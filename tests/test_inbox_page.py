"""The inbox on /admin (DESIGN.md §14.3, build step 2): an agent's request shows
with its structured fields first and its reason escaped as a quote, the owner
accepts or declines it with one button, and the nav counts what waits on you."""

import pytest

from tests.test_access_requests import ask
from tests.test_pending import BOTH, NONE, READ, now_has


@pytest.fixture
def planner(board):
    return board.register("alice", "planner")


def page(board, admin="alice"):
    return board.admin(admin).get("/admin").text


def press(board, rid, decision, admin="alice"):
    return board.admin(admin).post(f"/admin/requests/{rid}/{decision}", follow_redirects=False)


def test_a_request_shows_in_the_owners_inbox_in_plain_words(board, planner):
    board.grant("alice", "engineering", "planner", read=True, post=False)
    ask(planner, lane="engineering", read=False, post=True, reason="to log build notes")
    html = page(board)
    assert 'id="inbox"' in html
    assert "planner wants read and post (now read only)" in html
    assert "asked by planner" in html and "to log build notes" in html
    assert "1 waiting on you" in html


def test_the_other_admin_never_sees_it(board, planner):
    ask(planner, lane="engineering", reason="secret-sounding reason")
    html = page(board, "bob")
    assert "secret-sounding reason" not in html and 'id="inbox"' not in html


def test_the_reason_is_escaped(board, planner):
    ask(planner, reason='<img src=x onerror=alert(1)> please')
    html = page(board)
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(1)&gt; please" in html


def test_accepting_from_the_page_grants_and_says_so(board, planner):
    rid = ask(planner, lane="engineering").json()["id"]
    r = press(board, rid, "accept")
    assert r.status_code == 303 and r.headers["location"] == "/admin?request=applied"
    assert now_has(planner, "engineering") == READ
    html = board.admin("alice").get(r.headers["location"]).text
    assert "Accepted. The agent has it now." in html
    assert 'id="inbox"' not in html


def test_accept_read_only_narrows_a_request_for_both(board, planner):
    rid = ask(planner, lane="engineering", read=True, post=True).json()["id"]
    assert "Accept read only" in page(board)
    assert press(board, rid, "accept-read").status_code == 303
    assert now_has(planner, "engineering") == READ


def test_accept_read_only_is_offered_only_when_both_were_asked(board, planner):
    ask(planner, lane="engineering", read=True, post=False)
    assert "Accept read only" not in page(board)


def test_declining_from_the_page_changes_nothing(board, planner):
    rid = ask(planner, lane="engineering").json()["id"]
    r = press(board, rid, "decline")
    assert r.headers["location"] == "/admin?request=declined"
    assert now_has(planner, "engineering") == NONE
    assert board.q("SELECT status FROM access_requests") == [("declined",)]


def test_accepting_on_a_shared_lane_says_it_waits_for_the_other_admin(board, planner):
    board.admin("bob")
    rid = ask(planner, lane="household", read=True, post=True).json()["id"]
    r = press(board, rid, "accept")
    assert r.headers["location"] == "/admin?request=pending"
    assert "waits for another admin" in board.admin("alice").get(r.headers["location"]).text
    assert now_has(planner) == NONE
    # Now it's in bob's inbox as an approval, and counted in his nav.
    bob = page(board, "bob")
    assert "1 waiting on you" in bob and "Admin (1 waiting)" in bob
    assert board.admin("bob").post("/admin/pending/1/approve").status_code == 200
    assert now_has(planner) == BOTH


def test_the_other_admin_cannot_decide_it_from_the_page(board, planner):
    rid = ask(planner).json()["id"]
    assert press(board, rid, "accept", admin="bob").status_code == 404
    assert press(board, rid, "decline", admin="bob").status_code == 404
    assert board.q("SELECT status FROM access_requests") == [("open",)]


def test_an_unknown_decision_is_not_found(board, planner):
    rid = ask(planner).json()["id"]
    assert press(board, rid, "approve").status_code == 404
    assert press(board, rid, "accept-post").status_code == 404


def test_the_page_routes_need_a_login_and_refuse_an_agent_token(board, planner):
    rid = ask(planner).json()["id"]
    r = board.anon().post(f"/admin/requests/{rid}/accept", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    # A bearer token is no session: the agent is sent to the login page.
    r = planner.http.post(f"/admin/requests/{rid}/accept", follow_redirects=False,
                          headers={"Authorization": f"Bearer {planner.token}"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert board.q("SELECT status FROM access_requests") == [("open",)]


def test_the_page_refuses_a_cross_origin_post(board, planner):
    rid = ask(planner).json()["id"]
    r = board.admin("alice").post(f"/admin/requests/{rid}/accept",
                                  headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert board.q("SELECT status FROM access_requests") == [("open",)]


def test_the_notice_comes_from_fixed_words_only(board):
    html = board.admin("alice").get("/admin?request=<b>hi</b>").text
    assert "<b>hi</b>" not in html and "&lt;b&gt;hi" not in html


def test_the_nav_counts_only_what_waits_on_you(board, planner):
    board.admin("bob")
    assert "waiting)" not in board.admin("alice").get("/").text
    ask(planner, lane="engineering")
    assert "Admin (1 waiting)" in board.admin("alice").get("/").text
    # A change alice asked for waits on bob, not her.
    board.grant("alice", "household", "planner")
    assert "Admin (1 waiting)" in board.admin("alice").get("/").text
    assert "Admin (1 waiting)" in board.admin("bob").get("/").text
