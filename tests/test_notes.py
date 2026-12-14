from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.config import Settings
from app.models import AnalysisNote, CandidateProfile, TailoredResume
from app.profile.master_resume import parse_master_resume_text
from app.profile.notes import apply_notes
from app.service import ApplicationService

JD = """
Senior Platform Engineer
We need Ansible, Kubernetes, Terraform, CI/CD, Python, and Linux experience.
Automate configuration and deploys with Ansible across platform teams.
Build reliable delivery pipelines and cloud infrastructure for engineering teams.
"""


def _settings(tmp_path: Path, master_text: str) -> Settings:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    return Settings(
        llm_provider="none",
        master_resume_path=master,
        portfolio_base_url="http://127.0.0.1:9",
        data_dir=tmp_path / "data",
        ollama_timeout_seconds=1,
        shared_password="",
    )


@pytest.mark.asyncio
async def test_notes_revalidate_and_gate_generation(tmp_path: Path, master_text: str) -> None:
    service = ApplicationService(_settings(tmp_path, master_text))
    try:
        record = service.start_analysis(text=JD, company="Acme", role="Platform Engineer")
        assert await _wait(service, record.id, {"analyzed"}) == "analyzed"
        before = service.analysis_payload(record.id)
        assert before["analysis"]["keyword_coverage"].get("Ansible") is False

        updated = service.save_notes(
            record.id,
            [
                {
                    "target": "Ansible",
                    "text": "I used Ansible to automate configuration and application rollouts.",
                }
            ],
        )
        assert updated.notes_revision != updated.notes_validated_revision
        with pytest.raises(ValueError, match="Revalidate"):
            service.start_generation(record.id)

        service.start_revalidation(record.id)
        assert await _wait(service, record.id, {"analyzed"}) == "analyzed"
        after = service.analysis_payload(record.id)
        assert after["analysis"]["keyword_coverage"].get("Ansible") is True
        assert after["record"]["notes"][0]["status"] == "accepted"
        assert after["record"]["notes_revision"] == after["record"]["notes_validated_revision"]
        assert after["analysis"]["provenance"]["evidence_counts"].get("user_note", 0) >= 1
        assert any(
            "User note" in source
            for source in after["analysis"]["keyword_sources"].get("Ansible", [])
        )

        service.start_generation(record.id)
        assert await _wait(service, record.id, {"generated"}) == "generated"
        metadata = service.analysis_payload(record.id)["metadata"]
        assert metadata["evidence_sources"]["evidence_counts"].get("user_note", 0) >= 1
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_manual_resume_edits_are_validated_and_regenerated(
    tmp_path: Path, master_text: str
) -> None:
    service = ApplicationService(_settings(tmp_path, master_text))
    try:
        record = service.start_analysis(text=JD, company="Acme", role="Platform Engineer")
        assert await _wait(service, record.id, {"analyzed"}) == "analyzed"
        service.start_generation(record.id)
        assert await _wait(service, record.id, {"generated"}) == "generated"

        payload = service.analysis_payload(record.id)
        resume = TailoredResume.model_validate(payload["resume"])
        edited_summary = (
            "Platform engineer with experience building secure cloud platforms and "
            "reliable delivery pipelines."
        )
        resume.summary = edited_summary
        updated = await service.update_resume(record.id, resume)

        assert updated["resume"]["summary"] == edited_summary
        assert edited_summary in updated["resume_markdown"]
        assert updated["metadata"]["method"] == "manual-edit"
        assert updated["record"]["status"] == "generated"
        assert (
            updated["record"]["message"]
            == "Resume edits applied. Preview and downloads were refreshed."
        )
        assert any(artifact["kind"] == "html" for artifact in updated["record"]["artifacts"])

        unsupported = TailoredResume.model_validate(updated["resume"])
        unsupported.experience[0].bullets.append("Increased revenue by 999%.")
        with pytest.raises(ValueError, match="Unsupported"):
            await service.update_resume(record.id, unsupported)
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_resume_edits_report_missing_artifacts(tmp_path: Path, master_text: str) -> None:
    service = ApplicationService(_settings(tmp_path, master_text))
    try:
        record = service.start_analysis(text=JD, company="Acme", role="Platform Engineer")
        assert await _wait(service, record.id, {"analyzed"}) == "analyzed"
        service.start_generation(record.id)
        assert await _wait(service, record.id, {"generated"}) == "generated"

        payload = service.analysis_payload(record.id)
        resume = TailoredResume.model_validate(payload["resume"])
        service.artifacts.delete(record.id, "analysis.json")
        with pytest.raises(ValueError, match="artifacts are missing"):
            await service.update_resume(record.id, resume)
    finally:
        await service.shutdown()


def test_notes_are_grounded_and_application_local(master_text: str) -> None:
    profile = parse_master_resume_text(master_text, source="latest.md")
    accepted, decisions = apply_notes(
        profile,
        [
            AnalysisNote(
                target="Ansible",
                text="I used Ansible to automate configuration for platform teams.",
            ),
            AnalysisNote(target="Ansible", text="I have broad platform experience."),
        ],
    )
    assert "Ansible" in accepted.skills
    assert "Ansible" not in profile.skills
    assert decisions[0].status == "accepted"
    assert decisions[1].status == "rejected"
    assert "must mention" in decisions[1].reason


async def _wait(service: ApplicationService, application_id: str, terminal: set[str]) -> str:
    for _ in range(600):
        record = service.get(application_id)
        assert record is not None
        if record.status in terminal:
            return record.status
        await asyncio.sleep(0.05)
    raise AssertionError("Timed out waiting for background task.")


_LONG_REQUIREMENT = (
    "Drives the application of AI across the full product development lifecycle, from idea and "
    "discovery through architecture, engineering, testing, implementation, production "
    "deployment, and continuous improvement."
)
_LONG_NOTE = (
    "I ideated, built and developed the entire CORE architecture and its infrastructure on my "
    "own, and set up its CI/CD with Cloud Build, Secure Source Manager and Cloud Run."
)


def test_note_on_a_requirement_sentence_is_accepted_and_scores_it(
    profile: CandidateProfile,
) -> None:
    from app.matching.scorer import analyze_match
    from app.models import JobDescription, Requirement
    from app.tailoring.selection import resume_skill_candidates

    job = JobDescription(
        title="AI Architect",
        must_have=[Requirement(skill=_LONG_REQUIREMENT)],
        responsibility_requirements=[Requirement(skill=_LONG_REQUIREMENT + " Again.")],
    )
    before = {match.skill: match.status for match in analyze_match(job, profile).matches}
    assert set(before.values()) == {"missing"}

    notes = [
        AnalysisNote(target=_LONG_REQUIREMENT, text=_LONG_NOTE),
        AnalysisNote(target=_LONG_REQUIREMENT + " Again.", text=_LONG_NOTE),
    ]
    noted, decisions = apply_notes(profile, notes)
    assert [decision.status for decision in decisions] == ["accepted", "accepted"]
    after = analyze_match(job, noted).matches
    assert all(match.status == "matched" for match in after)
    assert all(match.evidence[0].text == _LONG_NOTE for match in after)
    # The sentence is evidence for the requirement, never a skill on the resume.
    assert _LONG_REQUIREMENT not in resume_skill_candidates(noted, job)


def test_note_for_a_short_skill_name_must_still_mention_it(profile: CandidateProfile) -> None:
    _, decisions = apply_notes(
        profile, [AnalysisNote(target="Snowflake", text="I built data pipelines on my own.")]
    )
    assert decisions[0].status == "rejected"


def test_note_saved_under_a_cut_off_target_still_scores_its_requirement(
    profile: CandidateProfile,
) -> None:
    from app.matching.scorer import analyze_match
    from app.models import JobDescription, Requirement

    job = JobDescription(title="AI Architect", must_have=[Requirement(skill=_LONG_REQUIREMENT)])
    legacy = AnalysisNote(target=_LONG_REQUIREMENT[:120], text=_LONG_NOTE)
    noted, decisions = apply_notes(profile, [legacy])
    assert decisions[0].status == "accepted"
    match = analyze_match(job, noted).matches[0]
    assert match.status == "matched"
    assert match.evidence[0].text == _LONG_NOTE
