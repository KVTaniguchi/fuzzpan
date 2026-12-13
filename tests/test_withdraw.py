"""An admin withdraws their own open shared-lane request (decisions/0016). Only the
admin who asked can, a withdrawal only ever takes rights away, and a closed
request can't be withdrawn."""

import json

import pytest

from tests.conftest import slugs
from tests.test_lane_creation import allow, make, onboard
from tests.test_pending import BOTH, NONE, READ, now_has, open_rows, set_rights, statuses


@pytest.fixture
def agent(board):
    return board.register("alice", "planner")


def withdraw(board, admin, pending_id):
    return board.admin(admin).post(f"/v1/admin/pending/{pending_id}/withdraw")


def withdraw_lane(board, admin, request_id):
    return board.admin(admin).post(f"/v1/admin/lane-requests/{request_id}/withdraw")


def audit(board, action):
    return [(actor, scope, json.loads(detail)) for actor, scope, detail in
            board.q("SELECT actor, scope, detail FROM audit_log WHERE action = ? ORDER BY id",
                    action)]


# --- Shared-lane changes ----------------------------------------------------

def test_withdrawing_a_pending_change_changes_nothing_and_closes_it(board, agent):
    board.admin("bob")
    pid = set_rights(board, "alice", READ)["pending_id"]
    assert now_has(agent) == NONE
    r = withdraw(board, "alice", pid)
    assert r.status_code == 200 and r.json() == {"id": pid, "status": "withdrawn"}
    assert now_has(agent) == NONE
    assert open_rows(board) == [] and statuses(board) == ["rejected"]
    assert board.q("SELECT resolved_by FROM pending WHERE id = ?", pid) == [("alice",)]
    assert audit(board, "withdrawn") == [("alice", "shared", {"pending_id": pid})]


def test_withdrawing_a_provisional_change_takes_its_rights_back(board, agent):
    pid = set_rights(board, "alice", READ)["pending_id"]
    assert now_has(agent) == READ  # provisional: in effect until bob decides
    board.admin("bob")
    assert withdraw(board, "alice", pid).status_code == 200
    assert now_has(agent) == NONE
    assert open_rows(board) == []


def test_withdrawing_an_earlier_provisional_change_leaves_later_ones_for_bob(board, agent):
    first = set_rights(board, "alice", READ)["pending_id"]
    second = set_rights(board, "alice", BOTH)["pending_id"]
    board.admin("bob")
    assert withdraw(board, "alice", first).status_code == 200
    assert now_has(agent) == NONE
    row = next(r for r in open_rows(board) if r["id"] == second)
    assert (row["status"], row["after"]) == ("pending", list(BOTH))


def test_only_the_admin_who_asked_can_withdraw_a_change(board, agent):
    board.admin("bob")
    pid = set_rights(board, "alice", READ)["pending_id"]
    r = withdraw(board, "bob", pid)
    assert r.status_code == 403 and "only the admin who asked" in r.json()["error"]
    assert [row["id"] for row in open_rows(board)] == [pid]


def test_a_closed_or_unknown_change_cannot_be_withdrawn(board, agent):
    board.admin("bob")
    pid = set_rights(board, "alice", READ)["pending_id"]
    assert board.admin("bob").post(f"/v1/admin/pending/{pid}/approve").status_code == 200
    assert withdraw(board, "alice", pid).status_code == 404
    assert now_has(agent) == READ
    assert withdraw(board, "alice", 9999).status_code == 404
    assert board.admin("alice").post(f"/v1/admin/pending/{pid}/cancel").status_code == 404


def test_an_agent_cannot_withdraw(board, agent):
    board.admin("bob")
    pid = set_rights(board, "alice", READ)["pending_id"]
    assert agent.request("POST", f"/v1/admin/pending/{pid}/withdraw").status_code in (401, 403)
    assert [row["id"] for row in open_rows(board)] == [pid]


# --- Lane requests ----------------------------------------------------------

@pytest.fixture
def builder(board):
    agent = board.register("alice", "builder")
    assert allow(board, "alice", "builder").status_code == 200
    return agent


def test_withdrawing_a_pending_lane_request_frees_the_slug(board, builder):
    onboard(board, "alice", "bob")
    rid = make(builder, "chores", shared=True).json()["request_id"]
    r = withdraw_lane(board, "alice", rid)
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"
    assert "chores" not in slugs(board.app.state.db_path)
    assert board.admin("bob").get("/v1/admin/lane-requests").json() == []
    assert board.admin("bob").post(f"/v1/admin/lane-requests/{rid}/approve").status_code == 404
    assert [(a, s) for a, s, _ in audit(board, "lane-withdrawn")] == [("alice", "shared")]
    assert make(builder, "chores", shared=True).status_code == 202


def test_an_admin_withdraws_their_own_lane_request(board):
    onboard(board, "alice", "bob")
    rid = make(board.admin("alice"), "chores", shared=True).json()["request_id"]
    assert withdraw_lane(board, "alice", rid).status_code == 200
    assert board.q("SELECT status, resolved_by FROM lane_requests WHERE id = ?", rid) == [
        ("withdrawn", "alice")]


def test_withdrawing_a_provisional_lane_request_removes_the_empty_lane(board, builder):
    onboard(board, "alice")
    make(builder, "chores", shared=True)
    rid = board.q("SELECT id FROM lane_requests")[0][0]
    assert withdraw_lane(board, "alice", rid).status_code == 200
    assert "chores" not in slugs(board.app.state.db_path)
    assert builder.read("chores").status_code == 404


def test_withdrawing_a_provisional_lane_with_posts_keeps_them_but_cuts_everyone_off(board,
                                                                                    builder):
    onboard(board, "alice")
    make(builder, "chores", shared=True)
    builder.post("chores", "a post that must not be lost")
    rid = board.q("SELECT id FROM lane_requests")[0][0]
    assert withdraw_lane(board, "alice", rid).status_code == 200
    lane_id = board.q("SELECT id FROM lanes WHERE slug = 'chores'")[0][0]
    assert board.q("SELECT count(*) FROM grants WHERE lane_id = ?", lane_id) == [(0,)]
    assert board.q("SELECT count(*) FROM posts WHERE lane_id = ?", lane_id) == [(1,)]


def test_only_the_requesters_owner_can_withdraw_a_lane_request(board, builder):
    onboard(board, "alice", "bob")
    rid = make(builder, "chores", shared=True).json()["request_id"]
    assert withdraw_lane(board, "bob", rid).status_code == 403
    assert withdraw_lane(board, "alice", 9999).status_code == 404
    assert withdraw_lane(board, "alice", rid).status_code == 200
    assert withdraw_lane(board, "alice", rid).status_code == 404


# --- Admin page -------------------------------------------------------------

def test_the_admin_page_offers_withdraw_only_to_the_admin_who_asked(board, agent, builder):
    onboard(board, "alice", "bob")
    pid = set_rights(board, "alice", READ)["pending_id"]
    rid = make(builder, "chores", shared=True).json()["request_id"]
    alice = board.admin("alice").get("/admin").text
    assert f'action="/admin/pending/{pid}/withdraw"' in alice
    assert f'action="/admin/lane-requests/{rid}/withdraw"' in alice
    assert f'action="/admin/pending/{pid}/approve"' not in alice
    bob = board.admin("bob").get("/admin").text
    assert "/withdraw" not in bob
    assert f'action="/admin/pending/{pid}/reject"' in bob

    r = board.admin("alice").post(f"/admin/pending/{pid}/withdraw", follow_redirects=False)
    assert r.status_code == 303
    r = board.admin("alice").post(f"/admin/lane-requests/{rid}/withdraw", follow_redirects=False)
    assert r.status_code == 303
    assert open_rows(board) == []
    assert board.admin("bob").get("/v1/admin/lane-requests").json() == []
    assert board.admin("bob").post(f"/admin/pending/{pid}/withdraw").status_code == 404
