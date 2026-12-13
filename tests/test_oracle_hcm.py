from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from app.config import Settings
from app.jd import fetcher
from app.jd.fetcher import ManualPasteRequired
from app.jd.oracle_hcm import oracle_hcm_api_url, oracle_hcm_extraction
from app.service import ApplicationService

JOB_URL = "https://acme.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210812563"
API_URL = (
    "https://acme.fa.oraclecloud.com/hcmRestApi/resources/latest/"
    "recruitingCEJobRequisitionDetails"
    '?expand=all&onlyData=true&finder=ById;Id="210812563",siteNumber=CX_1001'
)
DESCRIPTION = (
    "<div>Run reliable platforms at scale.<br><br>"
    + ("<p>Operate Kubernetes and Terraform across cloud regions with strong SRE practice.</p>" * 8)
    + "</div>"
)


def _item(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "Title": "Lead Infrastructure Engineer - SRE",
        "PrimaryLocation": "Hyderabad, Telangana, India",
        "JobSchedule": "Full time",
        "LegalEmployer": None,
        "ExternalDescriptionStr": DESCRIPTION,
        "ExternalQualificationsStr": "<ul><li>Five years of Linux operations.</li></ul>",
        "ExternalResponsibilitiesStr": "",
    }
    item.update(overrides)
    return item


def test_api_url_only_for_oracle_job_links() -> None:
    assert oracle_hcm_api_url(JOB_URL) == API_URL
    preview = JOB_URL.replace("/job/", "/requisitions/preview/") + "/?mode=location"
    assert oracle_hcm_api_url(preview) == API_URL
    for url in (
        JOB_URL.replace("https://", "http://"),
        JOB_URL.replace("oraclecloud.com", "oraclecloud.com.evil.example"),
        "https://acme.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs",
        "https://acme.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX;x/job/1",
        "https://boards.greenhouse.io/acme/jobs/123",
    ):
        assert oracle_hcm_api_url(url) is None


def test_extraction_reads_sections_and_details() -> None:
    extraction = oracle_hcm_extraction({"items": [_item()]}, JOB_URL)
    assert extraction.method == "oracle-hcm-api"
    assert extraction.title == "Lead Infrastructure Engineer - SRE"
    assert extraction.location == "Hyderabad, Telangana, India"
    assert extraction.employment_type == "Full time"
    assert extraction.company == ""
    assert extraction.source_url == JOB_URL
    assert "<" not in extraction.text
    assert "Operate Kubernetes and Terraform" in extraction.text
    assert "Qualifications\nFive years of Linux operations." in extraction.text


def test_extraction_asks_for_paste_when_job_missing_or_thin() -> None:
    with pytest.raises(ManualPasteRequired, match="taken down"):
        oracle_hcm_extraction({"items": []}, JOB_URL)
    with pytest.raises(ManualPasteRequired, match="too little"):
        oracle_hcm_extraction(
            {"items": [_item(ExternalDescriptionStr="Short.", ExternalQualificationsStr="")]},
            JOB_URL,
        )


async def test_ingest_uses_public_api_instead_of_script_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def public(host: str) -> None:
        return None

    monkeypatch.setattr(fetcher, "_ensure_public_host", public)
    service = ApplicationService(
        Settings(llm_provider="none", data_dir=tmp_path / "data", ollama_timeout_seconds=1)
    )
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(url__startswith="https://acme.fa.oraclecloud.com/hcmRestApi/").mock(
            return_value=httpx.Response(200, json={"items": [_item()]})
        )
        extraction = await service._ingest(url=JOB_URL, text="")
    assert route.calls.last.request.headers["accept"] == "application/json"
    sent = str(route.calls.last.request.url)
    assert "210812563" in sent and "siteNumber=CX_1001" in sent
    assert extraction.method == "oracle-hcm-api"
    assert extraction.title == "Lead Infrastructure Engineer - SRE"
