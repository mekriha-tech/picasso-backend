"""Admin panel: edit an existing artist's profile (issue #82). Real routes and a real admin login
(no auth override), SQLite standing in for Postgres, in-memory object storage."""
import html
import re
import uuid
from types import SimpleNamespace

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin_panel.auth import get_session_admin_user
from app.core.security import get_password_hash
from app.db.session import get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.artwork import ArtworkStatus
from app.models.user import User
from app.services.storage import UnconfiguredStorage, get_image_storage
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage
from tests.test_artist_identity import auth, mk_artist, profile_row, user_row

STALE = "This profile changed while you were editing"
OLD_KEY = "staging/artists/old.webp"


class Panel:
    def __init__(self, client, h, storage):
        self.c, self.h, self.storage = client, h, storage

    def login(self, email="boss@example.test"):
        return self.c.post(
            "/admin/login", data={"email": email, "password": "admin-pass"},
            follow_redirects=False,
        )

    def artist(self, **kw):
        old = self.storage.public_url(OLD_KEY)
        self.storage.objects[OLD_KEY] = (b"old", "image/webp")
        kw.setdefault("avatar", old)
        return mk_artist(self.h, **kw)

    def form(self, pid):
        """The values a browser would submit for the form as rendered."""
        r = self.c.get(f"/admin/artists/{pid}/edit")
        assert r.status_code == 200, r.text
        data = {}
        for kind, name, value in re.findall(
            r'<input type="(\w+)"[^>]*?name="(\w+)" value="([^"]*)"', r.text
        ):
            if kind != "checkbox":  # unchecked boxes are not submitted
                data[name] = html.unescape(value)
        for name, value in re.findall(r'<textarea name="(\w+)"[^>]*>(.*?)</textarea>', r.text, re.S):
            data[name] = html.unescape(value)
        return data

    def save(self, pid, data=None, photo=None, follow=False, **over):
        data = self.form(pid) if data is None else dict(data)
        data.update(over)
        files = {"photo": ("p.jpg", photo, "image/jpeg")} if photo is not None else None
        return self.c.post(
            f"/admin/artists/{pid}/edit", data=data, files=files, follow_redirects=follow
        )

    def audit(self):
        async def go():
            async with self.h.session() as s:
                return (await s.execute(select(AdminAuditLog))).scalars().all()

        return self.h.run(go())

    def make_public(self, pid):
        """The public artist page only exists once the artist has a public work (rule 10f)."""
        self.h.make_artwork(pid, status=ArtworkStatus.published)

    def set(self, model, row_id, **values):
        async def go():
            async with self.h.session() as s:
                row = (await s.execute(select(model).where(model.id == row_id))).scalars().one()
                for k, v in values.items():
                    setattr(row, k, v)
                await s.commit()

        self.h.run(go())


@pytest.fixture
def panel(harness):
    async def make_admin():
        async with harness.session() as s:
            s.add(User(email="boss@example.test", full_name="Boss", is_admin=True,
                       password_hash=get_password_hash("admin-pass")))
            await s.commit()

    harness.run(make_admin())
    storage = InMemoryStorage()

    async def override_db():
        async with harness.session() as s:
            yield s

    async def session_admin(request: Request, db=Depends(get_db)):
        # The real check, in the request's own DB session. Only difference: SQLite needs the
        # cookie's id as a UUID where Postgres accepts the string.
        raw = request.session.get("admin_user_id")
        session = {"admin_user_id": uuid.UUID(raw)} if raw else {}
        return await get_session_admin_user(SimpleNamespace(session=session), db)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = session_admin
    app.dependency_overrides[get_image_storage] = lambda: storage
    # https: the session cookie may be Secure.
    p = Panel(TestClient(app, base_url="https://testserver"), harness, storage)
    assert p.login().status_code == 303
    yield p
    app.dependency_overrides.clear()


# ---------- the form ----------

def test_form_shows_current_values_and_read_only_email(panel):
    uid, pid = panel.artist()
    r = panel.c.get(f"/admin/artists/{pid}/edit")
    assert r.status_code == 200
    data = panel.form(pid)
    assert (data["display_name"], data["primary_medium"], data["years_practising"]) == (
        "Artist One", "Oil", "3")
    assert (data["statement"], data["location"]) == ("Hi", "Pune")
    assert "a@x.test" in r.text and 'name="email"' not in r.text
    assert 'name="website_url"' not in r.text and 'name="instagram"' not in r.text
    assert 'name="slug"' not in r.text
    assert panel.storage.public_url(OLD_KEY) in r.text and 'name="remove_photo"' in r.text


def test_linked_from_artists_list_and_user_detail(panel):
    uid, pid = panel.artist()
    link = f'href="/admin/artists/{pid}/edit"'
    assert link in panel.c.get("/admin/artists").text
    assert link in panel.c.get(f"/admin/users/{uid}").text


def test_unknown_artist_redirects_to_list(panel):
    missing = uuid.uuid4()
    r = panel.c.get(f"/admin/artists/{missing}/edit", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/artists?error=")
    token = re.search(
        r'name="csrf_token" value="([^"]+)"', panel.c.get("/admin/artists").text
    ).group(1)
    r = panel.save(missing, data={"csrf_token": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/artists?error=")


def test_stored_values_are_escaped(panel):
    uid, pid = panel.artist()
    panel.set(ArtistProfile, pid, statement='</textarea><script>x()</script>',
              display_name='"><b>')
    r = panel.c.get(f"/admin/artists/{pid}/edit")
    assert r.status_code == 200 and "&lt;script&gt;x()" in r.text
    assert "<script>x()" not in r.text and '"><b>' not in r.text


# ---------- saving ----------

@pytest.mark.parametrize(
    "field,posted,column,stored",
    [
        ("display_name", "  New Name ", "display_name", "New Name"),
        ("primary_medium", "Bronze", "primary_medium", "Bronze"),
        ("years_practising", "21", "years_practising", 21),
        ("years_practising", "", "years_practising", None),
        ("statement", "Line one\r\nLine two", "statement", "Line one\nLine two"),
        ("statement", "   ", "statement", None),
        ("location", "Goa", "location", "Goa"),
    ],
)
def test_edit_each_field(panel, field, posted, column, stored):
    uid, pid = panel.artist()
    r = panel.save(pid, **{field: posted})
    assert r.status_code == 303 and r.headers["location"] == (
        f"/admin/artists/{pid}/edit?notice=Profile%20saved.")
    p, u = profile_row(panel.h, pid), user_row(panel.h, uid)
    assert getattr(u if column == "location" else p, column) == stored
    assert p.slug == "artist-one"
    assert (p.website_url, p.instagram) == ("https://a.example", "@a")
    assert u.avatar_url == panel.storage.public_url(OLD_KEY) and panel.storage.deleted == []
    [row] = panel.audit()
    assert row.action == f"artist_profile_edited: {field}"
    assert (row.actor_email, row.target_email, row.target_user_id) == (
        "boss@example.test", "a@x.test", uid)


def test_display_name_change_keeps_slug_and_account_name(panel):
    uid, pid = panel.artist()
    panel.make_public(pid)
    panel.save(pid, display_name="Completely Different")
    assert profile_row(panel.h, pid).slug == "artist-one"
    assert user_row(panel.h, uid).full_name == "Artist One"
    assert panel.c.get("/api/v1/artists/artist-one").status_code == 200


def test_posted_website_instagram_slug_and_email_are_ignored(panel):
    uid, pid = panel.artist()
    panel.save(pid, location="Goa", website_url="", instagram="", slug="hijack",
               email="evil@x.test", cover_image_url="https://evil.test/c.jpg")
    p = profile_row(panel.h, pid)
    assert (p.website_url, p.instagram, p.slug, p.cover_image_url) == (
        "https://a.example", "@a", "artist-one", None)
    assert user_row(panel.h, uid).email == "a@x.test"


def test_success_notice_is_shown(panel):
    uid, pid = panel.artist()
    r = panel.save(pid, location="Goa", follow=True)
    assert "Profile saved." in r.text


def test_audit_never_contains_the_statement_text(panel):
    uid, pid = panel.artist()
    panel.save(pid, statement="A very private paragraph", primary_medium="Ink")
    [row] = panel.audit()
    assert row.action == "artist_profile_edited: primary_medium, statement"


def test_saving_unchanged_form_writes_nothing(panel):
    uid, pid = panel.artist()
    # Stored by the "Add artist" form, which keeps the browser's CRLF.
    panel.set(ArtistProfile, pid, statement="One\r\nTwo")
    before = profile_row(panel.h, pid)
    r = panel.save(pid, follow=True)
    assert "Nothing to change." in r.text
    after = profile_row(panel.h, pid)
    assert (after.statement, after.updated_at) == (before.statement, before.updated_at)
    assert panel.audit() == []


def test_public_artist_endpoint_reflects_the_change(panel):
    uid, pid = panel.artist()
    panel.make_public(pid)
    panel.save(pid, display_name="Elena", primary_medium="Ink", years_practising="9",
               statement="New words", photo=make_image_bytes())
    body = panel.c.get("/api/v1/artists/artist-one").json()
    assert (body["display_name"], body["primary_medium"], body["years_practising"]) == (
        "Elena", "Ink", 9)
    assert body["statement"] == "New words"
    assert body["avatar_url"] == user_row(panel.h, uid).avatar_url
    assert body["avatar_url"] != panel.storage.public_url(OLD_KEY)
    mine = panel.c.get("/api/v1/me/artist-profile", headers=auth(uid)).json()
    assert mine["statement"] == "New words"


# ---------- validation ----------

@pytest.mark.parametrize(
    "field,value,message",
    [
        ("display_name", "  ", "Tell us your display name."),
        ("display_name", "x" * 201, "The display name can be at most 200 characters."),
        ("primary_medium", "", "Tell us your primary medium."),
        ("years_practising", "101", "Enter a whole number from 0 to 100."),
        ("years_practising", "-1", "Enter a whole number from 0 to 100."),
        ("years_practising", "ten", "Enter a whole number from 0 to 100."),
        ("years_practising", "²", "Enter a whole number from 0 to 100."),
        ("years_practising", "9" * 5000, "Enter a whole number from 0 to 100."),
        ("statement", "s" * 5001, "This can be at most 5000 characters."),
        ("location", "l" * 201, "This can be at most 200 characters."),
    ],
    ids=["no-name", "long-name", "no-medium", "years-101", "years-negative", "years-word",
         "years-superscript", "years-huge", "long-statement", "long-location"],
)
def test_validation_errors_keep_typed_values_and_save_nothing(panel, field, value, message):
    uid, pid = panel.artist()
    typed = {"statement": "Typed but unsaved", "location": "Typed town", field: value}
    r = panel.save(pid, photo=make_image_bytes(), **typed)
    assert r.status_code == 422
    assert message in r.text
    for text in typed.values():
        if text.strip():
            assert html.escape(text) in r.text
    p, u = profile_row(panel.h, pid), user_row(panel.h, uid)
    assert (p.display_name, p.statement, u.location) == ("Artist One", "Hi", "Pune")
    assert list(panel.storage.objects) == [OLD_KEY] and panel.audit() == []


# ---------- photo ----------

def test_replace_photo_deletes_the_old_object(panel):
    uid, pid = panel.artist()
    r = panel.save(pid, photo=make_image_bytes(exif=True))
    assert r.status_code == 303
    url = user_row(panel.h, uid).avatar_url
    assert url.startswith("https://cdn.example.test/staging/artists/") and url.endswith(".webp")
    assert panel.storage.deleted == [OLD_KEY] and len(panel.storage.objects) == 1
    assert [a.action for a in panel.audit()] == ["artist_profile_edited: photo"]


def test_remove_photo_deletes_the_object(panel):
    uid, pid = panel.artist()
    panel.make_public(pid)
    r = panel.save(pid, remove_photo="1")
    assert r.status_code == 303
    assert user_row(panel.h, uid).avatar_url is None
    assert panel.storage.deleted == [OLD_KEY]
    assert [a.action for a in panel.audit()] == ["artist_profile_edited: photo_removed"]
    assert panel.c.get("/api/v1/artists/artist-one").json()["avatar_url"] is None


def test_remove_never_deletes_a_photo_we_do_not_own(panel):
    uid, pid = panel.artist(avatar="https://g.example/a.jpg")
    panel.save(pid, remove_photo="1")
    assert user_row(panel.h, uid).avatar_url is None and panel.storage.deleted == []


def test_bad_image_saves_nothing_and_keeps_typed_values(panel):
    uid, pid = panel.artist()
    r = panel.save(pid, photo=b"not an image", location="Goa")
    assert r.status_code == 422
    assert "That file is not a valid JPEG, PNG or WebP image." in r.text
    assert 'value="Goa"' in r.text
    u = user_row(panel.h, uid)
    assert (u.location, u.avatar_url) == ("Pune", panel.storage.public_url(OLD_KEY))
    assert panel.storage.deleted == [] and panel.audit() == []


def test_new_photo_and_remove_together_is_refused(panel):
    uid, pid = panel.artist()
    r = panel.save(pid, photo=make_image_bytes(), remove_photo="1")
    assert r.status_code == 422
    assert "Choose a new photo or remove the current one, not both." in r.text
    assert list(panel.storage.objects) == [OLD_KEY] and panel.audit() == []


def test_storage_failure_saves_nothing(panel):
    uid, pid = panel.artist()
    panel.storage.fail_put_after = 0
    r = panel.save(pid, photo=make_image_bytes(), location="Goa")
    assert r.status_code == 502 and "Could not store the image." in r.text
    assert user_row(panel.h, uid).location == "Pune" and panel.audit() == []


def test_text_edits_work_without_storage(panel):
    uid, pid = panel.artist()
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    assert "disabled" in panel.c.get(f"/admin/artists/{pid}/edit").text
    assert panel.save(pid, location="Goa").status_code == 303
    r = panel.save(pid, photo=make_image_bytes())
    assert r.status_code == 503
    assert "Image storage is not configured on this server." in r.text


def test_failed_commit_removes_the_uploaded_photo(panel, monkeypatch):
    uid, pid = panel.artist()
    data = panel.form(pid)

    from sqlalchemy.ext.asyncio import AsyncSession

    async def boom(self):
        raise RuntimeError("db down")

    monkeypatch.setattr(AsyncSession, "commit", boom)
    with pytest.raises(RuntimeError):
        panel.save(pid, data=data, photo=make_image_bytes())
    assert list(panel.storage.objects) == [OLD_KEY]


# ---------- concurrent edit ----------

@pytest.mark.parametrize(
    "model,column,value",
    [
        (ArtistProfile, "statement", "The artist's own new words"),
        (User, "location", "Artist moved"),
        (User, "avatar_url", "https://g.example/new.jpg"),
    ],
)
def test_stale_edit_is_rejected(panel, model, column, value):
    uid, pid = panel.artist()
    data = panel.form(pid)
    panel.set(model, pid if model is ArtistProfile else uid, **{column: value})
    r = panel.save(pid, data=data, display_name="Admin Name", photo=make_image_bytes())
    assert r.status_code == 409 and STALE in r.text
    assert 'value="Admin Name"' in r.text  # what the admin typed is not lost
    assert profile_row(panel.h, pid).display_name == "Artist One"
    row = profile_row(panel.h, pid) if model is ArtistProfile else user_row(panel.h, uid)
    assert getattr(row, column) == value
    assert list(panel.storage.objects) == [OLD_KEY] and panel.audit() == []
    # Pressing Save again must not push the stale form through.
    again = dict(data, display_name="Admin Name")
    assert panel.save(pid, data=again).status_code == 409


def test_unrelated_account_changes_do_not_make_the_form_stale(panel):
    uid, pid = panel.artist()
    data = panel.form(pid)
    panel.set(User, uid, phone="+91 99999 99999")
    panel.set(ArtistProfile, pid, instagram="@changed")
    assert panel.save(pid, data=data, location="Goa").status_code == 303
    assert profile_row(panel.h, pid).instagram == "@changed"


# ---------- access ----------

@pytest.mark.parametrize("token", [None, "nope"])
def test_missing_or_wrong_csrf_is_rejected(panel, token):
    uid, pid = panel.artist()
    data = panel.form(pid)
    data.pop("csrf_token")
    if token:
        data["csrf_token"] = token
    assert panel.save(pid, data=data, location="Goa").status_code == 403
    assert user_row(panel.h, uid).location == "Pune" and panel.audit() == []


def test_logged_out_cannot_read_or_save(panel):
    uid, pid = panel.artist()
    panel.c.cookies.clear()
    r = panel.c.get(f"/admin/artists/{pid}/edit", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/admin/login")
    assert panel.save(pid, data={"display_name": "X"}).status_code in (303, 403)
    assert profile_row(panel.h, pid).display_name == "Artist One"


def test_non_admin_is_refused(panel):
    uid, pid = panel.artist()
    data = panel.form(pid)

    async def demote():
        async with panel.h.session() as s:
            u = (await s.execute(select(User).where(User.email == "boss@example.test"))).scalars().one()
            u.is_admin = False
            await s.commit()

    panel.h.run(demote())
    r = panel.save(pid, data=data, location="Goa")
    assert (r.status_code, r.headers["location"]) == (303, "/admin/login")
    assert user_row(panel.h, uid).location == "Pune"
