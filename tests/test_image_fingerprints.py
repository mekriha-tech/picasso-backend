"""Fingerprint registry (issue #111): rows are written with every new image, survive deletion of
the image, link up on application approval, and the mark id is unique."""
import io

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.application_work import ApplicationWork
from app.models.artist_application import ArtistApplication
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.image_fingerprint import MARK_ALGORITHM, PHASH_ALGORITHM, ImageFingerprint
from app.models.user import User
from app.services import artist_applications as app_svc
from app.services import fingerprints, forensic_mark, perceptual_hash
from tests.fakes import InMemoryStorage
from tests.mark_helpers import textured, to_bytes
from tests.test_application_work_photos import (  # noqa: F401  (fixtures and helpers)
    api, h, mk_admin, put_work, rows, start, store, submitted_with_photos, upload as upload_work,
)
from tests.test_artwork_images_service import delete, setup_artwork, svc


def add(h, st, aid, seed=1):
    async def go():
        async with h.session() as s:
            return await svc.add_image(s, st, aid, to_bytes(textured(900, 600, seed=seed)))

    return h.run(go())


def fingerprints_of(h):
    async def go():
        async with h.session() as s:
            return list((await s.execute(select(ImageFingerprint))).scalars().all())

    return h.run(go())


def test_new_upload_records_the_mark_and_the_hash(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    image = add(harness, st, aid)
    rows_ = {r.algorithm: r for r in fingerprints_of(harness)}
    assert set(rows_) == {MARK_ALGORITHM, PHASH_ALGORITHM}
    for r in rows_.values():
        assert r.artwork_image_id == image.id and r.artwork_id == aid and r.source == "upload"
        assert r.created_at is not None
    assert len(rows_[MARK_ALGORITHM].hash) == 12 and len(rows_[PHASH_ALGORITHM].hash) == 16


def test_the_recorded_mark_is_the_one_in_the_stored_files(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    image = add(harness, st, aid)
    mark = next(r for r in fingerprints_of(harness) if r.algorithm == MARK_ALGORITHM).hash
    phash = next(r for r in fingerprints_of(harness) if r.algorithm == PHASH_ALGORITHM).hash
    for key in (image.storage_key, image.preview_storage_key):
        stored = Image.open(io.BytesIO(st.objects[key][0])).convert("RGB")
        assert forensic_mark.detect(stored).mark_id == mark
    full = Image.open(io.BytesIO(st.objects[image.storage_key][0])).convert("RGB")
    assert perceptual_hash.distance(perceptual_hash.from_hex(phash), perceptual_hash.phash(full)) <= 4


def test_every_image_gets_its_own_mark_id(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    add(harness, st, aid, 1)
    add(harness, st, aid, 1)  # the same file twice
    marks = [r.hash for r in fingerprints_of(harness) if r.algorithm == MARK_ALGORITHM]
    assert len(marks) == 2 and len(set(marks)) == 2


def test_a_failed_upload_leaves_no_fingerprints(harness):
    st, aid = InMemoryStorage(fail_put_after=1), setup_artwork(harness)
    with pytest.raises(Exception):
        add(harness, st, aid)
    assert fingerprints_of(harness) == []


def test_deleting_the_image_keeps_the_evidence(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    add(harness, st, aid)
    second = add(harness, st, aid, 2)
    delete(harness, st, aid, second.id)
    kept = [r for r in fingerprints_of(harness) if r.artwork_image_id is None]
    assert len(kept) == 2 and all(r.artwork_id == aid and r.artist_profile_id for r in kept)


def test_the_mark_id_is_unique_but_hashes_may_repeat(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    image = add(harness, st, aid)
    mark = next(r for r in fingerprints_of(harness) if r.algorithm == MARK_ALGORITHM).hash
    phash = next(r for r in fingerprints_of(harness) if r.algorithm == PHASH_ALGORITHM).hash

    async def add_row(algorithm, value):
        async with harness.session() as s:
            s.add(ImageFingerprint(algorithm=algorithm, hash=value, source="backfill"))
            await s.commit()

    harness.run(add_row(PHASH_ALGORITHM, phash))  # two copies of one picture: fine
    with pytest.raises(IntegrityError):
        harness.run(add_row(MARK_ALGORITHM, mark))


@pytest.mark.parametrize("algorithm,value", [
    (MARK_ALGORITHM, "abc"), (PHASH_ALGORITHM, "0" * 12), ("other", "0" * 16),
])
def test_the_database_rejects_malformed_rows(harness, algorithm, value):
    async def go():
        async with harness.session() as s:
            s.add(ImageFingerprint(algorithm=algorithm, hash=value))
            await s.commit()

    with pytest.raises(IntegrityError):
        harness.run(go())


def test_find_mark_and_nearest_hashes(harness):
    st, aid = InMemoryStorage(), setup_artwork(harness)
    image = add(harness, st, aid)
    stored = {r.algorithm: r.hash for r in fingerprints_of(harness)}

    async def go():
        async with harness.session() as s:
            hit = await fingerprints.find_mark(s, stored[MARK_ALGORITHM])
            miss = await fingerprints.find_mark(s, "ffffffffffff")
            value = perceptual_hash.from_hex(stored[PHASH_ALGORITHM])
            near = await fingerprints.nearest_hashes(s, {"as is": value ^ 0b111})
            far = await fingerprints.nearest_hashes(s, {"as is": value ^ ((1 << 40) - 1)})
            return hit, miss, near, far

    hit, miss, near, far = harness.run(go())
    assert hit.artwork_image_id == image.id and miss is None
    assert [(m.row.artwork_image_id, m.distance) for m in near] == [(image.id, 3)] and far == []


# ---- application photos ----

def test_application_photo_is_registered_and_linked_when_approved(h, api, store):  # noqa: F811
    mk_admin(h)
    submitted_with_photos(h, api, 2)
    before = [r for r in fingerprints_of(h) if r.algorithm == MARK_ALGORITHM]
    assert len(before) == 2 and all(r.application_work_id and r.artwork_image_id is None for r in before)
    admin = rows(h, User, User.is_admin.is_(True))[0]
    app_id = rows(h, ArtistApplication)[0].id

    async def go():
        async with h.session() as s:
            a = await app_svc.get_application_by_id(s, app_id)
            return await app_svc.approve_application(s, a, admin)

    profile = h.run(go())
    images = {i.id: i for i in rows(h, ArtworkImage)}
    after = fingerprints_of(h)
    assert len(after) == 4
    for r in after:
        assert r.artwork_image_id in images and r.artist_profile_id == profile.id
        assert images[r.artwork_image_id].artwork_id == r.artwork_id
