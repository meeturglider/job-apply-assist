from __future__ import annotations

import pytest

from app.models import (
    Evidence,
    ExperienceEntry,
    JobDescription,
    Requirement,
    ResumeExperience,
    ResumeHeader,
    ResumeProject,
    SkillGroup,
    TailoredResume,
)
from app.scoring.final_score import compute_final_score
from app.scoring.profile_strength import compute_profile_strength
from app.scoring.resume_evidence import profile_from_resume


def _resume(*, domain_bullet: str = "") -> TailoredResume:
    bullets = ["Led cloud operations and stakeholder reviews."]
    if domain_bullet:
        bullets.append(domain_bullet)
    return TailoredResume(
        header=ResumeHeader(name="Test Candidate", title="Senior Cloud Architect"),
        summary="Senior cloud architect with generative AI experience.",
        skills=[SkillGroup(category="AI", items=["Agentic AI"])],
        experience=[
            ResumeExperience(
                company="Example Corp",
                role="Senior Cloud Architect",
                start="Feb 2011",
                end="Present",
                bullets=bullets,
            )
        ],
        projects=[
            ResumeProject(
                name="AI Support Agents",
                period="2025 - Present",
                bullets=["Built agentic AI support agents."],
            )
        ],
        education=["Bachelor of Engineering - Electronics, Example University"],
    )


def test_resume_evidence_uses_only_generated_resume_origin() -> None:
    profile = profile_from_resume(_resume())
    assert profile.experience_years > 0
    assert {item.origin for item in profile.all_evidence()} <= {"generated_resume", "derived"}


def test_profile_strength_keeps_external_evidence_separate() -> None:
    profile = profile_from_resume(_resume())
    profile.identity.github = "https://github.com/example"
    profile.skills["Agentic AI"].append(
        Evidence(source="portfolio", text="Agentic AI case study", origin="portfolio")
    )
    strength = compute_profile_strength(profile)
    assert strength.value > 0
    assert strength.counts["external_evidence"] == 1
    assert "separate from the final resume match" in strength.summary


def test_final_score_audit_explains_every_point() -> None:
    job = JobDescription(
        title="AI Consultant",
        must_have=[Requirement(skill="Agentic AI", importance="must_have")],
    )
    result = compute_final_score(job=job, resume=_resume())
    assert result.status == "current"
    assert result.value > 0
    assert result.audit
    assert sum(item.points for item in result.audit) == pytest.approx(result.value, abs=0.1)
    cert = next(item for item in result.audit if item.category == "Certification")
    assert cert.points == 0
    assert "redistributed" in cert.explanation
    assert "portfolio excluded" in result.summary
    components = {item.component for item in result.audit}
    assert {"must_have", "seniority", "certifications"} <= components
    must = next(item for item in result.audit if item.component == "must_have")
    assert must.requirement == "Agentic AI"


def test_domain_experience_requires_dated_resume_evidence() -> None:
    requirement = Requirement(
        skill=(
            "3 years of experience in projects leveraging generative AI, Large Language Models "
            "(LLMs), and agentic automation"
        ),
        category="Experience",
        importance="must_have",
    )
    job = JobDescription(title="AI Consultant", experience_requirements=[requirement])
    without_domain = compute_final_score(job=job, resume=_resume())
    with_domain = compute_final_score(
        job=job,
        resume=_resume(domain_bullet="Built generative AI and agentic automation workflows."),
    )
    assert with_domain.value > without_domain.value
    experience_audit = next(item for item in with_domain.audit if item.category == "Experience")
    assert experience_audit.evidence


def test_extraction_warnings_make_score_provisional() -> None:
    job = JobDescription(
        title="AI Consultant",
        nice_to_have=[Requirement(skill="Agentic AI", importance="nice_to_have")],
    )
    jd_text = "\n".join(
        [
            "Minimum qualifications:",
            "- One",
            "- Two",
            "Preferred qualifications:",
            "- One",
            "- Two",
            "- Three",
            "- Four",
            "- Five",
            "About the job",
        ]
    )
    result = compute_final_score(job=job, resume=_resume(), jd_text=jd_text)
    assert result.status == "provisional"
    assert any("preferred qualifications" in item for item in result.warnings)
    assert result.summary.startswith("Provisional:")


def test_hash_payload_is_stable() -> None:
    entry = ExperienceEntry(company="Example", role="Engineer")
    from app.scoring.final_score import hash_payload

    assert hash_payload(entry.model_dump(mode="json")) == hash_payload(
        entry.model_dump(mode="json")
    )
