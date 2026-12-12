"""The admin "Send notification" page (issue #100): compose, pick recipients, preview, send once,
history and audit. Built on the checkout harness in tests/test_orders.py (SQLite, no network)."""
import re
import time
import uuid

import pytest
from sqlalchemy import select, update

from app.admin_panel.auth import get_session_admin_user
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_message import AdminMessage
from app.models.notification import Notification
from app.models.user import User
from app.services import admin_messages
from app.services import notifications as notifications_service
from tests.test_orders import API, env  # noqa: F401  (fixture)

PAGE = "/admin/notifications"
COMPOSE = f"{PAGE}/compose"
PREVIEW = f"{PAGE}/preview"
SEND = f"{PAGE}/send"

BAD_LINK = (
    "The link must be a page on canvico.com that starts with a single &#34;/&#34;, "
    "for example /explore. Leave it empty for no link."
)
ALREADY_SENT = "This message was already sent. Nothing was sent again."


def db(env, fn):
    async def go():
        async with env.h.session() as s:
            result = await fn(s)
            await s.commit()
            return result

    return env.h.run(go())


def all_of(env, model):
    async def go(s):
        return list((await s.execute(select(model))).scalars())

    return db(env, go)


def nothing_sent(env):
    return (
        all_of(env, Notification) == [] and all_of(env, AdminMessage) == []
        and all_of(env, AdminAuditLog) == []
    )


class Panel:
    def __init__(self, env):
        self.env, self.c = env, env.c
        self.admin = User(id=uuid.uuid4(), email="admin@picasso.test", full_name="Admin", is_admin=True)
        env.add(self.admin)
        app.dependency_overrides[get_session_admin_user] = lambda: self.admin

    def token(self):
        return re.search(r'name="csrf_token" value="([^"]+)"', self.c.get(PAGE).text).group(1)

    def post(self, path, csrf=True, **data):
        if csrf:
            data["csrf_token"] = self.token()
        return self.c.post(path, data=data, follow_redirects=False)

    def preview(self, **data):
        data = {"title": "Opening night", "message": "Join us on Friday.", "audience": "everyone", **data}
        return self.post(PREVIEW, **data)

    def send(self, send_id=None, **data):
        data = {"title": "Opening night", "message": "Join us on Friday.", "audience": "everyone", **data}
        return self.post(SEND, send_id=send_id or str(uuid.uuid4()), **data)


@pytest.fixture
def panel(env):
    return Panel(env)


@pytest.fixture
def people(env, panel):
    """The env's two artists and the panel's admin, plus two collectors and two deactivated."""
    collectors = [env.user("Asha Rao"), env.user("Bina Sen")]
    gone = env.user("Gone Collector", is_active=False)

    async def deactivate_artist(s):
        await s.execute(update(User).where(User.id == env.other_artist_uid).values(is_active=False))

    db(env, deactivate_artist)
    return {
        "everyone": {panel.admin.id, env.artist_uid, *collectors},
        "artists": {env.artist_uid},
        "collectors": {panel.admin.id, *collectors},
        "gone": gone, "picked": collectors,
    }


def send_id_of(html):
    return re.search(r'name="send_id" value="([^"]+)"', html).group(1)


# ---------------------------------------------------------------- access

def test_every_route_needs_an_admin_session(env):
    assert env.c.get(PAGE, follow_redirects=False).headers["location"] == "/admin/login"
    for path in (COMPOSE, PREVIEW, SEND):
        r = env.c.post(path, data={"csrf_token": "x"}, follow_redirects=False)
        assert r.status_code in (303, 403), path
    assert nothing_sent(env)


@pytest.mark.parametrize("path", [COMPOSE, PREVIEW, SEND])
def test_posts_need_a_csrf_token(env, panel, path):
    r = panel.post(path, csrf=False, title="T", message="M", audience="everyone",
                   send_id=str(uuid.uuid4()))
    assert r.status_code == 403
    assert nothing_sent(env)


def test_the_page_is_linked_from_the_admin_nav(env, panel):
    assert f'href="{PAGE}"' in env.c.get("/admin/users").text


# ---------------------------------------------------------------- preview

@pytest.mark.parametrize("audience", ["everyone", "artists", "collectors"])
def test_preview_counts_active_accounts_and_sends_nothing(env, panel, people, audience):
    r = panel.preview(audience=audience)
    count = len(people[audience])
    assert r.status_code == 200
    assert f"<strong>{count}</strong>" in r.text
    assert f'action="{SEND}"' in r.text
    assert nothing_sent(env)


def test_each_preview_gets_its_own_send_id(env, panel):
    assert send_id_of(panel.preview().text) != send_id_of(panel.preview().text)


def test_preview_of_picked_users_lists_them_and_says_who_is_skipped(env, panel, people):
    picked = [str(people["picked"][0]), str(people["gone"])]
    r = panel.preview(audience="selected", user_ids=picked)
    assert r.status_code == 200
    assert "<strong>1</strong>" in r.text
    assert "Asha Rao" in r.text and "Gone Collector" not in r.text
    assert "1 picked account is deactivated" in r.text


# ---------------------------------------------------------------- sending

@pytest.mark.parametrize("audience", ["everyone", "artists", "collectors", "selected"])
def test_send_notifies_exactly_the_recipients(env, panel, people, audience):
    extra = {}
    expected = people.get(audience)
    if audience == "selected":
        expected = set(people["picked"])
        extra["user_ids"] = [*map(str, expected), str(people["gone"]), str(uuid.uuid4()), "junk"]
    send_id = str(uuid.uuid4())

    r = panel.send(send_id, audience=audience, link="/exhibitions/monsoon?ref=bell", **extra)

    assert r.status_code == 303
    assert r.headers["location"].startswith(f"{PAGE}?notice=")
    sent = all_of(env, Notification)
    assert {n.user_id for n in sent} == expected and len(sent) == len(expected)
    for n in sent:
        assert (n.kind, n.title, n.body, n.link_url, n.read_at) == (
            "admin_message", "Opening night", "Join us on Friday.",
            "/exhibitions/monsoon?ref=bell", None,
        )
        assert n.dedupe_key == f"admin_message:{send_id}"
    (row,) = all_of(env, AdminMessage)
    assert (str(row.id), row.sender_id, row.sender_email) == (send_id, panel.admin.id, "admin@picasso.test")
    assert (row.title, row.body, row.audience, row.recipient_count) == (
        "Opening night", "Join us on Friday.", audience, len(expected))
    (audit,) = all_of(env, AdminAuditLog)
    assert (audit.actor_id, audit.action, audit.target_user_id) == (
        panel.admin.id, "notification_sent", None)
    assert str(len(expected)) in audit.target_email
    assert f"Sent to {len(expected)} user" in env.c.get(r.headers["location"]).text


def test_the_same_preview_cannot_send_twice(env, panel, people):
    send_id = send_id_of(panel.preview().text)
    assert panel.send(send_id).status_code == 303
    again = panel.send(send_id, title="Changed", audience="artists")
    assert again.status_code == 303
    assert ALREADY_SENT in env.c.get(again.headers["location"]).text
    assert len(all_of(env, Notification)) == len(people["everyone"])
    assert len(all_of(env, AdminMessage)) == 1 and len(all_of(env, AdminAuditLog)) == 1


def test_a_race_past_the_first_check_is_stopped_by_the_primary_key(env, panel, monkeypatch):
    send_id = str(uuid.uuid4())
    panel.send(send_id)
    before = len(all_of(env, Notification))

    async def not_seen(db, message_id):
        return False

    real = admin_messages._already_sent
    calls = []

    async def first_call_misses(db, message_id):
        calls.append(1)
        return await (not_seen if len(calls) == 1 else real)(db, message_id)

    monkeypatch.setattr(admin_messages, "_already_sent", first_call_misses)
    r = panel.send(send_id)
    assert ALREADY_SENT in env.c.get(r.headers["location"]).text
    assert len(all_of(env, Notification)) == before


def test_a_failed_send_leaves_nothing_and_can_be_retried(env, panel, monkeypatch):
    env.user()

    async def broken(db, notification):
        raise RuntimeError("outbox down")

    send_id = str(uuid.uuid4())
    monkeypatch.setattr(notifications_service, "DELIVERY_CHANNELS", [broken])
    with pytest.raises(RuntimeError):
        panel.send(send_id)
    assert nothing_sent(env)
    monkeypatch.setattr(notifications_service, "DELIVERY_CHANNELS", [])
    assert panel.send(send_id).status_code == 303
    assert len(all_of(env, AdminMessage)) == 1


def test_delivery_channels_see_every_recipient(env, panel, people, monkeypatch):
    seen = []

    async def channel(db, notification):
        seen.append((notification.user_id, notification.kind))

    monkeypatch.setattr(notifications_service, "DELIVERY_CHANNELS", [channel])
    panel.send()
    assert sorted(seen) == sorted((uid, "admin_message") for uid in people["everyone"])


def test_without_a_link_the_api_returns_null_link_url(env, panel):
    uid = env.user()
    panel.send(link="   ")
    r = env.c.get(f"{API}/me/notifications", headers=env.headers(uid))
    (item,) = r.json()["items"]
    assert item["kind"] == "admin_message" and item["link_url"] is None
    assert all_of(env, AdminMessage)[0].link_url is None


def test_nobody_to_send_to_is_refused(env, panel):
    gone = env.user(is_active=False)
    for data in (
        {"audience": "selected", "user_ids": [str(gone)]},
        {"audience": "selected", "user_ids": [str(uuid.uuid4())]},
    ):
        for r in (panel.preview(**data), panel.send(**data)):
            assert r.status_code == 422
            assert "There are no active users in that selection." in r.text
    assert nothing_sent(env)


def test_a_send_without_a_usable_send_id_is_refused(env, panel):
    r = panel.send("not-a-uuid")
    assert r.status_code == 422 and "Preview the message again before sending." in r.text
    assert nothing_sent(env)


# ---------------------------------------------------------------- validation

@pytest.mark.parametrize("data, message", [
    ({"title": "  "}, "Enter a title."),
    ({"title": "x" * 101}, "The title can be at most 100 characters."),
    ({"message": " \r\n "}, "Enter a message."),
    ({"message": "x" * 501}, "The message can be at most 500 characters."),
    ({"audience": ""}, "Choose who to send to."),
    ({"audience": "admins"}, "Choose who to send to."),
    ({"audience": "selected"}, "Pick at least one user."),
    ({"audience": "selected", "user_ids": [str(uuid.uuid4()) for _ in range(501)]},
     "Pick at most 500 users, or send to a group."),
    ({"link": "/" + "a" * 500}, "The link can be at most 500 characters."),
])
@pytest.mark.parametrize("step", ["preview", "send"])
def test_invalid_input_is_refused_at_both_steps(env, panel, step, data, message):
    r = getattr(panel, step)(**data)
    assert r.status_code == 422
    assert message in r.text
    assert nothing_sent(env)


def test_limits_are_inclusive_and_a_line_break_counts_once(env, panel):
    body = "a\r\n" + "b" * 498
    assert panel.send(title="t" * 100, message=body).status_code == 303
    assert all_of(env, AdminMessage)[0].body == "a\n" + "b" * 498


@pytest.mark.parametrize("link", [
    "https://evil.example", "http://canvico.com/x", "//evil.example", "///evil.example",
    "/\\evil.example", "\\\\evil.example", "/\t/evil.example", "/\n/evil.example",
    "javascript:alert(1)", "explore", "/a b", "/..//evil.example", "/a/../b", "/%2e%2e/x",
    "/%2F%2Fevil.example", "/%5cevil.example", "/a//b", "/∕evil", "/",
])
def test_links_that_are_not_an_internal_path_are_refused(env, panel, link):
    r = panel.send(link=link)
    assert r.status_code == 422, link
    assert BAD_LINK in r.text
    assert nothing_sent(env)


@pytest.mark.parametrize("link", [
    "/explore", "/artworks/niyantran-2", "/exhibitions/monsoon#room", "/explore?q=https://x.y/z",
    "/orders/5d1c0000-0000-0000-0000-000000000000", "/explore?q=a%20b",
])
def test_internal_paths_are_accepted(env, panel, link):
    assert panel.send(link=f" {link} ").status_code == 303
    assert all_of(env, Notification)[0].link_url == link


def test_text_is_stored_plain_and_escaped_on_every_admin_page(env, panel):
    nasty = '"><script>alert(1)</script>'
    env.user(nasty)
    data = {"title": nasty, "message": nasty}
    for r in (
        panel.post(COMPOSE, q="script", **data),
        panel.preview(**data),
        panel.preview(audience="", **data),
    ):
        assert "<script>alert(1)" not in r.text and "&lt;script&gt;" in r.text
    panel.send(**data)
    page = env.c.get(PAGE).text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert all_of(env, Notification)[0].title == nasty


# ---------------------------------------------------------------- picking and history

def test_search_finds_active_users_by_name_or_email_and_keeps_ticks(env, panel, people):
    by_name = panel.post(COMPOSE, q="bina", title="Half typed", message="Also half")
    assert by_name.status_code == 200
    assert "Bina Sen" in by_name.text and "Asha Rao" not in by_name.text
    assert 'value="Half typed"' in by_name.text and "Also half" in by_name.text

    bina = people["picked"][1]
    by_email = panel.post(
        COMPOSE, q=f"{people['picked'][0].hex}@b", user_ids=[str(bina)], audience="selected"
    )
    assert "Asha Rao" in by_email.text and "Bina Sen" in by_email.text
    assert re.search(rf'value="{bina}" checked', by_email.text)

    assert "Gone Collector" not in panel.post(COMPOSE, q="Gone").text
    assert "No active users match." in panel.post(COMPOSE, q="%").text
    assert nothing_sent(env)


def test_search_results_are_capped(env, panel):
    for i in range(30):
        env.user(f"Crowd {i:02d}")
    r = panel.post(COMPOSE, q="Crowd")
    assert r.text.count('name="user_ids"') == 25
    assert "Showing the first 25" in r.text


def test_history_lists_sent_messages_newest_first(env, panel):
    assert "Nothing sent yet." in env.c.get(PAGE).text
    env.user()
    panel.send(title="First one", audience="collectors", link="/explore")
    time.sleep(0.02)  # Windows clock ticks are ~16ms
    panel.send(title="Second one")
    page = env.c.get(PAGE).text
    assert page.index("Second one") < page.index("First one")
    for text in ("admin@picasso.test", "Collectors", "Everyone", "/explore", "Join us on Friday.", "UTC"):
        assert text in page


def test_history_is_paginated(env, panel, monkeypatch):
    monkeypatch.setattr(admin_messages, "PAGE_SIZE", 1)
    panel.send(title="Alpha note")
    time.sleep(0.02)
    panel.send(title="Beta note")
    first, second = env.c.get(PAGE).text, env.c.get(PAGE, params={"page": 2}).text
    assert "Beta note" in first and "Alpha note" not in first
    assert "Alpha note" in second and "Beta note" not in second


# ---------------------------------------------------------------- from the Artists list

NOT_AVAILABLE = "That account is deactivated or does not exist, so nobody was picked."


def artist_row(html, name):
    return next(row for row in html.split("<tr>") if name in row)


def test_artists_list_links_each_active_artist_to_a_prefilled_form(env, panel):
    row = artist_row(env.c.get("/admin/artists").text, "Elena Frost")
    link = f'<a href="{PAGE}?to={env.artist_uid}">Send notification</a>'
    assert link in row
    assert row.index("Bulk upload") < row.index(link)


def test_artists_list_has_no_link_for_a_deactivated_artist(env, panel, people):
    html = env.c.get("/admin/artists").text
    row = artist_row(html, "Rohan Das")
    assert f"?to={env.other_artist_uid}" not in html
    assert "Send notification (account deactivated)" in row


def test_opening_the_link_picks_only_that_artist_and_sends_nothing(env, panel):
    env.user("Someone Else")
    page = env.c.get(PAGE, params={"to": str(env.artist_uid)}).text
    assert re.findall(r'name="user_ids" value="([^"]+)"([^>]*)>', page) == [
        (str(env.artist_uid), " checked")
    ]
    assert re.search(r'value="selected" checked', page)
    assert NOT_AVAILABLE not in page
    assert nothing_sent(env)


@pytest.mark.parametrize("who", ["deactivated", "unknown", "junk", "empty"])
def test_a_crafted_link_picks_nobody(env, panel, people, who):
    to = {
        "deactivated": str(env.other_artist_uid), "unknown": str(uuid.uuid4()),
        "junk": "not-a-uuid", "empty": "",
    }[who]
    r = env.c.get(PAGE, params={"to": to})
    assert r.status_code == 200
    assert NOT_AVAILABLE in r.text
    assert 'name="user_ids"' not in r.text
    assert not re.search(r'name="audience"[^>]* checked', r.text)
    assert nothing_sent(env)


def test_the_prefilled_form_goes_through_preview_and_send(env, panel):
    env.user("Someone Else")
    picked = {"audience": "selected", "user_ids": [str(env.artist_uid)]}
    preview = panel.preview(**picked)
    assert "<strong>1</strong>" in preview.text
    assert panel.send(send_id_of(preview.text), **picked).status_code == 303
    assert [n.user_id for n in all_of(env, Notification)] == [env.artist_uid]
