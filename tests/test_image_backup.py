"""Step 1 of issue #108: the private backup of every stored artwork image. Fakes only: in-memory
stores, a local temp directory, SQLite. Nothing touches real storage."""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from app.models.artwork_image import ArtworkImage
from app.services.image_backup import (
    BackupRefused,
    LocalDirTarget,
    S3BackupTarget,
    backup_images,
    verify_backed_up,
)
from app.services.image_migration import Fetched
from app.services.storage import StorageError
from tests.fakes import InMemoryStorage
from tests.test_artwork_images_service import setup_artwork, upload

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup_images.py"


def load_script():
    spec = importlib.util.spec_from_file_location("backup_images_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["backup_images_script"] = mod
    spec.loader.exec_module(mod)
    return mod


class Source:
    def __init__(self):
        self.store = InMemoryStorage(provider="r2", base="https://r2.test")
        self.fetched = []
        self.broken: set[str] = set()

    def fetch(self, url):
        self.fetched.append(url)
        if url in self.broken:
            raise StorageError("404")
        key = url[len(self.store.base) + 1:]
        data, ct = self.store.objects[key]
        return Fetched(data, ct)


@pytest.fixture
def src():
    return Source()


def run(h, src, target, **kw):
    async def go():
        async with h.session() as s:
            return await backup_images(s, src.store, target, fetch=src.fetch, **kw)

    return h.run(go())


def seed(h, src, n=2):
    aid = setup_artwork(h)
    imgs = [upload(h, src.store, aid) for _ in range(n)]
    # an external (Wikimedia-style) row: not ours, never backed up

    async def go():
        async with h.session() as s:
            s.add(ArtworkImage(artwork_id=aid, url="https://upload.wikimedia.org/x.jpg", sort_order=9))
            await s.commit()

    h.run(go())
    return imgs


def test_backs_up_every_full_and_preview_object_byte_for_byte(harness, src, tmp_path):
    imgs = seed(harness, src)
    target = LocalDirTarget(tmp_path / "bk")
    r = run(harness, src, target)
    assert (r.images_scanned, r.objects_expected, r.objects_copied, r.errors) == (2, 6, 6, [])
    assert r.skipped_external == 1
    for im in imgs:
        for key in (im.storage_key, im.preview_storage_key):
            assert (tmp_path / "bk" / key).read_bytes() == src.store.objects[key][0]
        original = im.original_storage_key
        assert (tmp_path / "bk" / original).read_bytes() == src.store.private_objects[original][0]
    stored = {**src.store.objects, **src.store.private_objects}
    assert r.bytes_total == sum(len(d) for d, _ in stored.values())
    # the source is only ever read
    assert src.store.deleted == []


def test_manifest_lists_every_object_with_size_and_hash(harness, src, tmp_path):
    seed(harness, src)
    target = LocalDirTarget(tmp_path / "bk")
    run(harness, src, target)
    manifest = json.loads((tmp_path / "bk" / "_manifest.json").read_text())
    assert len(manifest["objects"]) == 6
    stored = {**src.store.objects, **src.store.private_objects}
    for o in manifest["objects"]:
        data = stored[o["key"]][0]
        assert o["bytes"] == len(data) and o["sha256"] == hashlib.sha256(data).hexdigest()


def test_dry_run_downloads_and_writes_nothing(harness, src, tmp_path):
    seed(harness, src)
    target = LocalDirTarget(tmp_path / "bk")
    r = run(harness, src, target, dry_run=True)
    assert (r.objects_expected, r.objects_copied) == (6, 0) and r.dry_run
    assert src.fetched == [] and not (tmp_path / "bk").exists()
    assert any("DRY RUN" in line for line in r.lines())


def test_rerun_is_resumable_and_does_not_rewrite(harness, src, tmp_path):
    seed(harness, src)
    target = LocalDirTarget(tmp_path / "bk")
    src_key = next(iter(src.store.objects))
    src.broken.add(src.store.public_url(src_key))  # one object fails the first time
    r1 = run(harness, src, target)
    assert r1.objects_copied == 5 and len(r1.errors) == 1
    src.broken.clear()
    r2 = run(harness, src, target)
    assert (r2.objects_copied, r2.already_present, r2.errors) == (1, 5, [])
    r3 = run(harness, src, target)
    assert (r3.objects_copied, r3.already_present) == (0, 6)


def test_size_mismatch_in_the_backup_is_replaced_and_verified(harness, src, tmp_path):
    imgs = seed(harness, src, 1)
    target = LocalDirTarget(tmp_path / "bk")
    run(harness, src, target)
    key = imgs[0].storage_key
    (tmp_path / "bk" / key).write_bytes(b"truncated")
    r = run(harness, src, target)
    assert r.objects_copied == 1 and r.errors == []
    assert (tmp_path / "bk" / key).read_bytes() == src.store.objects[key][0]


def test_foreign_objects_are_skipped_not_backed_up(harness, src, tmp_path):
    seed(harness, src, 1)
    other_env = InMemoryStorage(provider="r2", base="https://r2.test", key_prefix="production")
    src.store.key_prefix = "production"  # rows were written under "staging/": not this env's
    r = run(harness, src, LocalDirTarget(tmp_path / "bk"))
    assert r.objects_copied == 0 and r.skipped_not_owned == 1
    del other_env


def test_verify_backed_up_checks_sizes_against_the_given_bytes(tmp_path):
    t = LocalDirTarget(tmp_path / "bk")
    t.put("staging/artworks/a.webp", b"abc", "image/webp")
    assert verify_backed_up(t, "staging/artworks/a.webp", b"abc")
    assert not verify_backed_up(t, "staging/artworks/a.webp", b"abcd")
    assert not verify_backed_up(t, "staging/artworks/missing.webp", b"abc")


def test_local_target_rejects_path_escape(tmp_path):
    t = LocalDirTarget(tmp_path / "bk")
    with pytest.raises(BackupRefused):
        t.put("../evil.webp", b"x", "image/webp")


class FakeS3:
    def __init__(self):
        self.objects, self.calls = {}, []

    def put_object(self, **kw):
        self.calls.append(("put", kw))
        self.objects[kw["Key"]] = kw["Body"]

    def head_object(self, **kw):
        from botocore.exceptions import ClientError

        if kw["Key"] not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[kw["Key"]])}


def test_s3_target_writes_under_prefix_and_never_sets_a_public_acl():
    client = FakeS3()
    t = S3BackupTarget(bucket="private-bk", prefix="image-backup", client=client)
    t.put("production/artworks/a.webp", b"abc", "image/webp")
    assert client.objects == {"image-backup/production/artworks/a.webp": b"abc"}
    assert "ACL" not in client.calls[0][1]
    assert t.size("production/artworks/a.webp") == 3 and t.size("nope") is None
    assert not any(c[0] == "delete" for c in client.calls)  # the target has no delete at all
    assert not hasattr(t, "delete")


def test_script_refuses_a_backup_bucket_that_is_the_public_bucket():
    mod = load_script()
    env = {"BACKUP_S3_BUCKET": "pub", "BACKUP_S3_ACCESS_KEY_ID": "k", "BACKUP_S3_SECRET_ACCESS_KEY": "s"}
    with pytest.raises(BackupRefused):
        mod.check_private_bucket(env["BACKUP_S3_BUCKET"], public_buckets={"pub"})
    mod.check_private_bucket("private", public_buckets={"pub"})


def test_script_refuses_a_directory_inside_the_repository():
    mod = load_script()
    with pytest.raises(BackupRefused):
        mod.check_local_dir(Path(__file__).resolve().parent.parent / "backup")
    mod.check_local_dir(Path.home() / "canvico-backup")


def test_script_main_dry_run_uses_no_credentials_and_prints_counts(harness, src, tmp_path, capsys):
    mod = load_script()
    seed(harness, src)

    async def go():
        async with harness.session() as s:
            return await mod.run(
                s, source=src.store, target=LocalDirTarget(tmp_path / "bk"),
                dry_run=True, fetch=src.fetch,
            )

    assert harness.run(go()) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "objects to back up" in out and not (tmp_path / "bk").exists()


def test_same_size_but_different_content_is_not_verified(tmp_path):
    t = LocalDirTarget(tmp_path / "bk")
    t.put("staging/artworks/a.webp", b"abc", "image/webp")
    assert not verify_backed_up(t, "staging/artworks/a.webp", b"abd")


def test_empty_backup_is_not_complete_and_says_so(harness, src, tmp_path):
    r = run(harness, src, LocalDirTarget(tmp_path / "bk"))
    assert r.objects_expected == 0 and not r.complete
    lines = r.lines()
    assert any("NOTHING TO BACK UP" in line for line in lines)
    assert not any("VERIFIED" in line for line in lines)
