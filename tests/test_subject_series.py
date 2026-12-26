"""Artwork subject and series: public filter and counts, "more from this series", Studio and
admin panel editing. SQLite stands in for Postgres (no Postgres is reachable in dev)."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.admin_panel.auth import get_session_admin_user
from app.main import app
from app.models.artwork import ARTWORK_SUBJECTS, Artwork, ArtworkStatus
from app.services import artwork_admin, artwork_csv, bulk_artworks
# fixtures and helpers
from tests.test_artist_identity import api, auth, h, mk_artist, storage  # noqa: F401
from tests.test_studio_artworks import mk_art, row

LIST = "/api/v1/artworks"
SUBJECTS = "/api/v1/artworks/subjects"
STUDIO = "/api/v1/studio/artworks"
SERIES = "/api/v1/studio/series"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
VALUES = ["Landscape", "Nature", "Portrait", "Figurative", "Abstract", "Still life",
          "Cityscape", "Spiritual", "Other"]


@pytest.fixture
def me(h):
    uid, pid = mk_artist(h)
    return type("Me", (), {"uid": uid, "pid": pid, "h": auth(uid)})


@pytest.fixture
def other(h):
    uid, pid = mk_artist(h, email="b@x.test", name="Artist Two")
    return type("Other", (), {"uid": uid, "pid": pid, "h": auth(uid)})


def pub(h, artist, title, *, age=0, status=ArtworkStatus.published, **fields):
    return mk_art(h, artist, title=title, slug=title.lower().replace(" ", "-"), status=status,
                  published_at=T0 - timedelta(days=age), **fields)


def titles(response):
    assert response.status_code == 200, response.text
    return [i["title"] for i in response.json()["items"]]


def test_the_fixed_values():
    assert list(ARTWORK_SUBJECTS) == VALUES


# ---- public list and counts ----

def test_subject_filter_combines_and_pages(h, api, me):
    pub(h, me.pid, "A", age=1, subject="Nature")
    pub(h, me.pid, "B", age=2, subject="Portrait")
    pub(h, me.pid, "C", age=3, subject="Nature")
    pub(h, me.pid, "D", age=4)
    pub(h, me.pid, "E", age=5, subject="Nature", status=ArtworkStatus.draft)
    q = {"subject": "Nature"}
    assert titles(api.get(LIST, params=q, headers=me.h)) == ["A", "C"]
    assert titles(api.get(LIST, params={**q, "q": "c"}, headers=me.h)) == ["C"]
    first = api.get(LIST, params={**q, "limit": 1}, headers=me.h).json()
    assert [i["title"] for i in first["items"]] == ["A"] and first["next_cursor"]
    rest = api.get(LIST, params={**q, "limit": 1, "cursor": first["next_cursor"]}, headers=me.h)
    assert titles(rest) == ["C"]


@pytest.mark.parametrize("bad", ["nature", "Flowers", ""])
def test_unknown_subject_is_422(api, me, bad):
    r = api.get(LIST, params={"subject": bad}, headers=me.h)
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["query", "subject"]


def test_guest_subject_filter_needs_login_like_category(api):
    r = api.get(LIST, params={"subject": "Nature"})
    assert (r.status_code, r.json()) == (401, {"detail": "Log in to see more of the gallery."})


def test_subject_counts_are_all_nine_in_order_over_public_works(h, api, me):
    hidden_uid, hidden = mk_artist(h, email="c@x.test", name="Gone", active=False)
    pub(h, me.pid, "A", subject="Nature")
    pub(h, me.pid, "B", subject="Nature", status=ArtworkStatus.sold, sold=True)
    pub(h, me.pid, "C", subject="Other", status=ArtworkStatus.reserved)
    pub(h, me.pid, "D", subject="Portrait", status=ArtworkStatus.draft)
    pub(h, me.pid, "E", subject="Portrait", status=ArtworkStatus.unlisted)
    pub(h, me.pid, "F")
    pub(h, hidden, "G", subject="Portrait")
    r = api.get(SUBJECTS)  # guests too
    assert r.status_code == 200
    counts = {"Nature": 2, "Other": 1}
    assert r.json() == {"items": [{"value": v, "count": counts.get(v, 0)} for v in VALUES]}


# ---- detail ----

def test_detail_carries_subject_series_and_the_other_works(h, api, me, other):
    pub(h, me.pid, "Current", age=1, subject="Nature", series="Monsoon")
    pub(h, me.pid, "Old", age=9, series="Monsoon")
    pub(h, me.pid, "New", age=2, series="monsoon")
    pub(h, me.pid, "Pinned", age=20, series="Monsoon", display_priority=5)
    pub(h, me.pid, "Sold one", age=30, series="Monsoon", status=ArtworkStatus.sold, sold=True)
    pub(h, me.pid, "Draft", series="Monsoon", status=ArtworkStatus.draft)
    pub(h, me.pid, "Unlisted", series="Monsoon", status=ArtworkStatus.unlisted)
    pub(h, me.pid, "Else", series="Winter")
    pub(h, other.pid, "Theirs", series="Monsoon")
    body = api.get(f"{LIST}/current", headers=me.h).json()
    assert (body["subject"], body["series"]) == ("Nature", "Monsoon")
    assert [w["title"] for w in body["series_artworks"]] == ["Pinned", "New", "Old", "Sold one"]
    cards = api.get(LIST, headers=me.h).json()["items"]
    assert set(body["series_artworks"][0]) == set(cards[0])


def test_detail_without_a_series(h, api, me):
    pub(h, me.pid, "Alone")
    pub(h, me.pid, "Also alone")
    body = api.get(f"{LIST}/alone", headers=me.h).json()
    assert (body["subject"], body["series"], body["series_artworks"]) == (None, None, [])


def test_series_is_capped_at_12(h, api, me):
    for n in range(15):
        pub(h, me.pid, f"W{n}", age=n, series="Big")
    body = api.get(f"{LIST}/w0", headers=me.h).json()
    assert [w["title"] for w in body["series_artworks"]] == [f"W{n}" for n in range(1, 13)]


def test_guest_sees_only_teaser_works_in_a_series(h, api, me):
    pub(h, me.pid, "Current", series="S")
    for n in range(14):
        pub(h, me.pid, f"Filler {n}", age=n + 1)
    pub(h, me.pid, "Ancient", age=500, series="S")
    assert [w["title"] for w in api.get(f"{LIST}/current", headers=me.h).json()["series_artworks"]] == ["Ancient"]
    assert api.get(f"{LIST}/current").json()["series_artworks"] == []


def test_a_title_cannot_take_the_route_name_as_slug(h, me):
    for title, slug in (("Subjects", "subjects-2"), ("Featured", "featured-2")):
        async def go():
            async with h.session() as s:
                return await artwork_admin.create_artwork(
                    s, {"artist_id": str(me.pid), "title": title, "listing_type": "display"})

        assert h.run(go()).slug == slug


# ---- studio ----

def test_studio_create_and_patch(h, api, me):
    r = api.post(STUDIO, headers=me.h, json={"title": "T", "subject": "Still life", "series": "  Monsoon  "})
    assert r.status_code == 201, r.text
    assert (r.json()["subject"], r.json()["series"]) == ("Still life", "Monsoon")
    url = f"{STUDIO}/{r.json()['id']}"
    r = api.patch(url, headers=me.h, json={"title": "T2"})
    assert (r.json()["subject"], r.json()["series"]) == ("Still life", "Monsoon")
    r = api.patch(url, headers=me.h, json={"subject": None, "series": "   "})
    assert (r.json()["subject"], r.json()["series"]) == (None, None)


def test_studio_series_is_matched_case_insensitively_per_artist(h, api, me, other):
    api.post(STUDIO, headers=me.h, json={"title": "1", "series": "Monsoon"})
    second = api.post(STUDIO, headers=me.h, json={"title": "2", "series": "MONSOON"})
    assert second.json()["series"] == "Monsoon"
    theirs = api.post(STUDIO, headers=other.h, json={"title": "3", "series": "MONSOON"})
    assert theirs.json()["series"] == "MONSOON"
    # the only work of a series can be re-cased
    solo = api.post(STUDIO, headers=me.h, json={"title": "4", "series": "dawn"}).json()["id"]
    r = api.patch(f"{STUDIO}/{solo}", headers=me.h, json={"series": "Dawn"})
    assert r.json()["series"] == "Dawn"


def test_studio_series_list(h, api, me, other):
    mk_art(h, me.pid, series="monsoon")
    mk_art(h, me.pid, series="monsoon", status=ArtworkStatus.published)
    mk_art(h, me.pid, series="Alps")
    mk_art(h, me.pid, series="Deleted", deleted_at=T0)
    mk_art(h, me.pid)
    mk_art(h, other.pid, series="Theirs")
    assert api.get(SERIES, headers=me.h).json() == {"items": ["Alps", "monsoon"]}
    assert api.get(SERIES).status_code == 401


@pytest.mark.parametrize("body,field,message", [
    ({"subject": "nature"}, "subject", "Choose a subject from the list."),
    ({"series": "x" * 101}, "series", "This can be at most 100 characters."),
])
def test_studio_validation(api, me, body, field, message):
    r = api.post(STUDIO, headers=me.h, json={"title": "T", **body})
    assert (r.status_code, r.json()) == (422, {"detail": {field: [message]}})


def test_studio_approved_and_in_review_works_are_locked_as_for_category(h, api, me):
    approved = mk_art(h, me.pid, status=ArtworkStatus.published, subject="Nature", series="S")
    pending = mk_art(h, me.pid, status=ArtworkStatus.pending_review)
    for change in ({"subject": "Portrait"}, {"series": "T"}, {"series": None}):
        assert api.patch(f"{STUDIO}/{approved}", headers=me.h, json=change).status_code == 409
    assert api.patch(f"{STUDIO}/{pending}", headers=me.h, json={"subject": "Other"}).status_code == 409
    echo = api.patch(f"{STUDIO}/{approved}", headers=me.h, json={"subject": "Nature", "series": "S"})
    assert echo.status_code == 200
    assert (row(h, approved).subject, row(h, approved).series) == ("Nature", "S")


# ---- admin panel ----

@pytest.fixture
def admin(api):
    app.dependency_overrides[get_session_admin_user] = lambda: object()
    return api


def token(admin):
    html = admin.get("/admin/artworks/new").text
    return html.split('name="csrf_token" value="')[1].split('"')[0]


def post(admin, url, data):
    return admin.post(url, data={"csrf_token": token(admin), **data}, follow_redirects=False)


def form(me, **over):
    return {"artist_id": str(me.pid), "title": "Blue Hour", "year": "2024", "medium": "Oil",
            "listing_type": "display", "price": "", **over}


def test_admin_form_saves_suggests_and_never_resets(h, admin, me):
    mk_art(h, me.pid, series="Monsoon")
    aid = mk_art(h, me.pid, status=ArtworkStatus.published)
    url = f"/admin/artworks/{aid}/edit"
    assert post(admin, url, form(me, subject="Nature", series="monsoon")).status_code == 303
    assert (row(h, aid).subject, row(h, aid).series) == ("Nature", "Monsoon")
    html = admin.get(url).text
    assert 'value="Nature" selected' in html and '<option value="Monsoon">' in html
    assert post(admin, url, form(me)).status_code == 303  # neither field sent
    assert (row(h, aid).subject, row(h, aid).series) == ("Nature", "Monsoon")
    r = post(admin, url, form(me, subject="Nope"))
    assert r.status_code == 422 and "Choose a subject from the list." in r.text
    assert post(admin, url, form(me, subject="", series="")).status_code == 303
    assert (row(h, aid).subject, row(h, aid).series) == (None, None)


def test_admin_new_artwork(h, admin, me):
    r = post(admin, "/admin/artworks/new", form(me, subject="Portrait", series="Faces"))
    aid = uuid.UUID(r.headers["location"].split("/artworks/")[1].split("/")[0])
    assert (row(h, aid).subject, row(h, aid).series) == ("Portrait", "Faces")


def test_admin_list_tags_an_existing_work_without_touching_anything_else(h, admin, me):
    # No year or medium: the full edit form would refuse this published row.
    aid = mk_art(h, me.pid, status=ArtworkStatus.published, year=None, medium=None,
                 display_priority=3)
    assert f"/admin/artworks/{aid}/tags" in admin.get("/admin/artworks").text
    r = post(admin, f"/admin/artworks/{aid}/tags", {"subject": "Nature", "series": " Rain "})
    assert r.status_code == 303 and "notice=" in r.headers["location"]
    a = row(h, aid)
    assert (a.subject, a.series, a.display_priority, a.status) == (
        "Nature", "Rain", 3, ArtworkStatus.published)
    r = post(admin, f"/admin/artworks/{aid}/tags", {"subject": "Nope", "series": "x"})
    assert "error=" in r.headers["location"] and row(h, aid).series == "Rain"


def test_review_grid_saves_tags_and_leaves_them_when_not_sent(h, admin, me):
    aid = mk_art(h, me.pid)
    url = f"/admin/artists/{me.pid}/bulk-artworks/review"
    base = {"artwork_id": str(aid), f"{aid}-title": "Blue Hour", f"{aid}-listing_type": "display"}
    r = post(admin, url, {**base, f"{aid}-subject": "Abstract", f"{aid}-series": "Waves"})
    assert r.status_code == 200, r.text
    assert (row(h, aid).subject, row(h, aid).series) == ("Abstract", "Waves")
    assert post(admin, url, base).status_code == 200
    assert (row(h, aid).subject, row(h, aid).series) == ("Abstract", "Waves")


def test_csv_import_sets_tags_and_blank_or_missing_keeps_them(h, me):
    aid = mk_art(h, me.pid, original_filename="a.jpg", subject="Nature", series="Rain")

    def apply(text):
        async def go():
            async with h.session() as s:
                plan = await artwork_csv.build_plan(s, me.pid, text.encode())
                assert not [p for r in plan.rows for p in r.problems]
                return await artwork_csv.apply_plan(s, me.pid, plan)

        h.run(go())

    apply("filename,title\na.jpg,One\n")
    apply("filename,title,subject,series\na.jpg,Two,,\n")
    assert (row(h, aid).subject, row(h, aid).series) == ("Nature", "Rain")
    apply("filename,subject,series\na.jpg,still LIFE,Snow\n")
    assert (row(h, aid).subject, row(h, aid).series) == ("Still life", "Snow")
    assert {"subject", "series"} <= set(artwork_csv.COLUMNS)
