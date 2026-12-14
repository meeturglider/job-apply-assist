from __future__ import annotations

import re

from app.models import AnalysisNote, CandidateProfile, Evidence
from app.profile.provenance import summarize_provenance
from app.skills import lexicon
from app.tailoring.claims import extract_claims

CLAIM_TYPES = {
    "team_size",
    "financial",
    "scope",
    "date",
    "leadership",
    "outcome",
    "metric",
    "title",
}


def _mentions(text: str, target: str, aliases: list[str]) -> bool:
    needles = sorted({target, *aliases}, key=len, reverse=True)
    for needle in needles:
        cleaned = needle.strip()
        if not cleaned:
            continue
        pattern = re.escape(cleaned).replace(r"\ ", r"[\s-]+")
        if re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", text, re.IGNORECASE):
            return True
    return False


# A target of at most this many words is a skill name ("Kubernetes", "CI/CD"), and the note
# must mention it. A longer target is a requirement sentence the user attached the note to;
# nobody restates a whole responsibility in their own evidence, so the link is the target.
MAX_NAMED_TARGET_WORDS = 3


NOTE_SOURCE_PREFIX = "User note · "
# Notes saved before 2026-12-14 had their target cut to this many characters.
LEGACY_TARGET_LENGTH = 120


def note_source(target: str) -> str:
    return f"{NOTE_SOURCE_PREFIX}{' '.join(target.split())}"


def note_target_matches(saved: str, requirement: str) -> bool:
    """Whether a note saved for `saved` belongs to `requirement`: the same wording, or a
    requirement the note's target was cut from when targets were shortened to 120 characters."""
    saved_key = " ".join(saved.split()).casefold()
    wanted = " ".join(requirement.split()).casefold()
    if saved_key == wanted:
        return True
    return len(saved_key) == LEGACY_TARGET_LENGTH and wanted.startswith(saved_key)


def apply_notes(
    profile: CandidateProfile, notes: list[AnalysisNote]
) -> tuple[CandidateProfile, list[AnalysisNote]]:
    updated = profile.model_copy(deep=True)
    decisions: list[AnalysisNote] = []
    for note in notes:
        target = note.target.strip()
        if not target or not note.text.strip():
            decisions.append(
                note.model_copy(
                    update={"status": "rejected", "reason": "A target and text are required."}
                )
            )
            continue
        canonical = lexicon.canonicalize(target) or target
        aliases = lexicon.aliases_for(canonical)
        names_skill = len(target.split()) <= MAX_NAMED_TARGET_WORDS
        if names_skill and not _mentions(note.text, target, aliases):
            decisions.append(
                note.model_copy(
                    update={
                        "status": "rejected",
                        "reason": f'The note must mention the target skill "{target}".',
                    }
                )
            )
            continue
        evidence = Evidence(
            source=note_source(target),
            text=note.text.strip(),
            origin="user_note",
            origin_label="User note",
        )
        bucket = updated.skills.setdefault(canonical, [])
        if all(item.text != evidence.text or item.source != evidence.source for item in bucket):
            bucket.append(evidence)
        flags = sorted(
            {
                claim.claim_type
                for claim in extract_claims(note.text)
                if claim.claim_type in CLAIM_TYPES
            }
        )
        reason = "Accepted as application-specific evidence."
        if flags:
            reason += f" Review factual claims: {', '.join(flags)}."
        decisions.append(
            note.model_copy(update={"status": "accepted", "reason": reason, "claim_flags": flags})
        )
    updated.provenance = summarize_provenance(
        updated,
        resume_kind=updated.provenance.resume_kind,
        resume_name=updated.provenance.resume_name,
        portfolio_url=updated.provenance.portfolio_url,
        portfolio_cached=updated.provenance.portfolio_cached,
        portfolio_fetched_at=updated.provenance.portfolio_fetched_at,
        extra_urls=updated.provenance.extra_urls,
        warnings=updated.warnings,
    )
    return updated, decisions
