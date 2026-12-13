from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.config import Settings
from app.models import TailoredResume
from app.service import ApplicationService

JD = """
Senior Platform Engineer
We need a platform engineer with strong Google Cloud Platform, Kubernetes, Terraform,
Jenkins, CI/CD, Linux, and Python experience. Experience with IAM and cloud security helps.
"""


@pytest.mark.asyncio
async def test_analyze_and_generate_end_to_end(tmp_path: Path, master_text: str) -> None:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    settings = Settings(
        llm_provider="none",
        master_resume_path=master,
        portfolio_base_url="http://127.0.0.1:9",
        data_dir=tmp_path / "data",
        ollama_timeout_seconds=1,
    )
    service = ApplicationService(settings)
    record = service.start_analysis(text=JD, company="Acme", role="Senior Platform Engineer")
    status = await _wait(service, record.id)
    assert status == "analyzed"
    analyzed = service.get(record.id)
    assert analyzed is not None
    assert analyzed.score_status == "pending"
    assert analyzed.score == 0

    service.start_generation(record.id)
    status = await _wait(service, record.id, {"generated", "error"})
    assert status == "generated"
    generated = service.get(record.id)
    assert generated is not None
    assert generated.score > 0
    assert generated.score_status in {"current", "provisional"}
    kinds = {artifact.kind for artifact in generated.artifacts}
    assert {"markdown", "html", "docx"} <= kinds
    payload = service.analysis_payload(record.id)
    assert "metadata" in payload
    assert payload["metadata"]["method"] == "deterministic"
    assert payload["score"]["value"] == generated.score
    assert "final generated resume" in payload["score"]["summary"]
    assert "score.history" in payload
    assert "profile_strength" in payload
    assert payload["profile_strength"]["value"] > 0
    assert "separate from the final resume match" in payload["profile_strength"]["summary"]
    ats_checks = payload["metadata"]["ats"]["checks"]
    assert any(check["name"] == "DOCX text extraction" for check in ats_checks)

    updated_payload = await service.update_resume(
        record.id, TailoredResume.model_validate(payload["resume"])
    )
    updated = service.get(record.id)
    assert updated is not None
    assert updated.score_status in {"current", "provisional"}
    assert updated_payload["score"]["value"] == updated.score

    service.artifacts.delete(record.id, "score.json")
    migrated = service.analysis_payload(record.id)
    assert "score" in migrated
    assert service.get(record.id) is not None


async def _wait(
    service: ApplicationService, application_id: str, terminal: set[str] | None = None
) -> str:
    terminal = terminal or {"analyzed", "error", "needs_paste"}
    for _ in range(240):
        record = service.get(application_id)
        assert record is not None
        if record.status in terminal:
            return record.status
        await asyncio.sleep(0.05)
    raise AssertionError("Timed out waiting for background task.")


@pytest.mark.asyncio
async def test_failed_run_is_retried_in_place(tmp_path: Path, master_text: str) -> None:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    service = ApplicationService(
        Settings(
            llm_provider="none",
            master_resume_path=master,
            portfolio_base_url="http://127.0.0.1:9",
            data_dir=tmp_path / "data",
            ollama_timeout_seconds=1,
        )
    )
    failed = service._new_record("Acme", "Platform Engineer", "https://example.com/job", None)
    service._update(failed, status="needs_paste", message="The page had no text.")

    retried = service.start_analysis(text=JD, application_id=failed.id)
    assert retried.id == failed.id
    assert await _wait(service, failed.id) == "analyzed"
    assert len(service.list()) == 1

    # A finished analysis is not overwritten, even if a later step failed.
    analyzed = service.get(failed.id)
    assert analyzed is not None
    service._update(analyzed, status="error", message="Generation failed.")
    with pytest.raises(ValueError, match="failed runs"):
        service.start_analysis(text=JD, application_id=failed.id)


async def test_use_my_latest_resume_picks_up_resume_edits(tmp_path: Path, master_text: str) -> None:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    service = ApplicationService(
        Settings(
            llm_provider="none",
            master_resume_path=master,
            portfolio_base_url="http://127.0.0.1:9",
            data_dir=tmp_path / "data",
            ollama_timeout_seconds=1,
        )
    )
    record = service.start_analysis(text=JD)
    assert await _wait(service, record.id) == "analyzed"
    service.save_notes(record.id, [{"target": "Go", "text": "Wrote Go services at Example Corp."}])

    # The analysis keeps a snapshot of the resume, so a later edit is not seen until refreshed.
    master.write_text(master_text.replace("- Jenkins", "- Zyrtek Deploy"), encoding="utf-8")
    assert "Zyrtek Deploy" not in service._read_text(record.id, "profile.json")

    await service.refresh_profile(record.id)
    assert await _wait(service, record.id) == "analyzed"
    assert "Zyrtek Deploy" in service._read_text(record.id, "profile.json")
    refreshed = service.get(record.id)
    assert refreshed is not None
    assert [note.target for note in refreshed.notes] == ["Go"]


async def test_use_my_latest_resume_leaves_the_job_alone_without_a_resume(
    tmp_path: Path, master_text: str
) -> None:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    service = ApplicationService(
        Settings(
            llm_provider="none",
            master_resume_path=master,
            portfolio_base_url="http://127.0.0.1:9",
            data_dir=tmp_path / "data",
            ollama_timeout_seconds=1,
        )
    )
    record = service.start_analysis(text=JD)
    assert await _wait(service, record.id) == "analyzed"
    master.unlink()
    with pytest.raises(ValueError, match="could not be found"):
        await service.refresh_profile(record.id)
    unchanged = service.get(record.id)
    assert unchanged is not None and unchanged.status == "analyzed"
