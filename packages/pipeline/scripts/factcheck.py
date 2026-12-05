#!/usr/bin/env python3
"""Fact-check a generated cover letter against locked facts.

Usage:
    scripts/factcheck.py <letter> [--app-dir DIR] [--facts PATH] [--cv-data PATH] [--warn-only]

<letter> may be coverletter.yml, a rendered CoverLetter*.tex, a .txt/.md, or a
.pdf (needs pypdf). When --app-dir is omitted it defaults to the letter's
directory; meta.yml + job.txt there give the expected company name and the
sources used to verify figures.

Exit codes: 0 = clean (warnings allowed), 1 = fact errors, 2 = usage error.
--warn-only (or FACTCHECK=warn) reports errors but exits 0.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.factcheck import Report, check_text, rendered_letter_text  # noqa: E402
from lib.locked_facts import default_facts_path, load_locked_facts, resolve_company_name  # noqa: E402


def read_letter(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in (".yml", ".yaml"):
        return rendered_letter_text(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - env dependent
            raise SystemExit("❌ pypdf required to check PDFs: pip install pypdf") from exc
        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
        # XeTeX can position each glyph without encoding word spaces. Poppler
        # reconstructs those spaces from glyph coordinates in Awesome-CV PDFs.
        if shutil.which("pdftotext"):
            extracted = subprocess.run(
                ["pdftotext", "-layout", "-enc", "UTF-8", str(path.resolve()), "-"],
                capture_output=True,
                timeout=30,
            )
            if extracted.returncode == 0 and extracted.stdout.strip():
                text = extracted.stdout.decode("utf-8")
        return text
    text = path.read_text(encoding="utf-8")
    if suffix == ".tex":
        # Drop comments and the LaTeX escape backslashes; keep arguments.
        text = re.sub(r"(?<!\\)%.*", "", text)
        text = text.replace("\\&", "&").replace("\\%", "%").replace("\\$", "$").replace("\\#", "#")
    return text


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def check_letter(
    letter: Path,
    app_dir: Path | None = None,
    facts_path: Path | None = None,
    cv_data: Path | None = None,
) -> Report:
    app_dir = app_dir or letter.parent
    facts = load_locked_facts(facts_path or default_facts_path())
    meta = _read_yaml(app_dir / "meta.yml")
    job_text = _read(app_dir / "job.txt")
    raw_company = str(meta.get("company") or "")
    company = resolve_company_name(raw_company, app_dir.name, job_text)
    sources = [job_text, yaml.safe_dump(facts, allow_unicode=True)]
    if cv_data and cv_data.is_file():
        sources.append(_read(cv_data))
    return check_text(
        read_letter(letter),
        facts,
        company=company,
        app_name=app_dir.name,
        raw_company=raw_company,
        sources=sources,
    )


def print_report(report: Report, label: str) -> None:
    if not report.issues:
        print(f"✅ Fact check passed: {label}")
        return
    print(f"🔎 Fact check: {label}")
    for issue in report.issues:
        print(f"   {issue.format()}")
    print(f"   {len(report.errors)} error(s), {len(report.warnings)} warning(s)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fact-check a generated cover letter against locked facts")
    parser.add_argument("letter", type=Path, help="coverletter.yml, CoverLetter*.tex, .txt or .pdf")
    parser.add_argument("--app-dir", type=Path, help="Application dir (default: letter's directory)")
    parser.add_argument("--facts", type=Path, help="Locked facts YAML (default: $DATA_DIR/locked_facts.yml)")
    parser.add_argument("--cv-data", type=Path, help="Resume YAML used to verify figures (default: $DATA_DIR/cv.yml)")
    parser.add_argument("--warn-only", action="store_true", help="Report errors but exit 0")
    args = parser.parse_args(argv)

    if not args.letter.is_file():
        print(f"❌ Not found: {args.letter}", file=sys.stderr)
        return 2
    cv_data = args.cv_data or Path(os.environ.get("DATA_DIR") or "data") / "cv.yml"
    try:
        report = check_letter(args.letter, args.app_dir, args.facts, cv_data)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    print_report(report, str(args.letter))
    warn_only = args.warn_only or os.environ.get("FACTCHECK", "").lower() == "warn"
    if report.errors and not warn_only:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
