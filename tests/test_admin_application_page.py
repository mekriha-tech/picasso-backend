"""Admin application detail page (issue #85): the default-medium note renders real quote marks,
and a draft application says why there is nothing to decide."""
import pytest
from fastapi.testclient import TestClient

from app.admin_panel.auth import get_session_admin_user
from app.db.session import get_db
from app.main import app
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.user import User

DRAFT_NOTE = "Applicant has not submitted yet — nothing to approve."


@pytest.fixture
def panel(harness):
    admin = User(email="boss@example.test", full_name="Boss", is_admin=True)

    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = lambda: admin
    yield TestClient(app)
    app.dependency_overrides.clear()


def page(harness, panel, status, **fields):
    async def go():
        async with harness.session() as s:
            user = User(email="applicant@example.test", full_name="Meera Rao")
            s.add(user)
            await s.flush()
            row = ArtistApplication(user_id=user.id, status=status, full_name="Meera Rao", **fields)
            s.add(row)
            await s.commit()
            return row.id

    response = panel.get(f"/admin/applications/{harness.run(go())}")
    assert response.status_code == 200
    return response.text


def test_default_medium_note_has_real_quote_marks(harness, panel):
    text = page(harness, panel, ApplicationStatus.submitted)
    assert "profile will be created as “Mixed media”" in text
    assert "ldquo" not in text and "rdquo" not in text


def test_given_medium_is_still_escaped(harness, panel):
    text = page(harness, panel, ApplicationStatus.submitted, primary_medium="<b>Oil</b>")
    assert "<b>Oil</b>" not in text and "&lt;b&gt;Oil&lt;/b&gt;" in text


def test_draft_says_why_there_is_nothing_to_decide(harness, panel):
    text = page(harness, panel, ApplicationStatus.draft)
    assert DRAFT_NOTE in text
    assert "/approve" not in text and "/reject" not in text


@pytest.mark.parametrize("status", [s for s in ApplicationStatus if s != ApplicationStatus.draft])
def test_note_is_only_for_drafts(harness, panel, status):
    text = page(harness, panel, status)
    assert DRAFT_NOTE not in text
    open_for_decision = status in (ApplicationStatus.submitted, ApplicationStatus.under_review)
    assert ("/approve" in text) is open_for_decision
