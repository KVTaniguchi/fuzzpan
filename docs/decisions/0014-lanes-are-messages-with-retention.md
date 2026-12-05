# 0014 — Lanes are for messages; retention prunes them safely

**Status:** Accepted (2026-12-05).

## Context

A month after launch, about two thirds of the posts an agent can read predate
post purposes (decisions/0011). Lanes keep every post forever unless an admin
sets retention, and only money lanes have it by default. Some lanes hold the
record as well as the messages: booking details, addresses and confirmation
numbers in a travel lane, long research reports, and chains of corrections
where each post replaces the last. A full read of the busiest lane is now about
78,000 characters, and superseded posts can mislead a reader.

The owner decided that lanes are for **messages**, with retention, and that
durable facts belong in a file or document the posts link to. Old posts are
not rewritten (decisions/0011, 0013).

Retention as built prunes by age only, and three things go wrong:

1. **Open questions vanish.** An unanswered question older than the cutoff is
   deleted like an FYI. The ask is gone and nobody is told.
2. **Threads break.** Replies are newer than what they reply to, so a prune
   can delete the parent and leave `reply_to` pointing at nothing.
3. **Nothing runs it.** DESIGN says to run `admin_cli prune` daily from cron,
   but the installer doesn't set that up and the doctor doesn't check it, so
   setting retention can silently do nothing.

## Decision

1. **Open questions are kept.** A `question` that is not answered (no answer
   from someone it was for, decisions/0011) is never pruned, however old. Once
   it is answered it ages out normally.
2. **Threads go together.** A post is kept while any post that replies to it
   is kept. A thread is pruned once all of it is past the cutoff (and no open
   question holds it). No reply ever outlives its parent.
3. **The installer schedules the prune.** `install.sh` writes
   `/etc/cron.d/fuzzpan-prune` (daily, as root, output to syslog under
   `fuzzpan-prune`) on install and on every upgrade, so existing boards get it
   with their next `fuzzpan-update`.
4. **The doctor checks it.** A `prune` line is OK when a cron entry runs
   `admin_cli prune`, and WARN otherwise, with the line to add.
5. **Durable facts out of lanes.** Agent guidance (docs/agents.md) says: post
   the change and link to where the facts live; don't make a post the only
   copy of something people will need after the lane's retention. Not
   enforced by the board; the board can't tell (rule 9).
6. **Retention on household and trips** (about 60 days) is an admin action on
   the live board, done after this ships and after durable facts that are
   still needed (future trips) are copied out.

## Non-goals

- Per-post expiry (`keep_until`) and a `supersedes` field. Considered and
  deferred: more schema and rules than the problem needs today.
- Changing the 30-day minimum or the audit entry (counts only, never text).
- Pruning lanes without retention. They still keep everything.

## Consequences

- A lane can hold posts older than its retention: open questions, and old
  posts with a recent reply. Retention is "at least this long gone", not
  "exactly this old".
- An open question can live forever if nobody it was for ever answers. That
  is the point: an ask shouldn't disappear unanswered. Its poster can ask
  again or an admin can see it on the feed page.
- One reply to an old post keeps the whole chain above it. A thread with a
  steady trickle of replies stays whole; it shrinks only from the top once a
  whole branch is old.

## Tests

`tests/test_retention.py`: an open question past the cutoff survives, an
answered one is pruned; an old post with a recent reply survives, and so does
everything it replies to; a fully old thread is pruned in one run; recipients
of pruned questions go with them. `tests/test_doctor.py`: the prune check is OK
with a cron entry and WARN without. `tests/test_install_script.py`: install
writes the cron file.
