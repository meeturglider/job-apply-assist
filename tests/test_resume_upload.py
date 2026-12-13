from __future__ import annotations

import base64
import io
import zipfile
from pathlib import Path

import pytest
from docx import Document
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.profile.convert import to_master_markdown
from app.profile.documents import ResumeFileError, extract_resume_text
from app.profile.master_resume import parse_master_resume_text

PLAIN_RESUME = """Jane Doe
Senior Platform Engineer | jane@example.com | Pune, India

SUMMARY
Platform engineer with 9 years building cloud infrastructure on GCP and Kubernetes.

SKILLS
Cloud: Google Cloud, Kubernetes, Terraform
Languages: Python, Go

EXPERIENCE
Acme Corp — Senior Platform Engineer
January 2020 – Present, Pune
* Built GKE platform for 40 teams with Terraform modules and
reusable CI templates.
* Cut deploy time 60% with GitHub Actions pipelines.

Globex — Cloud Engineer
06/2016 - 12/2019 | Bengaluru
* Migrated 120 VMs to Google Cloud.

EDUCATION
B.Tech Computer Science
Pune University, 2015

CERTIFICATIONS
Professional Cloud Architect (Google)
"""


def _profile(text: str):  # type: ignore[no-untyped-def]
    return parse_master_resume_text(to_master_markdown(text), source="resume.pdf")


def test_converter_reads_a_typical_resume_without_adding_text() -> None:
    markdown = to_master_markdown(PLAIN_RESUME)
    profile = parse_master_resume_text(markdown, source="resume.pdf")

    assert profile.identity.name == "Jane Doe"
    assert profile.identity.email == "jane@example.com"
    roles = [(e.company, e.role, e.start, e.end, e.location) for e in profile.experience]
    assert roles == [
        ("Acme Corp", "Senior Platform Engineer", "Jan 2020", "Present", "Pune"),
        ("Globex", "Cloud Engineer", "Jun 2016", "Dec 2019", "Bengaluru"),
    ]
    # A bullet wrapped across two lines by the PDF is joined back together.
    assert profile.experience[0].bullets[0].endswith("and reusable CI templates.")
    assert {"Kubernetes", "Terraform", "Python"} <= set(profile.skills)
    assert [c.name for c in profile.certifications] == ["Professional Cloud Architect (Google)"]
    assert profile.education[0].degree == "B.Tech Computer Science"

    # Rearranging only: every word in the output comes from the input or the layout markers.
    def words(text: str) -> set[str]:
        return {
            word.strip(",.:;|()") for word in text.replace("—", " ").replace("/", " ").split()
        } - {""}

    layout = {"#", "##", "###", "*", "📅", "–", "PROFESSIONAL", "CORE", "Jan", "Jun", "Dec"}
    assert words(markdown) - words(PLAIN_RESUME) <= layout


def test_converter_handles_role_and_company_on_separate_lines() -> None:
    profile = _profile(
        """John Smith
john@example.com

Professional Experience
Site Reliability Engineer
Initech
Mar 2019 - Present
- Ran Kubernetes clusters on GKE.
Systems Administrator
Hooli
2014 - 2019
- Managed Linux servers.

Technical Skills
Linux, Kubernetes, Prometheus
"""
    )
    roles = [(e.role, e.company, e.start) for e in profile.experience]
    assert roles == [
        ("Site Reliability Engineer", "Initech", "Mar 2019"),
        # Year-only dates are kept as written, not turned into invented months.
        ("Systems Administrator", "Hooli", ""),
    ]
    assert {"Linux", "Kubernetes"} <= set(profile.skills)


def test_converter_leaves_the_app_layout_unchanged(master_text: str) -> None:
    assert to_master_markdown(master_text) == master_text


def _docx_bytes() -> bytes:
    document = Document()
    for line in PLAIN_RESUME.splitlines():
        if line.startswith("* "):
            document.add_paragraph(line[2:], style="List Bullet")
        else:
            document.add_paragraph(line)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf_bytes(lines: list[str]) -> bytes:
    """A minimal one-page PDF with one text line per entry (Helvetica, ASCII only)."""
    escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines]
    stream = "BT /F1 10 Tf 14 TL 50 780 Td " + " ".join(f"({line}) Tj T*" for line in escaped)
    stream += " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
    ]
    out = "%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


def _ascii_resume_lines() -> list[str]:
    text = PLAIN_RESUME.replace("—", "-").replace("–", "-").replace("* ", "- ")
    return text.splitlines()


def test_word_resume_text_keeps_bullets() -> None:
    text = extract_resume_text(_docx_bytes(), "jane.docx")
    assert "* Migrated 120 VMs to Google Cloud." in text
    profile = _profile(text)
    assert [e.company for e in profile.experience] == ["Acme Corp", "Globex"]


def test_pdf_resume_text_is_extracted() -> None:
    text = extract_resume_text(_pdf_bytes(_ascii_resume_lines()), "jane.pdf")
    assert "Acme Corp" in text
    profile = _profile(text)
    assert [e.role for e in profile.experience] == ["Senior Platform Engineer", "Cloud Engineer"]


def test_unusable_files_are_rejected_with_a_clear_reason() -> None:
    with pytest.raises(ResumeFileError, match=r"\.doc files"):
        extract_resume_text(b"anything", "old.doc")
    with pytest.raises(ResumeFileError, match="PDF, Word"):
        extract_resume_text(b"anything", "photo.png")
    with pytest.raises(ResumeFileError, match="5 MB"):
        extract_resume_text(b"x" * 5_000_001, "big.txt")
    with pytest.raises(ResumeFileError, match="scanned image"):
        extract_resume_text(_pdf_bytes(["Jane"]), "scan.pdf")
    with pytest.raises(ResumeFileError, match="could not be read"):
        extract_resume_text(b"not a pdf at all" * 20, "broken.pdf")

    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"0" * 31_000_000)
    with pytest.raises(ResumeFileError, match="too large"):
        extract_resume_text(bomb.getvalue(), "bomb.docx")


def _client(tmp_path: Path) -> TestClient:
    settings = Settings(
        llm_provider="none",
        master_resume_path=tmp_path / "MASTER_RESUME.md",
        portfolio_base_url="http://127.0.0.1:9",
        data_dir=tmp_path / "data",
        portal_mode=False,
        shared_password="",
    )
    return TestClient(create_app(settings))


def test_file_upload_route_accepts_word_and_rejects_bad_input(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        encoded = base64.b64encode(_docx_bytes()).decode()
        response = client.post(
            "/api/profile/resume/file", json={"filename": "jane.docx", "data_base64": encoded}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["experience_count"] == 2
        assert body["status"]["uploaded_resume"] is True

        bad = client.post(
            "/api/profile/resume/file", json={"filename": "jane.pdf", "data_base64": "%%%%"}
        )
        assert bad.status_code == 422

        scan = base64.b64encode(_pdf_bytes(["Jane"])).decode()
        rejected = client.post(
            "/api/profile/resume/file", json={"filename": "scan.pdf", "data_base64": scan}
        )
        assert rejected.status_code == 422
        assert "scanned image" in rejected.json()["detail"]
