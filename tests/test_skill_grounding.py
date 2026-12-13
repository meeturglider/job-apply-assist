"""The generated resume's skills list must stay grounded, current, unique and short."""

from __future__ import annotations

from datetime import date

from app.matching.scorer import analyze_match
from app.models import JobDescription, Requirement, SkillGroup
from app.profile.master_resume import parse_master_resume_text
from app.skills import lexicon
from app.tailoring.builder import _profile_payload, _resume_from_llm
from app.tailoring.selection import (
    MAX_RESUME_SKILLS,
    deterministic_skills,
    looks_like_job_title,
    stale_skills,
    tidy_skill_groups,
)
from app.tailoring.validator import _allowed_skills, _skill_supported

RESUME = """# Test Candidate
## Platform Engineer
- test@example.com

# Professional Summary

Platform engineer building secure cloud platforms.

# Core Skills

## Cloud
- Google Cloud Platform (GCP)
- Terraform
- Compliance
- FinOps

## Delivery
- DevOps
- Python

# Professional Experience

## Example Corp

### Senior Platform Engineer
Jan 2021 – Present | Remote
- Built agents for support (incident response, compliance guardian, FinOps controller).
- Automated delivery with Python and Terraform.

Technologies: Python, Terraform, Kubernetes

## Old Co

### Systems Engineer
Jan 2010 – Dec 2012 | Remote
- Ran virtual machines on VMware and OpenStack.

Technologies: VMware, OpenStack, Python

# Education

## B.Tech in Computer Science
Example University
"""


def _profile():
    return parse_master_resume_text(RESUME, "resume.md")


def _job() -> JobDescription:
    return JobDescription(
        title="Platform Engineer",
        must_have=[Requirement(skill="Terraform"), Requirement(skill="Kubernetes")],
    )


def test_names_that_only_contain_a_real_skill_are_rejected() -> None:
    allowed = _allowed_skills(_profile())
    for invented in (
        "Compliance Guardian",
        "FinOps Controller",
        "Cloud DevOps Engineer",
        "Cloud Compliance",
        "Workload Identity Federation",
    ):
        assert not _skill_supported(invented, allowed), invented
    for real in ("Compliance", "FinOps", "DevOps", "Terraform", "Kubernetes"):
        assert _skill_supported(real, allowed), real


def test_listed_names_and_synonyms_are_accepted() -> None:
    allowed = _allowed_skills(_profile())
    # Exactly as written in the skills section, even when the lexicon shortens it.
    assert _skill_supported("Google Cloud Platform (GCP)", allowed)
    # A known synonym of a supported skill.
    canonical = lexicon.canonicalize("Terraform")
    synonyms = [alias for alias in lexicon.aliases_for(canonical) if alias != canonical]
    for alias in synonyms[:3]:
        assert _skill_supported(alias, allowed), alias


def test_skills_from_old_roles_only_are_stale() -> None:
    stale = stale_skills(_profile(), today=date(2026, 12, 1))
    assert {"VMware", "OpenStack"} <= {lexicon.canonicalize(name) for name in stale}
    # Python is also used in the current role; Terraform is in the skills section.
    assert not {"Python", "Terraform"} & stale
    # With a long enough window nothing is stale.
    assert stale_skills(_profile(), today=date(2026, 12, 1), years=30) == set()


def test_job_titles_are_not_skills() -> None:
    for title in ("Cloud Architect", "Cloud DevOps Engineer", "Engineering Manager", "Team Lead"):
        assert looks_like_job_title(title), title
    for skill in (
        "Engineering Leadership",
        "Site Reliability Engineering",
        "Stakeholder Management",
    ):
        assert not looks_like_job_title(skill), skill


def test_tidy_drops_repeats_titles_and_stale_skills_and_caps_the_list() -> None:
    profile = _profile()
    groups = [
        SkillGroup(
            category="Cloud",
            items=["Terraform", "terraform", "Cloud Architect", "VMware", "Python"],
        ),
        SkillGroup(category="More", items=["Python", "Kubernetes", "OpenStack"]),
        SkillGroup(category="Filler", items=[f"Skill {index}" for index in range(60)]),
    ]
    tidy = tidy_skill_groups(groups, profile)
    items = [item for group in tidy for item in group.items]
    assert items[:3] == ["Terraform", "Python", "Kubernetes"]
    assert "Cloud Architect" not in items
    assert not {"VMware", "OpenStack"} & set(items)
    assert len(items) == MAX_RESUME_SKILLS
    assert len({item.casefold() for item in items}) == len(items)


def test_generated_skills_are_cleaned_before_validation() -> None:
    profile = _profile()
    pasted = (
        "Terraform, Python, Compliance Guardian, FinOps Controller, Cloud DevOps Engineer, "
        "Cloud DevOps Engineer, VMware, Terraform, Kubernetes"
    )
    data = {"skills": [{"category": "Cloud", "items": [x.strip() for x in pasted.split(",")]}]}
    resume = _resume_from_llm(data, profile, _job(), analyze_match(_job(), profile))
    items = [item for group in resume.skills for item in group.items]
    assert items.count("Terraform") == 1
    assert "Cloud DevOps Engineer" not in items
    assert "VMware" not in items
    allowed = _allowed_skills(profile)
    unsupported = [item for item in items if not _skill_supported(item, allowed)]
    assert unsupported == ["Compliance Guardian", "FinOps Controller"]


def test_model_gets_a_short_current_skill_list() -> None:
    profile = _profile()
    payload = _profile_payload(profile, _job(), analyze_match(_job(), profile))
    assert payload["max_skills"] == MAX_RESUME_SKILLS
    assert "VMware" not in payload["skills"]
    assert payload["skills"][:2] == sorted(["Kubernetes", "Terraform"])


def test_deterministic_skills_skip_stale_skills() -> None:
    items = [item for group in deterministic_skills(_profile(), _job()) for item in group.items]
    assert "Terraform" in items
    assert not {"VMware", "OpenStack"} & set(items)
