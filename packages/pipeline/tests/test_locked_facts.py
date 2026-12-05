import importlib
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from lib.factcheck import check_text
from lib.locked_facts import load_locked_facts, resolve_company_name

tailor = importlib.import_module("ai-tailor")
cli = importlib.import_module("factcheck")
FACTS = {"name": "Jerome Example", "years_experience": 14, "cv_url": "https://example.org/cv/"}


@pytest.mark.parametrize(
    ("raw", "folder", "posting", "expected"),
    [
        ("openai", "2026-12-openai", "Company: Example Labs", "Example Labs"),
        ("openai-mgr-startups", "2026-12-openai-mgr-startups", "OPENAI MGR STARTUPS", "OpenAI"),
        ("", "2026-12-palo-alto-networks-sales", "", "Palo Alto Networks"),
        ("acme", "2026-12-acme", "https://acme.example and AcMe", "AcMe"),
        ("eXample", "", "", "eXample"),
        ("", "2026-12-acme-labs", "", "Acme Labs"),
    ],
)
def test_display_name(raw, folder, posting, expected):
    assert resolve_company_name(raw, folder, posting) == expected


def test_optional_file(tmp_path):
    path = tmp_path / "locked_facts.yml"
    assert load_locked_facts(path) == {}
    path.write_text("years_experience: fourteen")
    with pytest.raises(ValueError):
        load_locked_facts(path)


@pytest.mark.parametrize("bad", ["Jérôme", "Jérome", "Jerôme"])
def test_name(bad):
    assert check_text(bad, FACTS, require_cv_link=False).errors[0].code == "name_accent"


@pytest.mark.parametrize(
    "claim", ["10+ years", "13 years", "20+ ans", "treize ans d’expérience", "plus de dix ans", "thirteen years"]
)
def test_seniority(claim):
    assert check_text(claim, FACTS, require_cv_link=False).errors[0].code == "years"


def test_valid_letter():
    assert check_text("Jerome, 14 years, 14 ans. Plans for the next two years. https://example.org/cv/", FACTS).ok


def test_errors_and_source_warnings():
    text = "OpenAI Mgr Startups Core and openai. 7 000 clients, $400, 55%, Gemini 4 Argon and GPT-6 Astra."
    report = check_text(text, FACTS, "OpenAI", "2026-12-openai-mgr-startups-core", sources=["55%"])
    assert {i.code for i in report.errors} == {"company_slug", "company_case", "cv_link_missing"}
    assert sorted(i.code for i in report.warnings) == ["unverified_figure"] * 2 + ["unverified_product"] * 2
    assert not check_text(text, {}, sources=[text]).warnings



@pytest.mark.parametrize("phrase", ["Over 14 years", "More than 14 years", "Nearly 14 years", "About 14 years",
                                  "14 years", "14+ years", "Over 14+ years", "Over 14 Years"])
def test_duration_is_not_a_product(phrase):
    report = check_text(f"{phrase} with Widget 9 Ultra.", FACTS, require_cv_link=False)
    assert [issue.excerpt for issue in report.warnings if issue.code == "unverified_product"] == ["Widget 9 Ultra"]


def test_rendered_link_keeps_complete_destination_and_short_label(tmp_path):
    renderer = importlib.import_module("render")
    url = "https://www.linkedin.com/in/example-profile/"
    facts = {**FACTS, "cv_url": url}
    label = "linkedin.com/in/example-profile"
    personal = yaml.safe_load((Path(tailor.__file__).resolve().parents[1] / "data/cv.yml").read_text())["personal"]
    letter = {
        "recipient": {"name": "Hiring Team", "company": "Example"},
        "title": "Application",
        "opening": "Dear Hiring Team,",
        "closing": "Sincerely,",
        "sections": [],
        "closing_paragraph": f"My CV is available at {url}.",
    }
    tex = tmp_path / "CoverLetter.tex"
    tex.write_text(renderer.render_coverletter(letter, personal))
    assert rf"\href{{{url}}}{{{label}}}." in tex.read_text()
    assert check_text(cli.read_letter(tex), facts).ok
    # The PDF checker requires the full profile path in extracted visible text.
    assert check_text(f"My CV is available at\n{label}.", facts).ok
    assert any(issue.code == "cv_link_missing" for issue in check_text(label[:-2], facts).errors)


@pytest.mark.skipif(shutil.which("xelatex") is None, reason="XeLaTeX is required to compile a PDF")
def test_link_fits_and_remains_clickable_in_pdf(tmp_path):
    from pypdf import PdfReader

    renderer = importlib.import_module("render")
    url = "https://www.linkedin.com/in/example-profile/"
    tex = tmp_path / "CoverLetter.tex"
    prose = renderer.render_letter_prose(f"My CV is available at {url}.")
    # Use a narrow paragraph so the full URL would be too wide on its own.
    tex.write_text(
        "\\documentclass{article}\n\\usepackage{hyperref}\n\\begin{document}\n"
        f"\\parbox{{145pt}}{{{prose}}}\n\\end{{document}}\n"
    )
    proc = subprocess.run(
        ["xelatex", "-interaction=nonstopmode", "-halt-on-error", tex.name],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout
    assert "Overfull" not in proc.stdout
    pdf = tex.with_suffix(".pdf")
    assert check_text(cli.read_letter(pdf), {**FACTS, "cv_url": url}).ok
    annotations = PdfReader(pdf).pages[0]["/Annots"]
    assert any(annotation.get_object()["/A"]["/URI"] == url for annotation in annotations)



def test_prompt_and_single_repair(tmp_path):
    folder = tmp_path / "2026-12-openai-sales"
    folder.mkdir()
    cv = tmp_path / "cv.yml"
    cv.write_text("personal: {}")
    (cv.parent / "locked_facts.yml").write_text(yaml.safe_dump(FACTS))
    bad = {"recipient": {"company": "openai"}, "sections": [{"content": "OpenAI Sales, 10+ years"}]}
    good = {"recipient": {"company": "OpenAI"}, "sections": [{"content": "14 years. https://example.org/cv/"}]}
    with patch.object(tailor, "call_ai", side_effect=[yaml.safe_dump(bad), yaml.safe_dump(good)]) as ai:
        path = tailor.generate_cover_letter(str(folder), "", "Job", "", "codex", str(cv))
        tailor.validate_generated(path, cv, "Job", "codex", "", None, True)
    first, repair = (call.args[0] for call in ai.call_args_list)
    for prompt in [first, repair]:
        assert all(term in prompt for term in ["Jerome Example", "14 years", "https://example.org/cv/", "OpenAI"])
    assert "[years]" in repair and "[cv_link_missing]" in repair
    assert "[company_slug]" not in repair and "[company_case]" not in repair
    assert yaml.safe_load((folder / "coverletter.yml").read_text()) == good


@pytest.mark.parametrize("advisory", [False, True])
def test_failed_retry_keeps_yaml(tmp_path, monkeypatch, advisory):
    monkeypatch.setenv("FACTCHECK", "warn" if advisory else "")
    cv = tmp_path / "cv.yml"
    cv.write_text("personal: {}")
    (tmp_path / "locked_facts.yml").write_text(yaml.safe_dump(FACTS))
    letter = tmp_path / "coverletter.yml"
    letter.write_text("sections: []")
    with patch.object(tailor, "call_ai", return_value="invalid: [") as ai:
        if advisory:
            tailor.validate_generated(letter, cv, "", "claude", "", None, True)
        else:
            with pytest.raises(SystemExit):
                tailor.validate_generated(letter, cv, "", "claude", "", None, True)
    ai.assert_called_once()
    assert letter.read_text() == "sections: []"


def test_standalone_checks_only_printed_fields(tmp_path, monkeypatch):
    facts = tmp_path / "facts.yml"
    facts.write_text(yaml.safe_dump(FACTS))
    letter = tmp_path / "coverletter.yml"
    letter.write_text(yaml.safe_dump({"cv_url": FACTS["cv_url"], "sections": []}))
    monkeypatch.delenv("FACTCHECK", raising=False)
    args = [str(letter), "--facts", str(facts)]
    assert cli.main(args) == 1
    assert cli.main([*args, "--warn-only"]) == 0
    letter.write_text(yaml.safe_dump({"closing_paragraph": FACTS["cv_url"]}))
    assert cli.main(args) == 0


def test_pdf_check_without_poppler(tmp_path, monkeypatch):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(400, 200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 12 100 Td (Jerome Example, thirteen years.) Tj ET")
    page[NameObject("/Contents")] = content
    pdf = tmp_path / "CoverLetter.pdf"
    writer.write(pdf)
    facts = tmp_path / "facts.yml"
    facts.write_text(yaml.safe_dump(FACTS))
    monkeypatch.setattr(cli.shutil, "which", lambda binary: None)
    assert {issue.code for issue in cli.check_letter(pdf, facts_path=facts).errors} == {"years", "cv_link_missing"}
