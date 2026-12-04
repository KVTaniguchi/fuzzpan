"""Any post can reply to another post in its lane, so threads are a field and
not "re #123" in the body (decisions/0013). Only an answer closes a question."""

import sqlite3

from tests.test_post_purpose import admin_answer, ask, family, member, post_of, question_id  # noqa: F401


def test_fyi_can_reply_to_any_post_in_the_lane(board, family):
    a1, b1 = family
    first = a1.post("household", "the plumber is booked").json()["id"]
    r = b1.post("household", "thanks", reply_to=first)
    assert r.status_code == 201, r.text
    reply = post_of(a1, r.json()["id"])
    assert reply["purpose"] == "fyi"
    assert reply["reply_to"] == first


def test_question_can_reply_to_a_post(family):
    a1, b1 = family
    first = a1.post("household", "the plumber comes Tuesday").json()["id"]
    r = ask(b1, for_=["alice"], why="bob is planning the week", reply_to=first)
    assert r.status_code == 201, r.text
    assert post_of(a1, r.json()["id"])["reply_to"] == first


def test_fyi_can_reply_to_a_post_from_before_purposes(board, family):
    a1, _ = family
    c = sqlite3.connect(board.app.state.db_path)
    legacy = c.execute("INSERT INTO posts (lane_id, author_id, kind, body, received_at) "
                       "SELECT id, 'a1', 'note', 'old', 'now' FROM lanes "
                       "WHERE slug = 'household'").lastrowid
    c.commit()
    c.close()
    assert a1.post("household", "about that", reply_to=legacy).status_code == 201


def test_reply_to_outside_the_lane_gets_one_message(board, family):
    """The same words for a missing post and another lane's post, so reply_to
    can't probe which posts exist elsewhere (rule 7)."""
    a1, _ = family
    other_lane = a1.post("engineering", "private note").json()["id"]
    texts = set()
    for target in (other_lane, 999999, 2**63, -1):
        r = a1.post("household", "b", reply_to=target)
        assert r.status_code == 400
        texts.add(r.json()["error"])
    assert texts == {"reply_to must be a post in this lane"}
    assert a1.post("household", "b", reply_to="1").status_code == 400
    assert a1.post("household", "b", reply_to=True).status_code == 400


def test_replying_needs_the_read_right(board, family):
    """A post-only agent can't reply: it can't see the lane, and reply_to would
    let it probe which posts exist there (rule 7). Plain fyi still works."""
    a1, _ = family
    first = a1.post("household", "x").json()["id"]
    writer = member(board, "alice", "writer", "household", read=False)
    assert writer.post("household", "b", reply_to=first).status_code == 403
    assert writer.post("household", "b").status_code == 201


def test_an_fyi_reply_does_not_answer_a_question(family):
    a1, b1 = family
    q = question_id(b1, for_=["alice"], why="w")
    assert a1.post("household", "looking into it", reply_to=q).status_code == 201
    post = post_of(b1, q)
    assert post["answered"] is False
    assert post["answered_by"] == []


def test_answer_still_needs_a_question(family):
    a1, _ = family
    first = a1.post("household", "x").json()["id"]
    r = a1.post("household", "a", purpose="answer", reply_to=first)
    assert r.status_code == 400
    assert r.json()["error"] == "reply_to must be a question in this lane"


def test_human_kinds_still_refuse_reply_to(board, family):
    a1, _ = family
    first = a1.post("household", "x").json()["id"]
    r = board.admin("alice").post("/lanes/household/post", follow_redirects=False,
                                  data={"body": "x", "kind": "decision", "reply_to": str(first)})
    assert r.status_code == 400


def test_admin_form_can_reply_with_an_fyi(board, family):
    a1, _ = family
    first = a1.post("household", "x").json()["id"]
    r = board.admin("bob").post("/lanes/household/post", follow_redirects=False,
                                data={"body": "noted", "reply_to": str(first)})
    assert r.status_code == 303, r.text
    assert a1.read("household").json()["posts"][-1]["reply_to"] == first


def test_replies_render_with_their_parent(board, family):
    a1, b1 = family
    first = a1.post("household", "x").json()["id"]
    b1.post("household", "<b>noted</b>", reply_to=first)
    from client.render import render_feed
    text = render_feed({"lane": "household", "name": "Household", "notice": None,
                        "posts": a1.read("household").json()["posts"]})
    assert f"FYI, no reply needed · reply to #{first}" in text
    page = board.admin("alice").get("/lanes/household").text
    assert f"re #{first}" in page
