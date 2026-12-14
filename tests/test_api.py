from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import ApplicationRecord, ArtifactInfo


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        llm_provider="none",
        master_resume_path=tmp_path / "MASTER_RESUME.md",
        portfolio_base_url="http://127.0.0.1:9",
        data_dir=tmp_path / "data",
        portal_mode=False,
        shared_password="",
    )


def test_html_artifact_is_inline_for_preview_and_attachment_for_download(
    tmp_path: Path,
) -> None:
    app = create_app(_settings(tmp_path))
    service = app.state.service
    record = service._new_record("Acme", "Platform Engineer", "")
    directory = service._directory(record.id)
    html = "<html><body>Preview</body></html>"
    (directory / "resume.html").write_text(html, encoding="utf-8")
    record.artifacts = [
        ArtifactInfo(kind="html", filename="resume.html", size=len(html.encode("utf-8")))
    ]
    service.store.save(record)
    url = f"/api/applications/{record.id}/artifacts/resume.html"

    with TestClient(app) as client:
        preview = client.get(url)
        assert preview.status_code == 200
        assert preview.headers["content-disposition"].startswith("inline")
        assert preview.headers["x-content-type-options"] == "nosniff"
        assert "Preview" in preview.text

        download = client.get(f"{url}?download=1")
        assert download.status_code == 200
        assert download.headers["content-disposition"].startswith("attachment")
        assert "Preview" in download.text


def test_binary_artifact_always_downloads(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    service = app.state.service
    record = service._new_record("Acme", "Platform Engineer", "")
    directory = service._directory(record.id)
    pdf = b"%PDF-1.4\n%%EOF\n"
    (directory / "resume.pdf").write_bytes(pdf)
    record.artifacts = [
        ArtifactInfo(kind="pdf", filename="resume.pdf", size=len(pdf)),
    ]
    service.store.save(record)

    with TestClient(app) as client:
        response = client.get(f"/api/applications/{record.id}/artifacts/resume.pdf")
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["cache-control"] == "no-store"
    assert response.content == pdf


def test_api_errors_include_codes_and_request_ids(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        missing = client.get(
            "/api/applications/missing",
            headers={"X-Request-ID": "request-123"},
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "not_found"
        assert missing.json()["request_id"] == "request-123"
        assert missing.headers["x-request-id"] == "request-123"
        assert missing.headers["cache-control"] == "no-store"

        empty = client.post("/api/analyze", json={})
        assert empty.status_code == 422
        assert empty.json()["code"] == "validation_error"
        assert empty.json()["request_id"]

        oversized = client.post("/api/analyze", json={"text": "x" * 100_001})
        assert oversized.status_code == 422
        assert oversized.json()["code"] == "validation_error"


def test_progress_percentage_tracks_analysis_substages() -> None:
    record = ApplicationRecord(id="progress", status="analyzing", stage="extracting")
    assert record.progress_pct == 40
    assert record.model_copy(update={"stage": "reviewing"}).progress_pct == 55
    assert record.model_copy(update={"stage": "matching"}).progress_pct == 65
    assert record.model_copy(update={"stage": "scoring"}).progress_pct == 85
    assert record.model_copy(update={"stage": "suggestions"}).progress_pct == 95
    assert record.model_copy(update={"stage": "notes"}).progress_pct == 60
    assert record.model_copy(update={"status": "analyzed", "stage": "done"}).progress_pct == 100


def test_status_includes_progress_percentage(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    service = app.state.service
    record = service._new_record("Acme", "Platform Engineer", "")
    assert record.progress_pct == 5

    record.status = "analyzing"
    record.stage = "matching"
    service.store.save(record)
    with TestClient(app) as client:
        status = client.get(f"/api/applications/{record.id}/status")
    assert status.status_code == 200
    assert status.json()["application"]["progress_pct"] == 65

    record.status = "generating"
    record.stage = "rendering"
    assert record.progress_pct == 75
    record.status = "generated"
    record.stage = "done"
    assert record.progress_pct == 100


def test_notes_endpoint_validates_and_blocks_generation(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    service = app.state.service
    record = service._new_record("Acme", "Platform Engineer", "")
    service._update(record, status="analyzed", stage="done")

    with TestClient(app) as client:
        url = f"/api/applications/{record.id}"
        invalid = client.put(
            f"{url}/notes", json={"notes": [{"target": "Ansible", "text": "too short"}]}
        )
        assert invalid.status_code == 422
        assert invalid.json()["code"] == "validation_error"

        valid = client.put(
            f"{url}/notes",
            json={
                "notes": [
                    {
                        "target": "Ansible",
                        "text": "I used Ansible for configuration and deployment automation.",
                    }
                ]
            },
        )
        assert valid.status_code == 200
        application = valid.json()["application"]
        assert application["notes_revision"]
        assert application["notes_validated_revision"] == ""

        long_target = "senior technical program management and cloud operations leadership " * 3
        long_note = client.put(
            f"{url}/notes",
            json={
                "notes": [
                    {
                        "target": long_target,
                        "text": "I led program management and cloud operations across platform teams.",
                    }
                ]
            },
        )
        assert long_note.status_code == 200
        # The full requirement is kept: a shortened target no longer matches its requirement.
        saved_target = long_note.json()["application"]["notes"][0]["target"]
        assert saved_target == " ".join(long_target.split())
        assert len(saved_target) > 120

        assert client.post(f"{url}/generate", json={}).status_code == 409
        assert client.post(f"{url}/revalidate", json={}).status_code == 409


def test_unhandled_errors_do_not_leak_internal_details(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))

    @app.get("/api/explode")
    async def explode() -> None:
        raise RuntimeError("sensitive internal detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/explode")
    assert response.status_code == 500
    assert response.json()["code"] == "internal_error"
    assert "sensitive internal detail" not in response.text
    assert response.headers["x-request-id"]
