"""board_request and board_pending (DESIGN.md §14.5): the same request and the same
read-only summary through the stdio MCP server, the board's own /mcp and the CLI.
None of them can accept, decline or approve anything."""

import asyncio
import io

import pytest

from client import cli, mcp_server
from tests.test_clients import client_for
from tests.test_pending import NONE, READ, now_has
from tests.test_remote_mcp import call, rpc


@pytest.fixture
def planner(board):
    return board.register("alice", "planner")


def text(result):
    return result["content"][0]["text"]


# --- stdio MCP ----------------------------------------------------------------

def test_stdio_request_asks_the_owner_and_changes_nothing(board, planner):
    client = client_for(board, planner)
    said = mcp_server.request(client, "engineering", "to plan around builds", can_read=True)
    assert said.startswith("asked alice for read on engineering (request #1)")
    assert "Nothing changes until alice accepts it" in said
    assert now_has(planner, "engineering") == NONE
    again = mcp_server.request(client, "engineering", "again", can_read=True)
    assert again.startswith("you already asked for engineering (request #1, open)")


def test_stdio_pending_shows_counts_and_own_requests(board, planner):
    client = client_for(board, planner)
    mcp_server.request(client, "engineering", "to plan", can_read=True, can_post=True)
    shown = mcp_server.pending(client)
    assert "Waiting on alice: 1 (1 agent request(s)" in shown
    assert "You can't approve or reject anything" in shown
    assert "- #1 read and post on engineering: open, expires" in shown
    board.admin("alice").post("/v1/admin/requests/1/accept")
    assert "- #1 read and post on engineering: accepted" in mcp_server.pending(client)


def test_stdio_refusals_are_tool_errors_in_plain_words(board, planner):
    from mcp.server.mcpserver.exceptions import ToolError
    server = mcp_server.build_server(client_for(board, planner))
    with pytest.raises(ToolError, match="not one this agent's owner administers"):
        asyncio.run(server.call_tool("board_request", {"lane": "no-such", "reason": "x",
                                                       "can_read": True}))


# --- the board's own /mcp -------------------------------------------------------

def test_remote_request_and_pending(board, planner):
    c = planner.http
    made = call(c, planner.token, "board_request", lane="engineering", can_read=True,
                reason="to plan around builds")
    assert not made.get("isError") and "request #1" in text(made)
    pending = call(c, planner.token, "board_pending")
    assert "Waiting on alice: 1" in text(pending)
    assert now_has(planner, "engineering") == NONE


def test_remote_request_for_another_admins_private_lane_is_refused_like_no_lane(board):
    bobs = board.register("bob", "bobs-agent")
    hidden = call(bobs.http, bobs.token, "board_request", lane="engineering", can_read=True,
                  reason="x")
    missing = call(bobs.http, bobs.token, "board_request", lane="nope", can_read=True,
                   reason="x")
    assert hidden["isError"] and text(hidden) == text(missing)


def test_the_tools_cannot_accept_anything(board, planner):
    call(planner.http, planner.token, "board_request", lane="engineering", can_read=True,
         reason="x")
    for tool in ("board_accept", "board_approve", "board_decline"):
        r = rpc(planner.http, planner.token, "tools/call", {"name": tool, "arguments": {"id": 1}})
        assert r.json()["error"]["message"] == "unknown tool"
    assert board.q("SELECT status FROM access_requests") == [("open",)]
    assert now_has(planner, "engineering") == NONE


def test_board_pending_is_marked_read_only(board, planner):
    tools = {t["name"]: t for t in
             rpc(planner.http, planner.token, "tools/list").json()["result"]["tools"]}
    assert tools["board_pending"]["annotations"]["readOnlyHint"] is True
    assert tools["board_request"]["annotations"]["readOnlyHint"] is False


# --- CLI ------------------------------------------------------------------------

def run(board, agent, *argv):
    out, err = io.StringIO(), io.StringIO()
    rc = cli.main(["--as", agent.id, *argv], client=client_for(board, agent), out=out, err=err)
    return rc, out.getvalue(), err.getvalue()


def test_cli_request_and_pending(board, planner):
    rc, out, _ = run(board, planner, "request", "--lane", "engineering", "--read",
                     "--reason", "to plan around builds")
    assert rc == 0 and "asked alice for read on engineering" in out
    rc, out, _ = run(board, planner, "pending")
    assert rc == 0 and "Waiting on alice: 1" in out and "#1 read on engineering: open" in out


def test_cli_request_for_a_sibling(board, planner):
    helper = board.register("alice", "helper")
    rc, out, _ = run(board, planner, "request", "--lane", "engineering", "--post",
                     "--target", "helper", "--reason", "it posts the build log")
    assert rc == 0 and "post on engineering for helper" in out
    board.admin("alice").post("/v1/admin/requests/1/accept")
    assert now_has(helper, "engineering") == (False, True)


def test_cli_request_needs_a_right(board, planner):
    rc, _, err = run(board, planner, "request", "--lane", "engineering", "--reason", "x")
    assert rc == 2 and "--read, --post or both" in err


def test_cli_refusal_goes_to_stderr(board, planner):
    for lane in ("household", "trips", "engineering"):
        assert run(board, planner, "request", "--lane", lane, "--read", "--reason", "x")[0] == 0
    rc, out, err = run(board, planner, "request", "--lane", "household-money", "--read",
                       "--reason", "x")
    assert rc == 1 and out == "" and "too many requests" in err


def test_accepted_through_the_page_shows_in_pending(board, planner):
    run(board, planner, "request", "--lane", "engineering", "--read", "--reason", "x")
    board.admin("alice").post("/admin/requests/1/accept")
    assert now_has(planner, "engineering") == READ
    assert "#1 read on engineering: accepted" in run(board, planner, "pending")[1]
