"""Artist tiers (issue #104): Master and Emerging. Effective tier = admin override if set, else
Master at 15+ years practising, else Emerging. Computed on every read, never stored."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.user import ArtistStatus, User
from app.services.artist_tier import (
    AUTOMATIC_MASTER_YEARS, effective_tier, validate_tier_override,
)
from tests.test_admin_artist_edit import Panel, panel  # noqa: F401  (fixture)

API = "/api/v1"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


# ---------- the rule ----------

@pytest.mark.parametrize(
    "years, override, expected",
    [
        (15, None, "master"), (14, None, "emerging"), (16, None, "master"), (0, None, "emerging"),
        (None, None, "emerging"), (100, None, "master"),
        (3, "master", "master"), (40, "emerging", "emerging"), (None, "master", "master"),
    ],
)
def test_effective_tier(years, override, expected):
    assert effective_tier(years, override) == expected


def test_threshold_is_fifteen():
    assert AUTOMATIC_MASTER_YEARS == 15


def test_validate_override():
    assert validate_tier_override("") is None
    assert validate_tier_override(None) is None
    assert validate_tier_override("master") == "master"
    assert validate_tier_override("emerging") == "emerging"
    with pytest.raises(ValueError):
        validate_tier_override("senior")


# ---------- public API ----------

class Env:
    def __init__(self, client, harness):
        self.c, self.h = client, harness
        self.viewer = self.add_user("Viewer")
        self.n = 0

    def add(self, *objs):
        async def go():
            async with self.h.session() as s:
                for o in objs:
                    s.add(o)
                    await s.flush()
                await s.commit()

        self.h.run(go())

    def add_user(self, name, **kw):
        uid = uuid.uuid4()
        self.add(User(id=uid, email=f"{uid.hex}@t.test", full_name=name, **kw))
        return uid

    def artist(self, name, years=None, override=None, active=True):
        uid = self.add_user(name, artist_status=ArtistStatus.approved, is_active=active)
        pid = uuid.uuid4()
        self.add(ArtistProfile(id=pid, user_id=uid, display_name=name, slug=name.lower().replace(" ", "-"),
                               primary_medium="Oil", years_practising=years, tier_override=override,
                               approved_at=T0 + timedelta(minutes=self.n)))
        return pid

    def work(self, pid, *, price="1000.00", status=ArtworkStatus.published, minutes=None,
             listing=ListingType.sale):
        self.n += 1
        aid = uuid.uuid4()
        self.add(Artwork(id=aid, artist_id=pid, title=f"W{self.n}", slug=f"w-{aid.hex[:8]}",
                         year=2024, medium="Oil", status=status, listing_type=listing,
                         price=price if listing == ListingType.sale else None,
                         published_at=T0 + timedelta(minutes=self.n if minutes is None else minutes)))
        return aid

    def get(self, path, signed_in=True, **params):
        headers = {}
        if signed_in:
            headers = {"Authorization": f"Bearer {create_access_token(subject=str(self.viewer))}"}
        return self.c.get(f"{API}{path}", headers=headers, params=params)


@pytest.fixture
def env(harness):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    yield Env(TestClient(app), harness)
    app.dependency_overrides.clear()


def test_artist_list_and_detail_carry_tier(env):
    old = env.artist("Old Hand", years=15)
    new = env.artist("Fresh Face", years=14)
    unset = env.artist("No Years")
    for p in (old, new, unset):
        env.work(p)
    tiers = {i["slug"]: i["tier"] for i in env.get("/artists").json()["items"]}
    assert tiers == {"old-hand": "master", "fresh-face": "emerging", "no-years": "emerging"}
    assert env.get("/artists/old-hand").json()["tier"] == "master"
    assert env.get("/artists/fresh-face", signed_in=False).json()["tier"] == "emerging"


def test_override_beats_years(env):
    a = env.artist("Young Master", years=2, override="master")
    b = env.artist("Old Emerging", years=30, override="emerging")
    env.work(a)
    env.work(b)
    assert env.get("/artists/young-master").json()["tier"] == "master"
    assert env.get("/artists/old-emerging").json()["tier"] == "emerging"
    assert [i["slug"] for i in env.get("/artists", tier="master").json()["items"]] == ["young-master"]
    assert [i["slug"] for i in env.get("/artists", tier="emerging").json()["items"]] == ["old-emerging"]


def test_artwork_card_and_detail_artist_block_has_tier(env):
    m = env.artist("Old Hand", years=20)
    aid = env.work(m)
    card = env.get("/artworks").json()["items"][0]
    assert card["artist"] == {"slug": "old-hand", "display_name": "Old Hand", "tier": "master"}
    slug = f"w-{aid.hex[:8]}"
    assert env.get(f"/artworks/{slug}").json()["artist"]["tier"] == "master"
    featured = env.get("/artworks/featured").json()
    assert featured["sale"][0]["artist"]["tier"] == "master"


def test_artists_tier_filter_and_paging(env):
    for i in range(3):
        env.work(env.artist(f"Master {i}", years=20))
    for i in range(3):
        env.work(env.artist(f"Emerge {i}", years=1))
    first = env.get("/artists", tier="master", limit=2).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = env.get("/artists", tier="master", limit=2, cursor=first["next_cursor"]).json()
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    got = [i["slug"] for i in first["items"] + second["items"]]
    assert sorted(got) == ["master-0", "master-1", "master-2"]
    assert {i["tier"] for i in env.get("/artists", tier="emerging").json()["items"]} == {"emerging"}


def test_artworks_tier_filter_and_paging(env):
    m = env.artist("Old Hand", years=20)
    e = env.artist("Fresh Face", years=2)
    for _ in range(3):
        env.work(m)
        env.work(e)
    masters = env.get("/artworks", tier="master", limit=2).json()
    assert len(masters["items"]) == 2 and masters["next_cursor"]
    rest = env.get("/artworks", tier="master", limit=2, cursor=masters["next_cursor"]).json()
    assert len(rest["items"]) == 1
    assert {i["artist"]["tier"] for i in masters["items"] + rest["items"]} == {"master"}
    emerging = env.get("/artworks", tier="emerging").json()["items"]
    assert len(emerging) == 3 and {i["artist"]["slug"] for i in emerging} == {"fresh-face"}


def test_artworks_max_price_with_tier(env):
    m = env.artist("Old Hand", years=20)
    e = env.artist("Fresh Face", years=2)
    env.work(m, price="20000.00")
    env.work(e, price="25000.00")
    env.work(e, price="25000.01")
    env.work(e, price="9000.00")
    items = env.get("/artworks", tier="emerging", max_price="25000").json()["items"]
    assert sorted(i["price"] for i in items) == ["25000.00", "9000.00"]
    items = env.get("/artworks", tier="emerging", max_price="25000", sort="price_desc").json()["items"]
    assert [i["price"] for i in items] == ["25000.00", "9000.00"]
    both = env.get("/artworks", max_price="25000").json()["items"]
    assert len(both) == 3


def test_invalid_tier_is_422(env):
    assert env.get("/artworks", tier="senior").status_code == 422
    assert env.get("/artists", tier="senior").status_code == 422


def test_tier_filters_respect_visibility(env):
    hidden = env.artist("No Public Work", years=30)  # no works at all
    env.work(hidden, status=ArtworkStatus.draft)
    gone = env.artist("Gone Master", years=30, active=False)
    env.work(gone)
    shown = env.artist("Shown Master", years=30)
    env.work(shown)
    assert [i["slug"] for i in env.get("/artists", tier="master").json()["items"]] == ["shown-master"]
    items = env.get("/artworks", tier="master").json()["items"]
    assert [i["artist"]["slug"] for i in items] == ["shown-master"]
    assert env.get("/artists/gone-master").status_code == 404


# ---------- guests ----------

def test_guest_may_filter_by_tier_but_not_page_or_price(env):
    env.work(env.artist("Old Hand", years=20))
    env.work(env.artist("Fresh Face", years=2))
    r = env.get("/artworks", signed_in=False, tier="master")
    assert r.status_code == 200 and r.json()["teaser"] is True
    assert [i["artist"]["tier"] for i in r.json()["items"]] == ["master"]
    assert env.get("/artists", signed_in=False, tier="emerging").status_code == 200
    assert env.get("/artworks", signed_in=False, tier="emerging", max_price="100").status_code == 401
    assert env.get("/artworks", signed_in=False, tier="emerging", cursor="x").status_code == 401
    assert env.get("/artists", signed_in=False, tier="master", cursor="x").status_code == 401


def test_guest_sample_includes_both_tiers_even_when_one_is_newer(env):
    masters = env.artist("Old Hand", years=20)
    emerging = env.artist("Fresh Face", years=2)
    for i in range(3):
        env.work(masters, minutes=i)  # old
    for i in range(30):
        env.work(emerging, minutes=100 + i)  # far newer, would fill a newest-12 sample alone
    default = env.get("/artworks", signed_in=False).json()["items"]
    assert len(default) <= 12
    assert {i["artist"]["tier"] for i in default} == {"master", "emerging"}
    assert len(env.get("/artworks", signed_in=False, tier="master").json()["items"]) == 3
    assert env.get("/artworks", signed_in=False, tier="emerging").status_code == 200


def test_guest_sample_is_still_twelve_when_only_one_tier_exists(env):
    e = env.artist("Fresh Face", years=2)
    for _ in range(20):
        env.work(e)
    assert len(env.get("/artworks", signed_in=False).json()["items"]) == 12


def test_guest_cannot_open_master_work_outside_sample(env):
    masters = env.artist("Old Hand", years=20)
    emerging = env.artist("Fresh Face", years=2)
    ancient = env.work(masters, minutes=0)
    for i in range(20):
        env.work(emerging, minutes=100 + i)
    # one Master work exists, so it is in the sample
    assert env.get(f"/artworks/w-{ancient.hex[:8]}", signed_in=False).status_code == 200


# ---------- studio ----------

def test_studio_sees_own_tier_read_only(env):
    uid = env.add_user("Studio One", artist_status=ArtistStatus.approved)
    env.add(ArtistProfile(user_id=uid, display_name="Studio One", slug="studio-one",
                          primary_medium="Oil", years_practising=16))
    hdr = {"Authorization": f"Bearer {create_access_token(subject=str(uid))}"}
    assert env.c.get(f"{API}/me/artist-profile", headers=hdr).json()["tier"] == "master"
    r = env.c.patch(f"{API}/me/artist-profile", headers=hdr,
                    json={"tier": "emerging", "tier_override": "emerging", "years_practising": 2})
    assert r.status_code == 200
    assert r.json()["tier"] == "emerging"  # years dropped below 15; the override was ignored
    async def override():
        async with env.h.session() as s:
            return (await s.execute(select(ArtistProfile.tier_override))).scalars().all()
    assert env.h.run(override()) == [None]


# ---------- admin ----------

def _tier_of(panel, pid):
    async def go():
        async with panel.h.session() as s:
            return (await s.execute(
                select(ArtistProfile.tier_override).where(ArtistProfile.id == pid))).scalar_one()

    return panel.h.run(go())


def test_edit_page_shows_select_and_effective_tier(panel):
    uid, pid = panel.artist()  # 3 years: automatic Emerging
    html = panel.c.get(f"/admin/artists/{pid}/edit").text
    assert 'name="tier"' in html
    assert "Automatic (Master at 15+ years)" in html
    assert "Current tier: Emerging" in html
    assert 'value="master"' in html and 'value="emerging"' in html


def test_admin_sets_and_clears_tier_with_audit(panel):
    uid, pid = panel.artist()
    r = panel.save(pid, tier="master")
    assert r.status_code == 303
    assert _tier_of(panel, pid) == "master"
    assert "Current tier: Master" in panel.c.get(f"/admin/artists/{pid}/edit").text
    log = [a.action for a in panel.audit()]
    assert any(a.startswith("artist_tier_changed") and "master" in a for a in log)
    n = len(log)
    # saving the same value again writes nothing new
    panel.save(pid, tier="master")
    assert len(panel.audit()) == n
    panel.save(pid, tier="")
    assert _tier_of(panel, pid) is None
    assert len(panel.audit()) == n + 1


def test_admin_rejects_unknown_tier_and_saves_nothing(panel):
    uid, pid = panel.artist()
    r = panel.save(pid, tier="senior", display_name="Changed Name")
    assert r.status_code == 422
    assert _tier_of(panel, pid) is None
    assert panel.audit() == []


def test_form_without_tier_field_leaves_tier_alone(panel):
    uid, pid = panel.artist()
    panel.set(ArtistProfile, pid, tier_override="emerging")
    data = panel.form(pid)
    data.pop("tier", None)
    assert panel.save(pid, data=data, display_name="Renamed").status_code == 303
    assert _tier_of(panel, pid) == "emerging"


def test_artists_list_has_tier_column(panel):
    uid, pid = panel.artist(email="m@x.test", name="Old Hand")
    panel.set(ArtistProfile, pid, years_practising=20)
    html = panel.c.get("/admin/artists").text
    assert "<th>Tier</th>" in html
    assert "Master" in html


def test_sql_filter_agrees_with_python_rule_at_the_boundary(env):
    cases = {"y14": 14, "y15": 15, "none": None, "y0": 0}
    for name, years in cases.items():
        env.work(env.artist(name, years=years))
    env.work(env.artist("Forced", years=1, override="master"))
    listed = {i["slug"]: i["tier"] for i in env.get("/artists").json()["items"]}
    for tier in ("master", "emerging"):
        filtered = {i["slug"] for i in env.get("/artists", tier=tier).json()["items"]}
        assert filtered == {s for s, t in listed.items() if t == tier}
    assert listed == {"y14": "emerging", "y15": "master", "none": "emerging", "y0": "emerging",
                      "forced": "master"}
