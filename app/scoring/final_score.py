from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from typing import Any

from app.matching.dimensions import tokens
from app.matching.matcher import match_requirements
from app.matching.scorer import (
    _certification_score,
    _seniority_score,
)
from app.models import (
    Evidence,
    FinalScore,
    JobDescription,
    ScoreAuditItem,
    SkillMatch,
    TailoredResume,
)
from app.profile.master_resume import MONTHS
from app.scoring.resume_evidence import profile_from_resume
from app.skills import lexicon

FINAL_SCORER_VERSION = "final-resume-v1"
BASE_WEIGHTS = {
    "must_have": 50.0,
    "nice_to_have": 15.0,
    "responsibilities": 15.0,
    "experience": 5.0,
    "education": 5.0,
    "certifications": 5.0,
    "seniority": 5.0,
}
DOMAIN_RE = re.compile(
    r"generative\s+ai|large\s+language\s+model|\bllms?\b|agentic|\brag\b|"
    r"gemini|vertex\s+ai|machine\s+learning|ai-first|ai\s+automation",
    re.IGNORECASE,
)
YEAR_RE = re.compile(r"\b(\d{1,2})\+?\s*(?:years?|yrs?)\b", re.IGNORECASE)
MONTH_YEAR_RE = re.compile(r"\b([A-Za-z]{3,})\s+(\d{4})\b")


def hash_payload(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def extraction_warnings(job: JobDescription, jd_text: str) -> list[str]:
    warnings: list[str] = []
    if not jd_text.strip():
        return warnings

    minimum = _section_bullet_count(jd_text, "Minimum qualifications", ["Preferred qualifications"])
    preferred = _section_bullet_count(jd_text, "Preferred qualifications", ["About the job"])
    responsibilities = _section_bullet_count(
        jd_text, "Responsibilities", ["Information collected", "Google Cloud accelerates"]
    )

    extracted_minimum = len(job.education_requirements) + len(job.experience_requirements)
    extracted_preferred = len(job.nice_to_have)
    extracted_responsibilities = len(job.responsibility_requirements) or len(job.responsibilities)

    if minimum and extracted_minimum < minimum:
        warnings.append(
            f"Only {extracted_minimum} of {minimum} minimum qualifications were extracted."
        )
    if preferred and extracted_preferred < preferred:
        warnings.append(
            f"Only {extracted_preferred} of {preferred} preferred qualifications were extracted."
        )
    if responsibilities and extracted_responsibilities < responsibilities:
        warnings.append(
            f"Only {extracted_responsibilities} of {responsibilities} responsibilities were extracted."
        )
    return warnings


def compute_final_score(
    *,
    job: JobDescription,
    resume: TailoredResume,
    jd_text: str = "",
    resume_hash: str = "",
    jd_hash: str = "",
    scored_at: datetime | None = None,
    status: str | None = None,
    warnings: list[str] | None = None,
) -> FinalScore:
    profile = profile_from_resume(resume)
    matches = match_requirements(job, profile)
    credits: dict[int, float] = {}
    score_warnings = [*(warnings or []), *extraction_warnings(job, jd_text)]
    _tighten_responsibilities(matches, credits)
    _validate_domain_experience(profile, job, matches, credits)

    weights = _weights(job)
    ratios = {
        "must_have": _requirement_ratio(job.must_have, matches, credits),
        "nice_to_have": _requirement_ratio(job.nice_to_have, matches, credits),
        "responsibilities": _category_ratio(matches, "Responsibility", credits),
        "experience": _requirement_ratio(job.experience_requirements, matches, credits),
        "education": _requirement_ratio(job.education_requirements, matches, credits),
        "seniority": _seniority_score(job, profile),
    }
    total = 0.0
    audit: list[ScoreAuditItem] = []
    for name, ratio in ratios.items():
        points = ratio * weights[name]
        total += points
        audit.extend(
            _component_audit(
                name=name,
                requirements=_requirements_for_component(job, name),
                matches=matches,
                credits=credits,
                weight=weights[name],
                ratio=ratio,
                explanation=_ratio_explanation(name, ratio, profile, job),
            )
        )

    if job.certifications:
        cert_ratio, _, _ = _certification_score(job, profile)
        points = cert_ratio * weights["certifications"]
        total += points
        audit.append(
            ScoreAuditItem(
                component="certifications",
                requirement=", ".join(item.skill for item in job.certifications),
                category="Certification",
                importance="must_have",
                status="matched" if cert_ratio >= 1 else "partial" if cert_ratio else "missing",
                evidence_class="direct"
                if cert_ratio >= 1
                else "adjacent"
                if cert_ratio
                else "unverified",
                credit=cert_ratio,
                points=points,
                explanation=f"{len(job.certifications)} JD certification(s) considered.",
                evidence=[
                    Evidence(source="Certification", text=item.name, origin="generated_resume")
                    for item in profile.certifications
                ],
            )
        )
    else:
        audit.append(
            ScoreAuditItem(
                component="certifications",
                requirement="Certification requirement",
                category="Certification",
                importance="must_have",
                status="missing",
                evidence_class="unverified",
                credit=0.0,
                points=0.0,
                explanation="No certification requirement; weight redistributed proportionally.",
            )
        )

    value = round(max(0.0, min(total, 100.0)), 1)
    counts = _counts(matches, credits)
    result_status: str = status or ("provisional" if score_warnings else "current")
    summary = _summary(value, counts, result_status, score_warnings)
    return FinalScore(
        value=value,
        status=result_status,  # type: ignore[arg-type]
        summary=summary,
        counts=counts,
        analysis_version="final-resume",
        scorer_version=FINAL_SCORER_VERSION,
        resume_hash=resume_hash,
        jd_hash=jd_hash,
        scored_at=scored_at or datetime.now(),
        audit=audit,
        warnings=score_warnings,
    )


def _section_bullet_count(text: str, start: str, stops: list[str]) -> int:
    lines = text.splitlines()
    start_index = next((index for index, line in enumerate(lines) if start in line), None)
    if start_index is None:
        return 0
    count = 0
    for line in lines[start_index + 1 :]:
        stripped = line.strip()
        if stripped and not stripped.startswith("-") and any(stop in stripped for stop in stops):
            break
        if stripped.startswith("- "):
            count += 1
    return count


def _weights(job: JobDescription) -> dict[str, float]:
    weights = dict(BASE_WEIGHTS)
    if job.certifications:
        return weights
    weights.pop("certifications")
    scale = 100.0 / sum(weights.values())
    return {name: value * scale for name, value in weights.items()}


def _credit(match: SkillMatch, credits: dict[int, float]) -> float:
    if id(match) in credits:
        return credits[id(match)]
    if match.evidence_class == "contradicted":
        return -0.25
    if match.status == "matched":
        return 1.0
    if match.status == "partial":
        return 0.5
    return 0.0


def _match_for_requirement(skill: str, matches: list[SkillMatch]) -> SkillMatch | None:
    key = lexicon.normalize(skill)
    return next((match for match in matches if lexicon.normalize(match.skill) == key), None)


def _requirement_ratio(
    requirements: list[Any], matches: list[SkillMatch], credits: dict[int, float]
) -> float:
    if not requirements:
        return 1.0
    total = 0.0
    earned = 0.0
    for requirement in requirements:
        weight = max(requirement.weight, 0.5)
        match = _match_for_requirement(requirement.skill, matches)
        total += weight
        if match is not None:
            earned += weight * _credit(match, credits)
    return earned / total if total else 1.0


def _category_ratio(matches: list[SkillMatch], category: str, credits: dict[int, float]) -> float:
    relevant = [match for match in matches if match.category == category]
    if not relevant:
        return 1.0
    return sum(_credit(match, credits) for match in relevant) / len(relevant)


def _requirements_for_component(job: JobDescription, name: str) -> list[Any]:
    if name == "must_have":
        return list(job.must_have)
    if name == "nice_to_have":
        return list(job.nice_to_have)
    if name == "responsibilities":
        return list(job.responsibility_requirements or job.responsibilities)
    if name in {"experience", "education"}:
        return getattr(job, f"{name}_requirements")
    return []


def _component_audit(
    *,
    name: str,
    requirements: list[Any],
    matches: list[SkillMatch],
    credits: dict[int, float],
    weight: float,
    ratio: float,
    explanation: str,
) -> list[ScoreAuditItem]:
    items: list[ScoreAuditItem] = []
    if name == "seniority":
        return [
            ScoreAuditItem(
                component=name,
                requirement="Seniority level support",
                category="Seniority",
                importance="must_have",
                status="matched" if ratio >= 1 else "partial" if ratio else "missing",
                evidence_class="direct" if ratio >= 1 else "adjacent" if ratio else "unverified",
                credit=ratio,
                points=weight * ratio,
                explanation=explanation,
            )
        ]
    if not requirements:
        return [
            ScoreAuditItem(
                component=name,
                requirement=f"{name.replace('_', ' ').title()} requirement",
                category=name.replace("_", " ").title(),
                importance="must_have",
                status="matched",
                evidence_class="direct",
                credit=1.0,
                points=weight,
                explanation=f"No explicit {name.replace('_', ' ')} requirement; neutral credit applied.",
            )
        ]
    total_weight = sum(max(getattr(item, "weight", 1.0), 0.5) for item in requirements)
    if total_weight <= 0:
        return items
    for requirement in requirements:
        skill = requirement if isinstance(requirement, str) else requirement.skill
        match = _match_for_requirement(skill, matches)
        credit = _credit(match, credits) if match else 0.0
        item_weight = max(getattr(requirement, "weight", 1.0), 0.5)
        items.append(
            ScoreAuditItem(
                component=name,
                requirement=skill,
                category=getattr(requirement, "category", name),
                importance=getattr(requirement, "importance", "must_have"),
                status=match.status if match else "missing",
                evidence_class=match.evidence_class if match else "unverified",
                credit=credit,
                points=weight * (item_weight * credit / total_weight),
                explanation=match.note if match else explanation,
                evidence=match.evidence if match else [],
            )
        )
    return items


def _ratio_explanation(name: str, ratio: float, profile: Any, job: JobDescription) -> str:
    if name == "seniority":
        return f"{profile.experience_years:g} years of dated resume experience support seniority."
    if name == "responsibilities":
        return "Only responsibilities with direct resume evidence receive full credit."
    if name == "experience":
        return "Domain-specific experience requires dated resume evidence."
    return f"{name.replace('_', ' ')} coverage from the final generated resume."


def _tighten_responsibilities(matches: list[SkillMatch], credits: dict[int, float]) -> None:
    for match in matches:
        if match.category != "Responsibility":
            continue
        requirement_tokens = tokens(match.requirement or match.skill)
        if not requirement_tokens:
            credits[id(match)] = 0.0
            continue
        overlap = max(
            (
                len(requirement_tokens & tokens(item.text)) / len(requirement_tokens)
                for item in match.evidence
            ),
            default=0.0,
        )
        if match.evidence_class == "contradicted" or overlap < 0.2:
            credit = -0.25 if match.evidence_class == "contradicted" else 0.0
            match.status = "missing"
            match.evidence_class = "contradicted" if credit < 0 else "unverified"
        elif overlap < 0.35:
            credit = 0.5
            match.status = "partial"
            match.evidence_class = "adjacent"
        else:
            credit = 1.0
            match.status = "matched"
            match.evidence_class = "direct"
        credits[id(match)] = credit


def _validate_domain_experience(
    profile: Any, job: JobDescription, matches: list[SkillMatch], credits: dict[int, float]
) -> None:
    domain_months: set[int] | None = None
    domain_evidence: list[Evidence] | None = None
    for requirement in job.experience_requirements:
        if not DOMAIN_RE.search(requirement.skill):
            continue
        required = _required_years(requirement.skill)
        if not required:
            continue
        if domain_months is None:
            domain_months, domain_evidence = _domain_months_and_evidence(profile)
        years = len(domain_months) / 12 if domain_months else 0.0
        credit = max(0.0, min(years / required, 1.0))
        match = _match_for_requirement(requirement.skill, matches)
        if match is None:
            continue
        credits[id(match)] = credit
        match.evidence = (domain_evidence or [])[:5]
        if credit >= 1.0:
            match.status = "matched"
            match.evidence_class = "direct"
        elif credit > 0:
            match.status = "partial"
            match.evidence_class = "adjacent"
        else:
            match.status = "missing"
            match.evidence_class = "unverified"
        match.note = f"{years:.1f} dated years of domain-specific resume evidence found."


def _required_years(text: str) -> int | None:
    values = [int(value) for value in YEAR_RE.findall(text)]
    return min(values) if values else None


def _parse_month(value: str) -> int | None:
    match = MONTH_YEAR_RE.search(value)
    if match:
        month = MONTHS.get(match.group(1)[:3].casefold())
        if month:
            return int(match.group(2)) * 12 + month
    year_match = re.search(r"\b((?:19|20)\d{2})\b", value)
    if year_match:
        return int(year_match.group(1)) * 12 + 1
    return None


def _month_range(start: int, end: int) -> set[int]:
    return set(range(start, end + 1))


def _domain_months_and_evidence(profile: Any) -> tuple[set[int], list[Evidence]]:
    months: set[int] = set()
    evidence: list[Evidence] = []
    today = date.today()
    current_month = today.year * 12 + today.month
    for entry in profile.experience:
        texts = [entry.summary, *entry.bullets, *entry.technologies]
        if not any(DOMAIN_RE.search(text) for text in texts if text):
            continue
        evidence.extend(
            Evidence(source=entry.company, text=text, origin="generated_resume")
            for text in entry.bullets
            if text and DOMAIN_RE.search(text)
        )
        start = _parse_month(entry.start)
        end = current_month if entry.current else _parse_month(entry.end)
        if start and end and end >= start:
            months |= _month_range(start, end)
    for project in profile.projects:
        texts = [project.context, project.summary, *project.bullets, *project.technologies]
        if not any(DOMAIN_RE.search(text) for text in texts if text):
            continue
        evidence.extend(
            Evidence(source=project.name, text=text, origin="generated_resume")
            for text in project.bullets
            if text and DOMAIN_RE.search(text)
        )
        bounds = [
            value for value in (_parse_month(part) for part in project.period.split("–")) if value
        ]
        if len(bounds) == 1:
            months |= _month_range(bounds[0], bounds[0] + 11)
        elif len(bounds) >= 2 and bounds[1] >= bounds[0]:
            months |= _month_range(bounds[0], bounds[1])
    return months, evidence


def _counts(matches: list[SkillMatch], credits: dict[int, float]) -> dict[str, int]:
    counts = {"strong": 0, "partial": 0, "missing": 0, "contradicted": 0}
    for match in matches:
        credit = _credit(match, credits)
        if match.evidence_class == "contradicted" or credit < 0:
            counts["contradicted"] += 1
        elif credit >= 1:
            counts["strong"] += 1
        elif credit > 0:
            counts["partial"] += 1
        else:
            counts["missing"] += 1
    return counts


def _summary(value: float, counts: dict[str, int], status: str, warnings: list[str]) -> str:
    if status == "pending":
        return "Generate a resume to calculate the final match."
    if status == "stale":
        return "Resume changed. Generate or save again to refresh the score."
    details = (
        f"{counts['strong']} strong, {counts['partial']} partial, {counts['missing']} unsupported"
    )
    if counts["contradicted"]:
        details += f", {counts['contradicted']} contradicted"
    summary = f"Based on final generated resume: {details}; portfolio excluded."
    if warnings:
        summary = f"Provisional: {warnings[0]} {summary}"
    return summary
