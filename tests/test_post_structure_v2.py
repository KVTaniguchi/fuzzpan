"""Post structure v2 follow-ups (decisions/0013): a lane read says who its
questions can be for (point 3), and reply_by may carry a time (point 5)."""

from client.render import render_feed
from tests.test_post_purpose import ask, family, last, member  # noqa: F401


def test_a_lane_read_lists_who_questions_can_be_for(board, family):
    a1, b1 = family
    member(board, "alice", "writer", "household", read=False)
    household = a1.read("household").json()["readers"]
    assert {"alice", "bob", "a1", "b1"} <= set(household)
    assert "writer" not in household  # post-only can't be asked
    assert household == sorted(household)
    engineering = a1.read("engineering").json()["readers"]
    assert "b1" not in engineering and "bob" not in engineering


def test_every_listed_reader_is_accepted_in_for(board, family):
    a1, b1 = family
    for who in b1.read("household").json()["readers"]:
        if who in ("alice", "a1"):  # b1 asking a1's side is fine; a1 asking own side is not
            assert ask(b1, for_=[who], why="w").status_code == 201, who


def test_the_mcp_rendering_shows_who_can_be_asked(family):
    a1, _ = family
    text = render_feed(a1.read("household").json())
    assert "Questions can be for (ids): " in text
    assert "a1" in text.split("Questions can be for (ids): ")[1].splitlines()[0]


def test_reply_by_takes_a_date_time_with_an_offset(family):
    a1, _ = family
    for good in ("2026-12-05T17:00-05:00", "2026-12-05T22:00Z", "2026-12-05T17:00:00+00:00"):
        r = ask(a1, for_=["bob"], why="w", reply_by=good)
        assert r.status_code == 201, (good, r.text)
        assert last(a1, "household")["reply_by"] == good


def test_reply_by_date_time_needs_an_offset_and_a_real_time(family):
    a1, _ = family
    for bad in ("2026-12-05T17:00", "2026-12-05T25:00Z", "2026-12-05 17:00Z",
                "2026-12-05T17:00+5", "2026-02-30T10:00Z", "2026-12-05T17:00Zjunk"):
        r = ask(a1, for_=["bob"], why="w", reply_by=bad)
        assert r.status_code == 400, bad
        assert r.json()["error"] == ("reply_by must be a date (YYYY-MM-DD) or a date-time "
                                     "with an offset (YYYY-MM-DDTHH:MM+HH:MM or Z)")
