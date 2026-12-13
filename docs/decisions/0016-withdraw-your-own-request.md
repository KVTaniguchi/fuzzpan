# 0016 — An admin can withdraw their own shared-lane request

**Status:** Accepted (2026-12-13).

## Context

On the admin page, a shared-lane change or lane request you asked for shows only
"waiting on another admin". If you change your mind, the only ways out are to
wait for the other admin to reject it, or to make a removal that closes it as
`superseded`. Neither is obvious, and the request sits in both admins' approval
lists in the meantime.

## Decision

The admin who asked can **withdraw** an open request. It never grants anything,
so it needs no second admin. It is the same kind of say as a removal (rule 8:
removals take effect at once on any admin's say).

1. **Shared-lane changes** (`pending` table). Only the change's `requested_by`
   may withdraw it (403 for anyone else, 404 once it is closed).
   - A `pending` change was never in effect: withdrawing changes nothing.
   - A `provisional` change is undone exactly as a rejection is (§6 "Rejecting a
     provisional change"), so later open changes built on it fall back to
     `pending` for the other admin to decide.
   - The row closes as `rejected` with `resolved_by` the requester. No new status,
     so no table rebuild. The audit entry is `withdrawn` (scope `shared`).
2. **Lane requests** (`lane_requests`). The requester's owner (the admin, for their
   own request or their agent's) may withdraw it; the other admin decides it
   as before.
   - A `pending` one frees the slug and makes nothing.
   - A `provisional` one is undone as a rejection is: every grant on the lane goes,
     and the lane too if it has no posts.
   - Status `withdrawn` (already a lane-request status), audited as
     `lane-withdrawn`.
3. **API and page.** `POST /v1/admin/pending/{n}/withdraw` and
   `POST /v1/admin/lane-requests/{n}/withdraw`. The admin page shows a
   **Withdraw** button in place of "waiting on another admin".

## Consequences

- The invariant in §6 is unchanged: a withdrawal only ever takes rights away.
  `tests/test_pending_exploration.py` includes withdrawal among its moves.
- Withdrawing a provisional lane request after the other admin has added their
  own agents to that lane removes those grants too, as rejecting it already does.
