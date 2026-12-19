"""Board rules. Every permission decision is made here, from the database, on
every call: nothing is cached, which is what makes revocation instant."""

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pyotp

from board.db import connect, now_iso  # noqa: F401  (connect re-exported for callers)
from client.render import CHECK_REQUEST

MAX_BODY_CHARS = 8192
# Sensitive lanes (money, health) take short summaries, not records.
SENSITIVE_MAX_CHARS = 2048
SENSITIVE_DIGIT_RUN = 9  # one run of this many digits looks like an account number
# Digits, with single spaces or dashes between them (card numbers, SSNs). \d also
# matches non-ASCII digits, so full-width numbers are caught too.
_DIGIT_RUN = re.compile(r"\d(?:[ -]?\d)*")
# The most a post's JSON request can legitimately take: every character written as
# a \uXXXX escape (12 bytes for one outside the basic plane, as the client does),
# plus the envelope around it. Any body within MAX_BODY_CHARS fits.
MAX_RAW_BYTES = 12 * MAX_BODY_CHARS + 1024
# The cap on any request, checked before anything parses it. The largest legitimate
# one is a full post from a browser form, where a character can take 12 bytes once
# percent-encoded, plus the other fields. Keep the Caddyfile's max_size above this.
MAX_REQUEST_BYTES = 12 * MAX_BODY_CHARS + 4096
SESSION_SECONDS = 12 * 3600
SETUP_SECONDS = 24 * 3600
MIN_PASSWORD_CHARS = 12
LOCK_AFTER = 5  # failures per (username, client address)
LOCK_SECONDS = 900
PAIR_FORGET_SECONDS = 3600  # a pair with no failure for this long, and no live lock, is deleted
TOKEN_PREFIX = "fb_"
INVITE_PREFIX = "inv_"
INVITE_SECONDS = 3600
MAX_NAME_CHARS = 80
LAST_SEEN_INTERVAL = 60
MAX_CONNECTIONS = 10  # OAuth connections kept per agent (decisions/0005)
HUMAN_KINDS = {"decision", "approval", "stop"}
POST_KINDS = {"note"} | HUMAN_KINDS
# What a note asks of its readers (decisions/0011). A question names who must act
# and why; an answer points at its question; everything else is fyi.
POST_PURPOSES = {"fyi", "question", "answer"}
MAX_RECIPIENTS = 5
MAX_WHY_CHARS = 300
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# reply_by may also carry a time, always with an offset so it means one moment
# (decisions/0013).
ISO_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})")


def _now():
    """Wall-clock time for human login; tests replace it to freeze the clock."""
    return time.time()


class BoardError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


INT64 = range(-2**63, 2**63)  # what SQLite can store; a larger int raises OverflowError


def _is_text(value):
    """A string SQLite can store. JSON can carry a lone surrogate, which it can't."""
    if not isinstance(value, str):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def not_found():
    # Same answer for "doesn't exist" and "no rights on it", so lanes can't be probed.
    return BoardError(404, "not found")


@dataclass(frozen=True)
class Caller:
    id: str
    kind: str   # 'agent' or 'human'
    owner: str  # the admin who owns the principal


def list_admins(conn):
    return [r["name"] for r in conn.execute("SELECT name FROM admins ORDER BY name")]


def other_admins(conn, name):
    return [a for a in list_admins(conn) if a != name]


def own_agent(conn, owner, principal_id, active_only=False):
    """The agent row if `owner` owns it (and, with active_only, it is active), else None."""
    return conn.execute("SELECT * FROM principals WHERE id = ? AND kind = 'agent' AND owner = ?"
                        + (" AND status = 'active'" if active_only else ""),
                        (principal_id, owner)).fetchone()


# --- Authentication -----------------------------------------------------

def _hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue_agent_token(conn, principal_id):
    """Make a new bearer token for an agent, replacing any it had. Only the
    SHA-256 is stored; the caller must show the token once and never keep it."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    conn.execute("UPDATE principals SET token_hash = ?, last_seen_at = NULL WHERE id = ?",
                 (_hash_token(token), principal_id))
    return token


def add_agent_connection(conn, principal_id):
    """Make a token for one more OAuth connection of an agent (decisions/0005). It
    replaces nothing, so other connections keep working. Past MAX_CONNECTIONS the
    connection used least recently is dropped. Only the SHA-256 is stored."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    conn.execute("INSERT INTO agent_connections (token_hash, agent_id, created_at) "
                 "VALUES (?, ?, ?)", (_hash_token(token), principal_id, _now()))
    conn.execute(
        "DELETE FROM agent_connections WHERE agent_id = ? AND token_hash NOT IN ("
        "SELECT token_hash FROM agent_connections WHERE agent_id = ? "
        "ORDER BY COALESCE(last_seen_at, created_at) DESC, rowid DESC LIMIT ?)",
        (principal_id, principal_id, MAX_CONNECTIONS))
    return token


def authenticate_token(conn, token):
    """The agent holding this bearer token: its invite token or one of its OAuth
    connections. Any failure is the same plain 401."""
    denied = BoardError(401, "invalid token")
    if not token:
        raise denied
    token_hash = _hash_token(token)
    row = conn.execute("SELECT * FROM principals WHERE token_hash = ?",
                       (token_hash,)).fetchone()
    connection = None
    if row is None:
        connection = conn.execute("SELECT agent_id, last_seen_at FROM agent_connections "
                                  "WHERE token_hash = ?", (token_hash,)).fetchone()
        if connection is not None:
            row = conn.execute("SELECT * FROM principals WHERE id = ?",
                               (connection["agent_id"],)).fetchone()
    if row is None or row["kind"] != "agent" or row["status"] != "active":
        raise denied
    now = _now()
    # Decide in Python: even an UPDATE that matches no rows takes SQLite's write
    # lock, which would serialize every agent request and block an admin's revoke.
    if row["last_seen_at"] is None or row["last_seen_at"] <= now - LAST_SEEN_INTERVAL:
        conn.execute("UPDATE principals SET last_seen_at = ? WHERE id = ?", (now, row["id"]))
    if connection is not None and (connection["last_seen_at"] is None or
                                   connection["last_seen_at"] <= now - LAST_SEEN_INTERVAL):
        conn.execute("UPDATE agent_connections SET last_seen_at = ? WHERE token_hash = ?",
                     (now, token_hash))
    return Caller(row["id"], "agent", row["owner"])


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


# Hashed once at import: unknown and unenrolled users get the same scrypt work.
_DUMMY_HASH = hash_password("no-such-account")


def _password_ok(password, stored):
    _, salt_hex, _ = (stored or _DUMMY_HASH).split("$")
    candidate = hash_password(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(candidate, stored or _DUMMY_HASH) and stored is not None


def _matching_step(secret, code, after_step):
    """The TOTP step `code` is valid for (one step either side of now), if it is
    later than `after_step`; else None. Time comes from _now so tests can freeze it."""
    code = (code or "").replace(" ", "")
    if not code.isascii():
        return None  # compare_digest raises on non-ASCII text
    totp = pyotp.TOTP(secret or pyotp.random_base32())
    now = int(_now())
    found = None
    for offset in (-1, 0, 1):
        step = now // totp.interval + offset
        if hmac.compare_digest(totp.at(step * totp.interval), code) and step > after_step:
            found = step
    return found if secret else None


def issue_setup_link(conn, admin):
    """Make a one-time, 24-hour setup token (stored hashed) and a fresh TOTP secret."""
    row = conn.execute("SELECT pass_hash FROM admins WHERE name = ?", (admin,)).fetchone()
    if row is None:
        raise BoardError(400, "unknown admin")
    if row["pass_hash"]:
        raise BoardError(409, "this admin already has a login; reset it first")
    token = secrets.token_urlsafe(32)
    conn.execute("UPDATE admins SET totp_secret = ?, totp_last_step = 0, setup_hash = ?, "
                 "setup_expires_at = ? WHERE name = ?",
                 (pyotp.random_base32(), _hash_token(token), _now() + SETUP_SECONDS, admin))
    return token


SETUP_DONE = "setup is already done for this link, so you can log in"
SETUP_GONE = "this setup link has expired or was replaced"


def _setup_row(conn, token):
    row = conn.execute("SELECT * FROM admins WHERE setup_hash = ?",
                       (_hash_token(token or ""),)).fetchone()
    if row is not None and row["setup_expires_at"] is None:
        raise BoardError(410, SETUP_DONE)
    if row is None or row["setup_expires_at"] <= _now():
        raise BoardError(410, SETUP_GONE)
    return row


def setup_details(conn, token):
    """What the setup page shows. Viewing it uses nothing up."""
    row = _setup_row(conn, token)
    url = pyotp.TOTP(row["totp_secret"]).provisioning_uri(name=row["name"],
                                                         issuer_name="FuzzPan")
    return {"admin": row["name"], "secret": row["totp_secret"], "otpauth_url": url}


def complete_setup(conn, token, password, code):
    """Set the password and confirm the authenticator in one step; nothing is
    saved unless both are good. The token works once. Its hash stays, with no
    expiry, so a second tap on the button can say setup is already done."""
    row = _setup_row(conn, token)
    if len(password) < MIN_PASSWORD_CHARS:
        raise BoardError(400, f"Use a password of at least {MIN_PASSWORD_CHARS} characters.")
    step = _matching_step(row["totp_secret"], code, 0)
    if step is None:
        raise BoardError(400, "That code did not match. Check the authenticator and try again.")
    used = conn.execute(
        "UPDATE admins SET pass_hash = ?, totp_last_step = ?, setup_expires_at = NULL "
        "WHERE name = ? AND setup_hash = ? AND setup_expires_at IS NOT NULL",
        (hash_password(password), step, row["name"], row["setup_hash"])).rowcount
    if not used:
        raise BoardError(410, SETUP_DONE)
    return row["name"]


def begin_session(conn, name):
    """Log an admin in right after setup finished: they have just proved the
    password and a current authenticator code, so a second login would only make
    them wait for the next code. Counts as their first login (it onboards them),
    and returns a session token like `login` does."""
    now = _now()
    conn.execute("UPDATE admins SET last_login_at = ? WHERE name = ?", (now_iso(), name))
    return _new_session(conn, name, now)


def _new_session(conn, name, now):
    token = secrets.token_urlsafe(32)
    # Only the hash is stored, so a copy of the database holds no usable session.
    conn.execute("INSERT INTO sessions (token, admin, expires_at) VALUES (?, ?, ?)",
                 (_hash_token(token), name, now + SESSION_SECONDS))
    return token


def _record_login_failure(conn, username, client, now):
    """Count one failure for this (username, client) pair and forget pairs gone
    stale. A single statement, so parallel attempts can't undercount, and one that
    lost a race can't overwrite a lock another just set. There is no lock on the
    username itself: a lock that anyone's guesses could set would let an attacker
    keep the admin out."""
    conn.execute("DELETE FROM login_pairs WHERE last_failure_at <= ? "
                 "AND (locked_until IS NULL OR locked_until <= ?)",
                 (now - PAIR_FORGET_SECONDS, now))
    conn.execute(
        "INSERT INTO login_pairs (username, client, failures, locked_until, last_failure_at) "
        "VALUES (?, ?, 1, NULL, ?) ON CONFLICT (username, client) DO UPDATE SET "
        "locked_until = CASE WHEN failures + 1 >= ? THEN ? ELSE locked_until END, "
        "failures = CASE WHEN failures + 1 >= ? THEN 0 ELSE failures + 1 END, "
        "last_failure_at = excluded.last_failure_at "
        "WHERE locked_until IS NULL OR locked_until <= ?",
        (username, client, now, LOCK_AFTER, now + LOCK_SECONDS, LOCK_AFTER, now))


def login(conn, username, password, code, client="unknown"):
    """Return a session token, or None. Every failure looks the same, including
    unknown users, unenrolled accounts and a locked account or address. `client`
    is the caller's address (limits.client_key): failures lock that pair, so
    someone elsewhere can't lock an admin out. A first login onboards the admin."""
    username = username.strip().lower()  # admin names are lowercase; phones capitalize
    if not _prove(conn, username, password, code, client, logging_in=True):
        return None
    return _new_session(conn, username, _now())


def _prove(conn, username, password, code, client, logging_in):
    """True if `password` and `code` are this admin's, claiming the code's step so
    it works once. The checks a login makes, shared with re-authentication inside
    the board: failures count towards the same (username, client) lock."""
    row = conn.execute("SELECT * FROM admins WHERE name = ?", (username,)).fetchone()
    enrolled = row is not None and row["pass_hash"] and row["totp_secret"]
    now = _now()
    # Always do the password work and the code check, whatever is wrong.
    password_ok = _password_ok(password, row["pass_hash"] if enrolled else None)
    step = _matching_step(row["totp_secret"] if enrolled else None, code,
                          row["totp_last_step"] if enrolled else 0)
    if not enrolled:
        return False
    pair_locked = conn.execute("SELECT 1 FROM login_pairs WHERE username = ? AND client = ? "
                               "AND locked_until > ?", (username, client, now)).fetchone()
    if pair_locked:
        return False  # locked: no counting, and the code is not consumed
    if not (password_ok and step is not None):
        _record_login_failure(conn, username, client, now)
        return False
    # Claim the step atomically so two concurrent logins can't share a code. The
    # claim also requires the credentials we checked to still be the stored ones
    # (a reset in between clears them) and no lock to have been set meanwhile.
    # Re-authenticating is not a login, so it leaves last_login_at alone.
    claimed = conn.execute(
        "UPDATE admins SET totp_last_step = ?, "
        "last_login_at = CASE WHEN ? THEN ? ELSE last_login_at END "
        "WHERE name = ? AND totp_last_step < ? AND pass_hash = ? AND totp_secret = ? "
        "AND NOT EXISTS (SELECT 1 FROM login_pairs WHERE username = ? AND client = ? "
        "AND locked_until > ?)",
        (step, logging_in, now_iso(), username, step, row["pass_hash"], row["totp_secret"],
         username, client, now)).rowcount
    if not claimed:
        return False
    conn.execute("DELETE FROM login_pairs WHERE username = ? AND client = ?", (username, client))
    return True


# --- Changing your own login, from inside the board ------------------------
#
# A logged-in admin may change their password or move their authenticator to a
# new device, but only after proving both again (password and a current code):
# a session left open on a shared computer must not be enough to take over the
# account. Losing the password or the authenticator is still a host-side reset
# (reset_admin): someone who can prove neither has nothing to prove here.

AUTHENTICATOR_SECONDS = 600  # how long a new authenticator waits to be confirmed
REAUTH_FAILED = "Wrong password or code, or this account is locked here for a while."


def _fresh_session(conn, caller, what, **detail):
    """End every session this admin has, including the current one, and return a
    new one for the browser that made the change. A session someone else holds
    stops working at once. Tells every admin, as a reset does."""
    ended = conn.execute("DELETE FROM sessions WHERE admin = ?", (caller.id,)).rowcount
    _audit(conn, caller.id, what, "shared", admin=caller.id,
           other_sessions_ended=max(ended - 1, 0), **detail)
    return _new_session(conn, caller.id, _now())


def change_password(conn, caller, current_password, code, new_password, client="unknown"):
    """Set a new password after proving the current password and a current code.
    Returns a new session token, or None if the proof failed (counted like a
    failed login). Every other session of this admin ends."""
    _require_admin(caller)
    if len(new_password) < MIN_PASSWORD_CHARS:
        raise BoardError(400, f"Use a new password of at least {MIN_PASSWORD_CHARS} characters.")
    if not _prove(conn, caller.id, current_password, code, client, logging_in=False):
        return None
    conn.execute("UPDATE admins SET pass_hash = ? WHERE name = ?",
                 (hash_password(new_password), caller.id))
    return _fresh_session(conn, caller, "password-changed")


def start_authenticator_change(conn, caller, session, password, code, client="unknown"):
    """After proving the password and a code from the current authenticator, make a
    new TOTP secret for this browser session to show and confirm. Nothing changes
    until it is confirmed: the old authenticator keeps working meanwhile. The secret
    is tied to the session, so another session of the same admin can't see it.
    Returns False if the proof failed (counted like a failed login)."""
    _require_admin(caller)
    if not _prove(conn, caller.id, password, code, client, logging_in=False):
        return False
    conn.execute("UPDATE sessions SET totp_pending = ?, totp_pending_expires_at = ? "
                 "WHERE token = ? AND admin = ?",
                 (pyotp.random_base32(), _now() + AUTHENTICATOR_SECONDS,
                  _hash_token(session or ""), caller.id))
    return True


def _pending_secret(conn, caller, session):
    row = conn.execute("SELECT totp_pending FROM sessions WHERE token = ? AND admin = ? "
                       "AND totp_pending IS NOT NULL AND totp_pending_expires_at > ?",
                       (_hash_token(session or ""), caller.id, _now())).fetchone()
    return row["totp_pending"] if row else None


def pending_authenticator(conn, caller, session):
    """What the confirm page shows (as setup_details does), or None when this
    session has not started a change or let it expire."""
    _require_admin(caller)
    secret = _pending_secret(conn, caller, session)
    if secret is None:
        return None
    url = pyotp.TOTP(secret).provisioning_uri(name=caller.id, issuer_name="FuzzPan")
    return {"admin": caller.id, "secret": secret, "otpauth_url": url}


def finish_authenticator_change(conn, caller, session, code):
    """Switch to the new authenticator once it shows a valid code. Returns a new
    session token. Every other session of this admin ends."""
    _require_admin(caller)
    secret = _pending_secret(conn, caller, session)
    if secret is None:
        raise BoardError(410, "That change expired. Start again.")
    step = _matching_step(secret, code, 0)
    if step is None:
        raise BoardError(400, "That code did not match the new authenticator. "
                              "Check it and try again.")
    conn.execute("UPDATE admins SET totp_secret = ?, totp_last_step = ? WHERE name = ?",
                 (secret, step, caller.id))
    return _fresh_session(conn, caller, "authenticator-replaced")


def reset_admin(conn, admin):
    """Host-side only. Clears the password, authenticator, passkeys and sessions, tells
    every admin, and returns a new setup token."""
    if conn.execute("SELECT 1 FROM admins WHERE name = ?", (admin,)).fetchone() is None:
        raise BoardError(400, "unknown admin")
    conn.execute("UPDATE admins SET pass_hash = NULL, totp_secret = NULL, totp_last_step = 0, "
                 "setup_hash = NULL, setup_expires_at = NULL WHERE name = ?", (admin,))
    conn.execute("DELETE FROM sessions WHERE admin = ?", (admin,))
    conn.execute("DELETE FROM login_pairs WHERE username = ?", (admin,))
    # Passkeys were added by whoever held the account before (decisions/0008).
    conn.execute("DELETE FROM passkeys WHERE admin = ?", (admin,))
    conn.execute("DELETE FROM passkey_challenges WHERE admin = ?", (admin,))
    # Links made before the reset are void: whoever now holds the account is not
    # who made them.
    conn.execute("UPDATE invites SET status = 'cancelled' WHERE owner = ? AND status = 'open'",
                 (admin,))
    conn.execute("DELETE FROM oauth_codes WHERE owner = ?", (admin,))
    conn.execute("DELETE FROM oauth_approvals WHERE owner = ?", (admin,))
    _audit(conn, "host", "admin-reset", "shared", admin=admin)
    return issue_setup_link(conn, admin)


def remove_lane(conn, slug):
    """Host-side only. Removes a lane that has no posts, with its grants and its
    requests. Refuses a lane that holds posts (nothing is ever discarded silently)
    or that an open invite still names. Tells every admin, whatever the lane's scope,
    so removing a private lane is never invisible to its owner."""
    lane = _lane(conn, slug)
    if lane is None:
        raise BoardError(400, "unknown lane")
    posts = conn.execute("SELECT count(*) FROM posts WHERE lane_id = ?", (lane["id"],)).fetchone()[0]
    if posts:
        raise BoardError(409, f"{slug} has {posts} post(s); only an empty lane can be removed")
    for (lanes_json,) in conn.execute("SELECT lanes_json FROM invites WHERE status = 'open'"):
        try:
            named = json.loads(lanes_json)
        except ValueError:
            named = {}
        if isinstance(named, dict) and slug in named:
            raise BoardError(409, f"an open invite still names {slug}; cancel it first")
    grants = conn.execute("SELECT count(*) FROM grants WHERE lane_id = ?", (lane["id"],)).fetchone()[0]
    requests = conn.execute("SELECT count(*) FROM pending WHERE lane_id = ?", (lane["id"],)).fetchone()[0]
    conn.execute("DELETE FROM pending WHERE lane_id = ?", (lane["id"],))
    conn.execute("DELETE FROM grants WHERE lane_id = ?", (lane["id"],))
    conn.execute("UPDATE lane_requests SET status = CASE WHEN status IN ('pending', 'provisional') "
                 "THEN 'withdrawn' ELSE status END, lane_id = NULL WHERE lane_id = ?",
                 (lane["id"],))
    for row in conn.execute("SELECT * FROM access_requests WHERE lane_id = ? AND "
                            "status = 'open'", (lane["id"],)).fetchall():
        _close_request(conn, "host", row, "withdrawn", "request-withdraw")
    conn.execute("UPDATE access_requests SET lane_id = NULL WHERE lane_id = ?", (lane["id"],))
    conn.execute("DELETE FROM lanes WHERE id = ?", (lane["id"],))
    _audit(conn, "host", "lane-removed", "shared", lane=slug, lane_scope=lane["scope"],
           grants=grants, requests=requests)
    return {"lane": slug, "grants": grants, "requests": requests}


def set_sensitive(conn, slug, on):
    """Host-side only. Turns the sensitive-lane rules on or off for a lane. Audited,
    visible to every admin; turning them off is as visible as turning them on."""
    lane = _lane(conn, slug)
    if lane is None:
        raise BoardError(400, "unknown lane")
    conn.execute("UPDATE lanes SET sensitive = ? WHERE id = ?", (int(bool(on)), lane["id"]))
    _audit(conn, "host", "lane-sensitive-on" if on else "lane-sensitive-off",
           "shared", lane=slug, lane_scope=lane["scope"])
    return {"lane": slug, "sensitive": bool(on)}


MIN_RETENTION_DAYS = 30


def set_retention(conn, slug, days):
    """Host-side only. How many days a lane keeps posts; None keeps them forever.
    Audited with scope 'shared', so both admins see it."""
    lane = _lane(conn, slug)
    if lane is None:
        raise BoardError(400, "unknown lane")
    if days is not None and (isinstance(days, bool) or not isinstance(days, int)
                             or days < MIN_RETENTION_DAYS):
        raise BoardError(400, f"retention must be at least {MIN_RETENTION_DAYS} days, or off")
    conn.execute("UPDATE lanes SET retention_days = ? WHERE id = ?", (days, lane["id"]))
    _audit(conn, "host", "lane-retention-set", "shared", lane=slug, lane_scope=lane["scope"],
           days=days)
    return {"lane": slug, "days": days}


# --- Adding lanes (decisions/0012) ----------------------------------------

LANE_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MAX_LANE_NAME_CHARS = 80
MAX_NOTICE_CHARS = 300
MAX_LANES_PER_DAY = 5  # made or requested by one agent in 24 hours
LANE_DAY_SECONDS = 24 * 3600
OPEN_LANE_REQUEST = ("pending", "provisional")
SLUG_TAKEN = "that lane slug is taken; pick another"


def _sensitive_slug(slug):
    """Money and health lanes: never an agent's to make; an admin's are made sensitive."""
    return "money" in slug or "health" in slug


def _lane_notice(slug, notice):
    from board.lanes import BASE_NOTICE, SENSITIVE_NOTICE
    parts = [BASE_NOTICE]
    if _sensitive_slug(slug):
        parts.append(SENSITIVE_NOTICE)
    if notice:
        parts.append(notice)
    return " ".join(parts)


def _check_new_lane(conn, slug, name, notice):
    if not _is_text(slug) or not LANE_SLUG.fullmatch(slug):
        raise BoardError(400, "slug must be 1 to 64 lowercase letters, digits and hyphens, "
                              "starting with a letter or digit")
    if not _is_text(name) or not name.strip() or len(name.strip()) > MAX_LANE_NAME_CHARS:
        raise BoardError(400, f"give the lane a name of 1 to {MAX_LANE_NAME_CHARS} characters")
    if notice is not None and (not _is_text(notice) or len(notice.strip()) > MAX_NOTICE_CHARS):
        raise BoardError(400, f"a notice is text of at most {MAX_NOTICE_CHARS} characters")
    # One message whoever holds the slug, so another admin's private lane isn't named.
    if _lane(conn, slug) is not None or conn.execute(
            "SELECT 1 FROM lane_requests WHERE slug = ? AND status IN ('pending', 'provisional')",
            (slug,)).fetchone():
        raise BoardError(409, SLUG_TAKEN)
    return name.strip(), (notice or "").strip() or None


def _insert_lane(conn, slug, name, scope, notice, created_by, sensitive=None, retention_days=None):
    from board.lanes import MONEY_RETENTION_DAYS
    if sensitive is None:
        sensitive = _sensitive_slug(slug)
        if retention_days is None and "money" in slug:
            retention_days = MONEY_RETENTION_DAYS
    cur = conn.execute(
        "INSERT INTO lanes (slug, name, scope, notice, sensitive, retention_days, created_at, "
        "created_by, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (slug, name, scope, notice, int(bool(sensitive)), retention_days, now_iso(),
         created_by, _now() if created_by else None))
    return cur.lastrowid


def _lane_creator(conn, caller):
    """Refuse (403) unless the caller may add lanes now: an admin, or an active
    agent whose owner turned the right on. Read fresh on every call (rule 4)."""
    if caller.kind == "human":
        return
    row = conn.execute("SELECT status, can_create_lanes FROM principals WHERE id = ? "
                       "AND kind = 'agent'", (caller.id,)).fetchone()
    if row is None or row["status"] != "active" or not row["can_create_lanes"]:
        raise BoardError(403, "this agent may not create lanes; its owner can allow it")


def _give_creator(conn, lane_id, slug, scope, creator, actor, **detail):
    """The agent that asked for a lane gets read and post on it."""
    row = conn.execute("SELECT kind, status FROM principals WHERE id = ?", (creator,)).fetchone()
    if row is None or row["kind"] != "agent" or row["status"] != "active":
        return
    _apply_grant(conn, lane_id, creator, True, True)
    _audit(conn, actor, "grant", scope, lane=slug, principal=creator, before=(False, False),
           after=(True, True), **detail)


def create_lane(conn, caller, slug, name, shared=False, notice=None):
    """Add a lane (decisions/0012). Private: made at once in the owner's scope.
    Shared: made at once for a sole admin; provisional before any other admin has
    logged in; otherwise a pending request another admin decides."""
    _lane_creator(conn, caller)
    if not isinstance(shared, bool):
        raise BoardError(400, "shared must be true or false")
    if caller.kind != "human":
        if notice is not None:
            raise BoardError(400, "only an admin can give a lane a notice")
        if _is_text(slug) and _sensitive_slug(slug):
            raise BoardError(403, "money and health lanes are made by an admin")
    name, notice = _check_new_lane(conn, slug, name, notice)
    if caller.kind != "human":
        since = _now() - LANE_DAY_SECONDS
        made = conn.execute("SELECT count(*) FROM lanes WHERE created_by = ? AND created_ts > ?",
                            (caller.id, since)).fetchone()[0]
        asked = conn.execute("SELECT count(*) FROM lane_requests WHERE requested_by = ? "
                             "AND created_ts > ? AND lane_id IS NULL",
                             (caller.id, since)).fetchone()[0]
        if made + asked >= MAX_LANES_PER_DAY:
            raise BoardError(429, f"an agent may add at most {MAX_LANES_PER_DAY} lanes a day")
    owner = caller.owner
    full_notice = _lane_notice(slug, notice)
    agent = caller.id if caller.kind != "human" else None
    if not shared:
        lane_id = _insert_lane(conn, slug, name, owner, full_notice, caller.id)
        _audit(conn, caller.id, "lane-created", owner, lane=slug, lane_scope=owner)
        if agent:
            _give_creator(conn, lane_id, slug, owner, agent, owner)
        return {"lane": slug, "scope": owner, "status": "created"}
    others = other_admins(conn, owner)
    if not others:
        lane_id = _insert_lane(conn, slug, name, "shared", full_notice, caller.id)
        _audit(conn, caller.id, "lane-created", "shared", lane=slug, lane_scope="shared")
        if agent:
            _give_creator(conn, lane_id, slug, "shared", agent, owner)
        return {"lane": slug, "scope": "shared", "status": "created"}
    provisional = not any(is_onboarded(conn, a) for a in others)
    lane_id = None
    if provisional:
        lane_id = _insert_lane(conn, slug, name, "shared", full_notice, caller.id)
    cur = conn.execute(
        "INSERT INTO lane_requests (slug, name, notice, requested_by, owner, lane_id, status, "
        "created_at, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (slug, name, full_notice, caller.id, owner, lane_id,
         "provisional" if provisional else "pending", now_iso(), _now()))
    _audit(conn, caller.id, "lane-requested", "shared", request_id=cur.lastrowid, lane=slug,
           owner=owner, provisional=provisional)
    if provisional and agent:
        _give_creator(conn, lane_id, slug, "shared", agent, owner, lane_request=cur.lastrowid)
    return {"lane": slug, "scope": "shared",
            "status": "provisional" if provisional else "pending", "request_id": cur.lastrowid}


def custom_notice(notice):
    """The part of a stored notice an admin wrote, without the lines every lane or
    every sensitive lane carries."""
    from board.lanes import BASE_NOTICE, SENSITIVE_NOTICE
    text = notice or ""
    for fixed in (BASE_NOTICE, SENSITIVE_NOTICE):
        if text.startswith(fixed):
            text = text[len(fixed):].lstrip()
    return text


def set_lane_notice(conn, caller, slug, notice):
    """Replace the admin-written part of a lane's notice; None or blank clears it. The
    no-purchase line, and a sensitive lane's totals-only line, always stay. An admin
    of the lane, or the host when `caller` is None. Agents never write notices: one
    reads like a standing instruction to every agent on the lane."""
    from board.lanes import BASE_NOTICE, SENSITIVE_NOTICE
    if caller is None:
        lane = _lane(conn, slug)
        if lane is None:
            raise BoardError(400, "unknown lane")
    else:
        _require_admin(caller)
        lane = administered_lane(conn, caller, slug)
    if notice is not None and (not _is_text(notice) or len(notice.strip()) > MAX_NOTICE_CHARS):
        raise BoardError(400, f"a notice is text of at most {MAX_NOTICE_CHARS} characters")
    notice = (notice or "").strip()
    parts = [BASE_NOTICE] + ([SENSITIVE_NOTICE] if lane["sensitive"] else []) \
        + ([notice] if notice else [])
    conn.execute("UPDATE lanes SET notice = ? WHERE id = ?", (" ".join(parts), lane["id"]))
    # A private lane's change is its owner's business; a shared lane's, everyone's.
    scope = "shared" if caller is None else lane["scope"]
    _audit(conn, "host" if caller is None else caller.id, "lane-notice-set", scope,
           lane=slug, lane_scope=lane["scope"], cleared=not notice)
    return {"lane": slug, "notice": notice}


def add_lane(conn, slug, name, scope, notice=None, sensitive=False, retention_days=None):
    """Host-side only: add a lane at once, in any scope. Told to every admin, as
    removing one is."""
    if scope != "shared" and scope not in list_admins(conn):
        raise BoardError(400, "scope must be 'shared' or an admin's name")
    name, notice = _check_new_lane(conn, slug, name, notice)
    if retention_days is not None and (isinstance(retention_days, bool)
                                       or not isinstance(retention_days, int)
                                       or retention_days < MIN_RETENTION_DAYS):
        raise BoardError(400, f"retention must be at least {MIN_RETENTION_DAYS} days")
    sensitive = bool(sensitive) or _sensitive_slug(slug)
    from board.lanes import BASE_NOTICE, SENSITIVE_NOTICE
    parts = [BASE_NOTICE] + ([SENSITIVE_NOTICE] if sensitive else []) + ([notice] if notice else [])
    _insert_lane(conn, slug, name, scope, " ".join(parts), None, sensitive, retention_days)
    _audit(conn, "host", "lane-added", "shared", lane=slug, lane_scope=scope,
           sensitive=sensitive, retention_days=retention_days)
    return {"lane": slug, "scope": scope, "sensitive": sensitive}


def set_lane_creation(conn, caller, agent_id, allowed):
    """Whether one of the caller's agents may add lanes. Turning it off withdraws
    the agent's lane requests that are still waiting."""
    _require_admin(caller)
    if not isinstance(allowed, bool):
        raise BoardError(400, "allowed must be true or false")
    if not _is_text(agent_id) or own_agent(conn, caller.id, agent_id, active_only=True) is None:
        raise not_found()
    conn.execute("UPDATE principals SET can_create_lanes = ? WHERE id = ?",
                 (int(allowed), agent_id))
    _audit(conn, caller.id, "lane-creation-on" if allowed else "lane-creation-off", caller.id,
           principal=agent_id)
    if not allowed:
        _withdraw_lane_requests(conn, caller.id, agent_id)
    return {"id": agent_id, "can_create_lanes": allowed}


def _withdraw_lane_requests(conn, actor, agent_id):
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM lane_requests WHERE requested_by = ? AND status = 'pending'", (agent_id,))]
    if ids:
        conn.executemany("UPDATE lane_requests SET status = 'withdrawn', resolved_by = ?, "
                         "resolved_at = ? WHERE id = ?", [(actor, now_iso(), i) for i in ids])
        _audit(conn, actor, "lane-withdrawn", "shared", principal=agent_id, request_ids=ids)


def list_lane_requests(conn, caller):
    """Open shared-lane requests. Shared lanes concern every admin, so all see them."""
    _require_admin(caller)
    rows = conn.execute("SELECT * FROM lane_requests WHERE status IN ('pending', 'provisional') "
                        "ORDER BY id").fetchall()
    return [{"id": r["id"], "slug": r["slug"], "name": r["name"],
             "requested_by": r["requested_by"], "owner": r["owner"], "status": r["status"],
             "created_at": r["created_at"]} for r in rows]


def resolve_lane_request(conn, caller, request_id, approve):
    """Another admin, never the requester's owner, decides a shared-lane request.
    Approving a pending one makes the lane and gives the requesting agent read and
    post; ratifying a provisional one keeps it. Rejecting a provisional one removes
    every grant on the lane, and the lane itself if it has no posts."""
    _require_admin(caller)
    if isinstance(request_id, bool) or not isinstance(request_id, int) or request_id not in INT64:
        raise not_found()
    row = conn.execute("SELECT * FROM lane_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None or row["status"] not in OPEN_LANE_REQUEST:
        raise BoardError(404, "this lane request was already decided or withdrawn")
    if row["owner"] == caller.id:
        raise BoardError(403, "another admin must approve or reject this lane")
    detail = {"request_id": request_id, "lane": row["slug"]}
    if row["status"] == "pending" and approve:
        if _lane(conn, row["slug"]) is not None:
            raise BoardError(409, SLUG_TAKEN)
        lane_id = _insert_lane(conn, row["slug"], row["name"], "shared", row["notice"],
                               row["requested_by"])
        conn.execute("UPDATE lane_requests SET lane_id = ? WHERE id = ?", (lane_id, request_id))
        _give_creator(conn, lane_id, row["slug"], "shared", row["requested_by"], caller.id,
                      lane_request=request_id)
        status = "approved"
    elif row["status"] == "pending":
        status = "rejected"
    elif approve:
        status = "ratified"
    else:
        status = "rejected"
        _undo_provisional_lane(conn, caller, row, detail)
    conn.execute("UPDATE lane_requests SET status = ?, resolved_by = ?, resolved_at = ? "
                 "WHERE id = ?", (status, caller.id, now_iso(), request_id))
    _audit(conn, caller.id, f"lane-{status}", "shared", **detail)
    return {"id": request_id, "lane": row["slug"], "status": status}


def _undo_provisional_lane(conn, caller, row, detail):
    """A provisional lane request is turned down: every grant on its lane goes, and
    the lane too if it holds no posts."""
    lane = conn.execute("SELECT * FROM lanes WHERE id = ?", (row["lane_id"],)).fetchone()
    if lane is None:
        return
    posts = conn.execute("SELECT count(*) FROM posts WHERE lane_id = ?",
                         (lane["id"],)).fetchone()[0]
    conn.execute("DELETE FROM grants WHERE lane_id = ?", (lane["id"],))
    conn.execute("UPDATE pending SET status = 'superseded', resolved_by = ?, "
                 "resolved_at = ? WHERE lane_id = ? AND status IN "
                 "('pending', 'provisional')", (caller.id, now_iso(), lane["id"]))
    if not posts:
        conn.execute("DELETE FROM pending WHERE lane_id = ?", (lane["id"],))
        conn.execute("DELETE FROM lanes WHERE id = ?", (lane["id"],))
        conn.execute("UPDATE lane_requests SET lane_id = NULL WHERE id = ?", (row["id"],))
    detail["lane_removed"] = not posts


def withdraw_lane_request(conn, caller, request_id):
    """The requester's owner takes back an open shared-lane request
    (decisions/0016). Only ever removes: a pending one makes nothing, and a
    provisional one is undone as a rejection is."""
    _require_admin(caller)
    if isinstance(request_id, bool) or not isinstance(request_id, int) or request_id not in INT64:
        raise not_found()
    row = conn.execute("SELECT * FROM lane_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None or row["status"] not in OPEN_LANE_REQUEST:
        raise BoardError(404, "this lane request was already decided or withdrawn")
    if row["owner"] != caller.id:
        raise BoardError(403, "only the admin who asked can withdraw this lane request")
    detail = {"request_id": request_id, "lane": row["slug"]}
    if row["status"] == "provisional":
        _undo_provisional_lane(conn, caller, row, detail)
    conn.execute("UPDATE lane_requests SET status = 'withdrawn', resolved_by = ?, "
                 "resolved_at = ? WHERE id = ?", (caller.id, now_iso(), request_id))
    _audit(conn, caller.id, "lane-withdrawn", "shared", **detail)
    return {"id": request_id, "lane": row["slug"], "status": "withdrawn"}


def prune_posts(conn, now=None):
    """Host-side only. Deletes posts older than their lane's retention. Returns
    {slug: count} for lanes that lost posts. Writes one `posts-pruned` entry per such
    lane with scope 'shared' (the lane, its scope and the count; never any text), so
    each admin sees that posts in a private lane were pruned. Lanes without retention
    are untouched. This is the one way a post is ever deleted."""
    now = now or datetime.now(timezone.utc)
    pruned = {}
    for lane in conn.execute("SELECT * FROM lanes WHERE retention_days IS NOT NULL").fetchall():
        cutoff = (now - timedelta(days=lane["retention_days"])).isoformat(timespec="seconds")
        doomed = _prunable(conn, lane["id"], cutoff)
        conn.executemany("DELETE FROM post_recipients WHERE post_id = ?", [(i,) for i in doomed])
        conn.executemany("DELETE FROM posts WHERE id = ?", [(i,) for i in doomed])
        count = len(doomed)
        if count:
            pruned[lane["slug"]] = count
            _audit(conn, "host", "posts-pruned", "shared", lane=lane["slug"],
                   lane_scope=lane["scope"], posts=count, older_than=cutoff,
                   retention_days=lane["retention_days"])
    return pruned


def _prunable(conn, lane_id, cutoff):
    """Ids of this lane's posts that may go (decisions/0014): older than the cutoff,
    except open questions, anything a kept post replies to, and the answers that
    close a kept question. So no reply outlives its parent, an unanswered ask never
    vanishes, and an answered question never turns open again."""
    rows = conn.execute("SELECT * FROM posts WHERE lane_id = ?", (lane_id,)).fetchall()
    parent = {r["id"]: r["reply_to"] for r in rows}
    questions = _post_dicts(conn, lane_id, [r for r in rows if r["purpose"] == "question"])
    closers = {q["id"]: q["answered_in"] for q in questions}
    keep = {r["id"] for r in rows if r["received_at"] >= cutoff}
    keep |= {q["id"] for q in questions if not q["answered"]}
    todo = list(keep)
    while todo:
        post_id = todo.pop()
        for linked in [parent.get(post_id), *closers.get(post_id, ())]:
            if linked in parent and linked not in keep:
                keep.add(linked)
                todo.append(linked)
    return sorted(set(parent) - keep)


def logout(conn, token):
    conn.execute("DELETE FROM sessions WHERE token = ?", (_hash_token(token or ""),))


def session_admin(conn, token):
    if not token:
        return None
    row = conn.execute("SELECT admin FROM sessions WHERE token = ? AND expires_at > ?",
                       (_hash_token(token), _now())).fetchone()
    return Caller(row["admin"], "human", row["admin"]) if row else None


def is_onboarded(conn, admin):
    row = conn.execute("SELECT last_login_at FROM admins WHERE name = ?", (admin,)).fetchone()
    return bool(row and row["last_login_at"])


# --- Lanes and rights ---------------------------------------------------

def _lane(conn, slug):
    if not _is_text(slug):
        return None
    return conn.execute("SELECT * FROM lanes WHERE slug = ?", (slug,)).fetchone()


def _grant(conn, lane_id, principal_id):
    row = conn.execute("SELECT can_read, can_post FROM grants WHERE lane_id = ? "
                       "AND principal_id = ?", (lane_id, principal_id)).fetchone()
    return (bool(row["can_read"]), bool(row["can_post"])) if row else (False, False)


def administers(caller, lane):
    return caller.kind == "human" and lane["scope"] in (caller.id, "shared")


def rights(conn, caller, lane):
    """(can_read, can_post) for this caller on this lane."""
    if administers(caller, lane):
        return True, True
    return _grant(conn, lane["id"], caller.id)


def known_lane(conn, caller, slug):
    """The lane, if the caller holds either right on it. With neither: 404."""
    lane = _lane(conn, slug)
    if lane is None or not any(rights(conn, caller, lane)):
        raise not_found()
    return lane


def administered_lane(conn, caller, slug):
    """The lane, if the caller administers it. 404 if they can't see it, else 403."""
    lane = known_lane(conn, caller, slug)
    if not administers(caller, lane):
        raise BoardError(403, "you do not administer this lane")
    return lane


def readable_lane(conn, caller, slug):
    """404 with neither right; 403 for a post-only caller."""
    lane = known_lane(conn, caller, slug)
    if not rights(conn, caller, lane)[0]:
        raise BoardError(403, "no read right on this lane")
    return lane


def visible_lanes(conn, caller):
    """The lanes the caller can read: the feed page and the admin views."""
    lanes = conn.execute("SELECT * FROM lanes ORDER BY id").fetchall()
    return [l for l in lanes if rights(conn, caller, l)[0]]


def me(conn, caller):
    """Every lane the caller holds either right on, post-only ones included."""
    lanes = {}
    for lane in conn.execute("SELECT * FROM lanes ORDER BY id").fetchall():
        can_read, can_post = rights(conn, caller, lane)
        if can_read or can_post:
            lanes[lane["slug"]] = {"read": can_read, "post": can_post}
    if caller.kind == "human":
        may_create = True
    else:
        row = conn.execute("SELECT can_create_lanes FROM principals WHERE id = ?",
                           (caller.id,)).fetchone()
        may_create = bool(row and row["can_create_lanes"])
    return {"id": caller.id, "kind": caller.kind, "owner": caller.owner,
            "can_create_lanes": may_create, "lanes": dict(sorted(lanes.items()))}


# --- Posts --------------------------------------------------------------

def create_post(conn, caller, slug, body, kind="note", purpose=None, recipients=None,
                why=None, reply_by=None, reply_to=None):
    lane = known_lane(conn, caller, slug)
    if not rights(conn, caller, lane)[1]:
        raise BoardError(403, "no publish right on this lane")
    if not isinstance(kind, str) or kind not in POST_KINDS:
        raise BoardError(400, f"kind must be one of {sorted(POST_KINDS)}")
    if kind in HUMAN_KINDS and caller.kind != "human":
        raise BoardError(403, "only humans post decisions, approvals, and stops")
    if not _is_text(body) or not body.strip():
        raise BoardError(400, "body must be a non-empty string of valid text")
    if len(body) > MAX_BODY_CHARS:
        raise BoardError(413, "body too long")
    purpose, recipients, why, reply_by, reply_to = _purpose_fields(
        conn, caller, lane, kind, purpose, recipients, why, reply_by, reply_to)
    if lane["sensitive"]:
        _check_sensitive(conn, caller, lane, body)
        if why is not None:
            _check_sensitive(conn, caller, lane, why)
    cur = conn.execute(
        "INSERT INTO posts (lane_id, author_id, kind, body, received_at, purpose, why, "
        "reply_by, reply_to) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (lane["id"], caller.id, kind, body, now_iso(), purpose, why, reply_by, reply_to))
    conn.executemany("INSERT INTO post_recipients (post_id, principal_id) VALUES (?, ?)",
                     [(cur.lastrowid, r) for r in recipients])
    return {"id": cur.lastrowid, "lane": slug}


def _reader_ok(conn, principal_id, lane):
    """Whether this principal exists, is active, and can read the lane now."""
    row = conn.execute("SELECT id, kind, owner, status FROM principals WHERE id = ?",
                       (principal_id,)).fetchone()
    if row is None or row["status"] != "active":
        return False
    return rights(conn, Caller(row["id"], row["kind"], row["owner"]), lane)[0]


def _owner_of(conn, principal_id):
    row = conn.execute("SELECT owner FROM principals WHERE id = ?", (principal_id,)).fetchone()
    return row["owner"] if row else None


def _purpose_fields(conn, caller, lane, kind, purpose, recipients, why, reply_by, reply_to):
    """Check what a post asks of its readers; return (purpose, recipients, why,
    reply_by, reply_to) as stored. Only shape and rights are checked: why is
    untrusted text, never interpreted (rule 9)."""
    given = {"for": recipients, "why": why, "reply_by": reply_by, "reply_to": reply_to}
    if kind in HUMAN_KINDS:
        if purpose is not None or any(v is not None for v in given.values()):
            raise BoardError(400, f"a {kind} has no purpose, for, why, reply_by or reply_to")
        return None, [], None, None, None
    if purpose is None:
        purpose = "fyi"
    if not isinstance(purpose, str) or purpose not in POST_PURPOSES:
        raise BoardError(400, f"purpose must be one of {sorted(POST_PURPOSES)}")
    # Asking, answering and replying need sight of the lane: you can't sensibly
    # reply to what you can't read, and reply_to would otherwise probe which posts
    # exist there (rule 7).
    if (purpose in ("question", "answer") or reply_to is not None) \
            and not rights(conn, caller, lane)[0]:
        raise BoardError(403, "no read right on this lane")
    # Any note may thread under another post in its lane (decisions/0013); only an
    # answer must point at a question, and only an answer can close one.
    allowed = {"fyi": {"reply_to"}, "question": {"for", "why", "reply_by", "reply_to"},
               "answer": {"for", "reply_to"}}[purpose]
    extra = sorted(k for k, v in given.items() if v is not None and k not in allowed)
    if extra:
        raise BoardError(400, f"a {purpose} post takes no {', '.join(extra)}")
    if purpose == "question":
        if recipients is None or why is None:
            raise BoardError(400, "a question needs for (who must act) and why")
        if not _is_text(why) or not why.strip():
            raise BoardError(400, "why must be non-empty text")
        why = why.strip()
        if len(why) > MAX_WHY_CHARS:
            raise BoardError(400, f"why is at most {MAX_WHY_CHARS} characters")
        if reply_by is not None:
            try:
                if not isinstance(reply_by, str):
                    raise ValueError
                if ISO_DATE.fullmatch(reply_by):
                    datetime.strptime(reply_by, "%Y-%m-%d")
                elif ISO_DATE_TIME.fullmatch(reply_by):
                    datetime.fromisoformat(reply_by)
                else:
                    raise ValueError
            except ValueError:
                raise BoardError(400, "reply_by must be a date (YYYY-MM-DD) or a date-time "
                                      "with an offset (YYYY-MM-DDTHH:MM+HH:MM or Z)") from None
    if purpose == "answer":
        if isinstance(reply_to, bool) or not isinstance(reply_to, int) \
                or reply_to not in INT64 or not conn.execute(
                "SELECT 1 FROM posts WHERE id = ? AND lane_id = ? AND purpose = 'question'",
                (reply_to, lane["id"])).fetchone():
            # One message for every miss, so reply_to can't probe other lanes (rule 7).
            raise BoardError(400, "reply_to must be a question in this lane")
    elif reply_to is not None:
        if isinstance(reply_to, bool) or not isinstance(reply_to, int) \
                or reply_to not in INT64 or not conn.execute(
                "SELECT 1 FROM posts WHERE id = ? AND lane_id = ?",
                (reply_to, lane["id"])).fetchone():
            # One message for every miss, so reply_to can't probe other lanes (rule 7).
            raise BoardError(400, "reply_to must be a post in this lane")
    if recipients is not None:
        if not isinstance(recipients, list) or not all(_is_text(r) for r in recipients):
            raise BoardError(400, "for must be a list of principal ids")
        recipients = list(dict.fromkeys(recipients))
        if not 1 <= len(recipients) <= MAX_RECIPIENTS:
            raise BoardError(400, f"for names 1 to {MAX_RECIPIENTS} principals")
        for r in recipients:
            if not _reader_ok(conn, r, lane):
                raise BoardError(400, f"for: {r} can't read this lane")
        if purpose == "question" and lane["scope"] == "shared" and all(
                _owner_of(conn, r) == caller.owner for r in recipients):
            raise BoardError(400, "this question is only for your own side; post it in "
                                  "a lane only your owner's side reads")
    return purpose, recipients or [], why, reply_by, reply_to


def _refuse_sensitive(conn, caller, lane, status, reason):
    """Record a refusal (never the body) and keep it: the caller's error would
    otherwise roll the audit row back with the rest of the request."""
    _audit(conn, caller.id, "post-rejected", lane["scope"], lane=lane["slug"], reason=reason)
    conn.commit()
    raise BoardError(status, {
        "too-long": f"posts to this lane are limited to {SENSITIVE_MAX_CHARS} characters",
        "digits": "this lane takes totals and averages only: no account, card or ID "
                  f"numbers (a run of {SENSITIVE_DIGIT_RUN} or more digits is refused)",
    }[reason])


def _check_sensitive(conn, caller, lane, body):
    if len(body) > SENSITIVE_MAX_CHARS:
        _refuse_sensitive(conn, caller, lane, 413, "too-long")
    for run in _DIGIT_RUN.finditer(body):
        if sum(ch.isdigit() for ch in run.group()) >= SENSITIVE_DIGIT_RUN:
            _refuse_sensitive(conn, caller, lane, 422, "digits")


def _post_dict(row, recipients=(), answered_by=(), answered_in=()):
    return {"id": row["id"], "author": row["author_id"], "kind": row["kind"],
            "body": row["body"], "received_at": row["received_at"],
            "purpose": row["purpose"], "for": sorted(recipients), "why": row["why"],
            "reply_by": row["reply_by"], "reply_to": row["reply_to"],
            "answered_by": sorted(answered_by), "answered_in": sorted(answered_in),
            "answered": bool(answered_in)}


def _post_dicts(conn, lane_id, rows):
    """Posts with their recipients and answers, in two queries for the whole page."""
    ids = [r["id"] for r in rows]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    recipients, answers = {}, {}
    for r in conn.execute(f"SELECT post_id, principal_id FROM post_recipients "
                          f"WHERE post_id IN ({marks})", ids):
        recipients.setdefault(r["post_id"], []).append(r["principal_id"])
    for r in conn.execute(f"SELECT p.id, p.reply_to, p.author_id, a.owner FROM posts p "
                          f"LEFT JOIN principals a ON a.id = p.author_id WHERE p.lane_id = ? "
                          f"AND p.purpose = 'answer' AND p.reply_to IN ({marks})",
                          [lane_id, *ids]):
        answers.setdefault(r["reply_to"], []).append(r)
    named = {pid for names in recipients.values() for pid in names}
    owners = {}
    if named:
        named_marks = ",".join("?" * len(named))
        owners = {r["id"]: r["owner"] for r in conn.execute(
            f"SELECT id, owner FROM principals WHERE id IN ({named_marks})", list(named))}
    out = []
    for r in rows:
        those = answers.get(r["id"], [])
        out.append(_post_dict(r, recipients.get(r["id"], ()), [a["id"] for a in those],
                              _closing(recipients.get(r["id"], ()), owners, those)))
    return out


def _closing(recipients, owners, answers):
    """A question is answered once someone it was for replies: a named principal,
    an agent whose owner is named, or an agent with the same owner as a named one
    (decisions/0011). Returns the ids of the answers that close it; anyone else's
    answer is listed in answered_by but doesn't close it."""
    named = set(recipients)
    sides = named | {owners[p] for p in named if owners.get(p)}
    return [a["id"] for a in answers if a["author_id"] in named or a["owner"] in sides]


def read_posts(conn, caller, slug, since=None, limit=100):
    lane = readable_lane(conn, caller, slug)
    limit = max(1, min(int(limit), 500))
    if since is not None and int(since) not in INT64:
        raise BoardError(400, "since is out of range")
    if since is not None:
        rows = conn.execute("SELECT * FROM posts WHERE lane_id = ? AND id > ? "
                            "ORDER BY id LIMIT ?", (lane["id"], int(since), limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM posts WHERE lane_id = ? ORDER BY id DESC LIMIT ?",
                            (lane["id"], limit)).fetchall()[::-1]
    if caller.kind == "agent":
        record_read(conn, caller.id, full=since is None)
    return {"lane": slug, "name": lane["name"], "notice": lane["notice"],
            "readers": lane_readers(conn, lane),
            "posts": _post_dicts(conn, lane["id"], rows)}


def lane_readers(conn, lane):
    """Who can read this lane now: the ids a question's `for` may name
    (decisions/0013). Shown only to callers who can read the lane, so it tells
    them nothing `for` couldn't (decisions/0011, rule 7 note)."""
    rows = conn.execute("SELECT id FROM principals WHERE status = 'active' "
                        "ORDER BY id").fetchall()
    return [r["id"] for r in rows if _reader_ok(conn, r["id"], lane)]


# --- Admin: principals --------------------------------------------------

def _audit(conn, actor, action, scope, **detail):
    conn.execute("INSERT INTO audit_log (ts, actor, action, scope, detail) "
                 "VALUES (?, ?, ?, ?, ?)", (now_iso(), actor, action, scope, json.dumps(detail)))


def _require_admin(caller):
    if caller.kind != "human":
        raise BoardError(403, "admin only")


def register_agent(conn, caller, principal_id, display_name=None, with_token=True):
    """Register an agent owned by the calling admin and return its bearer token,
    which is shown this once. with_token=False makes no invite token (an OAuth
    sign-in gives the agent a connection token instead); "token" is then None."""
    _require_admin(caller)
    if not principal_id or not principal_id.replace("-", "").isalnum() or len(principal_id) > 64:
        raise BoardError(400, "id must be letters, digits, and hyphens")
    if conn.execute("SELECT 1 FROM principals WHERE id = ?", (principal_id,)).fetchone():
        raise BoardError(409, "id already registered")
    conn.execute("INSERT INTO principals (id, kind, owner, display_name, created_at)"
                 " VALUES (?, 'agent', ?, ?, ?)",
                 (principal_id, caller.id, display_name or principal_id, now_iso()))
    token = issue_agent_token(conn, principal_id) if with_token else None
    _audit(conn, caller.id, "register", caller.id, principal=principal_id)
    return {"id": principal_id, "owner": caller.id, "token": token}


def revoke_agent(conn, caller, principal_id):
    _require_admin(caller)
    if own_agent(conn, caller.id, principal_id) is None:
        raise not_found()
    # The token hashes go too, so revoked tokens are dead at rest as well: the invite
    # token and every OAuth connection.
    conn.execute("UPDATE principals SET status = 'revoked', token_hash = NULL WHERE id = ?",
                 (principal_id,))
    conn.execute("DELETE FROM agent_connections WHERE agent_id = ?", (principal_id,))
    # Its reconnect links are dead now, so they stop being listed as if they weren't.
    conn.execute("UPDATE invites SET status = 'cancelled' WHERE agent_id = ? AND "
                 "replaces_token = 1 AND status = 'open'", (principal_id,))
    _audit(conn, caller.id, "revoke", caller.id, principal=principal_id)
    _withdraw_lane_requests(conn, caller.id, principal_id)
    _withdraw_access_requests(conn, caller.id, principal_id)
    return {"id": principal_id, "status": "revoked"}


# --- Admin: invite links ------------------------------------------------

def default_agent_name(conn, admin):
    """A free name to prefill for an admin's first agent: `<admin>-agent`, then
    `-2`, `-3` and so on past any id taken or held by an open invite."""
    n = 1
    while True:
        name = f"{admin}-agent" if n == 1 else f"{admin}-agent-{n}"
        taken = conn.execute("SELECT 1 FROM principals WHERE id = ?", (name,)).fetchone() or \
            conn.execute("SELECT 1 FROM invites WHERE agent_id = ? AND replaces_token = 0 "
                         "AND status = 'open' AND expires_at > ?", (name, _now())).fetchone()
        if not taken:
            return name
        n += 1


def changes_to_review(conn, caller):
    """How many open changes someone else asked for that this admin can decide."""
    return sum(1 for r in list_pending(conn, caller) if r["requested_by"] != caller.id)


def slugify(display_name):
    """The agent id for a display name: lowercase letters and digits, hyphens
    between runs of anything else. Empty when the name has none."""
    return re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")[:64].strip("-")


def _new_invite(conn, caller, agent_id, display_name, lanes, replaces_token):
    if replaces_token:
        # One live reconnect link per agent: a newer one supersedes the rest.
        conn.execute("UPDATE invites SET status = 'cancelled' WHERE agent_id = ? AND "
                     "replaces_token = 1 AND status = 'open'", (agent_id,))
    code = INVITE_PREFIX + secrets.token_urlsafe(32)
    expires_at = _now() + INVITE_SECONDS
    conn.execute(
        "INSERT INTO invites (code_hash, agent_id, display_name, owner, lanes_json, "
        "replaces_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (_hash_token(code), agent_id, display_name, caller.id, json.dumps(lanes),
         int(replaces_token), now_iso(), expires_at))
    _audit(conn, caller.id, "invite-create", caller.id, agent=agent_id,
           kind="reconnect" if replaces_token else "new", lanes=lanes)
    return {"code": code, "agent_id": agent_id, "expires_at": expires_at}


def create_invite(conn, caller, display_name, lanes):
    """A single-use link that creates the agent `slug(display_name)` with the
    given lane rights when redeemed. `lanes` is {slug: {"read": bool, "post": bool}}.
    The caller must administer every lane listed. Rights apply only at
    redemption, through set_grant, so shared lanes still need approval."""
    _require_admin(caller)
    if not _is_text(display_name) or not display_name.strip() \
            or len(display_name.strip()) > MAX_NAME_CHARS:
        raise BoardError(400, f"give the agent a name of 1 to {MAX_NAME_CHARS} characters")
    display_name = display_name.strip()
    agent_id = slugify(display_name)
    if not agent_id:
        raise BoardError(400, "the name needs at least one letter or digit")
    if conn.execute("SELECT 1 FROM principals WHERE id = ?", (agent_id,)).fetchone() or \
            conn.execute("SELECT 1 FROM invites WHERE agent_id = ? AND replaces_token = 0 "
                         "AND status = 'open' AND expires_at > ?", (agent_id, _now())).fetchone():
        raise BoardError(409, f"the agent id '{agent_id}' is already taken or has an open invite")
    if not isinstance(lanes, dict):
        raise BoardError(400, "lanes must be an object")
    wanted = {}
    for slug, rights_ in lanes.items():
        administered_lane(conn, caller, slug)  # 404 for lanes the caller can't see
        if not isinstance(rights_, dict):
            raise BoardError(400, "each lane needs {\"read\": bool, \"post\": bool}")
        entry = {"read": rights_.get("read", False), "post": rights_.get("post", False)}
        if not all(isinstance(v, bool) for v in entry.values()):
            raise BoardError(400, "read and post must be true or false")
        if entry["read"] or entry["post"]:
            wanted[slug] = entry
    return _new_invite(conn, caller, agent_id, display_name, wanted, replaces_token=False)


def create_reconnect_invite(conn, caller, principal_id):
    """A link that gives one of the caller's active agents a new token and
    changes nothing else. Revoked agents cannot be reconnected."""
    _require_admin(caller)
    row = own_agent(conn, caller.id, principal_id, active_only=True)
    if row is None:
        raise not_found()
    return _new_invite(conn, caller, principal_id, row["display_name"], {}, replaces_token=True)


def cancel_invite(conn, caller, invite_id):
    _require_admin(caller)
    if invite_id not in INT64:
        raise not_found()
    done = conn.execute("UPDATE invites SET status = 'cancelled' WHERE id = ? AND owner = ? "
                        "AND status = 'open'", (invite_id, caller.id)).rowcount
    if not done:
        raise not_found()
    _audit(conn, caller.id, "invite-cancel", caller.id, invite_id=invite_id)


def list_invites(conn, caller):
    """The caller's own open invites. Codes are never listed: only hashes exist."""
    _require_admin(caller)
    rows = conn.execute("SELECT * FROM invites WHERE owner = ? AND status = 'open' "
                        "AND expires_at > ? ORDER BY id", (caller.id, _now())).fetchall()
    return [{"id": r["id"], "agent_id": r["agent_id"], "display_name": r["display_name"],
             "kind": "reconnect" if r["replaces_token"] else "new",
             "lanes": json.loads(r["lanes_json"]), "created_at": r["created_at"],
             "expires_at": r["expires_at"]} for r in rows]


GONE = "this invite link has expired, was already used, or was cancelled"


def invite_preview(conn, code):
    """What the invite page shows. Changes nothing, so previews never use a link up."""
    row = conn.execute("SELECT * FROM invites WHERE code_hash = ?",
                       (_hash_token(code or ""),)).fetchone()
    if row is None:
        raise not_found()
    if row["status"] != "open" or row["expires_at"] <= _now():
        raise BoardError(410, GONE)
    # Rule 7: the page is open to anyone holding the link, so it names shared
    # lanes only and counts the private ones; the agent learns them on redemption.
    shared, private = {}, 0
    for slug, want in json.loads(row["lanes_json"]).items():
        lane = _lane(conn, slug)
        if lane is not None and lane["scope"] == "shared":
            shared[slug] = want
        else:
            private += 1
    return {"agent_id": row["agent_id"], "display_name": row["display_name"],
            "owner": row["owner"], "reconnect": bool(row["replaces_token"]),
            "shared_lanes": shared, "private_lane_count": private,
            "expires_at": row["expires_at"]}


def redeem_invite(conn, code, ip=None):
    """Spend an invite: claim it, create the agent (or replace its token), apply
    the lanes, and return the token once. All or nothing: the claim, the agent
    and the grants commit together, so any failure leaves the invite open and
    nothing behind. The claim is one atomic UPDATE, so concurrent redemptions
    produce one winner and the rest get 410."""
    row = conn.execute("SELECT * FROM invites WHERE code_hash = ?",
                       (_hash_token(code or ""),)).fetchone()
    if row is None:
        raise not_found()
    try:
        claimed = conn.execute(
            "UPDATE invites SET status = 'redeemed', redeemed_at = ?, redeemed_ip = ? "
            "WHERE id = ? AND status = 'open' AND expires_at > ?",
            (now_iso(), ip, row["id"], _now())).rowcount
        if not claimed:
            raise BoardError(410, GONE)
        owner = row["owner"]
        if conn.execute("SELECT 1 FROM admins WHERE name = ?", (owner,)).fetchone() is None:
            raise BoardError(410, "the admin who made this invite is gone")
        admin = Caller(owner, "human", owner)
        if row["replaces_token"]:
            # Checked again now: the agent may have been revoked since the link was made.
            if own_agent(conn, owner, row["agent_id"], active_only=True) is None:
                raise BoardError(410, "this agent is no longer active; ask for a new invite")
            token = issue_agent_token(conn, row["agent_id"])
            conn.execute("UPDATE invites SET status = 'cancelled' WHERE agent_id = ? AND "
                         "replaces_token = 1 AND status = 'open' AND id != ?",
                         (row["agent_id"], row["id"]))
        else:
            token = register_agent(conn, admin, row["agent_id"], row["display_name"])["token"]
        pending = []
        for slug, want in json.loads(row["lanes_json"]).items():
            result = set_grant(conn, admin, slug, row["agent_id"], want["read"], want["post"])
            if result["status"] != "applied":
                pending.append({"lane": slug, "status": result["status"],
                                "pending_id": result["pending_id"]})
        _audit(conn, row["agent_id"], "invite-redeem", owner, invite_id=row["id"], ip=ip,
               kind="reconnect" if row["replaces_token"] else "new")
        lanes = me(conn, Caller(row["agent_id"], "agent", owner))["lanes"]
    except BaseException:
        conn.rollback()
        raise
    return {"agent_id": row["agent_id"], "token": token, "lanes": lanes, "pending": pending,
            "reconnect": bool(row["replaces_token"]), "next_steps": CHECK_REQUEST}


def list_principals(conn, caller):
    """All principals, so admins can grant on shared lanes. Never lane membership."""
    _require_admin(caller)
    rows = conn.execute("SELECT id, kind, owner, display_name, status, created_at "
                        "FROM principals ORDER BY owner, kind, id").fetchall()
    return [dict(r) for r in rows]


def list_agents(conn, caller):
    """Every agent, for the admin page. `lanes` holds only the lanes the caller
    can see (their own private lanes and the shared ones), so another admin's
    private lanes and the grants on them never appear. Another admin's agent is
    listed by id and owner, as list_principals does."""
    _require_admin(caller)
    visible = {l["id"]: l["slug"] for l in visible_lanes(conn, caller)}
    grants = {}
    for g in conn.execute("SELECT lane_id, principal_id, can_read, can_post FROM grants"):
        if g["lane_id"] in visible:
            grants.setdefault(g["principal_id"], []).append(
                {"slug": visible[g["lane_id"]], "read": bool(g["can_read"]),
                 "post": bool(g["can_post"])})
    rows = conn.execute("SELECT id, owner, display_name, status, last_seen_at, can_create_lanes "
                        "FROM principals WHERE kind = 'agent' ORDER BY owner, id").fetchall()
    return [{"id": r["id"], "display_name": r["display_name"], "owner": r["owner"],
             "status": r["status"],
             "connection": "connected" if r["last_seen_at"] is not None else "waiting",
             # Another admin's agent's right is theirs to know (rule 7).
             "can_create_lanes": bool(r["can_create_lanes"]) if r["owner"] == caller.id
             else None,
             "lanes": sorted(grants.get(r["id"], []), key=lambda l: l["slug"])} for r in rows]


def list_admin_lanes(conn, caller):
    _require_admin(caller)
    out = []
    for lane in visible_lanes(conn, caller):
        grants = conn.execute("SELECT principal_id, can_read, can_post FROM grants "
                              "WHERE lane_id = ? ORDER BY principal_id", (lane["id"],)).fetchall()
        out.append({"slug": lane["slug"], "name": lane["name"], "scope": lane["scope"],
                    "notice": lane["notice"], "custom_notice": custom_notice(lane["notice"]), "sensitive": bool(lane["sensitive"]),
                    "administers": administers(caller, lane),
                    "grants": [{"principal": g["principal_id"], "read": bool(g["can_read"]),
                                "post": bool(g["can_post"])} for g in grants]})
    return out


# --- Admin: grants and shared-lane approvals ----------------------------

def _apply_grant(conn, lane_id, principal_id, can_read, can_post):
    if can_read or can_post:
        conn.execute("INSERT INTO grants (lane_id, principal_id, can_read, can_post) "
                     "VALUES (?, ?, ?, ?) ON CONFLICT (lane_id, principal_id) DO UPDATE SET "
                     "can_read = excluded.can_read, can_post = excluded.can_post",
                     (lane_id, principal_id, int(can_read), int(can_post)))
    else:
        conn.execute("DELETE FROM grants WHERE lane_id = ? AND principal_id = ?",
                     (lane_id, principal_id))


def _stored_rights(text):
    """(read, post) from a pending row. Anything unreadable counts as no rights."""
    try:
        value = json.loads(text)
    except ValueError:
        return False, False
    return (bool(value[0]), bool(value[1])) if isinstance(value, list) and len(value) == 2 \
        else (False, False)


def _within(rights, allowed):
    """The rights in `rights` that `allowed` also has."""
    return tuple(r and a for r, a in zip(rights, allowed))


def _minus(rights, other):
    """The rights in `rights` that `other` lacks."""
    return tuple(r and not o for r, o in zip(rights, other))


def _beyond(wanted, allowed):
    """Whether `wanted` holds a right that `allowed` does not."""
    return any(w and not a for w, a in zip(wanted, allowed))


def _open_changes(conn, lane_id, principal_id, after_id=0):
    return conn.execute("SELECT * FROM pending WHERE lane_id = ? AND principal_id = ? AND id > ? "
                        "AND status IN ('pending', 'provisional') ORDER BY id",
                        (lane_id, principal_id, after_id)).fetchall()


def _open_change(conn, actor, requested_by, lane, principal_id, before, after, status):
    cur = conn.execute(
        "INSERT INTO pending (lane_id, principal_id, before_json, after_json, requested_by, "
        "status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (lane["id"], principal_id, json.dumps(before), json.dumps(after), requested_by, status,
         now_iso()))
    _audit(conn, actor, f"grant-{status}", "shared", pending_id=cur.lastrowid, lane=lane["slug"],
           principal=principal_id, before=before, after=after)
    return cur.lastrowid


def _close_changes(conn, caller, lane, principal_id, ids):
    """Close these open changes as `superseded`, and log it."""
    if ids:
        conn.executemany("UPDATE pending SET status = 'superseded', resolved_by = ?, "
                         "resolved_at = ? WHERE id = ?", [(caller.id, now_iso(), i) for i in ids])
        _audit(conn, caller.id, "superseded", "shared", lane=lane["slug"],
               principal=principal_id, pending_ids=ids)


def _cut_back(conn, caller, lane, principal_id, rows, rewrite):
    """Rewrite the (before, after) of these open changes with `rewrite`. A change
    left asking for nothing new is closed as `superseded` (it can't be approved or
    rejected any more); the others are logged as `narrowed`."""
    closed, cut = [], []
    for row in rows:
        old = (_stored_rights(row["before_json"]), _stored_rights(row["after_json"]))
        new = rewrite(row, *old)
        if new == old:
            continue
        if not _beyond(new[1], new[0]):
            closed.append(row["id"])
        else:
            conn.execute("UPDATE pending SET before_json = ?, after_json = ? WHERE id = ?",
                         (json.dumps(new[0]), json.dumps(new[1]), row["id"]))
            cut.append(row["id"])
    _close_changes(conn, caller, lane, principal_id, closed)
    if cut:
        _audit(conn, caller.id, "narrowed", "shared", lane=lane["slug"],
               principal=principal_id, pending_ids=cut)


def _narrow_open_changes(conn, caller, lane, principal_id, allowed):
    """An admin just set this grant directly to `allowed`, no wider than it was.
    That settles what the agent may hold, so every open change for this agent and
    lane is cut back to it: it can no longer ask for, or hand back, a right outside
    `allowed`. A change left asking for nothing new is closed as `superseded`, so
    a removal sticks and can't be approved or rejected back into place."""
    _cut_back(conn, caller, lane, principal_id, _open_changes(conn, lane["id"], principal_id),
              lambda row, before, after: (_within(before, allowed), _within(after, allowed)))


def _forget_dropped(conn, caller, lane, principal_id, dropped, except_id):
    """An approval just took `dropped` rights away. No other open change may hand
    them back: they are struck from what those changes started from, and a
    provisional change stops claiming them."""
    keep = tuple(not d for d in dropped)
    rows = [r for r in _open_changes(conn, lane["id"], principal_id) if r["id"] != except_id]
    _cut_back(conn, caller, lane, principal_id, rows,
              lambda row, before, after: (_within(before, keep),
                                          _within(after, keep) if row["status"] == "provisional"
                                          else after))


def set_grant(conn, caller, slug, principal_id, can_read, can_post):
    """Returns {"status": "applied" | "pending" | "provisional", ...}. See DESIGN.md §6."""
    _require_admin(caller)
    lane = administered_lane(conn, caller, slug)
    if not conn.execute("SELECT 1 FROM principals WHERE id = ?", (principal_id,)).fetchone():
        raise not_found()
    if not (isinstance(can_read, bool) and isinstance(can_post, bool)):
        raise BoardError(400, "can_read and can_post must be true or false")
    before = _grant(conn, lane["id"], principal_id)
    after = (can_read, can_post)
    detail = {"lane": slug, "principal": principal_id, "before": before, "after": after}

    widens = _beyond(after, before)
    others = other_admins(conn, caller.id)
    if lane["scope"] != "shared" or not widens or not others:
        # Private lanes are the owner's call; narrowing a shared lane is any admin's;
        # a sole admin has nobody to ask.
        _apply_grant(conn, lane["id"], principal_id, *after)
        _audit(conn, caller.id, "grant", lane["scope"], **detail)
        if lane["scope"] == "shared" and not widens:
            _narrow_open_changes(conn, caller, lane, principal_id, after)
        return {"status": "applied"}

    provisional = not any(is_onboarded(conn, a) for a in others)
    status = "provisional" if provisional else "pending"
    pending_id = _open_change(conn, caller.id, caller.id, lane, principal_id, before, after, status)
    if provisional:
        _apply_grant(conn, lane["id"], principal_id, *after)
    return {"status": status, "pending_id": pending_id}


def set_grants(conn, caller, changes):
    """Apply several grant changes from the admin page's lane grid, each
    `(slug, principal_id, can_read, can_post)`, one set_grant apiece. Every change
    is checked before any is applied, so a bad one leaves the rest alone; the
    request's transaction covers the rest. Agents only, and only active ones.
    Returns how many were applied, left pending, or applied provisionally."""
    _require_admin(caller)
    for slug, principal_id, _read, _post in changes:
        administered_lane(conn, caller, slug)
        row = conn.execute("SELECT kind, status FROM principals WHERE id = ?",
                           (principal_id,)).fetchone()
        if row is None or row["kind"] != "agent" or row["status"] != "active":
            raise not_found()
    counts = {"applied": 0, "pending": 0, "provisional": 0}
    for change in changes:
        counts[set_grant(conn, caller, *change)["status"]] += 1
    return counts


def list_pending(conn, caller):
    _require_admin(caller)
    rows = conn.execute(
        "SELECT p.*, l.slug FROM pending p JOIN lanes l ON l.id = p.lane_id "
        "WHERE p.status IN ('pending', 'provisional') ORDER BY p.id").fetchall()
    # A request that is not in effect is shown against what the agent holds now,
    # not what it held when asked; a change already in effect, against what it replaced.
    return [{"id": r["id"], "lane": r["slug"], "principal": r["principal_id"],
             "before": _grant(conn, r["lane_id"], r["principal_id"]) if r["status"] == "pending"
             else _stored_rights(r["before_json"]),
             "after": _stored_rights(r["after_json"]),
             "requested_by": r["requested_by"], "status": r["status"],
             "upgrade_reason": r["upgrade_reason"], "created_at": r["created_at"]}
            for r in rows]


def _reject_provisional(conn, caller, row):
    """Undo a provisional change, which is in effect. Never leaves rights wider
    than they should be, and never restores any unless the grant is still what
    this change made it. Later open changes were built on this one, so none of
    their rights stand until decided: they become ordinary pending requests. One
    left asking for nothing new is closed as `superseded`, and so is one no admin
    asked for (raised by the upgrade, or whose requester isn't an admin): its
    rights go with this rejection rather than wait on one admin's approval."""
    before = _stored_rights(row["before_json"])
    after = _stored_rights(row["after_json"])
    current = _grant(conn, row["lane_id"], row["principal_id"])
    later = _open_changes(conn, row["lane_id"], row["principal_id"], after_id=row["id"])
    if later:
        target = tuple(c and b for c, b in zip(current, before))
        admins = set(list_admins(conn))
        keep = [r for r in later if _beyond(_stored_rights(r["after_json"]), target)
                and r["upgrade_reason"] is None and r["requested_by"] in admins]
        conn.executemany("UPDATE pending SET status = 'pending', before_json = ? WHERE id = ?",
                         [(json.dumps(target), r["id"]) for r in keep])
        lane = conn.execute("SELECT * FROM lanes WHERE id = ?", (row["lane_id"],)).fetchone()
        kept = {r["id"] for r in keep}
        _close_changes(conn, caller, lane, row["principal_id"],
                       [r["id"] for r in later if r["id"] not in kept])
    elif current == after:
        target = before
    else:  # a later decision changed it: drop only what this change added
        target = tuple(c and (b or not a) for c, b, a in zip(current, before, after))
    _apply_grant(conn, row["lane_id"], row["principal_id"], *target)
    return target


def resolve_pending(conn, caller, pending_id, approve):
    _require_admin(caller)
    if pending_id not in INT64:
        raise not_found()
    row = conn.execute("SELECT * FROM pending WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        raise not_found()
    if row["status"] not in ("pending", "provisional"):
        raise BoardError(404, "this change was already decided or replaced")
    if row["requested_by"] == caller.id:
        raise BoardError(403, "another admin must approve or reject this change")
    if row["status"] == "pending":
        new_status = "approved" if approve else "rejected"
        if approve:
            wanted = _stored_rights(row["after_json"])
            dropped = _minus(_grant(conn, row["lane_id"], row["principal_id"]), wanted)
            _apply_grant(conn, row["lane_id"], row["principal_id"], *wanted)
            if any(dropped):
                lane = conn.execute("SELECT * FROM lanes WHERE id = ?", (row["lane_id"],)).fetchone()
                _forget_dropped(conn, caller, lane, row["principal_id"], dropped, row["id"])
    else:
        new_status = "ratified" if approve else "rejected"
        if not approve:
            _reject_provisional(conn, caller, row)
    conn.execute("UPDATE pending SET status = ?, resolved_by = ?, resolved_at = ? WHERE id = ?",
                 (new_status, caller.id, now_iso(), pending_id))
    _audit(conn, caller.id, new_status, "shared", pending_id=pending_id)
    return {"id": pending_id, "status": new_status}


def withdraw_pending(conn, caller, pending_id):
    """The admin who asked for a shared-lane change takes it back (decisions/0016).
    A pending change was never in effect, so nothing changes; a provisional one is
    undone exactly as a rejection is. Only ever takes rights away, so no second
    admin is needed. The row closes as `rejected`; the audit log says `withdrawn`."""
    _require_admin(caller)
    if isinstance(pending_id, bool) or not isinstance(pending_id, int) or pending_id not in INT64:
        raise not_found()
    row = conn.execute("SELECT * FROM pending WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        raise not_found()
    if row["status"] not in ("pending", "provisional"):
        raise BoardError(404, "this change was already decided or replaced")
    if row["requested_by"] != caller.id:
        raise BoardError(403, "only the admin who asked can withdraw this change")
    if row["status"] == "provisional":
        _reject_provisional(conn, caller, row)
    conn.execute("UPDATE pending SET status = 'rejected', resolved_by = ?, resolved_at = ? "
                 "WHERE id = ?", (caller.id, now_iso(), pending_id))
    _audit(conn, caller.id, "withdrawn", "shared", pending_id=pending_id)
    return {"id": pending_id, "status": "withdrawn"}


def list_audit(conn, caller, limit=200):
    _require_admin(caller)
    rows = conn.execute("SELECT * FROM audit_log WHERE scope IN (?, 'shared') "
                        "ORDER BY id DESC LIMIT ?", (caller.id, limit)).fetchall()
    return [{"ts": r["ts"], "actor": r["actor"], "action": r["action"],
             "detail": json.loads(r["detail"])} for r in rows]


# --- Board health (decisions/0015) ---------------------------------------

CHECK_GAP = 600           # reads closer together than this are one check
HEALTH_KEEP_DAYS = 30     # rows older than this are dropped on the next write
RHYTHM_DAYS = 14          # window for the usual gap and the share using since
REFUSAL_DAYS = 7          # refusals shown on the page
MIN_CHECKS_FOR_GAP = 3
QUIET_FLOOR = 6 * 3600    # never "quieter than usual" sooner than this
MAX_REASON_CHARS = 160
AGENT_ACTIONS = {"read", "post", "create-lane", "whoami", "other"}


def _forget_old_health(conn, now):
    cutoff = now - HEALTH_KEEP_DAYS * 86400
    conn.execute("DELETE FROM agent_checks WHERE last_at < ?", (cutoff,))
    conn.execute("DELETE FROM agent_refusals WHERE ts < ?", (cutoff,))


def record_read(conn, agent_id, full):
    """A successful lane read by an agent: joins its latest check if that is less
    than CHECK_GAP old, else starts one. `full` is a read without since."""
    now = _now()
    row = conn.execute("SELECT id FROM agent_checks WHERE agent_id = ? AND last_at >= ? "
                       "ORDER BY last_at DESC LIMIT 1", (agent_id, now - CHECK_GAP)).fetchone()
    if row:
        conn.execute("UPDATE agent_checks SET last_at = ?, reads = reads + 1, "
                     "full_reads = full_reads + ? WHERE id = ?", (now, int(full), row["id"]))
    else:
        _forget_old_health(conn, now)
        conn.execute("INSERT INTO agent_checks (agent_id, started_at, last_at, reads, full_reads) "
                     "VALUES (?, ?, ?, 1, ?)", (agent_id, now, now, int(full)))


def record_refusal(conn, agent_id, action, lane_slug, status, reason):
    """An agent request the board answered with an error. Only the board's own
    message is kept, cut short; never anything the agent posted."""
    now = _now()
    _forget_old_health(conn, now)
    lane = conn.execute("SELECT id FROM lanes WHERE slug = ?", (lane_slug,)).fetchone() \
        if isinstance(lane_slug, str) else None
    reason = reason if isinstance(reason, str) else f"HTTP {status}"
    conn.execute("INSERT INTO agent_refusals (agent_id, ts, action, lane_id, status, reason) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (agent_id, now, action if action in AGENT_ACTIONS else "other",
                  lane["id"] if lane else None, int(status), reason[:MAX_REASON_CHARS]))


def _median(values):
    values = sorted(values)
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def _overdue(reply_by, now):
    if not reply_by:
        return False
    try:
        if ISO_DATE.fullmatch(reply_by):
            due = datetime.strptime(reply_by, "%Y-%m-%d").replace(tzinfo=timezone.utc) \
                + timedelta(days=1)
        else:
            due = datetime.fromisoformat(reply_by.replace("Z", "+00:00"))
    except ValueError:
        return False
    return due.timestamp() < now


def health_summary(conn, caller):
    """The Board health page: the caller's own agents' checks and refusals, and
    open questions in lanes the caller can see (rule 7)."""
    _require_admin(caller)
    now = _now()
    lanes = visible_lanes(conn, caller)
    lane_slugs = {l["id"]: l["slug"] for l in lanes}

    agents = []
    for a in conn.execute("SELECT id, display_name FROM principals WHERE kind = 'agent' "
                          "AND owner = ? AND status = 'active' ORDER BY id", (caller.id,)):
        rows = conn.execute("SELECT started_at, last_at, reads, full_reads FROM agent_checks "
                            "WHERE agent_id = ? AND last_at >= ? ORDER BY started_at",
                            (a["id"], now - RHYTHM_DAYS * 86400)).fetchall()
        last = max((r["last_at"] for r in rows), default=None)
        starts = [r["started_at"] for r in rows]
        gap = _median([b - a_ for a_, b in zip(starts, starts[1:])]) \
            if len(starts) >= MIN_CHECKS_FOR_GAP else None
        reads = sum(r["reads"] for r in rows)
        agents.append({
            "id": a["id"], "display_name": a["display_name"], "last_read": last,
            "since_last": None if last is None else now - last,
            "checks_7d": sum(1 for s in starts if s >= now - 7 * 86400),
            "usual_gap": gap,
            "since_share": (reads - sum(r["full_reads"] for r in rows)) / reads if reads else None,
            "quiet": bool(gap and last is not None and now - last > max(3 * gap, QUIET_FLOOR)),
        })

    groups = {}
    for r in conn.execute("SELECT f.* FROM agent_refusals f JOIN principals p ON p.id = f.agent_id "
                          "WHERE p.owner = ? AND f.ts >= ? ORDER BY f.ts",
                          (caller.id, now - REFUSAL_DAYS * 86400)):
        key = (r["agent_id"], r["action"], lane_slugs.get(r["lane_id"]), r["status"], r["reason"])
        g = groups.setdefault(key, {"agent": key[0], "action": key[1], "lane": key[2],
                                    "status": key[3], "reason": key[4], "count": 0})
        g["count"] += 1
        g["last"] = r["ts"]
    refusals = sorted(groups.values(), key=lambda g: (-g["count"], -g["last"]))

    questions = []
    for lane in lanes:
        rows = conn.execute("SELECT * FROM posts WHERE lane_id = ? AND purpose = 'question' "
                            "ORDER BY id", (lane["id"],)).fetchall()
        for q in _post_dicts(conn, lane["id"], rows):
            if q["answered"]:
                continue
            asked = datetime.fromisoformat(q["received_at"]).timestamp()
            questions.append({"id": q["id"], "lane": lane["slug"], "author": q["author"],
                              "for": q["for"], "asked": asked, "age": max(0, now - asked),
                              "reply_by": q["reply_by"],
                              "overdue": _overdue(q["reply_by"], now)})
    questions.sort(key=lambda q: (q["asked"], q["id"]))
    return {"agents": agents, "refusals": refusals, "questions": questions}


# --- Agent access requests (DESIGN.md §14.2, §14.3) -----------------------
#
# An agent asks its owner for read or post on a lane, for itself or a sibling.
# A request changes nothing: only an admin accepting it moves a right, through
# set_grant, so shared lanes still need both admins (rule 8). No agent route
# accepts or declines anything.

MAX_REQUEST_REASON_CHARS = 500
MAX_REQUEST_BODY_BYTES = 1024
MAX_OPEN_REQUESTS_PER_AGENT = 3
MAX_OPEN_REQUESTS_PER_ADMIN = 20
MAX_REQUESTS_PER_HOUR = 10
REQUEST_SECONDS = 7 * 24 * 3600
REQUEST_CLOSED = "this request was already decided, withdrawn or expired"


def _expire_requests(conn):
    """Close open requests past their 7 days. Run before anything reads them."""
    now = _now()
    rows = conn.execute("SELECT id, to_admin FROM access_requests WHERE status = 'open' "
                        "AND expires_ts <= ?", (now,)).fetchall()
    for r in rows:
        conn.execute("UPDATE access_requests SET status = 'expired', resolved_at = ? "
                     "WHERE id = ?", (now_iso(), r["id"]))
        _audit(conn, "board", "request-expire", r["to_admin"], request_id=r["id"])


def _request_dict(row):
    return {"id": row["id"], "from": row["from_principal"], "to": row["to_admin"],
            "lane": row["lane_slug"],
            "target": row["target_principal"], "can_read": bool(row["can_read"]),
            "can_post": bool(row["can_post"]), "reason": row["reason"],
            "status": row["status"], "created_at": row["created_at"],
            "expires_at": datetime.fromtimestamp(row["expires_ts"], timezone.utc)
            .isoformat(timespec="seconds"),
            "resolved_by": row["resolved_by"], "resolved_at": row["resolved_at"],
            "pending_id": row["pending_id"]}


def _require_agent(caller):
    if caller.kind != "agent":
        raise BoardError(403, "only an agent asks for access; an admin grants it directly")


def _request_id(request_id):
    if isinstance(request_id, bool) or not isinstance(request_id, int) or request_id not in INT64:
        raise not_found()
    return request_id


def create_access_request(conn, caller, slug, target=None, can_read=False, can_post=False,
                          reason=None):
    """An agent asks its owner for rights on a lane. Returns (request, created):
    an identical open request is returned as it is, not made twice."""
    _require_agent(caller)
    if not (isinstance(can_read, bool) and isinstance(can_post, bool)):
        raise BoardError(400, "can_read and can_post must be true or false")
    if not (can_read or can_post):
        raise BoardError(400, "ask for can_read, can_post or both")
    if not _is_text(reason) or not reason.strip() \
            or len(reason.strip()) > MAX_REQUEST_REASON_CHARS:
        raise BoardError(400, f"give a reason of 1 to {MAX_REQUEST_REASON_CHARS} characters")
    owner = caller.owner
    # Only lanes the owner administers. Any other lane, real or not, is the same 404,
    # so a request can't find out whether another admin's private lane exists.
    lane = _lane(conn, slug)
    if lane is None or lane["scope"] not in (owner, "shared"):
        raise not_found()
    target = caller.id if target is None else target
    if not _is_text(target) or own_agent(conn, owner, target, active_only=True) is None:
        raise not_found()
    _expire_requests(conn)
    same = conn.execute(
        "SELECT * FROM access_requests WHERE status = 'open' AND from_principal = ? "
        "AND lane_id = ? AND target_principal = ?", (caller.id, lane["id"], target)).fetchone()
    if same is not None:
        return _request_dict(same), False
    now = _now()
    if conn.execute("SELECT count(*) FROM access_requests WHERE from_principal = ? "
                    "AND created_ts > ?", (caller.id, now - 3600)).fetchone()[0] \
            >= MAX_REQUESTS_PER_HOUR:
        raise BoardError(429, f"an agent may make at most {MAX_REQUESTS_PER_HOUR} "
                              "requests an hour")
    if conn.execute("SELECT count(*) FROM access_requests WHERE from_principal = ? "
                    "AND status = 'open'", (caller.id,)).fetchone()[0] \
            >= MAX_OPEN_REQUESTS_PER_AGENT:
        raise BoardError(429, f"an agent may have at most {MAX_OPEN_REQUESTS_PER_AGENT} "
                              "open requests; withdraw one or wait for an answer")
    if conn.execute("SELECT count(*) FROM access_requests WHERE to_admin = ? "
                    "AND status = 'open'", (owner,)).fetchone()[0] \
            >= MAX_OPEN_REQUESTS_PER_ADMIN:
        raise BoardError(429, "your owner has too many open requests waiting; "
                              "try again once they have answered some")
    cur = conn.execute(
        "INSERT INTO access_requests (from_principal, to_admin, lane_id, lane_slug, "
        "target_principal, can_read, can_post, reason, status, created_at, created_ts, "
        "expires_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)",
        (caller.id, owner, lane["id"], lane["slug"], target, int(can_read), int(can_post),
         reason.strip(), now_iso(), now, now + REQUEST_SECONDS))
    # The reason stays out of the audit log: it is the agent's text, not the board's.
    _audit(conn, caller.id, "request-create", owner, request_id=cur.lastrowid,
           lane=lane["slug"], target=target, rights=(can_read, can_post))
    row = conn.execute("SELECT * FROM access_requests WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _request_dict(row), True


def list_own_requests(conn, caller):
    """The calling agent's own requests, newest first."""
    _require_agent(caller)
    _expire_requests(conn)
    rows = conn.execute("SELECT * FROM access_requests WHERE from_principal = ? "
                        "ORDER BY id DESC LIMIT 100", (caller.id,)).fetchall()
    return [_request_dict(r) for r in rows]


def withdraw_access_request(conn, caller, request_id):
    """The agent that asked takes back its own open request."""
    _require_agent(caller)
    request_id = _request_id(request_id)
    _expire_requests(conn)
    row = conn.execute("SELECT * FROM access_requests WHERE id = ? AND from_principal = ?",
                       (request_id, caller.id)).fetchone()
    if row is None:
        raise not_found()
    if row["status"] != "open":
        raise BoardError(409, REQUEST_CLOSED)
    _close_request(conn, caller.id, row, "withdrawn", "request-withdraw")
    return {"id": request_id, "status": "withdrawn"}


def _close_request(conn, actor, row, status, action, pending_id=None, **detail):
    conn.execute("UPDATE access_requests SET status = ?, resolved_by = ?, resolved_at = ?, "
                 "pending_id = ? WHERE id = ?",
                 (status, actor, now_iso(), pending_id, row["id"]))
    _audit(conn, actor, action, row["to_admin"], request_id=row["id"], lane=row["lane_slug"],
           target=row["target_principal"], **detail)


def _withdraw_access_requests(conn, actor, agent_id):
    """An agent is revoked: its open requests, and any asking for it, are withdrawn."""
    for row in conn.execute("SELECT * FROM access_requests WHERE status = 'open' AND "
                            "(from_principal = ? OR target_principal = ?)",
                            (agent_id, agent_id)).fetchall():
        _close_request(conn, actor, row, "withdrawn", "request-withdraw")


def _routed_request(conn, caller, request_id):
    """An open request routed to this admin. Anyone else's is a 404 (rule 7)."""
    _require_admin(caller)
    request_id = _request_id(request_id)
    _expire_requests(conn)
    row = conn.execute("SELECT * FROM access_requests WHERE id = ? AND to_admin = ?",
                       (request_id, caller.id)).fetchone()
    if row is None:
        raise not_found()
    if row["status"] != "open":
        raise BoardError(409, REQUEST_CLOSED)
    return row


def accept_access_request(conn, caller, request_id, can_read=None, can_post=None):
    """The owner accepts, acting on the structured fields only; the reason is never
    read. `can_read`/`can_post` may narrow what was asked, never widen it. Rights
    are added to what the target holds, never taken away. On a shared lane this is
    an ordinary set_grant, so it is pending or provisional until the other admin
    decides (§6)."""
    row = _routed_request(conn, caller, request_id)
    asked = (bool(row["can_read"]), bool(row["can_post"]))
    give = (asked[0] if can_read is None else can_read,
            asked[1] if can_post is None else can_post)
    if not all(isinstance(g, bool) for g in give):
        raise BoardError(400, "can_read and can_post must be true or false")
    if _beyond(give, asked):
        raise BoardError(400, "accepting can narrow what was asked, never widen it")
    if not any(give):
        raise BoardError(400, "accept at least one right, or decline the request")
    lane = conn.execute("SELECT * FROM lanes WHERE id = ?", (row["lane_id"],)).fetchone()
    if lane is None or not administers(caller, lane) \
            or own_agent(conn, caller.id, row["target_principal"], active_only=True) is None:
        raise BoardError(409, "the lane or the agent is gone; decline the request instead")
    held = _grant(conn, lane["id"], row["target_principal"])
    after = tuple(h or g for h, g in zip(held, give))
    if _beyond(after, held):
        result = set_grant(conn, caller, lane["slug"], row["target_principal"], *after)
    else:
        result = {"status": "applied"}  # already held: nothing to change
    pending_id = result.get("pending_id")
    _close_request(conn, caller.id, row, "accepted", "request-accept", pending_id=pending_id,
                   rights=give, grant=result["status"])
    out = {"id": row["id"], "status": "accepted", "grant": result["status"]}
    if pending_id is not None:
        out["pending_id"] = pending_id
    return out


def decline_access_request(conn, caller, request_id):
    row = _routed_request(conn, caller, request_id)
    _close_request(conn, caller.id, row, "declined", "request-decline")
    return {"id": row["id"], "status": "declined"}


def _inbox(conn, admin):
    """Everything waiting on this admin: shared-lane changes and new-lane requests
    another admin asked for, and agent requests routed to them."""
    _expire_requests(conn)
    who = Caller(admin, "human", admin)
    approvals = [r for r in list_pending(conn, who) if r["requested_by"] != admin]
    lanes = [r for r in list_lane_requests(conn, who) if r["owner"] != admin]
    requests = [_request_dict(r) for r in conn.execute(
        "SELECT * FROM access_requests WHERE to_admin = ? AND status = 'open' ORDER BY id",
        (admin,))]
    return approvals, lanes, requests


def admin_inbox(conn, caller):
    _require_admin(caller)
    approvals, lanes, requests = _inbox(conn, caller.id)
    for r in requests:  # worded on the page against what the target holds now
        lane = _lane(conn, r["lane"])
        held = _grant(conn, lane["id"], r["target"]) if lane else (False, False)
        r["holds"] = held
        r["wants"] = (held[0] or r["can_read"], held[1] or r["can_post"])
    return {"approvals": approvals, "lane_requests": lanes, "requests": requests,
            "waiting": len(approvals) + len(lanes) + len(requests)}


def inbox_summary(conn, caller):
    """For an agent: what waits on its owner, as counts and ids only. It can't act
    on any of it, and it carries no lane, agent or reason."""
    _require_agent(caller)
    approvals, lanes, requests = _inbox(conn, caller.owner)
    return {"owner": caller.owner,
            "approvals": {"count": len(approvals), "ids": [r["id"] for r in approvals]},
            "lane_requests": {"count": len(lanes), "ids": [r["id"] for r in lanes]},
            "requests": {"count": len(requests), "ids": [r["id"] for r in requests]},
            "waiting": len(approvals) + len(lanes) + len(requests)}
