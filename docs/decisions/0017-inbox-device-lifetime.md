# 0017 — An inbox device lasts 90 days, and enrolling one needs a fresh code

**Status:** Accepted (2026-12-14). Resolves open question Q6. Not built yet: it
lands with step 4 of the inbox build order (DESIGN.md §14.7).

## Context

The inbox (§14.4) lets an admin resolve an item from a phone through a one-tap
link. A link alone is not a credential: the phone must also hold an inbox device
cookie, set once from `/admin`. Q6 asked how long that cookie lives (30 days,
90 days, or until revoked) and whether enrolling again needs the authenticator
code.

## Decision

1. **Lifetime: 90 days from enrollment, fixed.** Using the device does not
   extend it. The board stores the expiry and checks it on every request; the
   cookie's own `Max-Age` matches, but the stored value is what counts. An
   expired device fails exactly like a revoked one.
2. **Every enrollment needs a current authenticator code, entered then.** This
   covers the first enrollment and every re-enrollment (after expiry, on a new
   phone, or after a revoke). Being logged in to `/admin` is not enough on its
   own: a session left open on a shared computer must not be able to mint a
   90-day credential. This is the same reasoning as changing your password or
   authenticator (§5.3), but a code alone is asked here because the device
   can only resolve inbox items.
3. **Wrong codes count toward the existing login lockout.** An enrollment
   attempt with a wrong code is a failed attempt for that admin, as at login.
4. **Revocation stays instant (rule 4).** An admin can revoke a device on
   `/admin` before its 90 days are up, and it fails on its next request.
5. **Nothing else changes.** The cookie is still HttpOnly, Secure,
   SameSite=Strict, scoped to `/i/`, stored hashed, and can only resolve inbox
   items for its admin.

## Consequences

- An admin who uses one-tap links re-enrolls their phone about four times a year,
  with a code each time.
- A stolen phone's cookie works for at most 90 days unless revoked, and only
  for inbox items: never grants, tokens or agents.
- Tests to add with step 4: a device past 90 days fails; using a device does not
  extend it; enrolling without a code, or with a wrong or replayed code, fails
  and counts toward lockout; a revoked device fails on its next request.
