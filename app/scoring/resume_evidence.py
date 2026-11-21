from __future__ import annotations

from app.models import (
    CandidateProfile,
    Certification,
    EducationEntry,
    Evidence,
    ExperienceEntry,
    Identity,
    ProjectEntry,
    TailoredResume,
)
from app.profile.master_resume import years_of_experience

GENERATED_RESUME_SOURCE = "generated_resume"


def _evidence(source: str, text: str) -> Evidence:
    return Evidence(
        source=source,
        text=text,
        origin="generated_resume",
        origin_label="Generated resume",
    )


def _education_entries(values: list[str]) -> list[EducationEntry]:
    entries: list[EducationEntry] = []
    for value in values:
        if not value.strip():
            continue
        degree, separator, institution = value.partition(",")
        entries.append(
            EducationEntry(
                degree=degree.strip(),
                institution=institution.strip() if separator else "",
            )
        )
    return entries


def profile_from_resume(resume: TailoredResume) -> CandidateProfile:
    skills: dict[str, list[Evidence]] = {}
    for group in resume.skills:
        source = group.category.strip() or "Skills"
        for item in group.items:
            if item.strip():
                skills.setdefault(item.strip(), []).append(_evidence(source, item.strip()))
    if resume.summary.strip():
        skills.setdefault("Professional summary", []).append(
            _evidence("Professional summary", resume.summary.strip())
        )

    experience: list[ExperienceEntry] = []
    for entry in resume.experience:
        source = " / ".join(part for part in (entry.company, entry.role) if part.strip())
        experience.append(
            ExperienceEntry(
                company=entry.company,
                role=entry.role,
                location=entry.location,
                start=entry.start,
                end=entry.end,
                current=entry.end.strip().casefold() == "present",
                summary=source,
                bullets=[bullet for bullet in entry.bullets if bullet.strip()],
                technologies=[item for item in entry.technologies if item.strip()],
                sources=[GENERATED_RESUME_SOURCE],
            )
        )

    projects: list[ProjectEntry] = []
    for project in resume.projects:
        projects.append(
            ProjectEntry(
                name=project.name,
                context=project.context,
                period=project.period,
                status=project.status,
                summary=project.context,
                bullets=[bullet for bullet in project.bullets if bullet.strip()],
                technologies=[item for item in project.technologies if item.strip()],
                sources=[GENERATED_RESUME_SOURCE],
            )
        )

    profile = CandidateProfile(
        identity=Identity(
            name=resume.header.name,
            headline=resume.header.title,
            location=resume.header.location,
            email=resume.header.email,
            phone=resume.header.phone,
            linkedin=resume.header.linkedin,
            github=resume.header.github,
            portfolio=resume.header.portfolio,
        ),
        summary=resume.summary,
        experience_years=years_of_experience(experience),
        experience=experience,
        projects=projects,
        certifications=[Certification(name=name) for name in resume.certifications if name.strip()],
        education=_education_entries(resume.education),
        awards=[award for award in resume.awards if award.strip()],
        skills=skills,
        sources={"generated_resume": GENERATED_RESUME_SOURCE},
    )
    profile.provenance.resume_kind = "generated"
    profile.provenance.resume_name = GENERATED_RESUME_SOURCE
    return profile
