"""Admin-chosen watermark strength per image (issue: watermark strength). Fake storage only."""
import io
import re
from decimal import Decimal

import numpy as np
import pytest
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.models.admin_audit_log import AdminAuditLog
from app.models.application_work import ApplicationWork
from app.models.artist_application import ArtistApplication, ApplicationStatus
from app.models.artwork import Artwork, ArtworkStatus
from app.models.artwork_image import ArtworkImage
from app.models.exhibition import Exhibition, ViewerKind
from app.models.image_fingerprint import MARK_ALGORITHM, PHASH_ALGORITHM, ImageFingerprint
from app.services import forensic_mark, image_processing
from app.services import artwork_images as svc
from app.services import storage as storage_mod
from app.services import watermark_strength as wm
from app.services.storage import StorageError
from tests.fakes import InMemoryStorage
from tests.mark_helpers import textured, to_bytes
from tests.test_artwork_images_service import images, setup_artwork
from tests.test_originals import add, client, login, mk_user, rows  # noqa: F401  (client fixture)

D = Decimal


@pytest.fixture
def store():
    return InMemoryStorage(provider="cloudinary")


@pytest.fixture(autouse=True)
def vault(monkeypatch, store):
    """ORIGINALS_STORAGE=r2, on a second store."""
    vault = InMemoryStorage(provider="r2", base="https://never-public.test")
    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", "r2")
    monkeypatch.setattr(
        storage_mod, "private_storage_for_provider",
        lambda provider: {"r2": vault, "cloudinary": store}[provider],
    )
    return vault


def artwork_bytes():
    return to_bytes(textured(900, 600), "JPEG", quality=95)


def setup(harness, store, data=None, status=ArtworkStatus.draft):
    aid = setup_artwork(harness, status)
    img = add(harness, store, aid, data or artwork_bytes())
    return aid, img


def mk_admin(harness):
    return mk_user(harness, is_admin=True)


def apply(harness, store, admin, aid, image_id, value):
    async def go():
        async with harness.session() as s:
            return await wm.apply_strength(s, store, admin, aid, image_id, wm.parse_strength(value))

    return harness.run(go())


def only(harness, aid):
    return images(harness, aid)[0]


def pixels(data):
    return np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), np.float32)


# ---------- values ----------

@pytest.mark.parametrize("value", ["0.02", "0.05", "0.12", "0.18", "0.24", "0.30", "0.07"])
def test_accepted_values(value):
    assert wm.parse_strength(value) == D(value)


@pytest.mark.parametrize("value", ["", "0", "0.01", "0.31", "1", "-0.1", "0.125", "abc", "nan", "inf", "1e-1000"])
def test_rejected_values(value):
    with pytest.raises(wm.WatermarkError):
        wm.parse_strength(value)


def test_presets_and_default():
    assert wm.PRESETS == (D("0.05"), D("0.12"), D("0.18"), D("0.24"))
    assert image_processing.FULL_MARK_OPACITY == 0.05


# ---------- upload ----------

def test_upload_records_the_default_strength(harness, store):
    _, img = setup(harness, store)
    assert img.watermark_strength == D("0.05")
    assert wm.current_strength(img) == D("0.05")


# ---------- preview ----------

def test_preview_shows_the_strength_and_writes_nothing(harness, store, vault):
    aid, img = setup(harness, store)
    before = dict(store.objects), dict(vault.private_objects)

    async def go(value):
        async with harness.session() as s:
            return await wm.preview(s, store, aid, img.id, D(value))

    low, high = pixels(harness.run(go("0.05"))), pixels(harness.run(go("0.24")))
    assert np.abs(high - low).max() > 15
    assert (dict(store.objects), dict(vault.private_objects)) == before
    assert only(harness, aid).url == img.url


# ---------- apply ----------

def test_apply_rerenders_from_the_original_under_new_keys(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    old_full = store.objects[img.storage_key][0]
    old_keys = {img.storage_key, img.preview_storage_key}

    result = apply(harness, store, admin, aid, img.id, "0.24")

    new = only(harness, aid)
    assert result.changed and new.watermark_strength == D("0.24")
    assert {new.storage_key, new.preview_storage_key}.isdisjoint(old_keys)
    assert new.url == store.public_url(new.storage_key)
    assert set(store.objects) == {new.storage_key, new.preview_storage_key}  # old ones removed
    assert new.original_storage_key == img.original_storage_key
    full = store.objects[new.storage_key][0]
    assert np.abs(pixels(full) - pixels(old_full)).max() > 15
    with Image.open(io.BytesIO(full)) as out:
        assert out.size == (900, 600)
        assert "Canvico" in out.info["xmp"].decode()

    async def primary():
        async with harness.session() as s:
            return (await s.get(Artwork, aid)).primary_image_url

    assert harness.run(primary()) == new.url


def test_render_starts_from_the_original_not_the_marked_copy(harness, store):
    """Going 0.24 then back to 0.05 leaves no trace of the stronger mark."""
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    first = pixels(store.objects[img.storage_key][0])
    apply(harness, store, admin, aid, img.id, "0.24")
    apply(harness, store, admin, aid, img.id, "0.05")
    again = pixels(store.objects[only(harness, aid).storage_key][0])
    assert np.abs(again - first).mean() < 2.5  # only the random invisible mark differs


def test_old_copies_stay_traceable(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    old_full = store.objects[img.storage_key][0]
    apply(harness, store, admin, aid, img.id, "0.24")
    new = only(harness, aid)

    marks = {r.hash: r for r in rows(harness, ImageFingerprint) if r.algorithm == MARK_ALGORITHM}
    assert len(marks) == 2
    assert all(r.artwork_image_id == img.id for r in marks.values())
    old_read = forensic_mark.detect(image_processing.load_image(old_full)[0])
    new_read = forensic_mark.detect(image_processing.load_image(store.objects[new.storage_key][0])[0])
    assert old_read.mark_id != new_read.mark_id
    assert {old_read.mark_id, new_read.mark_id} == set(marks)


def test_apply_is_audit_logged(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    apply(harness, store, admin, aid, img.id, "0.18")
    entry = rows(harness, AdminAuditLog)[0]
    assert entry.action == f"watermark_strength:{img.id}:0.05->0.18"
    assert entry.actor_id == admin.id and entry.artwork_id == aid


def test_same_strength_changes_nothing(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    before = dict(store.objects)
    assert not apply(harness, store, admin, aid, img.id, "0.05").changed
    assert dict(store.objects) == before and rows(harness, AdminAuditLog) == []


@pytest.mark.parametrize("status", [ArtworkStatus.published, ArtworkStatus.sold])
def test_published_and_sold_works_can_be_changed(harness, store, status):
    admin = mk_admin(harness)
    aid, img = setup(harness, store, status=status)
    assert apply(harness, store, admin, aid, img.id, "0.12").changed


@pytest.mark.parametrize("fail_at", [0, 1])
def test_failed_upload_keeps_the_current_images(harness, store, fail_at):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    before = dict(store.objects)
    store.fail_put_after = len(store.objects) + fail_at
    with pytest.raises(StorageError):
        apply(harness, store, admin, aid, img.id, "0.24")
    now = only(harness, aid)
    assert (now.url, now.storage_key, now.watermark_strength) == (img.url, img.storage_key, D("0.05"))
    assert dict(store.objects) == before
    assert len([r for r in rows(harness, ImageFingerprint) if r.algorithm == MARK_ALGORITHM]) == 1


def test_unreadable_original_changes_nothing(harness, store, vault):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    before = dict(store.objects)
    vault.private_objects.clear()
    with pytest.raises(StorageError):
        apply(harness, store, admin, aid, img.id, "0.24")
    assert dict(store.objects) == before and only(harness, aid).url == img.url


def test_old_copy_still_referenced_is_kept(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)

    async def cover():
        async with harness.session() as s:
            s.add(Exhibition(slug="x", title="X", viewer_kind=ViewerKind.vendor_embed.value,
                             vr_tour_url="https://v.example.test", cover_image_url=img.url))
            await s.commit()

    harness.run(cover())
    result = apply(harness, store, admin, aid, img.id, "0.24")
    assert img.storage_key in store.objects and img.preview_storage_key not in store.objects
    assert result.kept == [img.storage_key]


def test_failed_cleanup_does_not_fail_the_change(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)

    def boom(key):
        raise StorageError("Could not delete the image from storage.")

    store.delete = boom
    result = apply(harness, store, admin, aid, img.id, "0.24")
    assert result.changed and len(result.not_removed) == 2
    assert only(harness, aid).watermark_strength == D("0.24")


def test_shared_application_photo_moves_to_the_new_copies(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)

    async def share():
        async with harness.session() as s:
            application = ArtistApplication(user_id=admin.id, full_name="W", status=ApplicationStatus.approved)
            s.add(application)
            await s.flush()
            s.add(ApplicationWork(
                application_id=application.id, slot_index=0, title="W", image_url=img.url,
                preview_url=img.preview_url, storage_provider=img.storage_provider,
                storage_key=img.storage_key, preview_storage_key=img.preview_storage_key,
            ))
            await s.commit()

    harness.run(share())
    apply(harness, store, admin, aid, img.id, "0.24")
    work, new = rows(harness, ApplicationWork)[0], only(harness, aid)
    assert (work.storage_key, work.image_url, work.preview_url) == (new.storage_key, new.url, new.preview_url)
    assert set(store.objects) == {new.storage_key, new.preview_storage_key}


def test_unchanged_picture_does_not_duplicate_the_perceptual_hash(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    for value in ("0.12", "0.05", "0.12"):
        apply(harness, store, admin, aid, img.id, value)
    hashes = [r.hash for r in rows(harness, ImageFingerprint) if r.algorithm == PHASH_ALGORITHM]
    assert len(hashes) == len(set(hashes))


def test_image_without_original_cannot_be_changed(harness, store):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)

    async def drop():
        async with harness.session() as s:
            row = await s.get(ArtworkImage, img.id)
            row.original_storage_key = row.original_storage_provider = None
            row.watermark_strength = None
            await s.commit()

    harness.run(drop())
    assert wm.current_strength(only(harness, aid)) is None
    with pytest.raises(wm.WatermarkError, match="Re-upload this image to change its watermark"):
        apply(harness, store, admin, aid, img.id, "0.24")


def test_compressed_original_on_cloudinary_is_a_valid_source(harness, store, vault, monkeypatch):
    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", None)
    store.private_max_bytes = 100_000
    admin = mk_admin(harness)
    aid, img = setup(harness, store)
    assert img.original_storage_provider == "cloudinary" and img.original_compressed_from_bytes
    assert apply(harness, store, admin, aid, img.id, "0.24").changed
    assert vault.private_objects == {}


def test_apply_to_all_reports_partial_failure(harness, store, vault):
    admin = mk_admin(harness)
    aid, first = setup(harness, store)
    second = add(harness, store, aid, artwork_bytes())
    third = add(harness, store, aid, artwork_bytes())
    del vault.private_objects[second.original_storage_key]

    async def go():
        async with harness.session() as s:
            return await wm.apply_to_all(s, store, admin, aid, D("0.18"))

    report = harness.run(go())
    assert (report.changed, len(report.problems)) == (2, 1)
    assert report.problems[0].startswith("image 2:")
    assert [i.watermark_strength for i in images(harness, aid)] == [D("0.18"), D("0.05"), D("0.18")]


# ---------- admin panel ----------

def page(client, aid):
    return client.get(f"/admin/artworks/{aid}/edit").text


def token(client, aid):
    return re.search(r'name="csrf_token" value="([^"]+)"', page(client, aid)).group(1)


def url(aid, image_id, tail=""):
    return f"/admin/artworks/{aid}/images/{image_id}/watermark{tail}"


def test_card_shows_strength_and_controls(harness, store, client):
    mk_admin(harness)
    aid, img = setup(harness, store)
    login(client)
    html = page(client, aid)
    assert "Watermark strength: 0.05" in html
    assert url(aid, img.id) in html
    for value in ("0.05", "0.12", "0.18", "0.24"):
        assert f'value="{value}"' in html


def test_card_without_original_is_disabled(harness, store, client):
    mk_admin(harness)
    aid = setup_artwork(harness)

    async def seed():
        async with harness.session() as s:
            s.add(ArtworkImage(artwork_id=aid, url="https://e.test/a.jpg", is_primary=True))
            await s.commit()

    harness.run(seed())
    login(client)
    assert "Re-upload this image to change its watermark" in page(client, aid)


def test_preview_page_and_image(harness, store, client):
    mk_admin(harness)
    aid, img = setup(harness, store)
    login(client)
    html = client.get(url(aid, img.id), params={"preset": "0.05", "custom": "0.2"}).text
    assert "watermark/preview?strength=0.20" in html and 'value="0.20"' in html
    r = client.get(url(aid, img.id, "/preview"), params={"strength": "0.24"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert r.headers["cache-control"] == "private, no-store"
    assert client.get(url(aid, img.id, "/preview"), params={"strength": "0.9"}).status_code == 422


def test_routes_need_an_admin(harness, store, client):
    mk_user(harness, is_admin=False)
    aid, img = setup(harness, store)
    for r in (
        client.get(url(aid, img.id), params={"preset": "0.24"}, follow_redirects=False),
        client.get(url(aid, img.id, "/preview"), params={"strength": "0.24"}, follow_redirects=False),
        client.post(url(aid, img.id), data={"strength": "0.24"}, follow_redirects=False),
    ):
        assert r.status_code in (303, 403)
        assert r.headers.get("content-type") != "image/webp"
    assert only(harness, aid).watermark_strength == D("0.05")


def test_apply_needs_csrf_then_applies(harness, store, client):
    mk_admin(harness)
    aid, img = setup(harness, store)
    login(client)
    assert client.post(url(aid, img.id), data={"strength": "0.24"}).status_code == 403
    assert only(harness, aid).watermark_strength == D("0.05")
    r = client.post(url(aid, img.id), data={"strength": "0.24", "csrf_token": token(client, aid)},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/admin/artworks/{aid}/edit?notice=")
    assert only(harness, aid).watermark_strength == D("0.24")
    r = client.post(url(aid, img.id), data={"strength": "0.5", "csrf_token": token(client, aid)},
                    follow_redirects=False)
    assert "error=" in r.headers["location"]


def test_review_view_shows_strength_and_returns_there(harness, store, client):
    mk_admin(harness)
    aid, img = setup(harness, store)

    async def submit():
        async with harness.session() as s:
            (await s.get(Artwork, aid)).status = ArtworkStatus.pending_review
            await s.commit()

    harness.run(submit())
    login(client)
    html = client.get(f"/admin/reviews/{aid}").text
    assert "Watermark strength: 0.05" in html and url(aid, img.id) in html
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    r = client.post(url(aid, img.id), data={"strength": "0.12", "next": "review", "csrf_token": csrf},
                    follow_redirects=False)
    assert r.headers["location"].startswith(f"/admin/reviews/{aid}?notice=")


def test_next_cannot_redirect_elsewhere(harness, store, client):
    mk_admin(harness)
    aid, img = setup(harness, store)
    login(client)
    r = client.post(url(aid, img.id), follow_redirects=False,
                    data={"strength": "0.12", "next": "https://evil.test", "csrf_token": token(client, aid)})
    assert r.headers["location"].startswith(f"/admin/artworks/{aid}/edit")


# ---------- reprocess script ----------

def test_reprocess_respects_the_stored_strength(harness, tmp_path):
    from tests.test_image_reprocess import World, do_backup, legacy, run

    world = World(tmp_path)
    aid = setup_artwork(harness)
    chosen = legacy(harness, world, aid)
    default = legacy(harness, world, aid, primary=False)

    async def choose():
        async with harness.session() as s:
            (await s.get(ArtworkImage, chosen)).watermark_strength = D("0.24")
            await s.commit()

    harness.run(choose())
    do_backup(harness, world)
    run(harness, world, confirm=True)

    by_id = {i.id: i for i in images(harness, aid)}
    assert by_id[chosen].watermark_strength == D("0.24")
    assert by_id[default].watermark_strength == D("0.05")
    strong, faint = (pixels(world.st.objects[by_id[i].storage_key][0]) for i in (chosen, default))
    assert np.abs(strong - faint).max() > 15


def test_read_failure_midstream_is_a_storage_error(harness, store, vault):
    admin = mk_admin(harness)
    aid, img = setup(harness, store)

    def broken(key):
        def chunks():
            raise ConnectionResetError("boom")
            yield b""

        return chunks()

    vault.open_private = broken
    with pytest.raises(StorageError):
        apply(harness, store, admin, aid, img.id, "0.24")
    assert only(harness, aid).url == img.url
