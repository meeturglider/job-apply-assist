from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import ApplicationRecord
from app.service import ApplicationService, _tracker_advance


def _settings(tmp_path: Path, master_text: str, **overrides: object) -> Settings:
    master = tmp_path / "MASTER_RESUME.md"
    master.write_text(master_text, encoding="utf-8")
    values: dict[str, object] = {
        "llm_provider": "none",
        "master_resume_path": master,
        "portfolio_base_url": "http://127.0.0.1:9",
        "data_dir": tmp_path / "data",
        "shared_password": "",
    }
    values.update(overrides)
    return Settings(**values)


def test_automatic_steps_only_move_forward() -> None:
    record = ApplicationRecord(id="a", tracker_status="draft")
    fields = _tracker_advance(record, "analyzed")
    assert fields["tracker_status"] == "analyzed"
    history = fields["tracker_history"]
    assert isinstance(history, list) and history[0].manual is False

    applied = ApplicationRecord(id="b", tracker_status="submitted")
    # Re-analysing, drafting an email or prefilling must not pull an application back.
    assert _tracker_advance(applied, "analyzed") == {}
    assert _tracker_advance(applied, "email_drafted") == {}
    assert _tracker_advance(applied, "prefilled") == {}
    assert _tracker_advance(ApplicationRecord(id="c", tracker_status="rejected"), "prefilled") == {}


def test_manual_status_changes_are_recorded_in_order(tmp_path: Path, master_text: str) -> None:
    service = ApplicationService(_settings(tmp_path, master_text))
    record = service._new_record("Microsoft", "Cloud Solution Architect", "")
    service.update_tracker(record.id, "submitted")
    service.update_tracker(record.id, "submitted")  # no duplicate event
    service.update_tracker(record.id, "interviewing")
    service.update_tracker(record.id, "analyzed")  # a person may move it back
    saved = service.store.get(record.id)
    assert saved is not None
    assert saved.tracker_status == "analyzed"
    assert [event.status for event in saved.tracker_history] == [
        "submitted",
        "interviewing",
        "analyzed",
    ]
    assert all(event.manual for event in saved.tracker_history)


def test_tracker_endpoint_accepts_new_statuses_and_list_limit(
    tmp_path: Path, master_text: str
) -> None:
    app = create_app(_settings(tmp_path, master_text))
    with TestClient(app) as client:
        workspace = app.state.service
        ids = [workspace._new_record(f"Co {index}", "Engineer", "").id for index in range(3)]
        for status in ("interviewing", "offer", "rejected", "withdrawn"):
            response = client.patch(f"/api/applications/{ids[0]}/tracker", json={"status": status})
            assert response.status_code == 200
            assert response.json()["application"]["tracker_status"] == status
        bad = client.patch(f"/api/applications/{ids[0]}/tracker", json={"status": "hired!"})
        assert bad.status_code == 422
        assert len(client.get("/api/applications?limit=2").json()["applications"]) == 2
        assert len(client.get("/api/applications?limit=500").json()["applications"]) == 3
        assert client.get("/api/applications?limit=0").status_code == 200
