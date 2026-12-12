"""Ask a question (issue #89): POST/GET /me/questions and the admin Questions pages. Built on the
checkout harness in tests/test_orders.py (SQLite, no network)."""
import re
import time
import uuid

import pytest
from sqlalchemy import select, update

from app.admin_panel.auth import get_session_admin_user
from app.main import app
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artwork import Artwork, ArtworkStatus
from app.models.notification import Notification
from app.models.question import Question
from app.models.user import User
from app.services import questions as questions_service
from tests.test_orders import API, env  # noqa: F401  (fixture)

URL = f"{API}/me/questions"
TOO_MANY = (
    "You already have 5 unanswered questions. Please wait for a reply before asking another."
)


def db(env, fn):
    async def go():
        async with env.h.session() as s:
            result = await fn(s)
            await s.commit()
            return result

    return env.h.run(go())


def all_questions(env) -> list[Question]:
    async def go(s):
        return list((await s.execute(select(Question).order_by(Question.created_at))).scalars())

    return db(env, go)


def notifications(env):
    async def go(s):
        return list((await s.execute(select(Notification))).scalars())

    return db(env, go)


def ask(env, uid, message="Is this still available?", **extra):
    time.sleep(0.02)  # Windows clock ticks are ~16ms; keep "newest first" unambiguous
    return env.c.post(URL, json={"message": message, **extra}, headers=env.headers(uid))


def mine(env, uid, **params):
    return env.c.get(URL, params=params, headers=env.headers(uid))


class Panel:
    def __init__(self, env):
        self.env, self.c = env, env.c
        self.admin = User(id=uuid.uuid4(), email="admin@picasso.test", full_name="Admin", is_admin=True)
        env.add(self.admin)
        app.dependency_overrides[get_session_admin_user] = lambda: self.admin

    def token(self):
        page = self.c.get("/admin/questions").text
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def post(self, path, csrf=True, **data):
        if csrf:
            data["csrf_token"] = self.token()
        return self.c.post(path, data=data, follow_redirects=False)


@pytest.fixture
def panel(env):
    return Panel(env)


# ---------------------------------------------------------------- asking

def test_endpoints_need_a_signed_in_user(env):
    assert env.c.get(URL).status_code == 401
    assert env.c.post(URL, json={"message": "hi"}).status_code == 401
    uid = env.user(must_change_password=True)
    assert ask(env, uid).status_code == 403


def test_ask_about_nothing_in_particular(env):
    uid = env.user()
    r = ask(env, uid, "  How do I\r\nsell my work?  ")
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "private, no-store"
    body = r.json()
    assert set(body) == {"id", "message", "artwork", "status", "answer", "answered_at", "created_at"}
    assert body["message"] == "How do I\nsell my work?"
    assert (body["artwork"], body["status"], body["answer"], body["answered_at"]) == (
        None, "open", None, None)
    assert body["created_at"].endswith("Z")
    assert all_questions(env)[0].user_id == uid
    assert notifications(env) == []


def test_ask_about_an_artwork(env):
    uid, aid = env.user(), env.work()
    r = ask(env, uid, artwork_id=str(aid))
    assert r.status_code == 201
    slug = env.artwork(aid).slug
    assert r.json()["artwork"] == {"slug": slug, "title": "Niyantran"}
    assert mine(env, uid).json()["items"][0]["artwork"] == {"slug": slug, "title": "Niyantran"}


@pytest.mark.parametrize("status", [ArtworkStatus.draft, ArtworkStatus.unlisted, ArtworkStatus.pending_review])
def test_cannot_ask_about_a_work_that_is_not_public(env, status):
    uid = env.user()
    r = ask(env, uid, artwork_id=str(env.work(status=status)))
    assert (r.status_code, r.json()) == (404, {"detail": "Artwork not found"})
    assert ask(env, uid, artwork_id=str(uuid.uuid4())).status_code == 404
    assert all_questions(env) == []


def test_a_work_that_stops_being_public_is_no_longer_linked(env):
    uid, aid = env.user(), env.work()
    ask(env, uid, artwork_id=str(aid))
    db(env, lambda s: s.execute(update(Artwork).where(Artwork.id == aid).values(status=ArtworkStatus.unlisted)))
    assert mine(env, uid).json()["items"][0]["artwork"] is None


@pytest.mark.parametrize("message,copy", [
    ("", "Write your question."),
    ("   \n ", "Write your question."),
    ("x" * 2001, "Your question can be at most 2000 characters."),
])
def test_message_length(env, message, copy):
    r = ask(env, env.user(), message)
    assert (r.status_code, r.json()) == (422, {"detail": {"message": [copy]}})
    assert all_questions(env) == []


def test_message_of_exactly_2000_characters_is_fine(env):
    assert ask(env, env.user(), "x" * 2000).status_code == 201
    assert ask(env, env.user(), "a\r\n" * 666 + "ab").status_code == 201  # newlines count once


def test_nul_characters_are_dropped(env):
    """Postgres cannot store them; without this they are a 500 there."""
    r = ask(env, env.user(), "a\x00b")
    assert (r.status_code, r.json()["message"]) == (201, "ab")


def test_bad_bodies(env):
    uid = env.user()
    assert env.c.post(URL, json={}, headers=env.headers(uid)).status_code == 422
    assert ask(env, uid, artwork_id="nope").status_code == 422


def test_five_unanswered_questions_is_the_limit(env, panel):
    uid, other = env.user("One"), env.user("Two")
    ids = [ask(env, uid, f"q{i}").json()["id"] for i in range(5)]
    r = ask(env, uid, "one too many")
    assert (r.status_code, r.json()) == (409, {"detail": TOO_MANY})
    assert ask(env, other).status_code == 201  # per user
    # answering or closing frees a slot
    panel.post(f"/admin/questions/{ids[0]}/reply", answer="Yes")
    assert ask(env, uid, "after answer").status_code == 201
    assert ask(env, uid).status_code == 409
    panel.post(f"/admin/questions/{ids[1]}/close")
    assert ask(env, uid, "after close").status_code == 201
    assert ask(env, uid).status_code == 409


def test_list_is_own_only_newest_first_and_paginated(env):
    uid, other = env.user("One"), env.user("Two")
    for i in range(3):
        ask(env, uid, f"q{i}")
    ask(env, other, "theirs")
    r = mine(env, uid)
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert [i["message"] for i in r.json()["items"]] == ["q2", "q1", "q0"]
    assert r.json()["next_cursor"] is None
    page = mine(env, uid, limit=2).json()
    assert [i["message"] for i in page["items"]] == ["q2", "q1"]
    rest = mine(env, uid, limit=2, cursor=page["next_cursor"]).json()
    assert [i["message"] for i in rest["items"]] == ["q0"] and rest["next_cursor"] is None
    r = mine(env, uid, cursor="nonsense")
    assert (r.status_code, r.json()) == (400, {"detail": "Invalid cursor"})
    assert mine(env, uid, limit=101).status_code == 422


# ---------------------------------------------------------------- admin panel

def test_admin_pages_need_an_admin_session(env):
    for path in ("/admin/questions", f"/admin/questions/{uuid.uuid4()}"):
        r = env.c.get(path, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/admin/login")
    qid = ask(env, env.user()).json()["id"]
    for action in ("reply", "close"):
        r = env.c.post(f"/admin/questions/{qid}/{action}", data={"answer": "x"}, follow_redirects=False)
        assert r.status_code in (303, 403)
    assert all_questions(env)[0].status == "open"


def test_admin_posts_need_a_csrf_token(env, panel):
    qid = ask(env, env.user()).json()["id"]
    for action in ("reply", "close"):
        assert panel.post(f"/admin/questions/{qid}/{action}", csrf=False, answer="x").status_code == 403
    assert all_questions(env)[0].status == "open"


def test_list_filters_and_nav_badge(env, panel):
    uid = env.user("Asha Rao")
    open_id = ask(env, uid, "open one").json()["id"]
    done_id = ask(env, uid, "answered one").json()["id"]
    shut_id = ask(env, uid, "closed one").json()["id"]
    panel.post(f"/admin/questions/{done_id}/reply", answer="Yes")
    panel.post(f"/admin/questions/{shut_id}/close")

    default = panel.c.get("/admin/questions").text
    assert "open one" in default and "answered one" not in default and "closed one" not in default
    assert 'Questions <span class="badge">1</span>' in default
    assert "Asha Rao" in default
    for status, expected in (("answered", "answered one"), ("closed", "closed one")):
        page = panel.c.get(f"/admin/questions?status={status}").text
        assert expected in page and "open one" not in page
    page = panel.c.get("/admin/questions?status=all").text
    assert all(t in page for t in ("open one", "answered one", "closed one"))
    # the badge is on other admin pages too, and goes when nothing is open
    assert 'Questions <span class="badge">1</span>' in panel.c.get("/admin/orders").text
    panel.post(f"/admin/questions/{open_id}/close")
    page = panel.c.get("/admin/orders").text
    assert '<a href="/admin/questions">Questions</a>' in page


def test_detail_shows_who_asked_and_about_what(env, panel):
    uid = env.user("Asha Rao", phone="+919000000001")
    aid = env.work()
    qid = ask(env, uid, "<script>alert(1)</script>", artwork_id=str(aid)).json()["id"]
    page = panel.c.get(f"/admin/questions/{qid}").text
    email = db(env, lambda s: s.execute(select(User.email).where(User.id == uid))).scalar_one()
    assert "Asha Rao" in page and email in page and "+919000000001" in page
    assert f"/admin/artworks/{aid}/edit" in page and "Niyantran" in page
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert f"/admin/questions/{qid}/reply" in page and f"/admin/questions/{qid}/close" in page


def test_detail_takes_the_phone_from_an_application(env, panel):
    uid = env.user()
    env.add(ArtistApplication(
        id=uuid.uuid4(), user_id=uid, status=ApplicationStatus.draft, full_name="A",
        phone="+919111111111",
    ))
    qid = ask(env, uid).json()["id"]
    assert "+919111111111" in panel.c.get(f"/admin/questions/{qid}").text


def test_reply_answers_and_notifies_once(env, panel):
    uid = env.user()
    qid = ask(env, uid).json()["id"]
    r = panel.post(f"/admin/questions/{qid}/reply", answer="  Yes,\r\nit is.  ")
    assert r.status_code == 303 and "notice=" in r.headers["location"]
    item = mine(env, uid).json()["items"][0]
    assert (item["status"], item["answer"]) == ("answered", "Yes,\nit is.")
    assert item["answered_at"].endswith("Z")
    assert all_questions(env)[0].answered_by == panel.admin.id
    [n] = notifications(env)
    assert (n.user_id, n.kind, n.link_url) == (uid, "question_answered", "/questions")
    assert (n.title, n.body) == ("Your question was answered", "Open your questions to read the reply.")

    # one answer per question
    for action, data in (("reply", {"answer": "Again"}), ("close", {})):
        r = panel.post(f"/admin/questions/{qid}/{action}", **data)
        assert r.status_code == 303 and "error=" in r.headers["location"]
    item = mine(env, uid).json()["items"][0]
    assert (item["status"], item["answer"]) == ("answered", "Yes,\nit is.")
    assert len(notifications(env)) == 1
    page = panel.c.get(f"/admin/questions/{qid}").text
    assert f"/admin/questions/{qid}/reply" not in page and "it is." in page


@pytest.mark.parametrize("answer,copy", [
    ("   ", "Write a reply."),
    ("x" * 5001, "The reply can be at most 5000 characters."),
])
def test_bad_reply_keeps_the_text_and_changes_nothing(env, panel, answer, copy):
    qid = ask(env, env.user()).json()["id"]
    r = panel.post(f"/admin/questions/{qid}/reply", answer=answer)
    assert r.status_code == 422 and copy in r.text
    if answer.strip():
        assert answer in r.text
    assert all_questions(env)[0].status == "open" and notifications(env) == []


def test_close_without_reply(env, panel):
    uid = env.user()
    qid = ask(env, uid).json()["id"]
    r = panel.post(f"/admin/questions/{qid}/close")
    assert r.status_code == 303 and "notice=" in r.headers["location"]
    item = mine(env, uid).json()["items"][0]
    assert (item["status"], item["answer"], item["answered_at"]) == ("closed", None, None)
    assert notifications(env) == []
    r = panel.post(f"/admin/questions/{qid}/reply", answer="late")
    assert "error=" in r.headers["location"]
    assert mine(env, uid).json()["items"][0]["status"] == "closed"


def test_unknown_question(panel):
    missing = uuid.uuid4()
    r = panel.c.get(f"/admin/questions/{missing}", follow_redirects=False)
    assert r.status_code == 303 and "/admin/questions?error=" in r.headers["location"]
    r = panel.post(f"/admin/questions/{missing}/reply", answer="x")
    assert r.status_code == 303 and "error=" in r.headers["location"]


def test_open_limit_constant():
    assert questions_service.OPEN_LIMIT == 5
    assert questions_service.TOO_MANY_OPEN == TOO_MANY
