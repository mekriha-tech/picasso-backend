"""Photo upload for artist-application works (issue #80). HTTP-level tests with the in-memory
storage fake; the SQLite harness stands in for Postgres."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.admin_panel.auth import get_session_admin_user
from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app
from app.models.application_work import ApplicationWork
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services import artist_applications as svc
from app.services import image_processing
from app.services.storage import UnconfiguredStorage, get_image_storage
from tests.fakes import InMemoryStorage

from tests.conftest import make_image_bytes

BASE = "/api/v1/me/artist-application"


@compiles(CITEXT, "sqlite")
def _citext_sqlite(type_, compiler, **kw):
    return "TEXT COLLATE NOCASE"


@compiles(INET, "sqlite")
def _inet_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def store():
    return InMemoryStorage()


@pytest.fixture
def api(harness, store):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_image_storage] = lambda: store
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def h(harness):
    return harness


def mk_user(h, email="collector@example.test", **kw):
    async def go():
        async with h.session() as s:
            u = User(email=email, full_name="Col", **kw)
            s.add(u)
            await s.commit()
            return u

    return h.run(go())


def auth(user):
    return {"Authorization": f"Bearer {create_access_token(subject=str(user.id))}"}


def rows(h, model, *where):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(model).where(*where))).scalars().all()

    return h.run(go())


def start(api, user):
    r = api.post(BASE, json={"full_name": "Meera Rao", "phone": "98765 43210"}, headers=auth(user))
    assert r.status_code == 200, r.text


def upload(api, user, slot=0, data=None, name="a.jpg", ctype="image/jpeg"):
    data = data if data is not None else make_image_bytes()
    return api.post(f"{BASE}/works/{slot}/image", files={"file": (name, data, ctype)}, headers=auth(user))


def put_work(api, user, slot=0, **over):
    body = {"title": f"Work {slot}"}
    body.update(over)
    return api.put(f"{BASE}/works/{slot}", json=body, headers=auth(user))


def drafter(h, api, email="collector@example.test"):
    u = mk_user(h, email)
    start(api, u)
    return u


def work_row(h, slot=0):
    return next(w for w in rows(h, ApplicationWork) if w.slot_index == slot)


def submitted_with_photos(h, api, n=2, email="collector@example.test"):
    u = drafter(h, api, email)
    for i in range(n):
        assert upload(api, u, i).status_code == 200
        assert put_work(api, u, i).status_code == 200
    assert api.post(f"{BASE}/submit", headers=auth(u)).status_code == 200
    return u


def mk_admin(h):
    return mk_user(h, "boss@example.test", is_admin=True)


# ---------- success ----------

def test_upload_creates_slot_and_exposes_final_urls(h, api, store):
    u = drafter(h, api)
    r = upload(api, u, 1)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["slot_index"] == 1 and out["title"] == ""
    assert out["image_url"].startswith("https://cdn.example.test/staging/artworks/")
    assert out["image_url"].endswith(".webp") and out["preview_url"].endswith(".webp")
    assert out["image_url"] != out["preview_url"]
    assert len(store.objects) == 2  # public: full + preview only; the original is private
    assert all(ct == "image/webp" for _, ct in store.objects.values())
    got = api.get(BASE, headers=auth(u)).json()["works"]
    assert got[0]["image_url"] == out["image_url"] and got[0]["preview_url"] == out["preview_url"]


def test_put_fills_title_and_keeps_uploaded_photo(h, api, store):
    u = drafter(h, api)
    url = upload(api, u).json()["image_url"]
    r = put_work(api, u, 0, title="Dusk", year=2022)
    assert r.status_code == 200
    assert r.json()["image_url"] == url and r.json()["title"] == "Dusk" and r.json()["year"] == 2022
    assert store.deleted == []
    # echoing the current url back is also a no-op
    assert put_work(api, u, 0, title="Dusk", image_url=url).json()["image_url"] == url
    assert store.deleted == []


def test_put_without_any_image_is_422(h, api):
    u = drafter(h, api)
    r = put_work(api, u, 0)
    assert r.status_code == 422


def test_existing_url_only_put_still_works(h, api):
    u = drafter(h, api)
    r = put_work(api, u, 0, image_url="https://img.test/0.jpg")
    assert r.status_code == 200 and r.json()["preview_url"] is None


# ---------- bad input ----------

def test_wrong_type_is_422(h, api, store):
    u = drafter(h, api)
    r = upload(api, u, data=b"%PDF-1.4 not an image", name="a.pdf", ctype="application/pdf")
    assert r.status_code == 422
    assert r.json() == {"detail": "That file is not a valid JPEG, PNG or WebP image."}
    assert store.objects == {} and rows(h, ApplicationWork) == []


def test_too_large_is_413(h, api, monkeypatch):
    u = drafter(h, api)
    monkeypatch.setattr(image_processing, "MAX_UPLOAD_BYTES", 100)
    r = upload(api, u, data=make_image_bytes(size=(400, 400)))
    assert r.status_code == 413
    assert r.json() == {"detail": "Image is too large. The maximum size is 15 MB."}


def test_too_many_pixels_is_413(h, api, monkeypatch):
    u = drafter(h, api)
    monkeypatch.setattr(image_processing, "MAX_PIXELS", 1000)
    r = upload(api, u, data=make_image_bytes(size=(100, 100)))
    assert r.status_code == 413
    assert r.json() == {"detail": "Image dimensions are too large. The maximum is 40 megapixels."}


def test_storage_not_configured_is_503(h, api):
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    u = drafter(h, api)
    r = upload(api, u)
    assert r.status_code == 503 and r.json() == {"detail": "Image storage is not configured."}


def test_no_application_is_404(h, api):
    u = mk_user(h)
    r = upload(api, u)
    assert r.status_code == 404 and r.json() == {"detail": "No application yet"}


@pytest.mark.parametrize("slot", [2, 3, -1])
def test_slot_bounds(h, api, slot):
    u = drafter(h, api)
    r = upload(api, u, slot)
    assert r.status_code == 422 and r.json() == {"detail": "slot must be 0 or 1"}


def test_slot_must_be_integer(h, api):
    u = drafter(h, api)
    assert upload(api, u, "abc").status_code == 422


# ---------- auth ----------

def test_unauthenticated_is_401(h, api):
    r = api.post(f"{BASE}/works/0/image", files={"file": ("a.jpg", make_image_bytes(), "image/jpeg")})
    assert r.status_code == 401
    assert api.delete(f"{BASE}/works/0/image").status_code == 401


def test_must_change_password_is_blocked(h, api):
    u = mk_user(h, must_change_password=True)
    r = upload(api, u)
    assert r.status_code == 403 and "password_change_required" in r.text


def test_cannot_touch_another_users_application(h, api, store):
    a = drafter(h, api, "a@x.test")
    assert upload(api, a).status_code == 200
    before = work_row(h).image_url
    b = mk_user(h, "b@x.test")
    assert upload(api, b).status_code == 404  # b has no application
    start(api, b)
    assert upload(api, b).status_code == 200  # lands on b's own application only
    assert api.delete(f"{BASE}/works/0/image", headers=auth(b)).status_code == 204
    mine = [w for w in rows(h, ApplicationWork)]
    assert len(mine) == 1 and mine[0].image_url == before


# ---------- locked state ----------

def test_locked_after_submit(h, api, store):
    u = submitted_with_photos(h, api, 1)
    n = len(store.objects)
    r = upload(api, u, 0)
    assert r.status_code == 409
    assert r.json() == {"detail": "Cannot edit an application after it's been submitted."}
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 409
    assert len(store.objects) == n and store.deleted == []


# ---------- replace / delete cleanup ----------

def test_replace_deletes_old_files(h, api, store):
    u = drafter(h, api)
    first = work_row_after_upload(h, api, u)
    old_keys = {first.storage_key, first.preview_storage_key}
    second = upload(api, u).json()
    assert second["image_url"] != first.image_url
    assert set(store.deleted) == old_keys
    assert len(store.objects) == 2 and old_keys.isdisjoint(store.objects)
    assert work_row(h).image_url == second["image_url"]


def work_row_after_upload(h, api, u, slot=0):
    assert upload(api, u, slot).status_code == 200
    return work_row(h, slot)


def test_delete_image_removes_files_and_slot_without_title(h, api, store):
    u = drafter(h, api)
    work_row_after_upload(h, api, u)
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 204
    assert store.objects == {} and len(store.deleted) == 2
    assert rows(h, ApplicationWork) == []
    # idempotent on an empty slot
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 204


def test_delete_image_keeps_slot_with_title_but_needs_image(h, api, store):
    u = drafter(h, api)
    work_row_after_upload(h, api, u)
    put_work(api, u, 0, title="Dusk")
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 204
    assert store.objects == {}
    # image_url is NOT NULL, so removing the photo removes the whole slot
    assert rows(h, ApplicationWork) == []


def test_delete_slot_removes_files(h, api, store):
    u = drafter(h, api)
    work_row_after_upload(h, api, u)
    assert api.delete(f"{BASE}/works/0", headers=auth(u)).status_code == 204
    assert store.objects == {} and len(store.deleted) == 2


def test_replacing_with_external_url_deletes_uploaded_files(h, api, store):
    u = drafter(h, api)
    work_row_after_upload(h, api, u)
    r = put_work(api, u, 0, image_url="https://img.test/x.jpg")
    assert r.status_code == 200 and r.json()["preview_url"] is None
    assert store.objects == {}
    w = work_row(h)
    assert w.storage_key is None and w.image_url == "https://img.test/x.jpg"


def test_external_url_slot_delete_touches_no_storage(h, api, store):
    u = drafter(h, api)
    put_work(api, u, 0, image_url="https://img.test/x.jpg")
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 204
    assert store.deleted == []


def test_cleanup_failure_never_fails_the_request(h, api, store):
    u = drafter(h, api)
    work_row_after_upload(h, api, u)

    def boom(key):
        raise RuntimeError("storage down")

    store.delete = boom
    assert upload(api, u).status_code == 200
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 204


def test_failed_upload_leaves_existing_photo_alone(h, api, store):
    u = drafter(h, api)
    first = work_row_after_upload(h, api, u)
    store.fail_put_after = 2  # the next put fails
    r = upload(api, u)
    assert r.status_code == 502
    assert work_row(h).image_url == first.image_url
    assert store.deleted == []


def test_shared_file_is_never_deleted(h, api, store):
    """Two rows pointing at one object: removing one must keep the file for the other."""
    u = drafter(h, api)
    first = work_row_after_upload(h, api, u, 0)

    async def share():
        async with h.session() as s:
            app_row = (await s.execute(select(ArtistApplication))).scalars().one()
            s.add(ApplicationWork(
                application_id=app_row.id, slot_index=1, title="Twin", image_url=first.image_url,
                preview_url=first.preview_url, storage_provider=first.storage_provider,
                storage_key=first.storage_key, preview_storage_key=first.preview_storage_key,
            ))
            await s.commit()

    h.run(share())
    assert api.delete(f"{BASE}/works/0/image", headers=auth(u)).status_code == 204
    assert store.deleted == [] and len(store.objects) == 2


# ---------- reject / delete application ----------

def test_reject_cleans_up_files_and_marks_images_removed(h, api, store):
    mk_admin(h)
    u = submitted_with_photos(h, api, 2)
    assert len(store.objects) == 4
    admin = rows(h, User, User.is_admin.is_(True))[0]
    app_id = rows(h, ArtistApplication)[0].id

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            await svc.reject_application(s, a, admin, "No", storage=store)

    h.run(go())
    assert store.objects == {}
    for w in rows(h, ApplicationWork):
        assert w.storage_key is None and w.image_url == ""


def test_reject_via_admin_api_cleans_up(h, api, store):
    admin = mk_admin(h)
    submitted_with_photos(h, api, 1)
    app_id = rows(h, ArtistApplication)[0].id
    from app.api.deps import get_current_user
    app.dependency_overrides[get_current_user] = lambda: admin
    r = api.post(f"/api/v1/admin/applications/{app_id}/reject", json={"reason": "No"})
    assert r.status_code == 200, r.text
    assert store.objects == {}
    assert r.json()["works"][0]["image_url"] == ""


def test_reject_cleanup_failure_does_not_fail(h, api, store):
    mk_admin(h)
    submitted_with_photos(h, api, 1)
    admin = rows(h, User, User.is_admin.is_(True))[0]
    app_id = rows(h, ArtistApplication)[0].id

    def boom(key):
        raise RuntimeError("down")

    store.delete = boom

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            return await svc.reject_application(s, a, admin, "No", storage=store)

    assert h.run(go()).status == ApplicationStatus.rejected


def test_delete_application_cleans_up_files(h, api, store):
    u = drafter(h, api)
    work_row_after_upload(h, api, u, 0)
    work_row_after_upload(h, api, u, 1)
    app_id = rows(h, ArtistApplication)[0].id

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            await svc.delete_application(s, a, storage=store)

    h.run(go())
    assert store.objects == {}
    assert rows(h, ArtistApplication) == [] and rows(h, ApplicationWork) == []


def test_delete_application_keeps_files_used_by_an_artwork(h, api, store):
    mk_admin(h)
    u = submitted_with_photos(h, api, 1)
    admin = rows(h, User, User.is_admin.is_(True))[0]
    app_id = rows(h, ArtistApplication)[0].id

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            await svc.approve_application(s, a, admin)
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            await svc.delete_application(s, a, storage=store)

    h.run(go())
    assert len(store.objects) == 2 and store.deleted == []
    assert len(rows(h, ArtworkImage)) == 1


# ---------- submit + approval ----------

def test_submit_requires_titles_on_uploaded_works(h, api):
    u = drafter(h, api)
    upload(api, u)
    r = api.post(f"{BASE}/submit", headers=auth(u))
    assert r.status_code == 422
    assert r.json() == {"detail": {"works": ["Give each work a title."]}}
    put_work(api, u, 0, title="Dusk")
    assert api.post(f"{BASE}/submit", headers=auth(u)).status_code == 200


def test_approval_carries_uploaded_images_to_draft_artworks(h, api, store):
    mk_admin(h)
    u = submitted_with_photos(h, api, 2)
    w = {x.slot_index: x for x in rows(h, ApplicationWork)}
    admin = rows(h, User, User.is_admin.is_(True))[0]
    app_id = rows(h, ArtistApplication)[0].id

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            await svc.approve_application(s, a, admin)

    h.run(go())
    imgs = {i.url: i for i in rows(h, ArtworkImage)}
    assert set(imgs) == {w[0].image_url, w[1].image_url}
    for work in w.values():
        img = imgs[work.image_url]
        assert img.is_primary and img.preview_url == work.preview_url
        assert img.storage_provider == "r2"
        assert img.storage_key == work.storage_key and img.preview_storage_key == work.preview_storage_key
        assert img.storage_key in store.objects and img.preview_storage_key in store.objects
    arts = rows(h, Artwork)
    assert {a.primary_image_url for a in arts} == set(imgs)
    assert store.deleted == []
    # deleting an artwork image later uses the existing pipeline and its stored keys
    assert all(i.preview_storage_key for i in imgs.values())


# ---------- admin detail ----------

def test_admin_detail_renders_uploaded_images(h, api, store):
    admin = mk_admin(h)
    u = submitted_with_photos(h, api, 1)
    w = work_row(h)
    app_id = rows(h, ArtistApplication)[0].id
    app.dependency_overrides[get_session_admin_user] = lambda: admin
    page = api.get(f"/admin/applications/{app_id}").text
    assert f'href="{w.image_url}"' in page and f'src="{w.preview_url}"' in page


def test_admin_detail_rejected_work_shows_note_not_broken_image(h, api, store):
    admin = mk_admin(h)
    submitted_with_photos(h, api, 1)
    app_id = rows(h, ArtistApplication)[0].id

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_id)
            await svc.reject_application(s, a, admin, "No", storage=store)

    h.run(go())
    app.dependency_overrides[get_session_admin_user] = lambda: admin
    page = api.get(f"/admin/applications/{app_id}").text
    assert "<img" not in page.split("Submitted works", 1)[1].split("</div>", 1)[0]
    assert "Photo removed" in page


def test_upload_without_a_name_on_the_application_is_422(h, api, store):
    from sqlalchemy import update
    from app.models.artist_application import ArtistApplication

    u = drafter(h, api)

    async def blank():
        async with h.session() as s:
            await s.execute(update(ArtistApplication).values(full_name=""))
            await s.commit()

    h.run(blank())
    r = upload(api, u)
    assert r.status_code == 422
    assert store.objects == {}
