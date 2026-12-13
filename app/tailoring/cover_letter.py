"""Cover letters written only from the candidate's evidence.

The opening, greeting and sign-off are fixed text. The body comes from the LLM when one is
enabled; every sentence of it goes through the same claim checks as the resume, and a
sentence with an unsupported claim is removed. If too little survives, or no LLM is enabled,
the body is built from the candidate's own evidence for the matched requirements.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.llm import LLMClient
from app.llm_schemas import LLMCoverLetter
from app.models import AnalysisResult, CandidateProfile, CoverLetter, JobDescription
from app.prompts import load_prompt
from app.tailoring.claims import check_claims
from app.tailoring.selection import compact_experience
from app.tailoring.validator import _experience_year_tokens, _source_texts

MIN_BODY_SENTENCES = 4
MAX_EXAMPLES = 3
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


def _role_and_company(job: JobDescription, role: str, company: str) -> tuple[str, str]:
    return job.title or role or "the role", job.company or company or "your team"


def _bullets(profile: CandidateProfile) -> list[str]:
    texts = [bullet for entry in profile.experience for bullet in entry.bullets]
    texts.extend(bullet for project in profile.projects for bullet in project.bullets)
    return [" ".join(text.split()).rstrip(".") for text in texts if len(text.split()) >= 5]


def _mentions(text: str, skill: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(skill)}(?!\w)", text, re.IGNORECASE) is not None


def _examples(profile: CandidateProfile, analysis: AnalysisResult) -> list[tuple[str, str]]:
    """(requirement, resume sentence) pairs for matched requirements, best first.

    The sentence is the requirement's own evidence when that is a full sentence, else a
    resume bullet that names the skill. Each sentence is used once.
    """
    bullets = _bullets(profile)
    seen: set[str] = set()
    examples: list[tuple[str, str]] = []
    for match in analysis.matches:
        if match.status != "matched":
            continue
        texts = [" ".join(item.text.split()).rstrip(".") for item in match.evidence]
        candidates = [text for text in bullets if _mentions(text, match.skill)]
        # Skill-list entries ("Cloud: Kubernetes") are not examples; full sentences are.
        candidates += [text for text in texts if len(text.split()) >= 5 and ": " not in text]
        for text in candidates:
            if text.casefold() not in seen:
                seen.add(text.casefold())
                examples.append((match.skill, text))
                break
        if len(examples) >= MAX_EXAMPLES:
            break
    return examples


def _payload(
    profile: CandidateProfile, job: JobDescription, analysis: AnalysisResult
) -> dict[str, Any]:
    return {
        "job": {
            "title": job.title,
            "company": job.company,
            "summary": job.summary,
            "responsibilities": job.responsibilities[:8],
        },
        "candidate": {
            "headline": profile.identity.headline,
            "experience_years": profile.experience_years,
            "summary": profile.summary,
            "experience": [compact_experience(entry, job) for entry in profile.experience[:4]],
        },
        "matched_requirements": [
            {"requirement": skill, "evidence": text} for skill, text in _examples(profile, analysis)
        ],
        "matched_skills": analysis.matched_skills[:12],
    }


def _sentences(paragraph: str) -> list[str]:
    return [
        part.strip() for part in _SENTENCE_RE.split(" ".join(paragraph.split())) if part.strip()
    ]


def _checked_body(
    paragraphs: list[str], profile: CandidateProfile, job: JobDescription
) -> tuple[list[str], list[str]]:
    """Keep only sentences whose claims the candidate's evidence supports."""
    sources = [*_source_texts(profile), job.title, job.company]
    sources = [text for text in sources if text]
    allowed_numbers = _experience_year_tokens(profile)
    kept_paragraphs: list[str] = []
    removed: list[str] = []
    for paragraph in paragraphs:
        kept: list[str] = []
        for sentence in _sentences(str(paragraph)):
            checks, _, _ = check_claims(sentence, sources, allowed_numbers=allowed_numbers)
            if all(check.supported for check in checks):
                kept.append(sentence)
            else:
                removed.append(sentence)
        if kept:
            kept_paragraphs.append(" ".join(kept))
    return kept_paragraphs, removed


def _deterministic_body(
    profile: CandidateProfile,
    job: JobDescription,
    analysis: AnalysisResult,
    title: str,
    company: str,
) -> list[str]:
    years = round(profile.experience_years)
    headline = profile.identity.headline.split("|", 1)[0].strip()
    if years >= 1 and headline:
        article = "an" if headline[0].upper() in "AEIOU" else "a"
        background = f"I'm {article} {headline} with {years}+ years of experience."
    elif years >= 1:
        background = f"I bring {years}+ years of professional experience."
    else:
        background = ""
    opening = f"I'm writing to apply for the {title} role at {company}. {background}".strip()
    paragraphs = [opening]
    examples = _examples(profile, analysis)
    if examples:
        lines = ["A few examples from my experience that match what the role asks for:"]
        lines.extend(f"- {skill}: {text}." for skill, text in examples)
        paragraphs.append("\n".join(lines))
    elif analysis.matched_skills:
        skills = ", ".join(analysis.matched_skills[:6])
        paragraphs.append(f"My resume shows hands-on experience with {skills}.")
    return paragraphs


def _assemble(body: list[str], profile: CandidateProfile, greeting_name: str = "") -> str:
    greeting = f"Dear {greeting_name}," if greeting_name else "Dear Hiring Team,"
    closing = (
        "I would welcome the chance to discuss how this experience fits your team. "
        "Thank you for your time and consideration."
    )
    name = profile.identity.name or "Candidate"
    return "\n\n".join([greeting, *body, closing, f"Sincerely,\n{name}"])


async def build_cover_letter(
    profile: CandidateProfile,
    job: JobDescription,
    analysis: AnalysisResult,
    llm: LLMClient,
    *,
    role: str = "",
    company: str = "",
    greeting_name: str = "",
) -> CoverLetter:
    title, company_name = _role_and_company(job, role, company)
    removed: list[str] = []
    message = ""
    if llm.enabled:
        prompt = (
            "Write the cover letter body from this JSON payload. Return only the JSON object.\n\n"
            + json.dumps(_payload(profile, job, analysis), indent=2, ensure_ascii=False)
        )
        try:
            data = await llm.json(
                load_prompt("cover_letter.md"),
                prompt,
                temperature=0.3,
                schema=LLMCoverLetter,
                operation="cover_letter",
            )
            plan = LLMCoverLetter.model_validate(data)
            body, removed = _checked_body(plan.paragraphs, profile, job)
            if sum(len(_sentences(part)) for part in body) >= MIN_BODY_SENTENCES:
                if removed:
                    message = (
                        f"Removed {len(removed)} sentence(s) that your evidence does not support."
                    )
                return CoverLetter(
                    status="ready",
                    text=_assemble(body, profile, greeting_name),
                    method="llm-checked" if removed else "llm",
                    removed=removed,
                    message=message,
                )
            message = "The model's draft failed the truthfulness checks; built from your evidence."
        except Exception:
            message = "The model could not write the letter; built from your evidence."
    body = _deterministic_body(profile, job, analysis, title, company_name)
    return CoverLetter(
        status="ready",
        text=_assemble(body, profile, greeting_name),
        method="deterministic",
        removed=removed,
        message=message,
    )
