"""Locked facts: a single source of truth for facts the AI must never rewrite.

The consumer repo ships ``$DATA_DIR/locked_facts.yml`` (name, years of
experience, CV URL, …). Every tailoring / cover-letter prompt injects
:func:`prompt_block` so all backends (claude, grok, codex, …) see the same
verbatim values and anti-hallucination rules, and :mod:`lib.factcheck` checks
the generated letter against the same file.

This module also owns company display-name resolution
(:func:`resolve_company_name`): the letter must say "OpenAI", never the folder
slug "Openai Mgr Startups Core".
"""

from __future__ import annotations

import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Optional

import yaml

LOCKED_FACTS_FILENAME = "locked_facts.yml"

# Lower-case company name → canonical display name, for brands whose casing
# cannot be recovered by title-casing a slug. Only add names whose casing you
# have verified.
KNOWN_COMPANY_NAMES: dict[str, str] = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "snowflake": "Snowflake",
    "zscaler": "Zscaler",
    "datadog": "Datadog",
    "databricks": "Databricks",
    "mongodb": "MongoDB",
    "crowdstrike": "CrowdStrike",
    "sentinelone": "SentinelOne",
    "servicenow": "ServiceNow",
    "hashicorp": "HashiCorp",
    "github": "GitHub",
    "gitlab": "GitLab",
    "netskope": "Netskope",
    "cloudflare": "Cloudflare",
    "palo alto networks": "Palo Alto Networks",
    "paloalto": "Palo Alto Networks",
    "mistral": "Mistral AI",
    "mistral ai": "Mistral AI",
    "varonis": "Varonis",
    "elevenlabs": "ElevenLabs",
    "huggingface": "Hugging Face",
    "hugging face": "Hugging Face",
    "cyberark": "CyberArk",
    "sailpoint": "SailPoint",
    "jfrog": "JFrog",
    "pagerduty": "PagerDuty",
}

_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\S+@\S+\.\w+", re.IGNORECASE)
_HEADER_RE = re.compile(
    r"^[ \t]*(?:company|employer|entreprise|société)[ \t]*:[ \t]*([^\n]+?)[ \t]*$", re.IGNORECASE | re.MULTILINE
)
_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-")


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def default_facts_path(data_dir: Optional[str] = None) -> Path:
    base = data_dir or os.environ.get("DATA_DIR") or "data"
    return Path(base) / LOCKED_FACTS_FILENAME


def load_locked_facts(path: Optional[os.PathLike[str] | str] = None) -> dict[str, Any]:
    """Load locked facts. Returns {} when the file does not exist.

    A malformed file raises ValueError: silently tailoring without the facts
    is exactly the failure mode this file exists to prevent.
    """
    facts_path = Path(path) if path else default_facts_path()
    if not facts_path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(facts_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"{facts_path}: invalid YAML: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"{facts_path}: expected a mapping at top level")
    years = loaded.get("years_experience")
    if years is not None and type(years) is not int:
        raise ValueError(f"{facts_path}: years_experience must be an integer, got {years!r}")
    return loaded


def full_name(facts: dict[str, Any]) -> str:
    return str(facts.get("name") or "").strip()


def cv_url(facts: dict[str, Any]) -> str:
    """CV URL, or '' when unset/TODO."""
    url = str(facts.get("cv_url") or "").strip()
    return url if url.lower().startswith(("http://", "https://")) else ""


# ---------------------------------------------------------------------------
# Prompt injection
# ---------------------------------------------------------------------------


def _fact_lines(facts: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    name = full_name(facts)
    if name:
        lines.append(f"- Full name: {name} (exact spelling, including capitalization and accent marks)")
    years = facts.get("years_experience")
    if years is not None:
        lines.append(
            f'- Years of experience: exactly {years} (write "{years} years" / "{years} ans"; '
            f'never any other number, never "10+", "a decade", "20+ ans")'
        )
    url = cv_url(facts)
    if url:
        lines.append(f"- CV link: {url}")
    for key, label in (
        ("current_title", "Current title"),
        ("current_employer", "Current employer"),
        ("location", "Location"),
        ("email", "Email"),
        ("linkedin_url", "LinkedIn"),
    ):
        value = facts.get(key)
        if value:
            lines.append(f"- {label}: {value}")
    languages = facts.get("languages")
    if languages:
        lines.append(f"- Languages: {', '.join(str(lang) for lang in languages)}")
    employers = facts.get("previous_employers")
    if employers:
        lines.append(f"- Previous employers: {', '.join(str(e) for e in employers)}")
    for extra in facts.get("other_facts") or []:
        lines.append(f"- {extra}")
    return lines


def prompt_block(facts: dict[str, Any], company: str = "", letter: bool = True) -> str:
    """Prompt section with locked facts + anti-hallucination rules.

    Always returns the anti-invention rules, even when ``facts`` is empty.
    """
    parts = ["### Locked facts (authoritative — override anything else, including the resume)"]
    lines = _fact_lines(facts)
    parts.extend(lines or ["- (no locked facts file provided)"])
    parts.append("")
    parts.append("### Factual accuracy rules (mandatory)")
    rules = [
        "Use the locked facts above VERBATIM. If the resume or job posting disagrees with them, the locked facts win.",
        'NEVER invent products, product versions, model names (e.g. no made-up "GPT-N"/"Gemini N" names), '
        "customer names, customer counts, revenue, percentages or any other figure. Only use names and numbers "
        "that appear literally in the job posting or in the resume data.",
        "If you are not sure a fact is true, leave it out rather than guessing.",
    ]
    if company:
        rules.append(f'The company name is exactly "{company}" — use this spelling and capitalization everywhere.')
    if letter:
        url = cv_url(facts)
        if url:
            rules.append(f"Include the CV link {url} once in the letter (e.g. in the closing paragraph).")
        else:
            rules.append("Do not invent a CV or portfolio URL.")
    parts.extend(f"{i}. {rule}" for i, rule in enumerate(rules, 1))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Company display name
# ---------------------------------------------------------------------------


def slug_from_app_name(app_name: str) -> str:
    """'2026-11-openai-mgr-startups-core' → 'openai-mgr-startups-core'."""
    return _DATE_PREFIX_RE.sub("", os.path.basename(str(app_name).rstrip("/")))


def prettify_slug(slug: str) -> str:
    """Fallback display name from a slug, using known casings when possible."""
    words = [w for w in re.split(r"[-_\s]+", slug) if w]
    if not words:
        return ""
    return " ".join(w if any(c.isupper() for c in w) else w.capitalize() for w in words)


def _header_company(job_text: str) -> str:
    match = _HEADER_RE.search(job_text or "")
    if not match:
        return ""
    value = match.group(1).strip().strip("\"'")
    return value if 0 < len(value) <= 60 else ""


def _casing_in_text(name: str, job_text: str) -> str:
    """Most common casing of ``name`` in ``job_text`` (URLs ignored), or ''."""
    if not name or not job_text:
        return ""
    text = _URL_RE.sub(" ", job_text)
    pattern = re.compile(r"(?<![\w-])" + r"\s+".join(map(re.escape, name.split())) + r"(?![\w-])", re.IGNORECASE)
    forms = Counter(m.group(0) for m in pattern.finditer(text))
    if not forms:
        return ""
    # Prefer forms that are not all lower-case (handles, hashtags, emails).
    ranked = sorted(forms.items(), key=lambda kv: (kv[0].islower(), -kv[1]))
    return re.sub(r"\s+", " ", ranked[0][0])


def resolve_company_name(raw_company: str = "", app_name: str = "", job_text: str = "") -> str:
    """Best display name for the company, never the folder slug.

    Priority:
      1. ``Company: X`` header in the ingested job posting (job.txt).
      2. Longest leading word-prefix of the raw/meta company (or slug) that is a
         known brand, or that appears in the job posting (posting casing wins).
      3. The raw/meta company when it is not all lower-case (caller typed it).
      4. Prettified slug.
    """
    header = _header_company(job_text)
    if header:
        known = KNOWN_COMPANY_NAMES.get(header.lower())
        return known or header

    raw = re.sub(r"\s+", " ", (raw_company or "").strip())
    slug = slug_from_app_name(app_name) if app_name else ""
    candidates = [re.split(r"[-_\s]+", value) for value in (raw, slug) if value]
    prefixes = sorted(
        {" ".join(words[:n]) for words in candidates for n in range(1, len(words) + 1)},
        key=lambda prefix: (-len(prefix.split()), -len(prefix), prefix),
    )
    for prefix in prefixes:
        known = KNOWN_COMPANY_NAMES.get(prefix.lower())
        if known:
            return known
    for prefix in prefixes:
        in_text = _casing_in_text(prefix, job_text)
        if in_text:
            return in_text

    if raw and not raw.islower():
        return raw
    return prettify_slug(raw or slug)


def slug_variants(app_name: str, raw_company: str = "") -> list[str]:
    """Strings that betray a slug-as-company leak in a letter."""
    slug = slug_from_app_name(app_name)
    variants = {slug, slug.replace("-", " "), slug.replace("-", " ").title()}
    if raw_company:
        variants.add(raw_company.strip())
    return sorted(v for v in variants if v)


def application_company(app_dir: Path, job_text: str = "") -> str:
    meta_path = app_dir / "meta.yml"
    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    job_path = app_dir / "job.txt"
    local = job_path.read_text(encoding="utf-8") if job_path.is_file() else ""
    return resolve_company_name((meta or {}).get("company", ""), app_dir.name, local + "\n" + job_text)
