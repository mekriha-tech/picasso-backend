"""The user-visible brand is Canvico (mekriha-tech/picasso-frontend#47)."""
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from scripts.export_openapi import build

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "admin_panel" / "templates"


def test_api_title_uses_the_brand():
    assert Settings.model_fields["PROJECT_NAME"].default == "Canvico API"
    assert build()["info"]["title"] == "Canvico API"


def test_admin_login_page_uses_the_brand():
    assert "<h1>Canvico Admin</h1>" in TestClient(app).get("/admin/login").text


def test_no_admin_template_shows_the_old_brand():
    assert "Canvico Admin" in (TEMPLATES / "base.html").read_text(encoding="utf-8")
    for template in TEMPLATES.glob("*.html"):
        assert "picasso" not in template.read_text(encoding="utf-8").lower(), template.name
