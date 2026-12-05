"""Post-generation fact check for cover letters (and any generated text).

Errors (fail the build):
  - ``name_accent``      — the locked name written with different accents
                           (e.g. "Jérôme" for "Jerome").
  - ``years``            — a years-of-experience claim other than the locked
                           value ("10+ years", "13 years", "thirteen years",
                           "20+ ans", "13 ans d'expérience", "plus de dix ans").
  - ``company_slug``     — the folder slug used as company name
                           ("Openai Mgr Startups Core", "openai-mgr-startups-core").
  - ``company_case``     — the company written with the wrong capitalization
                           ("Openai" instead of "OpenAI").
  - ``cv_link_missing``  — locked ``cv_url`` set but absent from the letter.

Warnings (reported, never fail): ``unverified_figure`` — a figure
(%, $, €, M/K/B, "N clients/customers") that appears neither in the job
posting nor in the resume data. Heuristic, so it only warns.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

from lib.locked_facts import cv_url, full_name, slug_variants

_URL_RE = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w-]+\.[\w.]+", re.IGNORECASE)

_NUMBER_WORDS = {
    # English
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "twenty-five": 25, "thirty": 30,
    # French
    "un": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "sept": 7, "huit": 8,
    "neuf": 9, "dix": 10, "onze": 11, "douze": 12, "treize": 13, "quatorze": 14, "quinze": 15,
    "seize": 16, "dix-sept": 17, "dix-huit": 18, "dix-neuf": 19, "vingt": 20,
    "vingt-cinq": 25, "trente": 30,
}  # fmt: skip
# Compound number words frequently appear in French and English prose.
for tens, base in (("twenty", 20), ("thirty", 30), ("forty", 40), ("fifty", 50)):
    _NUMBER_WORDS[tens] = base
    for unit in "one two three four five six seven eight nine".split():
        _NUMBER_WORDS[f"{tens}-{unit}"] = base + _NUMBER_WORDS[unit]
for tens, base in (("vingt", 20), ("trente", 30), ("quarante", 40), ("cinquante", 50)):
    _NUMBER_WORDS[tens] = base
    _NUMBER_WORDS[f"{tens} et un"] = base + 1
    for unit in "deux trois quatre cinq six sept huit neuf".split():
        _NUMBER_WORDS[f"{tens}-{unit}"] = base + _NUMBER_WORDS[unit]

_NUM = r"(?P<num>\d+|" + "|".join(sorted(map(re.escape, _NUMBER_WORDS), key=len, reverse=True)) + r")"
_YEARS_RE = re.compile(
    r"(?<![\w\-$€£])" + _NUM + r"(?P<plus>\s*\+)?\s*(?:-\s*)?(?P<unit>years?|yrs?|ans|années)\b",
    re.IGNORECASE,
)
# A duration that is not a seniority claim: "the next two years", "in the past
# 3 years", "2 years ago", "les deux dernières années".
_NOT_SENIORITY_BEFORE = re.compile(
    r"(?:next|last|past|coming|first|previous|recent|within the next|these|those|each|every|per|within|"
    r"prochaines?|dernières?|derniers?|ces|chaque|tous\s+les|toutes\s+les)\s+(?:\w+\s+)?$",
    re.IGNORECASE,
)
_NOT_SENIORITY_AFTER = re.compile(
    r"^\s*(?:ago|old|later|auparavant|plus tôt|from\s+now|plus\s+tard|à\s+venir)\b", re.IGNORECASE
)

_AMOUNT = r"\d+(?:(?:[.,]|[ \u00a0\u202f](?=\d{3}\b))\d+)*"
_SCALE = r"(?:[kmb]\b|bn\b|millions?\b|billions?\b|milliards?\b)"
_FIGURE_RE = re.compile(
    rf"(?<![\w.])(?:[$€£]\s*{_AMOUNT}(?:\s*{_SCALE})?|{_AMOUNT}\s*(?:%|{_SCALE}|"
    r"clients?\b|customers?\b|users?\b|utilisateurs?\b|entreprises?\b|companies\b|employees?\b|salariés?\b))",
    re.I,
)
_PRODUCT_RE = re.compile(r"\b[A-Z][A-Za-z]{1,}(?:-| )v?\d+(?:\.\d+)*(?:[ ]+[A-Z][a-z]+)?\b")


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    excerpt: str = ""
    severity: str = "error"  # "error" | "warning"

    def format(self) -> str:
        icon = "❌" if self.severity == "error" else "⚠️ "
        tail = f'  → "{self.excerpt}"' if self.excerpt else ""
        return f"{icon} [{self.code}] {self.message}{tail}"


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------


def letter_text(data: Any) -> str:
    """Flatten a cover-letter YAML mapping (or any nested data) into text."""
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        return "\n".join(letter_text(v) for k, v in data.items() if k != "theme")
    if isinstance(data, (list, tuple)):
        return "\n".join(letter_text(v) for v in data)
    return "" if data is None else str(data)


def rendered_letter_text(data: Any) -> str:
    """Check only fields the letter renderer puts on the page."""
    if not isinstance(data, dict):
        return letter_text(data)
    recipient = data.get("recipient") or {}
    fields = [recipient.get("name"), recipient.get("company")]
    fields.extend(data.get(key) for key in ("title", "opening", "closing", "closing_paragraph"))
    for section in data.get("sections", []):
        fields.extend([section.get("title"), section.get("content")])
    return letter_text(fields)


def _excerpt(text: str, start: int, end: int, pad: int = 30) -> str:
    snippet = text[max(0, start - pad) : end + pad]
    return re.sub(r"\s+", " ", snippet).strip()


def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


def _strip_urls(text: str) -> str:
    return _URL_RE.sub(lambda m: " " * len(m.group(0)), text)


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_name(text: str, facts: dict[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    clean = _strip_urls(text)
    spellings = {_strip_accents(word).casefold(): word for word in full_name(facts).split()}
    for m in re.finditer(r"\b[^\W\d_]+\b", unicodedata.normalize("NFC", clean)):
        actual = m.group()
        expected = spellings.get(_strip_accents(actual).casefold())
        if expected and actual.casefold() != expected.casefold():
            issues.append(Issue("name_accent", f'"{actual}" must be written "{expected}"', actual))
    return issues


def _years_value(token: str) -> int:
    return int(token) if token.isdigit() else _NUMBER_WORDS[token.lower()]


def check_years(text: str, facts: dict[str, Any]) -> list[Issue]:
    expected = facts.get("years_experience")
    if expected is None:
        return []
    issues: list[Issue] = []
    clean = _strip_urls(text)
    for m in _YEARS_RE.finditer(clean):
        before = clean[max(0, m.start() - 30) : m.start()]
        after = clean[m.end() : m.end() + 20]
        if _NOT_SENIORITY_BEFORE.search(before) or _NOT_SENIORITY_AFTER.search(after):
            continue
        value = _years_value(m.group("num"))
        if value == expected and not m.group("plus"):
            continue
        issues.append(
            Issue(
                "years",
                f"years of experience must be {expected}, found {m.group(0).strip()!r}",
                _excerpt(text, m.start(), m.end()),
            )
        )
    # "plus de dix ans" / "over a decade" style claims are caught above via the
    # number; "a decade" has no number, flag it explicitly.
    for m in re.finditer(r"\b(?:over|more than|nearly|almost|about)\s+(?:a|one|two)\s+decades?\b", clean, re.I):
        issues.append(
            Issue("years", f"vague seniority {m.group(0)!r}; use {expected} years", _excerpt(text, m.start(), m.end()))
        )
    return issues


def _word_pattern(name: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![\w-])" + r"[\s-]+".join(map(re.escape, re.split(r"[\s-]+", name))) + r"(?![\w-])",
        re.IGNORECASE,
    )


def check_company(text: str, company: str, app_name: str = "", raw_company: str = "") -> list[Issue]:
    if not company:
        return []
    issues: list[Issue] = []
    clean = _strip_urls(text)
    flagged: list[tuple[int, int]] = []
    if app_name:
        for variant in slug_variants(app_name, raw_company):
            if variant.casefold() == company.casefold():
                continue  # e.g. slug "openai" for company "OpenAI": case check handles it
            for m in _word_pattern(variant).finditer(clean):
                if (m.start(), m.end()) in flagged:
                    continue
                flagged.append((m.start(), m.end()))
                issues.append(
                    Issue(
                        "company_slug",
                        f"folder slug used as company name: {m.group(0)!r} (expected {company!r})",
                        _excerpt(text, m.start(), m.end()),
                    )
                )
    for m in _word_pattern(company).finditer(clean):
        if m.group(0) == company or any(s <= m.start() < e for s, e in flagged):
            continue
        if re.sub(r"[\s-]+", " ", m.group(0)) == company:
            continue
        issues.append(
            Issue(
                "company_case",
                f"company must be written {company!r}, found {m.group(0)!r}",
                _excerpt(text, m.start(), m.end()),
            )
        )
    return issues


def check_cv_link(text: str, facts: dict[str, Any]) -> list[Issue]:
    url = cv_url(facts)
    if not url:
        return []
    # Keep the host and complete profile path intact, even when PDF extraction
    # joins the URL scheme to the preceding word.
    target = re.sub(r"^https?://(?:www\.)?", "", url).rstrip("/")
    pattern = r"(?:https?://(?:www\.)?|(?<![\w/.-])(?:www\.)?)" + re.escape(target) + r"/?(?![\w/-])"
    if re.search(pattern, text, re.I):
        return []
    return [Issue("cv_link_missing", f"CV link {url} is missing from the letter")]


def _normalize_figure(fig: str) -> str:
    return re.sub(r"(?<=\d)[,.](?=\d{3}\b)", "", re.sub(r"\s+", "", fig)).casefold()


def check_figures(text: str, sources: Iterable[str]) -> list[Issue]:
    corpus = {_normalize_figure(m.group()) for source in sources for m in _FIGURE_RE.finditer(source)}

    issues: list[Issue] = []
    seen: set[str] = set()
    for m in _FIGURE_RE.finditer(_strip_urls(text)):
        fig = m.group(0).strip()
        digits = re.sub(r"\D", "", fig)
        key = _normalize_figure(fig)
        if not digits or key in seen:
            continue
        seen.add(key)
        if key in corpus:
            continue
        issues.append(
            Issue(
                "unverified_figure",
                f"figure {fig!r} not found in the job posting or resume — verify it is not invented",
                _excerpt(text, m.start(), m.end()),
                severity="warning",
            )
        )
    return issues


def check_text(
    text: str,
    facts: dict[str, Any],
    company: str = "",
    app_name: str = "",
    raw_company: str = "",
    sources: Iterable[str] = (),
    require_cv_link: bool = True,
) -> Report:
    issues: list[Issue] = []
    issues += check_name(text, facts)
    issues += check_years(text, facts)
    issues += check_company(text, company, app_name, raw_company)
    if require_cv_link:
        issues += check_cv_link(text, facts)
    sources = tuple(sources)
    issues += check_figures(text, sources)
    corpus = " ".join(" ".join(sources).casefold().split())
    clean = _strip_urls(text)
    durations = [duration.span() for duration in _YEARS_RE.finditer(clean)]
    for match in _PRODUCT_RE.finditer(clean):
        product = match.group()
        if any(match.start() <= start < match.end() for start, _ in durations):
            continue
        if re.match(
            r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d",
            product,
            re.I,
        ):
            continue
        if product.casefold() not in corpus:
            issues.append(Issue("unverified_product", f"Verify product name {product!r}", product, "warning"))
    return Report(issues)


def normalize_letter_company(data: dict, company: str, app_name: str) -> dict:
    """Replace slug/casing leaks in prose, preserving links and email addresses."""
    variants = [*slug_variants(app_name), company]
    aliases = "|".join(_word_pattern(v).pattern for v in sorted(set(variants), key=len, reverse=True) if v)
    if not aliases:
        return data
    pattern = re.compile(f"(?P<link>{_URL_RE.pattern})|{aliases}", re.I)

    def replace(value):
        if isinstance(value, dict):
            return {k: replace(v) for k, v in value.items()}
        if isinstance(value, list):
            return [replace(v) for v in value]
        if isinstance(value, str):
            return pattern.sub(lambda m: m.group() if m.group("link") else company, value)
        return value

    result = replace(data)
    if isinstance(result.get("recipient"), dict):
        result["recipient"]["company"] = company
    return result
