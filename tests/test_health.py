"""Board health (decisions/0015): checks, refusals and open questions, each
admin seeing only their own agents."""

import html as htmllib

from board import service
from tests.test_remote_mcp import rpc


def checks(board, agent_id):
    return board.q("SELECT reads, full_reads FROM agent_checks WHERE agent_id = ? "
                   "ORDER BY id", agent_id)


def refusals(board, agent_id):
    return board.q("SELECT action, lane_id, status, reason FROM agent_refusals "
                   "WHERE agent_id = ? ORDER BY id", agent_id)


def lane_id(board, slug):
    return board.q("SELECT id FROM lanes WHERE slug = ?", slug)[0][0]


def health(board, admin):
    r = board.admin(admin).get("/admin/health")
    assert r.status_code == 200, r.text
    return htmllib.unescape(r.text)


# --- Checks ------------------------------------------------------------------

def test_reads_close_together_are_one_check(board):
    a = board.agent("alice", "helper", "household", "trips")
    assert a.read("household").status_code == 200
    board.clock.advance(300)
    assert a.read("trips", since=0).status_code == 200
    assert checks(board, "helper") == [(2, 1)]


def test_a_gap_of_more_than_ten_minutes_starts_a_new_check(board):
    a = board.agent("alice", "helper", "household")
    a.read("household", since=0)
    board.clock.advance(601)
    a.read("household", since=0)
    assert checks(board, "helper") == [(1, 0), (1, 0)]


def test_mcp_reads_count_too(board):
    a = board.agent("alice", "helper", "household")
    r = rpc(a.http, a.token, "tools/call",
            {"name": "board_read_lane", "arguments": {"lane": "household"}})
    assert r.status_code == 200 and "isError" not in r.json()["result"]
    assert checks(board, "helper") == [(1, 1)]


def test_admins_reading_are_not_counted(board):
    board.admin("alice").get("/v1/lanes/household/posts")
    assert board.q("SELECT COUNT(*) FROM agent_checks") == [(0,)]


# --- Refusals ----------------------------------------------------------------

def test_a_refused_post_is_recorded_without_its_body(board):
    a = board.agent("alice", "helper")
    board.grant("alice", "household", "helper", read=True, post=False)
    r = a.post("household", "secret plans")
    assert r.status_code == 403
    assert refusals(board, "helper") == [
        ("post", lane_id(board, "household"), 403, "no publish right on this lane")]
    assert board.q("SELECT COUNT(*) FROM agent_refusals WHERE reason LIKE '%secret%'") == [(0,)]


def test_a_refused_mcp_call_is_recorded(board):
    a = board.agent("alice", "helper")
    board.grant("alice", "household", "helper", read=True, post=False)
    r = rpc(a.http, a.token, "tools/call",
            {"name": "board_post", "arguments": {"lane": "household", "body": "hi"}})
    assert r.json()["result"]["isError"] is True
    [(action, _, status, _)] = refusals(board, "helper")
    assert (action, status) == ("post", 403)


def test_an_unknown_lane_is_recorded_without_a_lane(board):
    a = board.agent("alice", "helper")
    assert a.read("no-such-lane").status_code == 404
    [(action, lane, status, _)] = refusals(board, "helper")
    assert (action, lane, status) == ("read", None, 404)


def test_a_bad_token_names_no_agent_and_is_not_recorded(board):
    r = board.anon().get("/v1/lanes/household/posts",
                         headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert board.q("SELECT COUNT(*) FROM agent_refusals") == [(0,)]


def test_successful_requests_are_not_refusals(board):
    a = board.agent("alice", "helper", "household")
    assert a.post("household", "hello").status_code == 201
    assert refusals(board, "helper") == []


def test_rows_older_than_thirty_days_are_dropped(board):
    a = board.agent("alice", "helper", "household")
    a.read("household")
    a.read("nope")
    board.clock.advance(31 * 86400)
    a.read("household")
    a.read("nope")
    assert len(checks(board, "helper")) == 1
    assert len(refusals(board, "helper")) == 1


# --- The page ----------------------------------------------------------------

def test_the_admin_page_links_to_health(board):
    assert 'href="/admin/health"' in board.admin("alice").get("/admin").text


def test_health_needs_a_login(board):
    r = board.anon().get("/admin/health", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_an_agent_that_never_read_says_so(board):
    board.agent("alice", "helper", "household")
    page = health(board, "alice")
    assert "helper" in page and "Never read" in page


def test_each_admin_sees_only_their_own_agents(board):
    a = board.agent("alice", "alice-bot", "household")
    a.read("household")
    a.read("nope")
    page = health(board, "bob")
    assert "alice-bot" not in page


def test_refusals_are_grouped_and_counted(board):
    a = board.agent("alice", "helper")
    board.grant("alice", "household", "helper", read=True, post=False)
    for _ in range(3):
        a.post("household", "hi")
    page = health(board, "alice")
    assert "no publish right on this lane" in page and "×3" in page


def test_a_refusal_never_names_a_lane_the_admin_cannot_see(board):
    a = board.agent("bob", "bob-bot")
    assert a.read("alice-money").status_code in (403, 404)
    assert refusals(board, "bob-bot")
    assert "alice-money" not in health(board, "bob")


def test_refusal_messages_are_escaped(board):
    a = board.agent("alice", "helper", "household")
    a.post("household", "q?", purpose="question", for_=["<b>x</b>"], why="w")
    raw = board.admin("alice").get("/admin/health").text
    assert "<b>x</b>" not in raw and "&lt;b&gt;x&lt;/b&gt;" in raw


def test_open_questions_are_listed_and_answered_ones_are_not(board):
    asker = board.agent("alice", "asker", "household")
    open_q = asker.post("household", "first?", purpose="question", for_=["bob"],
                        why="need it", reply_by="2020-01-01").json()["id"]
    done = asker.post("household", "second?", purpose="question", for_=["bob"],
                      why="need it").json()["id"]
    board.admin("bob").post("/v1/lanes/household/posts",
                            json={"body": "yes", "purpose": "answer", "reply_to": done})
    page = health(board, "alice")
    assert f'data-question="{open_q}"' in page and "overdue" in page
    assert f'data-question="{done}"' not in page
    assert "first?" not in page  # no bodies on this page


def test_open_questions_in_another_admins_private_lane_are_hidden(board):
    a = board.agent("alice", "asker", "engineering")
    board.agent("alice", "reader", "engineering")
    qid = a.post("engineering", "q?", purpose="question", for_=["reader"],
                 why="w").json()["id"]
    assert f'data-question="{qid}"' in health(board, "alice")
    assert f'data-question="{qid}"' not in health(board, "bob")


# --- Rhythm ------------------------------------------------------------------

def test_usual_gap_and_quieter_than_usual(board):
    a = board.agent("alice", "helper", "household")
    for _ in range(4):
        a.read("household", since=0)
        board.clock.advance(3600)
    with service.connect(board.app.state.db_path) as conn:
        alice = service.Caller("alice", "human", "alice")
        [row] = service.health_summary(conn, alice)["agents"]
    assert row["usual_gap"] == 3600 and row["quiet"] is False
    assert row["since_share"] == 1.0
    board.clock.advance(6 * 3600)
    with service.connect(board.app.state.db_path) as conn:
        [row] = service.health_summary(conn, alice)["agents"]
    assert row["quiet"] is True
