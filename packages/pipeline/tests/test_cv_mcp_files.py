"""Tests for cv_get_file: read-only PDF export of one application."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from cv_mcp.pipeline import (  # noqa: E402
    CvRepo,
    FileAccessError,
    get_application_files,
)

NAME = "2026-12-openai"
CV_PDF = b"%PDF-1.7\n% fake CV\n%%EOF\n"
CL_PDF = b"%PDF-1.7\n% fake cover letter\n%%EOF\n"
CV_FILE = "CV - OpenAI - Security Lead.pdf"
CL_FILE = "CoverLetter - OpenAI - Security Lead.pdf"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CvRepo:
    for var in ("APP_DIR", "DATA_DIR", "TRACKER_DIR"):
        monkeypatch.delenv(var, raising=False)
    app = tmp_path / "applications" / NAME
    app.mkdir(parents=True)
    (app / CV_FILE).write_bytes(CV_PDF)
    (app / CL_FILE).write_bytes(CL_PDF)
    (app / "CV - OpenAI - Security Lead.tex").write_text("\\documentclass{x}\n")
    (app / "meta.yml").write_text("company: OpenAI\n")
    return CvRepo(tmp_path, engine_root=tmp_path / "_no_engine")


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(root)): (p.lstat().st_size, p.lstat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
    }


# --- pipeline layer ---------------------------------------------------------


def test_get_cv_nominal(repo: CvRepo) -> None:
    files = get_application_files(repo, NAME, "cv")
    assert len(files) == 1
    item = files[0]
    assert item["kind"] == "cv"
    assert item["filename"] == CV_FILE
    assert item["mimeType"] == "application/pdf"
    assert item["size"] == len(CV_PDF)
    assert item["sha256"] == hashlib.sha256(CV_PDF).hexdigest()
    assert item["data"] == CV_PDF


def test_get_cover_letter(repo: CvRepo) -> None:
    files = get_application_files(repo, NAME, "cover_letter")
    assert [f["filename"] for f in files] == [CL_FILE]
    assert files[0]["data"] == CL_PDF


def test_get_both(repo: CvRepo) -> None:
    files = get_application_files(repo, NAME, "both")
    assert [(f["kind"], f["filename"]) for f in files] == [
        ("cv", CV_FILE),
        ("cover_letter", CL_FILE),
    ]


def test_is_read_only(repo: CvRepo) -> None:
    apps = repo.root / "applications"
    before = _snapshot(apps)
    get_application_files(repo, NAME, "both")
    assert _snapshot(apps) == before


def test_missing_application_folder(repo: CvRepo) -> None:
    with pytest.raises(FileNotFoundError, match="Unknown application"):
        get_application_files(repo, "2026-12-nope", "cv")


def test_missing_cover_letter_pdf(repo: CvRepo) -> None:
    (repo.root / "applications" / NAME / CL_FILE).unlink()
    with pytest.raises(FileNotFoundError, match="No cover letter PDF"):
        get_application_files(repo, NAME, "cover_letter")
    with pytest.raises(FileNotFoundError, match="No cover letter PDF"):
        get_application_files(repo, NAME, "both")
    # The CV alone still works.
    assert get_application_files(repo, NAME, "cv")[0]["filename"] == CV_FILE


def test_missing_both_pdfs(repo: CvRepo) -> None:
    app = repo.root / "applications" / NAME
    for pdf in app.glob("*.pdf"):
        pdf.unlink()
    with pytest.raises(FileNotFoundError, match="No CV or cover letter PDF"):
        get_application_files(repo, NAME, "both")


@pytest.mark.parametrize(
    "bad",
    [
        "../2026-12-openai",
        "..",
        "../../etc",
        "2026-12-openai/../../secret",
        "2026-12-openai/",
        "/etc/passwd",
        "2026-12-OpenAI",
        "2026-13-openai",
        "2026-12-open.ai",
        "2026-12-open_ai",
        "2026-12-openai\x00",
        "openai",
        "",
    ],
)
def test_rejects_bad_ids_and_traversal(repo: CvRepo, bad: str) -> None:
    with pytest.raises(ValueError, match="Invalid application id"):
        get_application_files(repo, bad, "cv")


def test_rejects_invalid_kind(repo: CvRepo) -> None:
    with pytest.raises(ValueError, match="Invalid kind"):
        get_application_files(repo, NAME, "resume")


def test_rejects_symlink_pdf_leaving_folder(repo: CvRepo, tmp_path: Path) -> None:
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF-1.4\nsecret\n")
    app = repo.root / "applications" / NAME
    (app / CV_FILE).unlink()
    os.symlink(outside, app / CV_FILE)
    with pytest.raises(FileAccessError, match="outside the application folder"):
        get_application_files(repo, NAME, "cv")
    assert outside.read_bytes() == b"%PDF-1.4\nsecret\n"


def test_rejects_symlink_to_other_application(repo: CvRepo) -> None:
    other = repo.root / "applications" / "2026-11-other"
    other.mkdir()
    (other / "CV.pdf").write_bytes(b"%PDF-1.4\nother\n")
    app = repo.root / "applications" / NAME
    (app / CV_FILE).unlink()
    os.symlink(other / "CV.pdf", app / CV_FILE)
    with pytest.raises(FileAccessError):
        get_application_files(repo, NAME, "cv")


def test_rejects_symlinked_application_folder(repo: CvRepo, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "CV.pdf").write_bytes(CV_PDF)
    os.symlink(outside, repo.root / "applications" / "2026-12-evil")
    with pytest.raises(FileAccessError, match="outside applications"):
        get_application_files(repo, "2026-12-evil", "cv")


def test_allows_symlink_inside_folder(repo: CvRepo) -> None:
    app = repo.root / "applications" / NAME
    (app / "CV.pdf").unlink(missing_ok=True)
    (app / CV_FILE).rename(app / "CV-real.pdf")
    os.symlink(app / "CV-real.pdf", app / CV_FILE)
    files = get_application_files(repo, NAME, "cv")
    assert {f["filename"] for f in files} == {"CV-real.pdf", CV_FILE}
    assert all(f["data"] == CV_PDF for f in files)


def test_rejects_oversized_pdf(repo: CvRepo) -> None:
    app = repo.root / "applications" / NAME
    (app / CV_FILE).write_bytes(b"%PDF-1.7\n" + b"0" * 2048)
    with pytest.raises(FileAccessError, match="over the 1024 byte limit"):
        get_application_files(repo, NAME, "cv", max_bytes=1024)


def test_default_cap_is_10_mb(repo: CvRepo) -> None:
    app = repo.root / "applications" / NAME
    big = app / CV_FILE
    with big.open("wb") as handle:
        handle.write(b"%PDF-1.7\n")
        handle.truncate(10 * 1024 * 1024 + 1)
    with pytest.raises(FileAccessError, match="byte limit"):
        get_application_files(repo, NAME, "cv")


def test_rejects_non_pdf_content(repo: CvRepo) -> None:
    (repo.root / "applications" / NAME / CV_FILE).write_bytes(b"#!/bin/sh\necho hi\n")
    with pytest.raises(FileAccessError, match="does not look like a PDF"):
        get_application_files(repo, NAME, "cv")


def test_ignores_non_pdf_and_unrelated_files(repo: CvRepo) -> None:
    app = repo.root / "applications" / NAME
    (app / "notes.pdf").write_bytes(b"%PDF-1.4\n")
    files = get_application_files(repo, NAME, "both")
    assert {f["filename"] for f in files} == {CV_FILE, CL_FILE}


# --- MCP tool layer ---------------------------------------------------------

mcp_server = pytest.importorskip("cv_mcp.server")


def _call(arguments: dict) -> list:
    result = asyncio.run(mcp_server.mcp.call_tool("cv_get_file", {"params": arguments}))
    # FastMCP returns either content blocks or (content, structured).
    if isinstance(result, tuple):
        result = result[0]
    return list(result)


@pytest.fixture
def served(repo: CvRepo, monkeypatch: pytest.MonkeyPatch) -> CvRepo:
    monkeypatch.setenv("OUT_DIR", str(repo.root))
    return repo


def test_tool_is_registered_read_only() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    tool = next(t for t in tools if t.name == "cv_get_file")
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    # No inferred output schema: blobs must not be duplicated in structuredContent.
    assert tool.outputSchema is None


def test_tool_both_returns_json_and_embedded_blobs(served: CvRepo) -> None:
    blocks = _call({"name": NAME, "kind": "both"})
    assert [b.type for b in blocks] == ["text", "resource", "resource"]
    payload = json.loads(blocks[0].text)
    assert payload["ok"] is True
    assert payload["name"] == NAME
    by_kind = {f["kind"]: f for f in payload["files"]}
    assert set(by_kind) == {"cv", "cover_letter"}
    cv = by_kind["cv"]
    assert cv["filename"] == CV_FILE
    assert cv["mimeType"] == "application/pdf"
    assert cv["size"] == len(CV_PDF)
    assert cv["sha256"] == hashlib.sha256(CV_PDF).hexdigest()
    assert base64.b64decode(cv["content_base64"]) == CV_PDF
    assert cv["uri"].startswith(f"cv://applications/{NAME}/CV%20-%20OpenAI")

    blobs = {str(b.resource.uri): b.resource for b in blocks[1:]}
    assert blobs[cv["uri"]].mimeType == "application/pdf"
    assert base64.b64decode(blobs[cv["uri"]].blob) == CV_PDF
    cl_uri = by_kind["cover_letter"]["uri"]
    assert base64.b64decode(blobs[cl_uri].blob) == CL_PDF


def test_tool_without_inline_base64(served: CvRepo) -> None:
    blocks = _call({"name": NAME, "kind": "cv", "inline_base64": False})
    payload = json.loads(blocks[0].text)
    assert "content_base64" not in payload["files"][0]
    assert len(blocks) == 2
    assert base64.b64decode(blocks[1].resource.blob) == CV_PDF


def test_tool_traversal_returns_error(served: CvRepo) -> None:
    blocks = _call({"name": "../../etc/passwd", "kind": "cv"})
    assert len(blocks) == 1
    payload = json.loads(blocks[0].text)
    assert payload["ok"] is False
    assert "Invalid application id" in payload["error"]


def test_tool_missing_file_returns_error(served: CvRepo) -> None:
    (served.root / "applications" / NAME / CL_FILE).unlink()
    payload = json.loads(_call({"name": NAME, "kind": "cover_letter"})[0].text)
    assert payload["ok"] is False
    assert "No cover letter PDF" in payload["error"]


def test_tool_rejects_invalid_kind(served: CvRepo) -> None:
    from mcp.server.fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="kind"):
        _call({"name": NAME, "kind": "resume"})
