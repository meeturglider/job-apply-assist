"""Job postings hosted on Oracle Recruiting Cloud (Oracle HCM "Candidate Experience").

Those career sites are JavaScript apps: the HTML at the job URL is an empty shell, so the page
text never reaches the fetcher. The same posting is published, without sign-in, by the site's
public REST endpoint, which this module reads instead.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from app.jd.extractor import JobExtraction, _html_to_text
from app.jd.fetcher import ManualPasteRequired

_HOST_SUFFIX = ".oraclecloud.com"
# /hcmUI/CandidateExperience/<lang>/sites/<site>/job/<id>, also with /requisitions/preview/<id>.
_JOB_PATH = re.compile(
    r"^/hcmUI/CandidateExperience/[A-Za-z_-]+/sites/(?P<site>[A-Za-z0-9_]+)"
    r"(?:/requisitions/preview|/job)/(?P<id>\d+)(?:/|$)"
)
_SECTIONS = (
    ("", "ExternalDescriptionStr"),
    ("Responsibilities", "ExternalResponsibilitiesStr"),
    ("Qualifications", "ExternalQualificationsStr"),
)
_MIN_TEXT = 400


def oracle_hcm_api_url(url: str) -> str | None:
    """Return the public job-details API URL for an Oracle Recruiting job link, else None."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").casefold()
    if parsed.scheme.casefold() != "https" or not host.endswith(_HOST_SUFFIX):
        return None
    match = _JOB_PATH.match(parsed.path)
    if not match:
        return None
    return (
        f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
        f'?expand=all&onlyData=true&finder=ById;Id="{match["id"]}",siteNumber={match["site"]}'
    )


def oracle_hcm_extraction(payload: Any, url: str) -> JobExtraction:
    """Build a job extraction from the job-details API response."""
    items = payload.get("items") if isinstance(payload, dict) else None
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
    if item is None:
        raise ManualPasteRequired(
            "The Oracle careers site did not return this job; it may have been taken down. "
            "Paste the job description text instead.",
            url,
        )
    parts: list[str] = []
    for heading, key in _SECTIONS:
        value = str(item.get(key) or "").strip()
        if not value:
            continue
        text = _html_to_text(value) if "<" in value else value
        parts.append(f"{heading}\n{text}" if heading else text)
    text = "\n\n".join(parts).strip()
    if len(text) < _MIN_TEXT:
        raise ManualPasteRequired(
            "The Oracle careers site returned too little of the job description. "
            "Paste the job description text instead.",
            url,
        )
    return JobExtraction(
        text=text,
        title=str(item.get("Title") or "").strip(),
        company=str(item.get("LegalEmployer") or "").strip(),
        location=str(item.get("PrimaryLocation") or "").strip(),
        employment_type=str(item.get("JobSchedule") or "").strip(),
        method="oracle-hcm-api",
        source_url=url,
    )
