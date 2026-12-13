"""The sign-in page's Contact section shows the operator's email."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _config(tmp_path: Path, master_text: str, **overrides: object) -> dict[str, object]:
    master = tmp_path / "MASTER_RESUME.md"
    lines = master_text.splitlines(keepends=True)
    contact = [line for line in lines[:6] if "@" in line]
    master.write_text("".join(line for line in lines if line not in contact), encoding="utf-8")
    (tmp_path / "MASTER_RESUME.contact.md").write_text("".join(contact), encoding="utf-8")
    values: dict[str, object] = {
        "llm_provider": "none",
        "portal_mode": True,
        "data_dir": tmp_path / "data",
        "master_resume_path": master,
        "portfolio_enabled": False,
        "shared_password": "",
    }
    values.update(overrides)
    with TestClient(create_app(Settings(**values))) as client:
        return client.get("/api/auth/config").json()


def test_contact_email_comes_from_the_private_contact_file(
    tmp_path: Path, master_text: str
) -> None:
    assert _config(tmp_path, master_text)["contact_email"] == "test@example.com"


def test_contact_email_can_be_overridden_or_hidden(tmp_path: Path, master_text: str) -> None:
    assert _config(tmp_path, master_text, contact_email="hello@example.org")["contact_email"] == (
        "hello@example.org"
    )
    assert _config(tmp_path, master_text, contact_email="none")["contact_email"] == ""
    assert _config(tmp_path, master_text, contact_email="not an email")["contact_email"] == ""


def test_contact_section_is_filled_from_config() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    assert 'id="contact-text"' in html
    assert "renderContact(config.contact_email)" in script
    assert "no self-service delete" not in html
