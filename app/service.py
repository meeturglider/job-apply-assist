from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import Response

from app.artifacts import ArtifactStore, FileArtifactStore
from app.config import Settings
from app.jd.analyze import extract_job_candidates, finalize_job_candidates
from app.jd.contacts import extract_contacts
from app.jd.extractor import JobExtraction, extract_job, manual_job_text
from app.jd.fetcher import FetchError, ManualPasteRequired, fetch_job_page, fetch_public_text
from app.jd.oracle_hcm import oracle_hcm_api_url, oracle_hcm_extraction
from app.llm import LLMClient, build_llm
from app.matching.matcher import literal_keyword_presence
from app.matching.provenance import attach_analysis_provenance
from app.matching.scorer import analyze_match
from app.matching.suggestions import enrich_profile_suggestions
from app.models import (
    TRACKER_ORDER,
    AnalysisNote,
    AnalysisResult,
    ApplicationRecord,
    ArtifactInfo,
    AtsCheck,
    AtsReport,
    CandidateProfile,
    ContactCandidate,
    CoverLetter,
    EmailDraft,
    ExternalJob,
    FinalScore,
    JobDescription,
    PrefillFields,
    QuickFit,
    TailoredResume,
    TrackerEvent,
    TrackerStatus,
    ValidationReport,
    utc_now,
)
from app.profile.memory_service import MemoryProfileService
from app.profile.notes import apply_notes
from app.profile.service import ProfileService
from app.rendering.ats import check_ats, check_docx
from app.rendering.docx import cover_letter_docx, render_docx
from app.rendering.html import resume_html
from app.rendering.markdown import resume_markdown
from app.rendering.pdf import RenderError, render_pdf
from app.scoring.final_score import compute_final_score, hash_payload
from app.scoring.profile_strength import compute_profile_strength
from app.store import ApplicationStore, MemoryApplicationStore
from app.tailoring.builder import build_resume
from app.tailoring.cover_letter import build_cover_letter
from app.tailoring.selection import merge_experience_entries
from app.tailoring.validator import validate_resume

logger = logging.getLogger(__name__)


_EXTERNAL_SCAN_LIMIT = 1000
_PENDING_QUICK_FIT_SECONDS = 24 * 3600
_PENDING_QUICK_FIT_LIMIT = 200


def _tracker_advance(record: ApplicationRecord, status: TrackerStatus) -> dict[str, object]:
    """Fields for an automatic tracker step. Automatic steps only move a job forward, so
    re-running an analysis never pulls a submitted application back to "analyzed"."""
    if TRACKER_ORDER[status] <= TRACKER_ORDER[record.tracker_status]:
        return {}
    return {
        "tracker_status": status,
        "tracker_history": [*record.tracker_history, TrackerEvent(status=status)],
    }


def _slug(value: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return value[:48] or "role"


def _notes_revision(notes: list[AnalysisNote]) -> str:
    payload = [
        {"target": note.target.strip(), "text": " ".join(note.text.split())} for note in notes
    ]
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


class ApplicationService:
    def __init__(
        self,
        settings: Settings,
        *,
        store: ApplicationStore | MemoryApplicationStore | None = None,
        profiles: ProfileService | MemoryProfileService | None = None,
        artifacts: ArtifactStore | None = None,
    ) -> None:
        if store is None or profiles is None or artifacts is None:
            settings.ensure_dirs()
        self.settings = settings
        self.store = store or ApplicationStore(settings.database_path)
        self.profiles = profiles or ProfileService(settings)
        self.artifacts = artifacts or FileArtifactStore(settings.applications_dir)
        self.llm: LLMClient = build_llm(settings)
        self._tasks: set[asyncio.Task[None]] = set()
        # Quick fits scored before their job was pushed, by job URL: (monotonic time, fit).
        self._pending_quick_fits: dict[str, tuple[float, QuickFit]] = {}

    def _new_record(
        self,
        company: str,
        role: str,
        source_url: str,
        profile_urls: list[str] | None = None,
    ) -> ApplicationRecord:
        now = datetime.now(UTC)
        application_id = (
            f"{now.strftime('%Y%m%d-%H%M%S')}-{_slug(company or role)}-{uuid.uuid4().hex[:4]}"
        )
        record = ApplicationRecord(
            id=application_id,
            created_at=now,
            updated_at=now,
            company=company,
            role=role,
            source_url=source_url,
            profile_urls=profile_urls or [],
            status="queued",
            stage="queued",
            message="Queued for analysis.",
            model=self.llm.model_name,
        )
        self.store.save(record)
        logger.info(
            "application_created",
            extra={"application_id": application_id, "has_url": bool(source_url)},
        )
        return record

    def _update(self, record: ApplicationRecord, **fields: object) -> ApplicationRecord:
        for key, value in fields.items():
            setattr(record, key, value)
        record.updated_at = datetime.now(UTC)
        self.store.save(record)
        return record

    def _directory(self, application_id: str) -> Path:
        directory = self.settings.applications_dir / application_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _write(self, application_id: str, name: str, data: str | bytes) -> None:
        self.artifacts.write(application_id, name, data)

    def _read_text(self, application_id: str, name: str) -> str:
        return self.artifacts.read_text(application_id, name)

    def _exists(self, application_id: str, name: str) -> bool:
        return self.artifacts.exists(application_id, name)

    def _track(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)

        def done(completed: asyncio.Task[None]) -> None:
            self._tasks.discard(completed)
            if completed.cancelled():
                logger.info("background_task_cancelled")
                return
            error = completed.exception()
            if error is not None:
                logger.error(
                    "background_task_failed",
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(done)

    def recover_interrupted(self) -> None:
        for record in self.store.list(limit=1000):
            if record.status in {"queued", "analyzing", "generating"}:
                self._update(
                    record,
                    status="error",
                    stage="error",
                    message="The run was interrupted by a server restart. Start it again.",
                    error="interrupted",
                )
            if record.cover_letter and record.cover_letter.status == "writing":
                self._update(
                    record,
                    cover_letter=record.cover_letter.model_copy(
                        update={
                            "status": "error",
                            "message": "Interrupted by a server restart. Write it again.",
                        }
                    ),
                )

    async def shutdown(self) -> None:
        tasks = [task for task in self._tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("service_stopped", extra={"cancelled_tasks": len(tasks)})

    def start_analysis(
        self,
        *,
        url: str = "",
        text: str = "",
        company: str = "",
        role: str = "",
        profile_urls: list[str] | None = None,
        application_id: str = "",
    ) -> ApplicationRecord:
        if application_id:
            record = self.store.get(application_id)
            if record is None:
                raise ValueError("Application not found.")
            if not self._can_analyze_in_place(record):
                raise ValueError("Only drafts and failed runs can be analyzed in place.")
            record = self._update(
                record,
                company=company or record.company,
                role=role or record.role,
                source_url=url or record.source_url,
                profile_urls=profile_urls or record.profile_urls,
                status="queued",
                stage="queued",
                message="Queued for analysis.",
            )
        else:
            record = self._new_record(company, role, url, profile_urls)
        task = asyncio.create_task(
            self._analyze(
                record.id,
                url=url,
                text=text,
                company=company,
                role=role,
                profile_urls=record.profile_urls,
            )
        )
        self._track(task)
        return record

    def _can_analyze_in_place(self, record: ApplicationRecord) -> bool:
        """Drafts, and runs that failed before producing an analysis, can be retried as-is."""
        if record.status in {"draft", "needs_paste"}:
            return True
        return record.status == "error" and not self._exists(record.id, "analysis.json")

    def create_manual_draft(
        self,
        *,
        company: str = "",
        role: str = "",
        source_url: str = "",
        profile_urls: list[str] | None = None,
    ) -> ApplicationRecord:
        record = self._new_record(company, role, source_url, profile_urls)
        return self._update(
            record,
            status="draft",
            stage="draft",
            message="Draft session created. Add a job description to analyze it.",
        )

    def find_external(
        self, source: str, url: str, requisition_id: str = "", company: str = ""
    ) -> ApplicationRecord | None:
        """Find a job this integration pushed before, by requisition ID or URL."""
        req = requisition_id.strip().casefold()
        firm = company.strip().casefold()
        for record in self.store.list(_EXTERNAL_SCAN_LIMIT):
            external = record.external
            if external is None or external.source != source:
                continue
            same_req = bool(req) and external.requisition_id.strip().casefold() == req
            if same_req and (not firm or record.company.strip().casefold() == firm):
                return record
            if url and record.source_url == url:
                return record
        return None

    def record_quick_fit(self, url: str, fit: QuickFit) -> ApplicationRecord | None:
        """Save a quick fit on the pushed job with this URL, or hold it until that job arrives."""
        if not url:
            return None
        for record in self.store.list(_EXTERNAL_SCAN_LIMIT):
            if record.external is not None and record.source_url == url:
                external = record.external.model_copy(update={"quick_fit": fit})
                return self._update(record, external=external)
        now = time.monotonic()
        pending = self._pending_quick_fits
        for key, (stored_at, _) in list(pending.items()):
            if now - stored_at > _PENDING_QUICK_FIT_SECONDS:
                pending.pop(key, None)
        if len(pending) >= _PENDING_QUICK_FIT_LIMIT:
            pending.pop(min(pending, key=lambda key: pending[key][0]))
        pending[url] = (now, fit)
        return None

    def _take_pending_quick_fit(self, url: str) -> QuickFit | None:
        entry = self._pending_quick_fits.pop(url, None)
        if entry is None or time.monotonic() - entry[0] > _PENDING_QUICK_FIT_SECONDS:
            return None
        return entry[1]

    def list_external(self, source: str = "", limit: int = 100) -> list[ApplicationRecord]:
        records = [
            record
            for record in self.store.list(_EXTERNAL_SCAN_LIMIT)
            if record.external is not None and (not source or record.external.source == source)
        ]
        return records[:limit]

    def dismiss_external(self, application_id: str, dismissed: bool = True) -> ApplicationRecord:
        """Hide (or restore) a job an integration shared; repeat pushes keep it hidden."""
        record = self.store.get(application_id)
        if record is None:
            raise LookupError("Application not found.")
        if record.external is None:
            raise ValueError("Only jobs shared by an integration such as JobScout can be removed.")
        external = record.external.model_copy(
            update={"dismissed_at": utc_now() if dismissed else None}
        )
        return self._update(record, external=external)

    def upsert_external_job(
        self, *, url: str, company: str, role: str, external: ExternalJob
    ) -> tuple[ApplicationRecord, bool]:
        """Add a pushed job as a draft, or refresh the integration's details on a repeat push.

        A repeat push never overwrites company, role or URL the user has already set, and never
        touches analysis results or tracker status.
        """
        existing = self.find_external(external.source, url, external.requisition_id, company)
        pending_fit = self._take_pending_quick_fit(url)
        if existing is not None:
            assert existing.external is not None
            refreshed = external.model_copy(
                update={
                    "first_seen_at": existing.external.first_seen_at,
                    "last_seen_at": utc_now(),
                    "dismissed_at": existing.external.dismissed_at,
                    "quick_fit": pending_fit or existing.external.quick_fit,
                }
            )
            return (
                self._update(
                    existing,
                    external=refreshed,
                    company=existing.company or company,
                    role=existing.role or role,
                    source_url=existing.source_url or url,
                ),
                False,
            )
        if pending_fit is not None:
            external = external.model_copy(update={"quick_fit": pending_fit})
        record = self._new_record(company, role, url)
        label = external.source.replace("_", " ").replace("-", " ").title()
        record = self._update(
            record,
            status="draft",
            stage="draft",
            message=f"Added by {label}. Open it and click Analyze when you want a full analysis.",
            external=external,
        )
        return record, True

    def update_details(
        self,
        application_id: str,
        *,
        company: str = "",
        role: str = "",
        source_url: str = "",
    ) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        record = self._update(
            record,
            company=company.strip(),
            role=role.strip(),
            source_url=source_url.strip(),
        )
        self._update_artifact_labels(application_id, company, role, source_url)
        if record.status == "generated" and self._exists(application_id, "resume.json"):
            record = self._update(
                record,
                status="generating",
                stage="rendering",
                message="Refreshing documents with updated job details...",
            )
            task = asyncio.create_task(self._rerender_details(application_id))
            self._track(task)
        return record

    def _update_artifact_labels(
        self, application_id: str, company: str, role: str, source_url: str
    ) -> None:
        updates = {
            "job.json": lambda data: (
                data.__setitem__("title", role.strip()),
                data.__setitem__("company", company.strip()),
                data.__setitem__("source_url", source_url.strip()),
            ),
            "metadata.json": lambda data: (
                data.__setitem__("job_title", role.strip()),
                data.__setitem__("company", company.strip()),
            ),
        }
        for filename, mutate in updates.items():
            if not self._exists(application_id, filename):
                continue
            data = json.loads(self._read_text(application_id, filename))
            mutate(data)
            self._write(application_id, filename, json.dumps(data, indent=2, ensure_ascii=False))
        if self._exists(application_id, "analysis.json"):
            data = json.loads(self._read_text(application_id, "analysis.json"))
            job_data = data.get("job")
            if isinstance(job_data, dict):
                job_data["title"] = role.strip()
                job_data["company"] = company.strip()
                job_data["source_url"] = source_url.strip()
                self._write(
                    application_id, "analysis.json", json.dumps(data, indent=2, ensure_ascii=False)
                )

    async def _rerender_details(self, application_id: str) -> None:
        record = self.store.get(application_id)
        if record is None:
            return
        try:
            job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
            profile = self._read_profile(application_id)
            resume = TailoredResume.model_validate_json(
                self._read_text(application_id, "resume.json")
            )
            validation = validate_resume(resume, profile, job)
            errors = [issue.message for issue in validation.issues if issue.severity == "error"]
            if errors:
                raise ValueError(errors[0])
            await self._render_resume(
                application_id,
                resume=resume,
                validation=validation,
                method="details-update",
                error="Job details updated. Documents refreshed.",
            )
        except Exception:
            logger.exception("details_rerender_failed", extra={"application_id": application_id})
            self._update(
                record,
                status="error",
                stage="error",
                message="Documents could not be refreshed. Check the app logs for details.",
                error="internal_error",
            )

    async def _analyze(
        self,
        application_id: str,
        *,
        url: str,
        text: str,
        company: str,
        role: str,
        profile_urls: list[str],
    ) -> None:
        record = self.store.get(application_id)
        if record is None:
            return
        source_url = url or record.source_url
        logger.info("analysis_started", extra={"application_id": application_id})
        try:
            self._update(
                record,
                status="analyzing",
                stage="fetching",
                message="Fetching the job description...",
            )
            extraction = await self._ingest(url=source_url, text=text)
            extraction = JobExtraction(
                text=extraction.text,
                title=role or extraction.title,
                company=company or extraction.company,
                location=extraction.location,
                employment_type=extraction.employment_type,
                method=extraction.method,
                warnings=extraction.warnings,
                source_url=source_url or extraction.source_url,
                job_posting=extraction.job_posting,
            )
            self._save_jd(application_id, extraction)

            self._update(
                record,
                stage="extracting",
                message="Extracting skill candidates...",
            )
            draft = extract_job_candidates(
                extraction.text,
                self.settings,
                title=extraction.title,
                company=extraction.company,
                location=extraction.location,
                source_url=source_url or extraction.source_url,
            )

            self._update(
                record,
                stage="reviewing",
                message="Reviewing extracted candidates with the model...",
            )
            job = await finalize_job_candidates(draft, self.llm)

            self._update(
                record,
                company=job.company or extraction.company or record.company,
                role=job.title or extraction.title or record.role,
                stage="matching",
                message="Loading your resume and portfolio...",
            )
            profile = await self.profiles.load(extra_urls=profile_urls)
            self._write(application_id, "profile.json", profile.model_dump_json(indent=2))
            contacts = extract_contacts(
                extraction.text,
                job_posting=extraction.job_posting,
                source_url=source_url or extraction.source_url,
            )
            job.contacts = contacts
            self._update(
                record,
                stage="scoring",
                message="Matching evidence and calculating your score...",
            )
            analysis = analyze_match(job, profile)
            self._update(
                record,
                stage="suggestions",
                message="Checking profile suggestions with the model...",
            )
            analysis = await enrich_profile_suggestions(job, profile, analysis, self.llm)
            analysis = self._finalize_analysis(analysis, profile)

            self._write(application_id, "job.json", job.model_dump_json(indent=2))
            self._write(application_id, "analysis.json", analysis.model_dump_json(indent=2))
            self._update(
                record,
                status="analyzed",
                stage="done",
                message="Analysis complete. Generate a resume to calculate the final match.",
                score=0,
                score_status="pending",
                score_summary="Generate a resume to calculate the final match.",
                company=job.company or record.company,
                role=job.title or record.role,
                profile_hash=ProfileService.hash(profile),
                contacts=contacts,
                **_tracker_advance(record, "analyzed"),
            )
        except ManualPasteRequired as exc:
            logger.warning(
                "analysis_needs_manual_paste",
                extra={"application_id": application_id},
            )
            self._update(
                record,
                status="needs_paste",
                stage="manual_paste",
                message=exc.message,
                error=exc.message,
            )
        except FetchError as exc:
            logger.warning(
                "analysis_fetch_failed",
                extra={"application_id": application_id, "error": str(exc)},
            )
            self._update(
                record,
                status="error",
                stage="error",
                message=str(exc),
                error=str(exc),
            )
        except Exception:
            logger.exception("analysis_failed", extra={"application_id": application_id})
            self._update(
                record,
                status="error",
                stage="error",
                message="Analysis failed unexpectedly. Check the app logs for details.",
                error="internal_error",
            )

    def _finalize_analysis(
        self, analysis: AnalysisResult, profile: CandidateProfile
    ) -> AnalysisResult:
        suggestions = [
            item
            for item in analysis.keyword_suggestions
            if not literal_keyword_presence(item.keyword, profile)
        ]
        return attach_analysis_provenance(
            analysis.model_copy(update={"keyword_suggestions": suggestions}), profile
        )

    def _read_jd_text(self, application_id: str) -> str:
        try:
            return self._read_text(application_id, "jd.md")
        except FileNotFoundError:
            return ""

    def _legacy_score(self, application_id: str, jd_hash: str) -> FinalScore | None:
        if not self._exists(application_id, "analysis.json"):
            return None
        analysis = AnalysisResult.model_validate_json(
            self._read_text(application_id, "analysis.json")
        )
        record = self.get(application_id)
        return FinalScore(
            value=analysis.score.total,
            status="legacy",
            summary=("Legacy profile-based score; superseded by final generated resume scoring."),
            analysis_version="legacy",
            scorer_version="legacy",
            jd_hash=jd_hash,
            scored_at=record.created_at if record else datetime.now(UTC),
            warnings=[
                "Legacy score was not based on the final generated resume.",
            ],
        )

    def _write_final_score(self, application_id: str, score: FinalScore) -> None:
        history: list[dict[str, object]] = []
        if self._exists(application_id, "score.history.json"):
            history = json.loads(self._read_text(application_id, "score.history.json"))
        previous: FinalScore | None = None
        if self._exists(application_id, "score.json"):
            previous = FinalScore.model_validate_json(self._read_text(application_id, "score.json"))
        elif not history:
            previous = self._legacy_score(application_id, score.jd_hash)
        if previous and previous.status in {"current", "provisional", "legacy"}:
            previous = previous.model_copy(
                update={
                    "status": "stale",
                    "summary": "Superseded by a newer final resume score.",
                }
            )
            history.append(previous.model_dump(mode="json"))
        history.append(score.model_dump(mode="json"))
        self._write(
            application_id,
            "score.history.json",
            json.dumps(history[-50:], indent=2, ensure_ascii=False),
        )
        self._write(application_id, "score.json", score.model_dump_json(indent=2))

    async def _ingest(self, *, url: str, text: str) -> JobExtraction:
        if text.strip() and len(text.strip()) >= 100:
            return manual_job_text(text, url)
        if not url.strip():
            raise FetchError("Provide a job URL or paste the job description text.")
        api_url = oracle_hcm_api_url(url)
        if api_url:
            # Oracle Recruiting pages are script-rendered; read the posting from its public API.
            response = await fetch_public_text(api_url, self.settings, accept="application/json")
            try:
                payload = json.loads(response.html)
            except json.JSONDecodeError as exc:
                raise ManualPasteRequired(
                    "The Oracle careers site returned an unreadable response. "
                    "Paste the job description text instead.",
                    url,
                ) from exc
            return oracle_hcm_extraction(payload, url.strip())
        fetched = await fetch_job_page(url, self.settings)
        extraction = extract_job(fetched.html, fetched.final_url)
        extraction.warnings.extend(fetched.warnings)
        extraction.source_url = fetched.final_url
        return extraction

    def _save_jd(self, application_id: str, extraction: JobExtraction) -> None:
        self._write(application_id, "jd.md", extraction.text)
        metadata = {
            "source_url": extraction.source_url,
            "title": extraction.title,
            "company": extraction.company,
            "location": extraction.location,
            "employment_type": extraction.employment_type,
            "method": extraction.method,
            "warnings": extraction.warnings,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        self._write(
            application_id,
            "jd.json",
            json.dumps(metadata, indent=2, ensure_ascii=False),
        )

    def save_notes(self, application_id: str, entries: list[dict[str, str]]) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status in {"queued", "analyzing", "generating"}:
            raise ValueError("Wait for the current task to finish before editing notes.")
        notes = [
            AnalysisNote(target=item["target"].strip(), text=item["text"].strip())
            for item in entries
        ]
        revision = _notes_revision(notes)
        self._write(
            application_id,
            "notes.json",
            json.dumps([item.model_dump(mode="json") for item in notes], indent=2),
        )
        self.artifacts.delete(application_id, "profile.noted.json")
        return self._update(
            record,
            status="analyzed",
            stage="notes",
            message="Evidence notes saved. Reanalyze when you're ready.",
            notes=notes,
            notes_revision=revision,
            notes_validated_revision="",
            artifacts=[],
            error="",
        )

    async def refresh_profile(self, application_id: str) -> ApplicationRecord:
        """Re-read the current resume for an analysed job, keep its notes, and rescore.

        Each analysis keeps a snapshot of the resume, so later resume edits are otherwise not
        seen by Regenerate. The resume is loaded before anything changes: if it cannot be read,
        the job is left as it was.
        """
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status not in {"analyzed", "generated"} or not self._exists(
            application_id, "job.json"
        ):
            raise ValueError("Analyze the job before refreshing your resume.")
        try:
            profile = await self.profiles.load(extra_urls=record.profile_urls)
        except FileNotFoundError as exc:
            raise ValueError(
                "Your resume could not be found. Upload it, or switch back to the master resume."
            ) from exc
        self._write(application_id, "profile.json", profile.model_dump_json(indent=2))
        logger.info("profile_refreshed", extra={"application_id": application_id})
        return self.start_revalidation(
            application_id, message="Rescoring with your latest resume..."
        )

    def start_revalidation(
        self, application_id: str, message: str = "Reanalyzing with your evidence notes..."
    ) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status not in {"analyzed", "generated"}:
            raise ValueError("Analyze the job before revalidating notes.")
        if not self._exists(application_id, "job.json") or not self._exists(
            application_id, "profile.json"
        ):
            raise ValueError("Analyze the job before revalidating notes.")
        self._update(
            record,
            status="analyzing",
            stage="notes",
            message=message,
        )
        task = asyncio.create_task(self._revalidate(application_id))
        self._track(task)
        return record

    async def _revalidate(self, application_id: str) -> None:
        record = self.store.get(application_id)
        if record is None:
            return
        try:
            job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
            profile = CandidateProfile.model_validate_json(
                self._read_text(application_id, "profile.json")
            )
            if self._exists(application_id, "analysis.json") and not self._exists(
                application_id, "analysis.baseline.json"
            ):
                self._write(
                    application_id,
                    "analysis.baseline.json",
                    self.artifacts.read_bytes(application_id, "analysis.json"),
                )

            noted_profile, decisions = apply_notes(profile, record.notes)
            self._write(
                application_id,
                "notes.json",
                json.dumps([item.model_dump(mode="json") for item in decisions], indent=2),
            )
            self._write(
                application_id,
                "profile.noted.json",
                noted_profile.model_dump_json(indent=2),
            )

            self._update(
                record,
                stage="scoring",
                message="Scoring your evidence notes...",
            )
            analysis = analyze_match(job, noted_profile)
            self._update(
                record,
                stage="suggestions",
                message="Checking which missing keywords your existing evidence supports...",
            )
            analysis = await enrich_profile_suggestions(job, noted_profile, analysis, self.llm)
            analysis = self._finalize_analysis(analysis, noted_profile)
            self._write(application_id, "analysis.json", analysis.model_dump_json(indent=2))

            accepted = sum(item.status == "accepted" for item in decisions)
            rejected = sum(item.status == "rejected" for item in decisions)
            self._update(
                record,
                status="analyzed",
                stage="done",
                message=(
                    f"Reanalyzed {len(decisions)} note(s): {accepted} accepted, {rejected} rejected. "
                    "Generate a resume to refresh the final match."
                ),
                score=0,
                score_status="pending",
                score_summary="Resume analysis changed. Generate a resume to refresh the score.",
                profile_hash=ProfileService.hash(noted_profile),
                notes=decisions,
                notes_validated_revision=record.notes_revision,
            )
            logger.info(
                "revalidation_completed",
                extra={"application_id": application_id, "notes": len(decisions)},
            )
        except Exception:
            logger.exception("revalidation_failed", extra={"application_id": application_id})
            self._update(
                record,
                status="error",
                stage="error",
                message="Reanalysis failed unexpectedly. Check the app logs for details.",
                error="internal_error",
            )

    def start_generation(self, application_id: str) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status not in {"analyzed", "generated"}:
            raise ValueError("Analyze the job before generating a resume.")
        if record.notes_revision != record.notes_validated_revision:
            raise ValueError("Revalidate your evidence notes before generating.")
        logger.info("generation_started", extra={"application_id": application_id})
        self._update(
            record,
            status="generating",
            stage="tailoring",
            message="Building a tailored resume...",
            score_status="pending",
            score_summary="Recalculating the final resume match...",
        )
        task = asyncio.create_task(self._generate(application_id))
        self._track(task)
        return record

    async def _render_resume(
        self,
        application_id: str,
        *,
        resume: TailoredResume,
        validation: ValidationReport,
        method: str,
        llm_attempts: int = 0,
        error: str = "",
    ) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
        self._read_text(application_id, "analysis.json")
        profile = self._read_profile(application_id)
        markdown = resume_markdown(resume)
        html = resume_html(resume)
        self._write(application_id, "resume.json", resume.model_dump_json(indent=2))
        self._write(application_id, "resume.md", markdown)
        self._write(application_id, "resume.html", html)
        self._write(application_id, "validation.json", validation.model_dump_json(indent=2))
        resume_hash = hash_payload(resume.model_dump(mode="json"))
        jd_hash = hash_payload(job.model_dump(mode="json"))
        final_score = compute_final_score(
            job=job,
            resume=resume,
            jd_text=self._read_jd_text(application_id),
            resume_hash=resume_hash,
            jd_hash=jd_hash,
        )
        self._write_final_score(application_id, final_score)
        profile_strength = compute_profile_strength(profile)
        self._write(
            application_id, "profile_strength.json", profile_strength.model_dump_json(indent=2)
        )

        artifacts: list[ArtifactInfo] = []
        artifacts.append(self._artifact(application_id, "markdown", "resume.md"))
        artifacts.append(self._artifact(application_id, "html", "resume.html"))

        pdf_error = ""
        ats_report: AtsReport
        with self.artifacts.render_dir(application_id) as render_dir:
            docx_path = render_dir / "resume.docx"
            render_docx(resume, docx_path)
            self._write(application_id, "resume.docx", docx_path.read_bytes())
            artifacts.append(self._artifact(application_id, "docx", "resume.docx"))

            pdf_path = render_dir / "resume.pdf"
            try:
                await render_pdf(html, pdf_path)
                self._write(application_id, "resume.pdf", pdf_path.read_bytes())
                artifacts.append(self._artifact(application_id, "pdf", "resume.pdf"))
            except RenderError as exc:
                pdf_error = str(exc)

            if pdf_error:
                checks = [AtsCheck(name="PDF rendering", passed=False, detail=pdf_error)]
                try:
                    checks.extend(check_docx(resume, docx_path))
                except Exception as exc:
                    checks.append(
                        AtsCheck(
                            name="DOCX text extraction",
                            passed=False,
                            detail=f"DOCX verification failed: {exc}",
                        )
                    )
                ats_report = AtsReport(checks=checks)
            else:
                try:
                    ats_report = check_ats(resume, markdown, pdf_path, job, html, docx_path)
                except Exception as exc:
                    ats_report = AtsReport(
                        checks=[
                            AtsCheck(
                                name="ATS inspection",
                                passed=False,
                                detail=f"ATS text extraction failed: {exc}",
                            )
                        ]
                    )
        self._write(application_id, "ats_report.json", ats_report.model_dump_json(indent=2))

        metadata = {
            "application_id": application_id,
            "generated_at": datetime.now(UTC).isoformat(),
            "method": method,
            "model": self.llm.model_name,
            "job_title": job.title,
            "company": job.company,
            "score": final_score.value,
            "score_status": final_score.status,
            "score_summary": final_score.summary,
            "score_version": final_score.scorer_version,
            "profile_strength": profile_strength.value,
            "validation": validation.model_dump(mode="json"),
            "llm_attempts": llm_attempts,
            "ats": ats_report.model_dump(),
            "pdf_error": pdf_error,
            "notes_revision": record.notes_revision,
            "evidence_sources": profile.provenance.model_dump(),
        }
        self._write(
            application_id,
            "metadata.json",
            json.dumps(metadata, indent=2, ensure_ascii=False),
        )
        method_labels = {
            "llm": "LLM tailoring",
            "llm-sanitized": "LLM tailoring with sanitization",
            "deterministic": "deterministic selection",
            "deterministic-fallback": "deterministic fallback",
            "manual-edit": "manual edits",
        }
        message = f"Resume generated with {method_labels.get(method, method)}."
        if pdf_error:
            message += " PDF rendering needs Playwright Chromium: playwright install chromium."
        if error:
            message = error
            if pdf_error:
                message += " PDF rendering needs Playwright Chromium: playwright install chromium."
        logger.info(
            "generation_completed",
            extra={
                "application_id": application_id,
                "method": method,
                "artifact_count": len(artifacts),
            },
        )
        return self._update(
            record,
            status="generated",
            stage="done",
            message=message,
            error=error or pdf_error,
            artifacts=artifacts,
            score=final_score.value,
            score_status=final_score.status,
            score_summary=final_score.summary,
            score_version=final_score.scorer_version,
            resume_hash=resume_hash,
            jd_hash=jd_hash,
            scored_at=final_score.scored_at,
        )

    async def _generate(self, application_id: str) -> None:
        record = self.store.get(application_id)
        if record is None:
            return
        logger.info("generation_rendering", extra={"application_id": application_id})
        try:
            job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
            analysis = AnalysisResult.model_validate_json(
                self._read_text(application_id, "analysis.json")
            )
            profile_name = (
                "profile.noted.json"
                if self._exists(application_id, "profile.noted.json")
                else "profile.json"
            )
            profile = CandidateProfile.model_validate_json(
                self._read_text(application_id, profile_name)
            )
            resume, validation, method = await build_resume(profile, job, analysis, self.llm)
            self._update(
                record,
                stage="rendering",
                message="Rendering Markdown, HTML, DOCX, and PDF...",
            )
            await self._render_resume(
                application_id,
                resume=resume,
                validation=validation,
                method=method,
                llm_attempts=validation.llm_attempts,
            )
        except Exception:
            logger.exception("generation_failed", extra={"application_id": application_id})
            self._update(
                record,
                status="error",
                stage="error",
                message="Resume generation failed unexpectedly. Check the app logs for details.",
                error="internal_error",
            )

    async def update_resume(self, application_id: str, resume: TailoredResume) -> dict[str, object]:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status != "generated":
            raise ValueError("Generate a resume before editing it.")
        try:
            job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
            profile = self._read_profile(application_id)
            resume.experience = merge_experience_entries(resume.experience, bullet_limit=False)
            validation = validate_resume(resume, profile, job)
            errors = [issue.message for issue in validation.issues if issue.severity == "error"]
            if errors:
                raise ValueError(errors[0])
            logger.info("resume_edits_applied", extra={"application_id": application_id})
            self._update(
                record,
                score_status="pending",
                score_summary="Recalculating the final resume match...",
            )
            await self._render_resume(
                application_id,
                resume=resume,
                validation=validation,
                method="manual-edit",
                error="Resume edits applied. Preview and downloads were refreshed.",
            )
        except FileNotFoundError as exc:
            raise ValueError(
                "Application artifacts are missing. Regenerate the resume before editing."
            ) from exc
        return self.analysis_payload(application_id)

    def _artifact(self, application_id: str, kind: str, filename: str) -> ArtifactInfo:
        return ArtifactInfo(
            kind=kind,
            filename=filename,
            size=self.artifacts.size(application_id, filename),
        )

    def get(self, application_id: str) -> ApplicationRecord | None:
        return self.store.get(application_id)

    def list(self, limit: int = 50) -> list[ApplicationRecord]:
        return self.store.list(limit)

    def _allowed_artifact(self, application_id: str, filename: str) -> None:
        record = self.store.get(application_id)
        if record is None:
            raise FileNotFoundError("Application not found.")
        allowed = {artifact.filename for artifact in record.artifacts}
        if filename not in allowed:
            raise FileNotFoundError("Artifact not found.")

    def artifact_path(self, application_id: str, filename: str) -> Path:
        self._allowed_artifact(application_id, filename)
        if not isinstance(self.artifacts, FileArtifactStore):
            raise FileNotFoundError("Artifacts are held in memory for this session.")
        path = self.artifacts.path(application_id, filename)
        if not path.exists():
            raise FileNotFoundError("Artifact file is missing.")
        return path

    def artifact_response(self, application_id: str, filename: str, *, download: bool) -> Response:
        self._allowed_artifact(application_id, filename)
        media_types = {
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".md": "text/markdown",
            ".html": "text/html",
        }
        suffix = Path(filename).suffix
        previewable = {".html", ".md"}
        disposition = "inline" if suffix in previewable and not download else "attachment"
        return self.artifacts.response(
            application_id,
            filename,
            media_types.get(suffix, "application/octet-stream"),
            disposition,
        )

    def _ensure_final_score(self, application_id: str, record: ApplicationRecord) -> None:
        if not self._exists(application_id, "profile_strength.json") and (
            self._exists(application_id, "profile.noted.json")
            or self._exists(application_id, "profile.json")
        ):
            strength = compute_profile_strength(self._read_profile(application_id))
            self._write(
                application_id,
                "profile_strength.json",
                strength.model_dump_json(indent=2),
            )
        if self._exists(application_id, "score.json"):
            return
        if not (
            self._exists(application_id, "job.json") and self._exists(application_id, "resume.json")
        ):
            return
        job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
        resume = TailoredResume.model_validate_json(self._read_text(application_id, "resume.json"))
        resume_hash = hash_payload(resume.model_dump(mode="json"))
        jd_hash = hash_payload(job.model_dump(mode="json"))
        score = compute_final_score(
            job=job,
            resume=resume,
            jd_text=self._read_jd_text(application_id),
            resume_hash=resume_hash,
            jd_hash=jd_hash,
        )
        self._write_final_score(application_id, score)
        if self._exists(application_id, "metadata.json"):
            metadata = json.loads(self._read_text(application_id, "metadata.json"))
            metadata.update(
                {
                    "score": score.value,
                    "score_status": score.status,
                    "score_summary": score.summary,
                    "score_version": score.scorer_version,
                }
            )
            self._write(
                application_id,
                "metadata.json",
                json.dumps(metadata, indent=2, ensure_ascii=False),
            )
        self._update(
            record,
            score=score.value,
            score_status=score.status,
            score_summary=score.summary,
            score_version=score.scorer_version,
            resume_hash=resume_hash,
            jd_hash=jd_hash,
            scored_at=score.scored_at,
        )

    def analysis_payload(self, application_id: str) -> dict[str, object]:
        record = self.store.get(application_id)
        if record is None:
            raise FileNotFoundError("Application not found.")
        self._ensure_final_score(application_id, record)
        record = self.store.get(application_id) or record
        payload: dict[str, object] = {"record": record.model_dump(mode="json")}
        for name in (
            "job",
            "analysis",
            "score",
            "score.history",
            "profile",
            "profile.noted",
            "profile_strength",
            "notes",
            "ats_report",
            "validation",
            "resume",
            "metadata",
        ):
            filename = f"{name}.json"
            if self._exists(application_id, filename):
                payload[name] = json.loads(self._read_text(application_id, filename))
        if self._exists(application_id, "resume.md"):
            payload["resume_markdown"] = self._read_text(application_id, "resume.md")
        validation = payload.get("validation")
        if isinstance(validation, dict):
            payload["validation"] = ValidationReport.model_validate(validation).model_dump(
                mode="json"
            )
        return payload

    def _read_profile(self, application_id: str) -> CandidateProfile:
        name = (
            "profile.noted.json"
            if self._exists(application_id, "profile.noted.json")
            else "profile.json"
        )
        return CandidateProfile.model_validate_json(self._read_text(application_id, name))

    def add_contact(self, application_id: str, email: str, name: str = "") -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        cleaned = email.strip().strip(".,;:()[]<>")
        if not re.fullmatch(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", cleaned, re.IGNORECASE):
            raise ValueError("Enter a valid contact email address.")
        contacts = [item for item in record.contacts if item.email.casefold() != cleaned.casefold()]
        contacts.append(
            ContactCandidate(
                email=cleaned,
                name=name.strip()[:120],
                source="Manual entry",
                confidence=1,
                confirmed=True,
            )
        )
        return self._update(
            record,
            contacts=contacts[:10],
            selected_contact=cleaned,
        )

    def draft_outreach(
        self,
        application_id: str,
        *,
        contact_email: str = "",
        user_note: str = "",
    ) -> dict[str, object]:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status not in {"analyzed", "generated"}:
            raise ValueError("Analyze the job before drafting an email.")
        if contact_email:
            record = self.add_contact(application_id, contact_email)
        selected = record.selected_contact
        if not selected:
            confirmed = [item for item in record.contacts if item.confirmed]
            candidates = confirmed or record.contacts
            if not candidates:
                raise ValueError("Add or select a recruiter contact first.")
            selected = candidates[0].email
            record = self._update(record, selected_contact=selected)
        job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
        analysis = AnalysisResult.model_validate_json(
            self._read_text(application_id, "analysis.json")
        )
        profile = self._read_profile(application_id)
        contact = next(
            (item for item in record.contacts if item.email.casefold() == selected.casefold()),
            None,
        )
        greeting = "Hello," if not contact or not contact.name else f"Hello {contact.name},"
        name = profile.identity.name or "Candidate"
        title = job.title or record.role or "the role"
        company = job.company or record.company or "your team"
        headline = profile.identity.headline
        years = profile.experience_years
        skills = ", ".join(analysis.matched_skills[:6]) or "the role-fit skills in my resume"
        note = " ".join(user_note.split())[:1000]
        lines = [
            greeting,
            "",
            f"I'm {name}, and I'm applying for the {title} role at {company}.",
        ]
        if headline and years:
            lines.append(f"I bring {years:g} years of experience in {headline}.")
        elif years:
            lines.append(f"I bring {years:g} years of professional experience.")
        lines.append(f"My profile includes evidence for: {skills}.")
        if note:
            lines.extend(["", note])
        attachment = (
            "I've attached my resume and would be glad to discuss how I can help."
            if self._resume_attachment(record)
            else "I'd be glad to share my resume and discuss how I can help."
        )
        lines.extend(
            [
                "",
                attachment,
                "",
                "Best regards,",
                name,
                profile.identity.email,
            ]
        )
        draft = EmailDraft(
            to=selected,
            subject=f"Application for {title} - {name}",
            body="\n".join(lines).strip(),
            source="deterministic-evidence",
        )
        self._update(
            record,
            email_draft=draft,
            selected_contact=selected,
            **_tracker_advance(record, "email_drafted"),
        )
        href = f"mailto:{quote(selected)}?subject={quote(draft.subject)}&body={quote(draft.body)}"
        return {
            "draft": draft.model_dump(mode="json"),
            "mailto": href,
            "attachment": self._resume_attachment(record),
        }

    def _resume_attachment(self, record: ApplicationRecord) -> str:
        """The generated resume file an email should carry: the PDF, else the Word file."""
        names = {item.filename for item in record.artifacts}
        for filename in ("resume.pdf", "resume.docx"):
            if filename in names and self._exists(record.id, filename):
                return filename
        return ""

    def _download_name(self, application_id: str, label: str, suffix: str) -> str:
        try:
            name = self._read_profile(application_id).identity.name
        except (FileNotFoundError, ValueError):
            name = ""
        stem = re.sub(r"[^A-Za-z0-9 ._-]", "", f"{name} {label}".strip()) or label
        return f"{stem}{suffix}"

    def email_file(self, application_id: str) -> tuple[bytes, str]:
        """The drafted email as an unsent .eml message with the resume attached.

        Opening it in a mail app gives a ready draft: Outlook treats it as unsent; in
        Apple Mail use Message > Send Again. Nothing is sent from here.
        """
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        draft = record.email_draft
        if draft is None:
            raise ValueError("Draft the email first.")
        profile = self._read_profile(application_id)
        message = EmailMessage()
        message["To"] = draft.to
        if profile.identity.email:
            message["From"] = profile.identity.email
        message["Subject"] = draft.subject
        message["X-Unsent"] = "1"
        message.set_content(draft.body)
        media = {
            ".pdf": ("application", "pdf"),
            ".docx": (
                "application",
                "vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
        }
        if attachment := self._resume_attachment(record):
            suffix = Path(attachment).suffix
            maintype, subtype = media[suffix]
            message.add_attachment(
                self.artifacts.read_bytes(application_id, attachment),
                maintype=maintype,
                subtype=subtype,
                filename=self._download_name(application_id, "Resume", suffix),
            )
        letter = record.cover_letter
        if letter and letter.status == "ready" and letter.text:
            maintype, subtype = media[".docx"]
            message.add_attachment(
                cover_letter_docx(letter.text),
                maintype=maintype,
                subtype=subtype,
                filename=self._download_name(application_id, "Cover Letter", ".docx"),
            )
        return bytes(message), self._download_name(application_id, "Email", ".eml")

    def start_cover_letter(self, application_id: str) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status not in {"analyzed", "generated"}:
            raise ValueError("Analyze the job before writing a cover letter.")
        if record.cover_letter and record.cover_letter.status == "writing":
            raise ValueError("The cover letter is already being written.")
        record = self._update(record, cover_letter=CoverLetter(status="writing"))
        self._track(asyncio.create_task(self._write_cover_letter(application_id)))
        return record

    async def _write_cover_letter(self, application_id: str) -> None:
        record = self.store.get(application_id)
        if record is None:
            return
        try:
            job = JobDescription.model_validate_json(self._read_text(application_id, "job.json"))
            analysis = AnalysisResult.model_validate_json(
                self._read_text(application_id, "analysis.json")
            )
            profile = self._read_profile(application_id)
            contact = next(
                (
                    item
                    for item in record.contacts
                    if item.email.casefold() == record.selected_contact.casefold()
                ),
                None,
            )
            letter = await build_cover_letter(
                profile,
                job,
                analysis,
                self.llm,
                role=record.role,
                company=record.company,
                greeting_name=contact.name if contact else "",
            )
        except Exception:
            logger.exception("cover_letter_failed", extra={"application_id": application_id})
            letter = CoverLetter(
                status="error",
                message="The cover letter could not be written. Check the app logs.",
            )
        current = self.store.get(application_id)
        if current is not None:
            self._update(current, cover_letter=letter)

    def cover_letter_file(self, application_id: str, kind: str) -> tuple[bytes, str, str]:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        letter = record.cover_letter
        if letter is None or letter.status != "ready" or not letter.text:
            raise ValueError("Write the cover letter first.")
        if kind == "docx":
            return (
                cover_letter_docx(letter.text),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                self._download_name(application_id, "Cover Letter", ".docx"),
            )
        return (
            letter.text.encode("utf-8"),
            "text/plain; charset=utf-8",
            self._download_name(application_id, "Cover Letter", ".txt"),
        )

    def save_cover_letter(self, application_id: str, text: str) -> ApplicationRecord:
        """Keep the candidate's own edits to a written letter."""
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        letter = record.cover_letter
        if letter is None or letter.status != "ready":
            raise ValueError("Write the cover letter first.")
        cleaned = text.replace("\r\n", "\n").strip()
        if not cleaned:
            raise ValueError("The cover letter is empty.")
        return self._update(
            record,
            cover_letter=letter.model_copy(
                update={"text": cleaned[:20000], "method": "manual-edit", "generated_at": utc_now()}
            ),
        )

    def update_tracker(self, application_id: str, status: TrackerStatus) -> ApplicationRecord:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if status == record.tracker_status:
            return record
        event = TrackerEvent(status=status, manual=True)
        return self._update(
            record,
            tracker_status=status,
            tracker_history=[*record.tracker_history, event],
        )

    def prefill_payload(self, application_id: str) -> dict[str, object]:
        record = self.store.get(application_id)
        if record is None:
            raise ValueError("Application not found.")
        if record.status not in {"analyzed", "generated"}:
            raise ValueError("Analyze the job before pre-filling an application.")
        profile = self._read_profile(application_id)
        analysis = AnalysisResult.model_validate_json(
            self._read_text(application_id, "analysis.json")
        )
        fields = PrefillFields(
            name=profile.identity.name,
            email=profile.identity.email,
            phone=profile.identity.phone,
            linkedin=profile.identity.linkedin,
            github=profile.identity.github,
            portfolio=profile.identity.portfolio,
            role=analysis.job.title or record.role,
            company=analysis.job.company or record.company,
            location=analysis.job.location,
            experience_years=profile.experience_years,
            skills=list(analysis.matched_skills),
        )
        markdown = (
            self._read_text(application_id, "resume.md")
            if self._exists(application_id, "resume.md")
            else ""
        )
        self._update(
            record,
            **_tracker_advance(record, "prefilled"),
            prefill_count=record.prefill_count + 1,
        )
        return {"fields": fields.model_dump(mode="json"), "resume_markdown": markdown}
