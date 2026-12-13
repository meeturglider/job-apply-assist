from __future__ import annotations

import asyncio
import email
import time
from email import policy
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.matching.scorer import analyze_match
from app.models import (
    ArtifactInfo,
    CandidateProfile,
    JobDescription,
    Requirement,
)
from app.tailoring.cover_letter import build_cover_letter


def _job() -> JobDescription:
    return JobDescription(
        title="Cloud Platform Engineer",
        company="Contoso",
        must_have=[
            Requirement(skill="Kubernetes"),
            Requirement(skill="Terraform"),
            Requirement(skill="Python"),
            Requirement(skill="COBOL"),
        ],
    )


class _ScriptedLLM:
    enabled = True
    model_name = "scripted"
    provider = "scripted"

    def __init__(self, paragraphs: list[str]) -> None:
        self.paragraphs = paragraphs

    async def json(self, *args: object, **kwargs: object) -> dict[str, Any]:
        return {"paragraphs": self.paragraphs}


class _DisabledLLM:
    enabled = False


def test_cover_letter_drops_sentences_the_evidence_does_not_support(
    profile: CandidateProfile,
) -> None:
    job = _job()
    analysis = analyze_match(job, profile)
    llm = _ScriptedLLM(
        [
            "The Cloud Platform Engineer role at Contoso fits the platform work I do every day.",
            "I built GCP landing zones with Terraform and Kubernetes. "
            "I also led a team of 40 engineers migrating workloads with Rust.",
            "I automated CI/CD pipelines with Jenkins and Python. "
            "I improved platform reliability for internal engineering teams.",
        ]
    )
    letter = asyncio.run(build_cover_letter(profile, job, analysis, llm))  # type: ignore[arg-type]
    assert letter.status == "ready"
    assert letter.method == "llm-checked"
    assert "Rust" not in letter.text
    assert "40 engineers" not in letter.text
    assert any("Rust" in sentence for sentence in letter.removed)
    assert "landing zones with Terraform and Kubernetes" in letter.text
    assert letter.text.startswith("Dear Hiring Team,")
    assert letter.text.rstrip().endswith(profile.identity.name)


def test_cover_letter_falls_back_to_evidence_when_the_draft_is_mostly_invented(
    profile: CandidateProfile,
) -> None:
    job = _job()
    analysis = analyze_match(job, profile)
    llm = _ScriptedLLM(["I wrote COBOL for 12 years and managed a $5M budget with Rust."])
    letter = asyncio.run(build_cover_letter(profile, job, analysis, llm))  # type: ignore[arg-type]
    assert letter.method == "deterministic"
    assert "COBOL" not in letter.text
    assert "Rust" not in letter.text
    assert "Cloud Platform Engineer role at Contoso" in letter.text


def test_cover_letter_without_llm_uses_only_evidence_and_skips_gaps(
    profile: CandidateProfile,
) -> None:
    job = _job()
    analysis = analyze_match(job, profile)
    letter = asyncio.run(
        build_cover_letter(profile, job, analysis, _DisabledLLM(), greeting_name="Dana")  # type: ignore[arg-type]
    )
    assert letter.method == "deterministic"
    assert letter.text.startswith("Dear Dana,")
    assert "COBOL" not in letter.text
    evidence = {item.text.rstrip(".") for item in profile.all_evidence()}
    examples = [line[2:] for line in letter.text.splitlines() if line.startswith("- ")]
    assert examples
    for line in examples:
        assert line.split(": ", 1)[1].rstrip(".") in evidence


def _settings(tmp_path: Path, master_text: str) -> Settings:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    return Settings(
        llm_provider="none",
        master_resume_path=master,
        portfolio_base_url="http://127.0.0.1:9",
        data_dir=tmp_path / "data",
        shared_password="",
        portal_mode=True,
        rate_limit_per_minute=240,
    )


def test_cover_letter_and_email_file_endpoints(tmp_path: Path, master_text: str) -> None:
    app = create_app(_settings(tmp_path, master_text))
    with TestClient(app) as client:
        registered = client.post(
            "/api/auth/register", json={"email": "letter@example.com", "password": "long-password"}
        )
        headers = {"x-csrf-token": str(registered.json()["csrf_token"])}
        uploaded = client.post(
            "/api/profile/resume",
            json={"text": master_text, "filename": "resume.md"},
            headers=headers,
        )
        assert uploaded.status_code == 200
        workspace = app.state.sessions.get(str(client.cookies.get("jobassist_session"))).workspace
        record = workspace._new_record("Contoso", "Cloud Platform Engineer", "")
        record.status = "analyzed"
        workspace.store.save(record)
        asyncio.run(workspace.profiles.load())
        profile_json = workspace.profiles.profile_path.read_text(encoding="utf-8")
        workspace._write(record.id, "profile.json", profile_json)
        job = _job()
        workspace._write(record.id, "job.json", job.model_dump_json())
        analysis = analyze_match(job, CandidateProfile.model_validate_json(profile_json))
        workspace._write(record.id, "analysis.json", analysis.model_dump_json())
        base = f"/api/applications/{record.id}"

        assert client.post(f"{base}/cover-letter", json={}).status_code == 403  # CSRF
        assert client.get(f"{base}/cover-letter.docx").status_code == 409
        started = client.post(f"{base}/cover-letter", json={}, headers=headers)
        assert started.status_code == 200
        for _ in range(200):
            letter = client.get(base).json()["record"]["cover_letter"]
            if letter["status"] != "writing":
                break
            time.sleep(0.02)
        assert letter["status"] == "ready"
        assert "Cloud Platform Engineer role at Contoso" in letter["text"]

        docx = client.get(f"{base}/cover-letter.docx")
        assert docx.status_code == 200
        assert docx.content[:2] == b"PK"
        assert "Cover Letter.docx" in docx.headers["content-disposition"]
        assert client.get(f"{base}/cover-letter.pdf").status_code == 404

        edited = client.put(
            f"{base}/cover-letter", json={"text": "Dear team,\n\nMy own words."}, headers=headers
        )
        assert edited.status_code == 200
        assert client.get(f"{base}/cover-letter.txt").text == "Dear team,\n\nMy own words."

        # Without a generated resume the email must not claim an attachment.
        drafted = client.post(
            f"{base}/outreach", json={"contact_email": "hr@contoso.example"}, headers=headers
        )
        assert drafted.status_code == 200
        assert "attached" not in drafted.json()["draft"]["body"]
        assert drafted.json()["attachment"] == ""

        workspace._write(record.id, "resume.pdf", b"%PDF-1.4 test")
        current = workspace.store.get(record.id)
        current.artifacts = [ArtifactInfo(kind="pdf", filename="resume.pdf", size=13)]
        workspace.store.save(current)
        drafted = client.post(f"{base}/outreach", json={}, headers=headers)
        assert "I've attached my resume" in drafted.json()["draft"]["body"]

        eml = client.get(f"{base}/email.eml")
        assert eml.status_code == 200
        assert eml.headers["content-type"].startswith("message/rfc822")
        message = email.message_from_bytes(eml.content, policy=policy.default)
        assert message["To"] == "hr@contoso.example"
        assert message["X-Unsent"] == "1"
        names = [part.get_filename() for part in message.iter_attachments()]
        assert any(name.endswith("Resume.pdf") for name in names)
        assert any(name.endswith("Cover Letter.docx") for name in names)
        body = message.get_body(preferencelist=("plain",))
        assert body is not None and "I've attached my resume" in body.get_content()


def test_interrupted_cover_letter_is_marked_as_error(tmp_path: Path, master_text: str) -> None:
    from app.models import CoverLetter
    from app.service import ApplicationService

    service = ApplicationService(_settings(tmp_path, master_text))
    record = service._new_record("Contoso", "Engineer", "")
    record.cover_letter = CoverLetter(status="writing")
    service.store.save(record)
    service.recover_interrupted()
    saved = service.store.get(record.id)
    assert saved is not None and saved.cover_letter is not None
    assert saved.cover_letter.status == "error"
