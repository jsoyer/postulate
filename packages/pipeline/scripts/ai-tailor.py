#!/usr/bin/env python3
"""
Tailor CV and generate cover letter using AI (Gemini, Claude, OpenAI, Mistral, Ollama).

Usage:
    scripts/ai-tailor.py <application-dir> [--cv-only | --cl-only] [--provider PROVIDER]

Providers:
    gemini   — Google Gemini (default, GEMINI_API_KEY)
    claude   — Anthropic Claude (ANTHROPIC_API_KEY)
    openai   — OpenAI GPT (OPENAI_API_KEY)
    mistral  — Mistral AI (MISTRAL_API_KEY)
    ollama   — Local Ollama server (no key, OLLAMA_HOST, OLLAMA_MODEL)

Flow:
    cv.yml + job.txt → AI → cv-tailored.yml → render.py → CV.tex → PDF
    cv.yml + job.txt → AI → coverletter.yml → render.py → CoverLetter.tex → PDF
"""

import argparse
import importlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

try:
    import yaml
except ImportError:
    print("❌ pyyaml required: pip install pyyaml")
    sys.exit(1)

from lib.ai import DEFAULT_AI, call_ai, KEY_ENV, VALID_PROVIDERS, PROVIDER_MODELS, record_ai_backends
from lib.factcheck import check_text, letter_text, normalize_letter_company, rendered_letter_text
from lib.locked_facts import application_company, default_facts_path, load_locked_facts, prompt_block
from lib.common import setup_logging, REPO_ROOT

# --- Script paths (resolved at import time) ---
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_RENDER_PY = os.path.join(_SCRIPT_DIR, "render.py")

# --- Auto-trim prompts ---
CV_TRIM_PROMPT = """\
The following CV YAML currently renders to {pages} pages but MUST fit in 2 pages.

Reduce it by:
1. Trim experience[0].items to {target_bullets} bullets maximum (keep the most impactful ones)
2. Shorten profile to 3 sentences maximum
3. Shorten each key_wins text to 1 concise sentence
4. Do NOT change any other sections

Return ONLY valid YAML with the exact same structure and keys — no markdown fences, no comments:

{yaml_text}"""

CL_TRIM_PROMPT = """\
The following cover letter YAML currently renders to {pages} pages but MUST fit in 1 page.

Reduce it by:
1. Shorten the "About Me" section to 2-3 sentences
2. Shorten "Why <company>?" to 2-3 sentences
3. Reduce "Why Me?" to 3 short paragraphs maximum
4. Keep the closing_paragraph as-is

Return ONLY valid YAML with the exact same structure and keys — no markdown fences, no comments:

{yaml_text}"""



_KEEP_FROM_MASTER = (
    "personal",
    "early_career",
    "education",
    "certifications",
    "awards",
    "publications",
    "languages",
    "interests",
)


def _fill_from_master(data: dict, master: dict) -> dict:
    """Copy sections the prompt forbids changing if the model dropped them."""
    if not isinstance(master, dict):
        return data
    for key in _KEEP_FROM_MASTER:
        if key not in data or data[key] in (None, "", [], {}):
            if key in master:
                data[key] = master[key]
    master_exp = master.get("experience") or []
    tailored_exp = data.get("experience") or []
    if master_exp and tailored_exp and len(tailored_exp) < len(master_exp):
        data["experience"] = [tailored_exp[0]] + master_exp[1:]
    return data


def _atomic_write(path: str, content: str) -> None:
    """Write content to path atomically using a temp file + os.replace."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def fetch_url_text(url):
    """Fetch URL and extract plain text (simple HTML stripping)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r} (only http/https)")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:15000]


# ---------------------------------------------------------------------------
# YAML helpers
# ---------------------------------------------------------------------------


def fix_yaml_bold(yaml_text):
    """Quote YAML values that start with ** (bold markdown) to prevent parse errors.
    key: **bold text**  →  key: "**bold text**"
    """
    return re.sub(
        r"^(\s*(?:-\s+)?\w[\w\s-]*:\s)(\*\*.+)$",
        lambda m: m.group(1) + '"' + m.group(2).replace('"', '\\"') + '"',
        yaml_text,
        flags=re.MULTILINE,
    )


def extract_yaml_block(text):
    """Extract YAML content from a response that may contain markdown fences."""
    match = re.search(r"```ya?ml\s*\n(.*?)```", text, re.DOTALL)
    if match:
        body = match.group(1).strip()
    else:
        match = re.search(r"```\s*\n(.*?)```", text, re.DOTALL)
        body = match.group(1).strip() if match else text.strip()
    for marker in ("personal:", "recipient:"):
        idx = body.find(marker)
        if idx > 0:
            body = body[idx:]
            break
    return fix_yaml_bold(body)


# ---------------------------------------------------------------------------
# Auto-trim helpers
# ---------------------------------------------------------------------------


def count_pdf_pages(pdf_path):
    """Count pages in a PDF. Returns -1 on failure."""
    try:
        from pathlib import Path

        check_pages = importlib.import_module("check-pages")
        return check_pages.count_pages(Path(pdf_path))
    except Exception:
        return -1


def render_and_compile(yml_path, tex_path, app_dir, xelatex):
    """Render YAML → LaTeX (via render.py) then compile to PDF (via xelatex).
    Returns PDF path on success, None on failure."""
    is_cl = "coverletter" in os.path.basename(yml_path).lower()
    python = os.environ.get("PYTHON") or sys.executable
    render_cmd = [python, _RENDER_PY, "-d", yml_path, "-o", tex_path]
    if is_cl:
        cv_data = os.path.join(app_dir, "cv-tailored.yml")
        if not os.path.exists(cv_data):
            data_dir = os.environ.get("DATA_DIR") or os.path.join(str(REPO_ROOT), "data")
            cv_data = os.path.join(data_dir, "cv.yml")
        render_cmd += ["--cv-data", cv_data]
    try:
        subprocess.run(render_cmd, check=True, capture_output=True, cwd=str(REPO_ROOT))
    except subprocess.CalledProcessError as e:
        log.warning("render.py failed: %s", e.stderr.decode(errors="ignore")[:200])
        return None

    env = os.environ.copy()
    awesome = os.environ.get("AWESOME_CV_DIR") or os.path.join(str(REPO_ROOT), "awesome-cv")
    env["TEXINPUTS"] = os.path.abspath(awesome) + ":" + env.get("TEXINPUTS", "")
    try:
        subprocess.run(
            [xelatex, "-interaction=nonstopmode", "-output-directory", app_dir, tex_path],
            check=True,
            capture_output=True,
            env=env,
            cwd=str(REPO_ROOT),
        )
    except subprocess.CalledProcessError:
        log.warning("xelatex failed (check %s manually)", tex_path)
        return None

    pdf_path = tex_path[:-4] + ".pdf" if tex_path.endswith(".tex") else tex_path + ".pdf"
    return pdf_path if os.path.exists(pdf_path) else None


class TrimFailed(RuntimeError):
    """Auto-trim could not compile or fit the page limit. Cover letter should still run."""


def _app_tex_path(app_dir, kind, company, position):
    """kind is 'CV' or 'CoverLetter'."""
    if company and position:
        return os.path.join(app_dir, f"{kind} - {company} - {position}.tex")
    return os.path.join(app_dir, f"{kind}.tex")


def trim_to_pages(app_dir, yml_path, tex_path, api_key, provider, page_limit, max_iterations=3, model=None, rules=None):
    """Render → compile → check pages → AI-trim loop until the PDF fits within page_limit.

    Raises TrimFailed if the document is still over the limit after max_iterations
    (or if compile/page-count fails). Skip only when xelatex is missing.
    """
    xelatex = os.environ.get("XELATEX") or shutil.which("xelatex")
    if not xelatex:
        log.warning("xelatex not in PATH — skipping auto-trim (set XELATEX env var to override)")
        return

    is_cl = "coverletter" in os.path.basename(yml_path).lower()

    def _fail(msg, *args):
        log.error(msg, *args)
        raise TrimFailed(msg % args if args else msg)

    for i in range(max_iterations):
        print(f"   Compiling to check page count (attempt {i + 1}/{max_iterations})...", flush=True)
        pdf_path = render_and_compile(yml_path, tex_path, app_dir, xelatex)
        if not pdf_path:
            _fail("Compilation failed — cannot enforce %d-page limit on %s", page_limit, yml_path)

        pages = count_pdf_pages(pdf_path)
        if pages == -1:
            _fail("Could not count pages — cannot enforce %d-page limit on %s", page_limit, yml_path)
        if pages <= page_limit:
            print(f"   Fits in {pages} page(s) (limit: {page_limit})")
            return

        print(f"   {pages} page(s) — needs trimming (limit: {page_limit})", flush=True)

        with open(yml_path, encoding="utf-8") as f:
            yaml_text = f.read()

        if is_cl:
            prompt = CL_TRIM_PROMPT.format(pages=pages, yaml_text=yaml_text)
        else:
            try:
                bullets = len(yaml.safe_load(yaml_text).get("experience", [{}])[0].get("items", []))
            except Exception:
                bullets = 5
            target_bullets = max(3, bullets - 2)
            prompt = CV_TRIM_PROMPT.format(
                pages=pages,
                bullet_count=bullets,
                target_bullets=target_bullets,
                yaml_text=yaml_text,
            )

        model_label = f" ({model})" if model else ""
        print(f"   Asking {provider}{model_label} to trim...", flush=True)
        prompt += "\n" + (rules or prompt_block(load_locked_facts(), application_company(Path(app_dir)), letter=is_cl))
        result = call_ai(prompt, provider, api_key, model=model)
        trimmed = extract_yaml_block(result)

        try:
            yaml.safe_load(trimmed)
        except yaml.YAMLError:
            _fail("Trim returned invalid YAML")

        _atomic_write(yml_path, trimmed)

    pdf_path = render_and_compile(yml_path, tex_path, app_dir, xelatex)
    if pdf_path:
        pages = count_pdf_pages(pdf_path)
        if pages <= page_limit:
            print(f"   Fits in {pages} page(s) after {max_iterations} trim(s)")
            return
    _fail("Still too long after %d trim(s) — %s exceeds %d pages", max_iterations, yml_path, page_limit)


# ---------------------------------------------------------------------------
# Core tailoring functions
# ---------------------------------------------------------------------------


def _facts(cv_data_path):
    return load_locked_facts(default_facts_path(str(Path(cv_data_path).parent)))


def tailor_cv(app_dir, job_url, job_text, api_key, provider, cv_data_path="data/cv.yml", model=None, dry_run=False):
    """Tailor the CV using the selected AI provider. Returns YAML, not LaTeX."""
    with open(cv_data_path, encoding="utf-8") as f:
        cv_yaml = f.read()

    prompt = f"""You are an expert career advisor specializing in Sales Engineering, \
Pre-Sales, and Technical Leadership roles.

I need you to tailor my resume YAML data for a specific job application.

### Target Job Posting
Content extracted from {job_url}:

{job_text}

### My Master Resume (YAML format)

```yaml
{cv_yaml}
```

### Instructions

1. **Analyze** the job description and identify the top 5-7 key requirements/skills.
2. **Rewrite** ONLY these sections to better align with the target role:
   - `profile`: Rewrite the summary to mirror the job's language. 3-4 sentences max.
   - `skills`: Reorder categories and adjust items. Add relevant keywords from the job posting.
   - `key_wins`: Rewrite titles and text to emphasize relevant achievements.
   - `experience[0].items` (the RVP role ONLY): Rewrite bullet labels and text to emphasize \
relevant accomplishments.
3. **Do NOT change**: `personal`, `experience[1:]` (past roles), `early_career`, `education`, \
`certifications`, `awards`, `publications`, `languages`, `interests`.
4. **Output format**: Return ONLY valid YAML with the exact same structure and keys as the input. \
No markdown fences, no comments, no explanations — just raw YAML.
5. **YAML rules**:
   - Use `>-` for multiline text (profile, key_wins text)
   - Use `**bold**` for emphasis (render.py converts this to LaTeX bold)
   - Never use LaTeX commands — this is YAML, not LaTeX
   - Do NOT escape special characters (& % $ #) — render.py handles escaping
6. **Tone**: Professional, leadership-focused, results-driven. Strong action verbs and metrics.
7. **Length constraint**: Keep content concise — the final PDF must fit on 2 pages."""

    company = application_company(Path(app_dir), job_text)
    prompt += "\n" + prompt_block(_facts(cv_data_path), company, letter=False)
    result = call_ai(prompt, provider, api_key, model=model)
    yaml_text = extract_yaml_block(result)

    try:
        data = yaml.safe_load(yaml_text)
        if not isinstance(data, dict) or "personal" not in data:
            raise ValueError("Missing 'personal' key — not a valid CV YAML")
    except (ValueError, yaml.YAMLError):
        if dry_run:
            log.warning("AI returned invalid YAML")
            print("--- AI response (cv-tailored.yml) ---")
            print(result)
            return None
        raw_path = os.path.join(app_dir, "cv-tailored-raw.txt")
        _atomic_write(raw_path, result)
        log.warning("AI returned invalid YAML")
        log.warning("Raw output saved to: %s", raw_path)
        log.warning("Fix the YAML manually and save as cv-tailored.yml")
        return None

    master = yaml.safe_load(cv_yaml) or {}
    data = _fill_from_master(data, master)
    yaml_text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)

    output = os.path.join(app_dir, "cv-tailored.yml")
    if dry_run:
        print(f"[DRY RUN] Would write: {output}")
        print("--- AI response (cv-tailored.yml) ---")
        print(yaml_text)
        return None
    _atomic_write(output, yaml_text)
    return output


def generate_cover_letter(
    app_dir, job_url, job_text, api_key, provider, cv_data_path="data/cv.yml", model=None, dry_run=False
):
    """Generate cover letter YAML using the selected AI provider."""
    with open(cv_data_path, encoding="utf-8") as f:
        cv_yaml = f.read()

    company = application_company(Path(app_dir), job_text)

    prompt = f"""You are an expert career advisor specializing in Sales Engineering, \
Pre-Sales, and Technical Leadership roles.

I need you to write a cover letter as YAML data for a specific job application.

### Target Job Posting
Content extracted from {job_url}:

{job_text}

### My Resume (YAML, for context)

```yaml
{cv_yaml}
```

### Output Format

Return ONLY valid YAML with this exact structure (no markdown fences, no comments):

recipient:
  name: [Hiring Manager name if found in job posting, else "Talent Acquisition Team"]
  company: {company}

title: "Application for [exact position title from job posting]"
opening: "Dear [recipient name],"
closing: "Best regards,"

sections:
  - title: About Me
    content: >-
      [3-4 sentences. Confident opening. Current role, scope and a key achievement from the resume.]
  - title: "Why {company}?"
    content: >-
      [4-5 sentences. Genuine enthusiasm. Reference specific details from the job posting.]
  - title: Why Me?
    content: >-
      [4-5 short paragraphs with **Bold Title:** format. Map strengths to company needs with metrics.]

closing_paragraph: >-
  [2-3 sentences. Thank them, express enthusiasm, mention next steps.]

### Rules
- Use `>-` for multiline content
- Use `**bold**` for emphasis (converted to LaTeX bold by render.py)
- Do NOT use LaTeX commands — this is YAML, not LaTeX
- Do NOT escape special characters (& % $ #) — render.py handles that
- Tone: Confident but not arrogant. Strategic and business-oriented.
- Length: Must fit on a single page when rendered."""

    prompt += "\n" + prompt_block(_facts(cv_data_path), company)
    result = call_ai(prompt, provider, api_key, model=model)
    yaml_text = extract_yaml_block(result)

    try:
        data = yaml.safe_load(yaml_text)
        if not isinstance(data, dict) or "sections" not in data:
            raise ValueError("Missing 'sections' key — not a valid cover letter YAML")
    except (ValueError, yaml.YAMLError):
        if dry_run:
            log.warning("AI returned invalid YAML")
            print("--- AI response (coverletter.yml) ---")
            print(result)
            return None
        raw_path = os.path.join(app_dir, "coverletter-raw.txt")
        _atomic_write(raw_path, result)
        log.warning("AI returned invalid YAML")
        log.warning("Raw output saved to: %s", raw_path)
        log.warning("Fix the YAML manually and save as coverletter.yml")
        return None

    output = os.path.join(app_dir, "coverletter.yml")
    if dry_run:
        print(f"[DRY RUN] Would write: {output}")
        print("--- AI response (coverletter.yml) ---")
        print(yaml_text)
        return None
    _atomic_write(output, yaml_text)
    return output


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _preserves_structure(original, repaired):
    if isinstance(original, dict):
        return isinstance(repaired, dict) and all(
            key in repaired and _preserves_structure(value, repaired[key]) for key, value in original.items()
        )
    if isinstance(original, list):
        return (
            isinstance(repaired, list)
            and len(original) == len(repaired)
            and all(_preserves_structure(old, new) for old, new in zip(original, repaired))
        )
    return isinstance(repaired, type(original))


def validate_generated(path, cv_path, job_text, provider, api_key, model, letter):
    path = Path(path)
    facts = _facts(cv_path)
    company = application_company(path.parent, job_text)
    master = Path(cv_path).read_text(encoding="utf-8")
    original = path.read_text(encoding="utf-8")
    data = yaml.safe_load(original)
    for attempt in range(2):
        if letter:
            normalized = normalize_letter_company(data, company, path.parent.name)
            if normalized != data:
                data = normalized
                _atomic_write(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        text = rendered_letter_text(data) if letter else letter_text(data)
        report = check_text(
            text, facts, company if letter else "", path.parent.name, sources=[master, job_text], require_cv_link=letter
        )
        for issue in report.issues:
            log.warning("%s", issue.format())
        if report.ok:
            break
        if attempt:
            break
        errors = "\n".join(issue.format() for issue in report.errors)
        prompt = (
            "Correct only the factual errors below. Preserve every field and the page limit. "
            "Return the entire corrected YAML.\n"
            + prompt_block(facts, company, letter)
            + "\nErrors:\n"
            + errors
            + "\nJob posting:\n"
            + job_text
            + "\nMaster CV:\n"
            + master
            + "\nYAML to correct:\n"
            + path.read_text(encoding="utf-8")
        )
        try:
            raw = call_ai(prompt, provider, api_key, model=model)
            repaired = yaml.safe_load(extract_yaml_block(raw))
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, yaml.YAMLError) as exc:
            log.warning("Repair failed (%s)", type(exc).__name__)
            repaired = None
        if not _preserves_structure(data, repaired):
            log.warning("Invalid repair for %s. Original YAML retained.", path)
            break
        data = repaired
        _atomic_write(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    if report.errors and os.environ.get("FACTCHECK", "").lower() != "warn":
        raise SystemExit(f"Fact check failed. Review {path}")
    return path.read_text(encoding="utf-8") != original


def refresh_corrected_pdf(app_dir, path, tex, page_limit):
    # Auto-trim compiled the earlier YAML. Publish the corrected document.
    xelatex = os.environ.get("XELATEX") or shutil.which("xelatex")
    if xelatex:
        pdf = render_and_compile(path, tex, app_dir, xelatex)
        if not pdf or not 1 <= count_pdf_pages(pdf) <= page_limit:
            raise SystemExit(f"Corrected document failed its {page_limit}-page check. Review {path}")


def main():
    parser = argparse.ArgumentParser(
        description="Tailor CV and cover letter using a logged-in CLI (claude, grok, codex, antigravity) or OpenCode HTTP"
    )
    parser.add_argument(
        "app_dir",
        help="Application directory (e.g. applications/2026-02-databricks)",
    )
    parser.add_argument(
        "--provider",
        default=os.environ.get("AI_PROVIDER", DEFAULT_AI),
        choices=sorted(VALID_PROVIDERS | {"gemini", "agy"}),
        help="AI provider (default: claude, or set AI_PROVIDER)",
    )
    parser.add_argument(
        "--cv-data",
        default=os.path.join(os.environ.get("DATA_DIR", "data"), "cv.yml"),
        help="Source CV YAML (default: $DATA_DIR/cv.yml)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--cv-only", action="store_true", help="Only tailor CV")
    group.add_argument("--cl-only", action="store_true", help="Only generate cover letter")
    parser.add_argument(
        "--auto-trim",
        action="store_true",
        help="After tailoring, loop render→compile→trim until PDF fits page limits (CV ≤ 2p, CL ≤ 1p)",
    )
    all_models = [m for ms in PROVIDER_MODELS.values() for m in ms]
    parser.add_argument(
        "--model",
        default=None,
        help=f"Override default model (e.g. {', '.join(all_models[:4])}…). Leave blank for provider default.",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Call the AI provider and show what would be written, but do not write any files or compile",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    log = setup_logging(args.verbose)

    from lib.ai_cli import BackendFailure, canonical_provider

    provider = canonical_provider(args.provider)
    model = args.model or None
    dry_run = args.dry_run
    if dry_run:
        print("[DRY RUN] No files will be written and no compilation will run.")

    key_var = KEY_ENV[provider]
    api_key = os.environ.get(key_var) if key_var else None
    print(f"🤖 Provider: {provider}" + (f" · Model: {model}" if model else ""), flush=True)
    if provider == "ollama":
        host = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
        ollama_model = model or os.environ.get("OLLAMA_MODEL", "llama3")
        print(f"   Host: {host}  Model: {ollama_model}", flush=True)

    app_dir = args.app_dir
    if not os.path.isdir(app_dir):
        log.error("Directory not found: %s", app_dir)
        sys.exit(1)

    # Read job URL / fallback to job.txt
    job_url = ""
    job_text = ""
    job_url_file = os.path.join(app_dir, "job.url")
    job_txt_file = os.path.join(app_dir, "job.txt")

    if os.path.exists(job_url_file):
        with open(job_url_file, encoding="utf-8") as f:
            job_url = f.read().strip().replace("\\", "")

    fetched = ""
    if job_url:
        print(f"🌐 Fetching: {job_url}")
        try:
            fetched = fetch_url_text(job_url)
            print(f"   Extracted {len(fetched)} characters")
        except Exception as e:
            log.warning("Could not fetch URL: %s", e)

    local = ""
    if os.path.exists(job_txt_file):
        with open(job_txt_file, encoding="utf-8") as f:
            local = f.read()

    def _usable(text: str) -> bool:
        low = (text or "").lower()
        if len(low) < 400:
            return False
        if "enable javascript" in low or "you need to enable javascript" in low:
            return False
        return True

    if _usable(fetched) and (not local or len(fetched) >= len(local)):
        job_text = fetched
    elif local.strip():
        job_text = local
        print(f"   Using fallback: {job_txt_file} ({len(local)} chars)")
    else:
        job_text = fetched

    if not job_text:
        log.error("No job description found. Provide job.url or job.txt")
        sys.exit(1)

    # Read meta.yml for company/position (needed for auto-trim .tex filenames)
    meta_company, meta_position = "", ""
    meta_path = os.path.join(app_dir, "meta.yml")
    if os.path.exists(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = yaml.safe_load(f)
            meta_company = (meta or {}).get("company", "")
            meta_position = (meta or {}).get("position", "")
        except Exception:
            pass

    trace_path = os.path.join(app_dir, "ai-backend.json")
    with record_ai_backends() as calls:
        if not dry_run:
            _atomic_write(trace_path, json.dumps({"ai_backend_used": None, "ai_backend_attempts": []}) + "\n")
        try:
            tailor_application(args, app_dir, job_url, job_text, provider, api_key, model, meta_company, meta_position)
        except BackendFailure as exc:
            raise SystemExit(str(exc)) from None
        finally:
            if not dry_run:
                used = next((call["used"] for call in reversed(calls) if call["used"]), None)
                trace = {"ai_backend_used": used, "ai_backend_attempts": calls}
                _atomic_write(trace_path, json.dumps(trace, indent=2) + "\n")


def tailor_application(args, app_dir, job_url, job_text, provider, api_key, model, meta_company, meta_position):
    dry_run = args.dry_run
    # CV tailoring
    cv_yml_path = None
    if not args.cl_only:
        print("🤖 Tailoring CV (YAML)...")
        cv_yml_path = tailor_cv(
            app_dir,
            job_url,
            job_text,
            api_key,
            provider,
            cv_data_path=args.cv_data,
            model=model,
            dry_run=dry_run,
        )
        if cv_yml_path:
            print(f"   ✅ {cv_yml_path}")
            if args.auto_trim:
                cv_tex = _app_tex_path(app_dir, "CV", meta_company, meta_position)
                print("📏 Auto-trimming CV to 2 pages...")
                try:
                    trim_to_pages(
                        app_dir,
                        cv_yml_path,
                        cv_tex,
                        api_key,
                        provider,
                        page_limit=2,
                        model=model,
                        rules=prompt_block(_facts(args.cv_data), application_company(Path(app_dir), job_text), False),
                    )
                except TrimFailed as exc:
                    log.error("%s — continuing with cover letter", exc)
            changed = validate_generated(cv_yml_path, args.cv_data, job_text, provider, api_key, model, letter=False)
            if changed and args.auto_trim:
                refresh_corrected_pdf(app_dir, cv_yml_path, cv_tex, 2)
        elif not dry_run:
            raise SystemExit("CV tailoring failed. Review cv-tailored-raw.txt")

    # Cover letter generation
    cl_yml_path = None
    if not args.cv_only:
        print("🤖 Generating cover letter (YAML)...")
        cl_yml_path = generate_cover_letter(
            app_dir,
            job_url,
            job_text,
            api_key,
            provider,
            cv_data_path=args.cv_data,
            model=model,
            dry_run=dry_run,
        )
        if cl_yml_path:
            print(f"   ✅ {cl_yml_path}")
            if args.auto_trim:
                cl_tex = _app_tex_path(app_dir, "CoverLetter", meta_company, meta_position)
                print("📏 Auto-trimming Cover Letter to 1 page...")
                try:
                    trim_to_pages(
                        app_dir,
                        cl_yml_path,
                        cl_tex,
                        api_key,
                        provider,
                        page_limit=1,
                        model=model,
                        rules=prompt_block(_facts(args.cv_data), application_company(Path(app_dir), job_text), True),
                    )
                except TrimFailed as exc:
                    log.error("%s — cover letter YAML kept", exc)
            changed = validate_generated(cl_yml_path, args.cv_data, job_text, provider, api_key, model, letter=True)
            if changed and args.auto_trim:
                refresh_corrected_pdf(app_dir, cl_yml_path, cl_tex, 1)
        elif not dry_run:
            raise SystemExit("Cover letter generation failed. Review coverletter-raw.txt")

    print(f"\n✨ Done! Next steps:")
    print(f"   1. Review YAML files in {app_dir}/")
    print(f"   2. make app NAME={os.path.basename(app_dir)}")


if __name__ == "__main__":
    main()
