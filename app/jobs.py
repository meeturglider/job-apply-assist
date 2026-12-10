from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.config import Settings


class JobsError(Exception):
    pass


@dataclass(frozen=True)
class FreshJob:
    id: str
    title: str
    company: str
    location: str
    url: str
    posted_at: str
    published_text: str
    source: str
    snippet: str
    salary: str
    employment_type: str
    category: str


def jobs_enabled(settings: Settings) -> bool:
    return settings.jobs_ready


def _parse_posted_at(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _published_text(value: str, posted_at: str) -> str:
    if value:
        return value
    parsed = _parse_posted_at(posted_at)
    if parsed is None:
        return ""
    days = max(0, (datetime.now(UTC) - parsed).days)
    if days == 0:
        return "today"
    if days == 1:
        return "1 day ago"
    return f"{days} days ago"


def _salary_text(raw: dict[str, Any]) -> str:
    minimum = raw.get("salary_min")
    maximum = raw.get("salary_max")
    if not minimum and not maximum:
        return ""
    predicted = str(raw.get("salary_is_predicted") or "") in {"1", "true", "True"}
    salary = f"{minimum} - {maximum}" if minimum and maximum else str(minimum or maximum)
    return f"{salary} (estimated)" if predicted else salary


def _from_adzuna(raw: Any) -> FreshJob | None:
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("redirect_url") or "")
    title = str(raw.get("title") or "")
    if not url.startswith(("http://", "https://")) or not title:
        return None
    company_data = raw.get("company")
    company = ""
    if isinstance(company_data, dict):
        company = str(company_data.get("display_name") or "")
    location_data = raw.get("location")
    location = ""
    if isinstance(location_data, dict):
        location = str(location_data.get("display_name") or "")
    category_data = raw.get("category")
    category = ""
    if isinstance(category_data, dict):
        category = str(category_data.get("label") or "")
    posted_at = str(raw.get("created") or "")
    types = [str(raw.get(key) or "") for key in ("contract_type", "contract_time")]
    return FreshJob(
        id=str(raw.get("id") or url),
        title=title,
        company=company,
        location=location,
        url=url,
        posted_at=posted_at,
        published_text=_published_text("", posted_at),
        source="Adzuna",
        snippet=str(raw.get("description") or ""),
        salary=_salary_text(raw),
        employment_type=" · ".join(value for value in types if value),
        category=category,
    )


def _from_pipefetch(raw: Any) -> FreshJob | None:
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or "")
    title = str(raw.get("title") or "")
    if not url.startswith(("http://", "https://")) or not title:
        return None
    company_data = raw.get("company")
    company = ""
    if isinstance(company_data, dict):
        company = str(company_data.get("name") or "")
    elif company_data:
        company = str(company_data)
    posted_at = str(raw.get("publishedAt") or "")
    return FreshJob(
        id=str(raw.get("id") or url),
        title=title,
        company=company,
        location=str(raw.get("location") or ""),
        url=url,
        posted_at=posted_at,
        published_text=_published_text(str(raw.get("publishedText") or ""), posted_at),
        source=str(raw.get("source") or "LinkedIn"),
        snippet="",
        salary="",
        employment_type="",
        category="",
    )


async def _fetch_adzuna(
    settings: Settings, query: str, location: str, limit: int
) -> list[FreshJob]:
    country = settings.jobs_country.strip() or "us"
    url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1"
    params: dict[str, str | int] = {
        "app_id": settings.jobs_app_id.strip(),
        "app_key": settings.jobs_api_key.strip(),
        "what": query,
        "results_per_page": min(limit, settings.jobs_max_results, 50),
        "max_days_old": 7,
        "sort_by": "date",
        "sort_dir": "down",
        "content-type": "application/json",
    }
    if location:
        params["where"] = location
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise JobsError("Could not reach the job source. Try again shortly.") from exc
    if response.status_code == 403:
        raise JobsError("Job source rejected its API credentials.")
    if response.status_code == 429:
        raise JobsError("Job source rate limit reached. Try again later.")
    if response.status_code >= 400:
        raise JobsError(f"Job source returned HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise JobsError("Job source returned an invalid response.") from exc
    raw_jobs = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw_jobs, list):
        raise JobsError("Job source returned an invalid response.")
    return [job for raw in raw_jobs if (job := _from_adzuna(raw)) is not None]


async def _fetch_pipefetch(
    settings: Settings, query: str, location: str, limit: int
) -> list[FreshJob]:
    params: dict[str, str | int] = {
        "q": query,
        "posted": "week",
        "sort": "recent",
        "limit": min(limit, settings.jobs_max_results, 25),
    }
    if location:
        params["location"] = location
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(
                settings.jobs_api_url,
                params=params,
                headers={"x-api-key": settings.jobs_api_key.strip()},
            )
    except httpx.HTTPError as exc:
        raise JobsError("Could not reach the job source. Try again shortly.") from exc
    if response.status_code == 404:
        return []
    if response.status_code >= 400:
        raise JobsError(f"Job source returned HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise JobsError("Job source returned an invalid response.") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    raw_jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(raw_jobs, list):
        raise JobsError("Job source returned an invalid response.")
    return [job for raw in raw_jobs if (job := _from_pipefetch(raw)) is not None]


async def search_recent_jobs(
    settings: Settings, query: str, location: str, limit: int
) -> list[FreshJob]:
    if not jobs_enabled(settings):
        raise JobsError("Fresh job search is not configured on this server.")
    provider = settings.jobs_provider.strip().casefold()
    if provider == "adzuna":
        jobs = await _fetch_adzuna(settings, query, location, limit)
    elif provider == "pipefetch":
        jobs = await _fetch_pipefetch(settings, query, location, limit)
    else:
        raise JobsError("Unsupported job source provider.")

    cutoff = datetime.now(UTC) - timedelta(days=7)
    filtered: list[FreshJob] = []
    seen: set[str] = set()
    for job in jobs:
        posted_at = _parse_posted_at(job.posted_at)
        if posted_at is None or posted_at < cutoff:
            continue
        identity = job.id or job.url
        if identity in seen:
            continue
        seen.add(identity)
        filtered.append(job)
    maximum = min(limit, settings.jobs_max_results)
    return filtered[:maximum]
