from __future__ import annotations

from collections import Counter

from app.models import CandidateProfile, ProfileStrength

EXTERNAL_ORIGINS = ("portfolio", "additional_url")
RESUME_ORIGINS = ("resume", "uploaded_resume", "generated_resume")


def compute_profile_strength(profile: CandidateProfile) -> ProfileStrength:
    origins = Counter(item.origin for item in profile.all_evidence())
    external_evidence = sum(
        count for origin, count in origins.items() if origin in EXTERNAL_ORIGINS
    )
    resume_evidence = sum(count for origin, count in origins.items() if origin in RESUME_ORIGINS)
    skill_count = len(profile.skills)
    project_count = len(profile.projects)
    certification_count = len(profile.certifications)
    has_public_links = bool(profile.identity.github or profile.identity.portfolio)

    value = min(
        100.0,
        (10.0 if resume_evidence else 0.0)
        + (10.0 if has_public_links else 0.0)
        + min(20.0, external_evidence / 5.0)
        + min(20.0, skill_count * 2.0)
        + min(20.0, project_count * 5.0)
        + min(20.0, certification_count * 5.0),
    )

    warnings: list[str] = []
    if not has_public_links and not external_evidence:
        warnings.append("No public portfolio or GitHub link is attached to the profile.")
    if not certification_count:
        warnings.append("No certifications are attached to the profile.")

    return ProfileStrength(
        value=round(value, 1),
        summary=(
            "Profile strength is separate from the final resume match. It reflects skill "
            "breadth, dated project evidence, certifications, and external links."
        ),
        counts={
            "skills": skill_count,
            "projects": project_count,
            "certifications": certification_count,
            "external_evidence": external_evidence,
            "resume_evidence": resume_evidence,
        },
        evidence_origins={origin: origins[origin] for origin in sorted(origins)},
        warnings=warnings,
    )
