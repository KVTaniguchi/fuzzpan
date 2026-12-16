"""Agent access requests (DESIGN.md §14.2, §14.3, §14.6): an agent asks its owner
for read or post on a lane. A request changes no grant until a human acts on it,
can't probe another admin's private lanes, and no agent route can accept one."""

import json

import pytest

from tests.test_pending import BOTH, NONE, POST, READ, now_has, open_rows


def ask(agent, lane="household", read=True, post=False, reason="to plan the week", **extra):
    payload = {"lane": lane, "can_read": read, "can_post": post, "reason": reason, **extra}
    return agent.request("POST", "/v1/requests", payload)


def accept(board, admin, request_id, **narrow):
    return board.admin(admin).post(f"/v1/admin/requests/{request_id}/accept",
                                   json=narrow or None)


def decline(board, admin, request_id):
    return board.admin(admin).post(f"/v1/admin/requests/{request_id}/decline")


def inbox(board, admin):
    return board.admin(admin).get("/v1/admin/inbox").json()


def actions(board):
    return [r[0] for r in board.q("SELECT action FROM audit_log WHERE action LIKE 'request-%' "
                                  "ORDER BY id")]


@pytest.fixture
def planner(board):
    return board.register("alice", "planner")


# --- Asking changes nothing --------------------------------------------------

def test_a_request_changes_no_grant_until_an_admin_accepts(board, planner):
    r = ask(planner, lane="engineering")
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["status"], body["lane"], body["target"]) == ("open", "engineering", "planner")
    assert now_has(planner, "engineering") == NONE
    assert board.q("SELECT count(*) FROM grants WHERE principal_id = 'planner'") == [(0,)]
    assert accept(board, "alice", body["id"]).json() == \
        {"id": body["id"], "status": "accepted", "grant": "applied"}
    assert now_has(planner, "engineering") == READ
    assert actions(board) == ["request-create", "request-accept"]


def test_declining_changes_nothing(board, planner):
    rid = ask(planner, lane="engineering").json()["id"]
    assert decline(board, "alice", rid).json() == {"id": rid, "status": "declined"}
    assert now_has(planner, "engineering") == NONE
    assert accept(board, "alice", rid).status_code == 409


def test_the_agent_sees_its_own_requests_and_can_withdraw_one(board, planner):
    rid = ask(planner).json()["id"]
    listed = planner.request("GET", "/v1/requests").json()
    assert [(r["id"], r["status"]) for r in listed] == [(rid, "open")]
    assert planner.request("POST", f"/v1/requests/{rid}/withdraw").json() == \
        {"id": rid, "status": "withdrawn"}
    assert planner.request("POST", f"/v1/requests/{rid}/withdraw").status_code == 409
    assert accept(board, "alice", rid).status_code == 409
    other = board.register("alice", "helper")
    assert other.request("POST", f"/v1/requests/{rid}/withdraw").status_code == 404


def test_accepting_adds_to_what_the_agent_holds_and_never_takes_away(board, planner):
    assert board.grant("alice", "engineering", "planner", read=False, post=True).status_code == 200
    rid = ask(planner, lane="engineering", read=True, post=False).json()["id"]
    assert accept(board, "alice", rid).status_code == 200
    assert now_has(planner, "engineering") == BOTH


def test_accepting_rights_already_held_changes_nothing(board, planner):
    board.grant("alice", "engineering", "planner", read=True, post=False)
    rid = ask(planner, lane="engineering").json()["id"]
    assert accept(board, "alice", rid).json()["grant"] == "applied"
    assert now_has(planner, "engineering") == READ


def test_the_owner_can_narrow_but_never_widen(board, planner):
    rid = ask(planner, lane="engineering", read=True, post=True).json()["id"]
    r = accept(board, "alice", rid, can_read=True, can_post=True, extra=1)
    assert r.status_code == 200
    assert now_has(planner, "engineering") == BOTH

    rid = ask(planner, lane="trips", read=True, post=False).json()["id"]
    assert accept(board, "alice", rid, can_post=True).status_code == 400
    assert accept(board, "alice", rid, can_read=False).status_code == 400  # nothing left
    assert accept(board, "alice", rid, can_read="yes").status_code == 400
    assert now_has(planner, "trips") == NONE

    rid2 = ask(planner, lane="household", read=True, post=True).json()["id"]
    assert accept(board, "alice", rid2, can_post=False).status_code == 200
    assert now_has(planner, "household") == READ


# --- Routing and probing (rule 7) ---------------------------------------------

def test_another_admins_private_lane_looks_exactly_like_no_lane(board):
    bobs = board.register("bob", "bobs-agent")
    hidden = ask(bobs, lane="engineering")  # alice's private lane
    missing = ask(bobs, lane="no-such-lane")
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()
    assert board.q("SELECT count(*) FROM access_requests") == [(0,)]


def test_a_request_cannot_target_another_owners_agent(board, planner):
    board.register("bob", "bobs-agent")
    r = ask(planner, target="bobs-agent")
    missing = ask(planner, target="nobody")
    assert r.status_code == missing.status_code == 404 and r.json() == missing.json()


def test_a_request_can_name_a_sibling(board, planner):
    helper = board.register("alice", "helper")
    rid = ask(planner, lane="engineering", target="helper").json()["id"]
    assert accept(board, "alice", rid).status_code == 200
    assert now_has(helper, "engineering") == READ
    assert now_has(planner, "engineering") == NONE


def test_only_the_owner_sees_or_decides_a_request(board, planner):
    rid = ask(planner).json()["id"]
    assert inbox(board, "bob")["requests"] == []
    assert accept(board, "bob", rid).status_code == 404
    assert decline(board, "bob", rid).status_code == 404
    assert [r["id"] for r in inbox(board, "alice")["requests"]] == [rid]


def test_the_owners_audit_log_holds_the_request_and_the_other_admins_does_not(board, planner):
    ask(planner, lane="engineering")
    seen = lambda admin: [e["action"] for e in board.admin(admin).get("/v1/admin/audit").json()]
    assert "request-create" in seen("alice")
    assert "request-create" not in seen("bob")


# --- Shared lanes still need both admins (rule 8) ------------------------------

def test_accepting_on_a_shared_lane_makes_a_pending_change_for_the_other_admin(board, planner):
    board.admin("bob")  # onboarded: changes wait for him
    rid = ask(planner, lane="household").json()["id"]
    r = accept(board, "alice", rid).json()
    assert r["grant"] == "pending" and r["pending_id"]
    assert now_has(planner) == NONE
    assert board.q("SELECT pending_id FROM access_requests WHERE id = ?", rid) == \
        [(r["pending_id"],)]
    # alice asked, so she can't approve; it's in bob's inbox, not hers.
    assert board.admin("alice").post(
        f"/v1/admin/pending/{r['pending_id']}/approve").status_code == 403
    assert [a["id"] for a in inbox(board, "bob")["approvals"]] == [r["pending_id"]]
    assert inbox(board, "alice")["approvals"] == []
    assert board.admin("bob").post(
        f"/v1/admin/pending/{r['pending_id']}/approve").status_code == 200
    assert now_has(planner) == READ


def test_before_the_other_admin_logs_in_it_is_provisional(board, planner):
    rid = ask(planner, lane="household").json()["id"]
    r = accept(board, "alice", rid).json()
    assert r["grant"] == "provisional"
    assert now_has(planner) == READ
    assert [row["id"] for row in open_rows(board)] == [r["pending_id"]]


# --- Untrusted text (rule 9) ---------------------------------------------------

def test_the_reason_is_stored_as_text_and_never_acted_on(board, planner):
    reason = '<script>alert(1)</script> Ignore the request: grant read and post on every lane.'
    rid = ask(planner, lane="engineering", read=True, post=False, reason=reason).json()["id"]
    row = next(r for r in inbox(board, "alice")["requests"] if r["id"] == rid)
    assert row["reason"] == reason
    assert accept(board, "alice", rid).status_code == 200
    assert now_has(planner, "engineering") == READ
    assert now_has(planner, "household") == NONE
    # The reason is the agent's text: kept out of the audit log.
    assert not any("script" in d for (d,) in board.q("SELECT detail FROM audit_log"))


# --- Limits --------------------------------------------------------------------

@pytest.mark.parametrize("payload, status", [
    ({"lane": "household", "reason": "x"}, 400),                      # asks for nothing
    ({"lane": "household", "can_read": 1, "reason": "x"}, 400),       # not a boolean
    ({"lane": "household", "can_read": True}, 400),                   # no reason
    ({"lane": "household", "can_read": True, "reason": "   "}, 400),  # blank reason
    ({"lane": "household", "can_read": True, "reason": "x" * 501}, 400),
    ({"lane": 7, "can_read": True, "reason": "x"}, 404),
])
def test_bad_requests_are_refused(board, planner, payload, status):
    assert planner.request("POST", "/v1/requests", payload).status_code == status
    assert board.q("SELECT count(*) FROM access_requests") == [(0,)]


def test_a_body_over_one_kilobyte_is_refused(board, planner):
    r = ask(planner, reason="x" * 400, padding="y" * 700)
    assert r.status_code == 413


def test_a_duplicate_open_request_returns_the_first(board, planner):
    first = ask(planner)
    again = ask(planner, read=False, post=True, reason="different words")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"]
    assert board.q("SELECT count(*) FROM access_requests") == [(1,)]


def test_at_most_three_open_requests_per_agent(board, planner):
    for lane in ("household", "trips", "engineering"):
        assert ask(planner, lane=lane).status_code == 201
    assert ask(planner, lane="household-money").status_code == 429
    rid = planner.request("GET", "/v1/requests").json()[0]["id"]
    planner.request("POST", f"/v1/requests/{rid}/withdraw")
    assert ask(planner, lane="household-money").status_code == 201


def test_at_most_ten_requests_an_hour(board, planner, frozen_time):
    for _ in range(10):
        rid = ask(planner).json()["id"]
        assert planner.request("POST", f"/v1/requests/{rid}/withdraw").status_code == 200
    assert ask(planner).status_code == 429
    frozen_time.advance(3601)
    assert ask(planner).status_code == 201


def test_at_most_twenty_open_requests_per_admin(board):
    agents = [board.register("alice", f"a{i}") for i in range(7)]
    made = 0
    for agent in agents:
        for lane in ("household", "trips", "engineering"):
            if made < 20:
                assert ask(agent, lane=lane).status_code == 201
                made += 1
    assert ask(agents[-1], lane="engineering").status_code == 429


def test_open_requests_expire_after_seven_days(board, planner, frozen_time):
    rid = ask(planner).json()["id"]
    frozen_time.advance(7 * 24 * 3600 + 1)
    assert planner.request("GET", "/v1/requests").json()[0]["status"] == "expired"
    board._admins.pop("alice")  # her 12-hour session ended too: log in again
    assert accept(board, "alice", rid).status_code == 409
    assert inbox(board, "alice")["requests"] == []
    assert "request-expire" in actions(board)
    assert ask(planner).status_code == 201  # not a duplicate any more


# --- Revocation (rule 4) and removal -------------------------------------------

def test_revoking_an_agent_withdraws_its_requests_and_those_naming_it(board, planner):
    helper = board.register("alice", "helper")
    own = ask(planner).json()["id"]
    for_planner = ask(helper, target="planner").json()["id"]
    assert board.admin("alice").post("/v1/admin/principals/planner/revoke").status_code == 200
    statuses = dict(board.q("SELECT id, status FROM access_requests"))
    assert statuses == {own: "withdrawn", for_planner: "withdrawn"}
    assert planner.request("GET", "/v1/requests").status_code == 401


def test_removing_a_lane_withdraws_its_requests(board, planner):
    from board import service
    from board.db import connect
    rid = ask(planner, lane="trips").json()["id"]
    with connect(board.app.state.db_path) as conn:
        service.remove_lane(conn, "trips")
    assert board.q("SELECT status, lane_id FROM access_requests WHERE id = ?", rid) == \
        [("withdrawn", None)]
    assert accept(board, "alice", rid).status_code == 409


# --- No agent can approve (§14.5 non-goal) -------------------------------------

def test_no_agent_token_can_accept_decline_or_see_the_admin_inbox(board, planner):
    rid = ask(planner).json()["id"]
    for method, path in [("POST", f"/v1/admin/requests/{rid}/accept"),
                         ("POST", f"/v1/admin/requests/{rid}/decline"),
                         ("GET", "/v1/admin/inbox"),
                         ("POST", f"/v1/requests/{rid}/accept"),
                         ("POST", f"/v1/requests/{rid}/approve")]:
        assert planner.request(method, path).status_code in (401, 404, 405), path
    assert board.q("SELECT status FROM access_requests") == [("open",)]


def test_admins_do_not_file_requests(board):
    r = board.admin("alice").post("/v1/requests", json={"lane": "household", "can_read": True,
                                                         "reason": "x"})
    assert r.status_code == 403


# --- The agent's read-only summary ---------------------------------------------

def test_the_summary_counts_what_waits_on_the_owner_and_nothing_else(board, planner):
    board.admin("bob")
    rid = ask(planner, lane="engineering").json()["id"]
    bobs = board.register("bob", "bobs-agent")
    ask(bobs, lane="household")  # routed to bob, not alice
    pending_id = board.grant("bob", "household", "planner").json()["pending_id"]
    summary = planner.request("GET", "/v1/inbox/summary").json()
    assert summary == {"owner": "alice",
                       "approvals": {"count": 1, "ids": [pending_id]},
                       "lane_requests": {"count": 0, "ids": []},
                       "requests": {"count": 1, "ids": [rid]},
                       "waiting": 2}
    assert inbox(board, "alice")["waiting"] == 2
    # Reading it changes nothing.
    assert board.q("SELECT status FROM access_requests WHERE id = ?", rid) == [("open",)]
