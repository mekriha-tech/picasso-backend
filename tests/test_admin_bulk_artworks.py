"""Issue #39: bulk-add draft artworks from photos, the review grid and the CSV details import."""
import asyncio
import base64
import html
import re
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.db.session import get_db
from app.main import app
from app.models.artwork import Artwork, ArtworkStatus
from app.models.artwork_image import ArtworkImage
from app.services import bulk_artworks, image_processing
from app.services.storage import StorageError, UnconfiguredStorage, get_image_storage
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage

PUBLISH_FIELDS = "Artwork needs a title, year, and medium before it can be published."
PUBLISH_IMAGE = "Artwork needs at least one image before it can be published."


class Panel:
    def __init__(self, client, harness, storage):
        self.c, self.h, self.storage = client, harness, storage
        self.artist_id = harness.make_artist("Elena Frost")
        self.base = f"/admin/artists/{self.artist_id}/bulk-artworks"

    def token(self):
        return re.search(r'name="csrf_token" value="([^"]+)"', self.c.get(self.base).text).group(1)

    def post(self, path, data=None, files=None, token=True):
        data = dict(data or {})
        if token is True:
            data["csrf_token"] = self.token()
        if files is None:
            files = []
        # always multipart, like the real forms
        parts = [(k, (None, v)) for k, vs in data.items() for v in (vs if isinstance(vs, list) else [vs])]
        return self.c.post(path, files=parts + files, follow_redirects=False)

    def upload(self, *named, **data):
        files = [("files", (name, body, "image/jpeg")) for name, body in named]
        return self.post(self.base, data, files)

    def artworks(self, artist_id=None):
        async def go():
            async with self.h.session() as s:
                q = select(Artwork).where(Artwork.artist_id == (artist_id or self.artist_id))
                return {a.title: a for a in (await s.execute(q)).scalars()}

        return self.h.run(go())

    def images(self):
        async def go():
            async with self.h.session() as s:
                return list((await s.execute(select(ArtworkImage))).scalars())

        return self.h.run(go())

    def draft(self, name):
        r = self.upload((name, make_image_bytes()))
        assert r.status_code == 200, r.text
        return self.artworks()[bulk_artworks.title_from_filename(name)]

    # review grid
    def row(self, art, **over):
        values = {
            "title": art.title, "year": "", "medium": "", "dimensions": "", "width_cm": "",
            "height_cm": "", "category": "", "listing_type": "display", "price": "",
            "description": "",
        }
        values.update(over)
        publish = values.pop("publish", False)
        data = {f"{art.id}-{k}": v for k, v in values.items()}
        if publish:
            data[f"{art.id}-publish"] = "on"
        return data

    def save(self, *rows):
        data = {"artwork_id": []}
        for row in rows:
            data["artwork_id"].append(next(iter(row)).rsplit("-", 1)[0])
            data.update(row)
        return self.post(f"{self.base}/review", data)

    # CSV
    def preview(self, body: bytes):
        return self.post(f"{self.base}/csv/preview", files=[("file", ("sheet.csv", body, "text/csv"))])

    def confirm_fields(self, page):
        return {
            name: re.search(rf'name="{name}" value="([^"]*)"', page).group(1)
            for name in ("csv_data", "digest")
        }

    def apply(self, preview_response):
        return self.post(f"{self.base}/csv/apply", self.confirm_fields(preview_response.text))


@pytest.fixture
def panel(harness):
    storage = InMemoryStorage()

    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = lambda: object()
    app.dependency_overrides[get_image_storage] = lambda: storage
    yield Panel(TestClient(app), harness, storage)
    app.dependency_overrides.clear()


def text(response):
    return html.unescape(response.text)


# --- access control ---------------------------------------------------------------------------

def test_every_route_requires_an_admin_session():
    app.dependency_overrides.clear()
    c = TestClient(app)
    base = f"/admin/artists/{uuid.uuid4()}/bulk-artworks"
    for method, path in (
        ("get", base), ("post", base), ("get", base + "/review"), ("post", base + "/review"),
        ("get", base + "/csv"), ("post", base + "/csv/preview"), ("post", base + "/csv/apply"),
    ):
        r = getattr(c, method)(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login", (method, path)


@pytest.mark.parametrize("suffix", ["", "/review", "/csv/preview", "/csv/apply"])
def test_every_post_needs_the_csrf_token(panel, suffix):
    panel.token()
    files = [("files", ("a.jpg", make_image_bytes(), "image/jpeg"))]
    for data in ({}, {"csrf_token": "forged"}):
        assert panel.post(panel.base + suffix, data, files, token=False).status_code == 403
    assert panel.artworks() == {} and panel.storage.objects == {}


def test_unknown_artist_redirects_to_the_artist_list(panel):
    r = panel.c.get(f"/admin/artists/{uuid.uuid4()}/bulk-artworks", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/artists?error=")


def test_page_states_the_cap_and_is_linked_from_artworks_list(panel):
    page = panel.c.get(panel.base).text
    assert "12 photos" in page and "next batch" in page and 'type="file"' in page and "drop" in page
    panel.draft("a.jpg")
    assert f'href="{panel.base}"' in panel.c.get("/admin/artworks").text


# --- upload -----------------------------------------------------------------------------------

def test_mixed_batch_creates_only_valid_files(panel, monkeypatch):
    monkeypatch.setattr(image_processing, "MAX_UPLOAD_BYTES", 20_000)
    good = make_image_bytes()
    r = panel.upload(
        ("Blue_Horizon-2.JPG", good),
        ("notes.jpg", b"just text"),
        ("huge.jpg", good + b"0" * 20_000),
        ("broken.jpg", good[: len(good) // 2]),
        ("second.png", make_image_bytes(fmt="PNG")),
    )
    assert r.status_code == 200
    arts = panel.artworks()
    assert set(arts) == {"Blue Horizon 2", "second"}
    for art in arts.values():
        assert art.status == ArtworkStatus.draft and art.listing_type.value == "display"
        assert art.price is None and art.primary_image_url
    assert arts["Blue Horizon 2"].original_filename == "Blue_Horizon-2.JPG"
    images = panel.images()
    assert len(images) == 2 and all(i.is_primary for i in images)
    assert {i.artwork_id for i in images} == {a.id for a in arts.values()}
    assert len(panel.storage.objects) == 4
    assert not any("Horizon" in key for key in panel.storage.objects)
    page = text(r)
    assert image_processing.INVALID_IMAGE_MESSAGE in page and image_processing.TOO_LARGE_MESSAGE in page
    assert "Created 2 drafts" in page
    for name in ("notes.jpg", "huge.jpg", "broken.jpg"):
        assert name in page


def test_storage_failure_leaves_nothing_half_created(panel):
    class Flaky(InMemoryStorage):
        calls = 0

        def put(self, key, data, content_type):
            self.calls += 1
            if self.calls == 4:  # the preview of the second file
                raise StorageError("Could not store the image.")
            return super().put(key, data, content_type)

    storage = Flaky()
    app.dependency_overrides[get_image_storage] = lambda: storage
    r = panel.upload(*[(f"{n}.jpg", make_image_bytes()) for n in ("one", "two", "three")])
    assert set(panel.artworks()) == {"one", "three"}
    assert len(panel.images()) == 2 and len(storage.objects) == 4 and len(storage.deleted) == 1
    assert "Could not store the image." in text(r)


def test_database_commit_failure_cleans_up_objects_and_draft(panel, monkeypatch):
    real = AsyncSession.commit
    calls = []

    async def failing_once(self):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db down")
        await real(self)

    monkeypatch.setattr(AsyncSession, "commit", failing_once)
    r = panel.upload(("one.jpg", make_image_bytes()), ("two.jpg", make_image_bytes()))
    monkeypatch.setattr(AsyncSession, "commit", real)
    assert r.status_code == 200
    assert set(panel.artworks()) == {"two"}
    assert len(panel.images()) == 1 and len(panel.storage.objects) == 2
    assert len(panel.storage.deleted) == 2
    assert "db down" not in r.text


def test_cap_of_twelve(panel):
    img = make_image_bytes(size=(20, 20))
    r = panel.upload(*[(f"p{i}.jpg", img) for i in range(13)])
    assert r.status_code == 422 and "at most 12" in text(r)
    assert panel.artworks() == {} and panel.storage.objects == {}
    assert panel.upload(*[(f"p{i}.jpg", img) for i in range(12)]).status_code == 200
    assert len(panel.artworks()) == 12


def test_oversized_request_is_refused_before_parsing(panel, monkeypatch):
    monkeypatch.setattr(bulk_artworks, "MAX_REQUEST_BYTES", 500)
    r = panel.upload(("a.jpg", make_image_bytes()))
    assert r.status_code == 413 and panel.artworks() == {}


def test_no_files_and_unconfigured_storage(panel):
    assert panel.post(panel.base).status_code == 422
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    r = panel.upload(("a.jpg", make_image_bytes()))
    assert r.status_code == 503 and "not configured" in r.text and panel.artworks() == {}


def test_image_processing_runs_off_the_event_loop(panel, monkeypatch):
    real, on_loop = image_processing.process_image, []

    def spy(data, *args):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(data, *args)

    monkeypatch.setattr(image_processing, "process_image", spy)
    panel.upload(("a.jpg", make_image_bytes()))
    assert on_loop == [False]


def test_filenames_are_escaped(panel):
    r = panel.upload(("<img src=x>.jpg", b"nope"), ("<b>ok</b>.jpg", make_image_bytes()))
    assert "<img src=x>" not in r.text and "<b>ok" not in r.text and "&lt;img src=x&gt;" in r.text
    review = panel.c.get(panel.base + "/review").text
    assert "<b>ok" not in review


@pytest.mark.parametrize(
    "name,title",
    [
        ("IMG_1234.jpeg", "IMG 1234"),
        ("C:\\photos\\Red--Sky__at dawn.png", "Red Sky at dawn"),
        ("../../etc/passwd", "passwd"),
        (".jpg", "Untitled"),
        ("x" * 300 + ".jpg", "x" * 200),
    ],
)
def test_title_from_filename(name, title):
    assert bulk_artworks.title_from_filename(name) == title


def test_duplicate_title_warns_instead_of_duplicating(panel):
    img = make_image_bytes()
    panel.upload(("Dawn.jpg", img))
    r = panel.upload(("dawn.png", img), ("New.jpg", img), ("new.jpg", img))
    assert set(panel.artworks()) == {"Dawn", "New"}
    assert text(r).count("already exists") == 2 and len(panel.storage.objects) == 4
    panel.upload(("Dawn.jpg", img), allow_duplicates="on")
    assert len(panel.images()) == 3


def test_reupload_warns_even_after_the_draft_was_retitled(panel):
    art = panel.draft("IMG_1.jpg")
    panel.save(panel.row(art, title="Harbour"))
    assert "already exists" in text(panel.upload(("IMG_1.jpg", make_image_bytes())))
    assert set(panel.artworks()) == {"Harbour"}


# --- review grid ------------------------------------------------------------------------------

def test_review_saves_valid_rows_and_reports_invalid_ones(panel):
    a, b = panel.draft("a.jpg"), panel.draft("b.jpg")
    page = panel.c.get(panel.base + "/review").text
    assert f'name="{a.id}-title"' in page and f'name="{b.id}-publish"' in page
    r = panel.save(
        panel.row(a, title="Alpha", year="2020", medium="Oil", listing_type="sale", price="1234.50",
                  width_cm="10.5", description="line one\r\nline two"),
        panel.row(b, title="Beta", listing_type="sale", price="12,500"),
    )
    assert r.status_code == 422
    assert "Price must be a number." in text(r) and 'value="12,500"' in r.text
    arts = panel.artworks()
    assert set(arts) == {"Alpha", "b"}
    alpha = arts["Alpha"]
    assert isinstance(alpha.price, Decimal) and alpha.price == Decimal("1234.50")
    assert alpha.width_cm == Decimal("10.50") and alpha.description == "line one\nline two"
    assert alpha.status == ArtworkStatus.draft


def test_publish_checkbox_enforces_rules_with_fixed_copy(panel):
    a, b, c, d = (panel.draft(f"{n}.jpg") for n in "abcd")

    async def drop_image():
        async with panel.h.session() as s:
            img = (await s.execute(
                select(ArtworkImage).where(ArtworkImage.artwork_id == c.id))).scalars().one()
            await s.delete(img)
            await s.commit()

    panel.h.run(drop_image())
    r = panel.save(
        panel.row(a, year="2020", medium="Oil", publish=True),
        panel.row(b, medium="Oil", publish=True),  # no year
        panel.row(c, year="2020", medium="Oil", publish=True),  # no image
        panel.row(d, title="", year="2020", medium="Oil", publish=True),
    )
    page = text(r)
    assert r.status_code == 422
    assert PUBLISH_FIELDS in page and PUBLISH_IMAGE in page and "Give the artwork a title." in page
    arts = panel.artworks()
    assert arts["a"].status == ArtworkStatus.published and arts["a"].published_at is not None
    assert {arts[n].status for n in "bcd"} == {ArtworkStatus.draft}
    assert arts["b"].medium == "Oil"  # the row itself was valid, so it was saved


@pytest.mark.parametrize("missing", ["year", "medium", "title"])
def test_publish_copy_for_each_missing_field(panel, missing):
    a = panel.draft("a.jpg")
    values = {"year": "2020", "medium": "Oil", "publish": True, missing: ""}
    assert PUBLISH_FIELDS in text(panel.save(panel.row(a, **values)))
    assert next(iter(panel.artworks().values())).status == ArtworkStatus.draft


def test_review_cannot_touch_other_artists_or_non_drafts(panel):
    other = panel.h.make_artist("Other")
    foreign = panel.h.make_artwork(other, title="Theirs")
    live = panel.h.make_artwork(panel.artist_id, status=ArtworkStatus.published, title="Live")

    class A:
        def __init__(self, i):
            self.id, self.title = i, "Hacked"

    r = panel.save(panel.row(A(foreign)), panel.row(A(live)))
    assert r.status_code == 422 and "no longer a draft" in text(r)
    assert set(panel.artworks(other)) == {"Theirs"} and set(panel.artworks()) == {"Live"}
    assert "Live" not in panel.c.get(panel.base + "/review").text


def test_review_handles_more_than_a_thousand_form_fields(panel):
    ids = [panel.h.make_artwork(panel.artist_id, title=f"t{i}") for i in range(100)]

    class A:
        def __init__(self, i, n):
            self.id, self.title = i, f"new {n}"

    r = panel.save(*[panel.row(A(i, n)) for n, i in enumerate(ids)])
    assert r.status_code == 200 and "new 99" in panel.artworks()


# --- CSV --------------------------------------------------------------------------------------

HEADER = "filename,title,year,medium,dimensions,width_cm,height_cm,category,listing_type,price,description"


def sheet(*lines, header=HEADER, bom=False, eol="\n"):
    body = eol.join([header, *lines]) + eol
    return (("\ufeff" if bom else "") + body).encode("utf-8")


def snapshot(panel):
    return {
        a.id: (a.title, a.year, a.medium, a.listing_type.value, a.price, a.description)
        for a in panel.artworks().values()
    }


def test_preview_writes_nothing_and_apply_writes(panel):
    panel.draft("a.jpg")
    before = snapshot(panel)
    r = panel.preview(sheet(
        'a.jpg,Alpha,2020,Oil,36 x 34 in,10,20,painting,sale,12500.10,"Story, with comma\r\nsecond"',
        bom=True, eol="\r\n",
    ))
    assert r.status_code == 200 and "Alpha" in r.text and snapshot(panel) == before
    r = panel.apply(r)
    assert r.status_code == 200 and "Updated 1 draft" in text(r)
    art = panel.artworks()["Alpha"]
    assert isinstance(art.price, Decimal) and art.price == Decimal("12500.10")
    assert art.year == 2020 and art.category == "painting" and art.status == ArtworkStatus.draft
    assert art.description == "Story, with comma\nsecond"


def test_csv_problems_are_reported_and_those_rows_not_written(panel):
    for n in ("a", "b", "c", "d", "e"):
        panel.draft(f"{n}.jpg")
    before = snapshot(panel)
    r = panel.preview(sheet(
        "a.jpg,Bad price,,,,,,,sale,12k5,",
        "b.jpg,Bad type,,,,,,,rent,,",
        "nope.jpg,Unknown,,,,,,,,,",
        "c.jpg,Dup one,,,,,,,,,",
        "C.JPG,Dup two,,,,,,,,,",
        'd.jpg,Unquoted,,,,,,,sale,12,500,extra',
        "e.jpg,Good,1999,,,,,,,,",
    ))
    page = text(r)
    for expected in (
        "Price must be a number.", "Choose a listing type.",
        "No draft of this artist was uploaded with this filename.",
        "more than once", "more values than there are columns",
    ):
        assert expected in page, expected
    assert snapshot(panel) == before
    r = panel.apply(r)
    assert "Updated 1 draft" in text(r)
    assert set(panel.artworks()) == {"a", "b", "c", "d", "Good"}


def test_blank_cells_keep_values_and_display_clears_price(panel):
    a = panel.draft("a.jpg")
    panel.save(panel.row(a, year="2001", medium="Ink", listing_type="sale", price="10"))
    assert "nothing to apply" in text(panel.preview(sheet("a.jpg,,,,,,,,,,")))
    art = panel.artworks()["a"]
    assert (art.year, art.medium, art.price) == (2001, "Ink", Decimal("10.00"))
    panel.apply(panel.preview(sheet("a.jpg,display", header="filename,listing_type")))
    art = panel.artworks()["a"]
    assert art.price is None and art.listing_type.value == "display" and art.medium == "Ink"


@pytest.mark.parametrize(
    "body,message",
    [
        (sheet("a.jpg,x", header="filename,titel"), "Unknown column"),
        (sheet("x", header="title"), "filename"),
        (sheet("a.jpg,x,y", header="filename,title,title"), "more than once"),
        (b"filename,title\na.jpg,caf\xe9\n", "UTF-8"),
        (b"filename,title\na.jpg,a\x00b\n", "UTF-8"),
        (b"", "empty"),
        (sheet(), "no rows"),
        (b"filename\n" + b"a\n" * 300_000, "too large"),
        (b"filename\n" + b"a\n" * 501, "500"),
    ],
    ids=[
        "unknown-column", "no-filename-column", "repeated-column", "latin1", "nul", "empty",
        "header-only", "too-big", "too-many-rows",
    ],
)
def test_unusable_files_are_refused(panel, body, message):
    r = panel.preview(body)
    assert r.status_code == 422 and message in text(r)


def test_cells_are_escaped(panel):
    panel.draft("a.jpg")
    r = panel.preview(sheet("<script>x</script>.jpg,<i>t</i>,,,,,,,,,", "a.jpg,<i>t</i>,,,,,,,,,"))
    assert "<script>x" not in r.text and "<i>t</i>" not in r.text


def test_apply_refuses_when_drafts_changed_since_preview(panel):
    a = panel.draft("a.jpg")
    preview = panel.preview(sheet("a.jpg,From sheet,,,,,,,,,"))
    panel.save(panel.row(a, title="Edited meanwhile"))
    r = panel.apply(preview)
    assert r.status_code == 409 and "changed since the preview" in text(r)
    assert set(panel.artworks()) == {"Edited meanwhile"}
    assert "Updated 1 draft" in text(panel.apply(r))  # the fresh preview can be confirmed


def test_apply_revalidates_tampered_data(panel):
    panel.draft("a.jpg")
    fields = panel.confirm_fields(panel.preview(sheet("a.jpg,Fine,,,,,,,,,")).text)
    fields["csv_data"] = base64.b64encode(sheet("a.jpg,Fine,,,,,,,sale,-5,")).decode()
    assert panel.post(panel.base + "/csv/apply", fields).status_code == 409
    fields["csv_data"] = "!!! not base64"
    assert panel.post(panel.base + "/csv/apply", fields).status_code == 422
    assert set(panel.artworks()) == {"a"}


def test_two_drafts_with_the_same_filename_are_ambiguous(panel):
    panel.draft("a.jpg")
    panel.upload(("a.jpg", make_image_bytes()), allow_duplicates="on")
    r = panel.preview(sheet("a.jpg,Which,,,,,,,,,"))
    assert "More than one draft" in text(r)
