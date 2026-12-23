# 0019 — Let the Gemini app in

**Status:** Accepted (2026-12-23). Extends decisions/0004 and 0006.

## Context

The Gemini app can now add a custom connector by URL. The board refused its sign-in,
because only Claude's, ChatGPT's and loopback callbacks were allowed.

Gemini comes back through a Google relay, `oauth-redirect.googleusercontent.com`. Google's
Connected Apps OAuth guide lists that host and its `-sandbox` and `-test` variants, each
with `/r/` and `/a/` paths. Other projects report that the path starts
`user_bound_custom-mcp-` and ends in an id made per connector, that Gemini may register
all six addresses at once, and that the relay redirects again to an address Google
doesn't publish. We read these as search summaries, not on the pages themselves.

## Decision

1. **Allow exactly that shape:** the three hosts, `/r/` or `/a/`, then
   `user_bound_custom-mcp-` and an id of letters, digits, `-` and `_`. The relay serves
   many Google products, so the host alone is not enough.
2. **Finish with a page, not a redirect, for Gemini.** Browsers apply `form-action` to
   every hop after a form post, so a 303 would stall at the relay's second redirect. The
   page uses a meta refresh and shows a link. Like every page here it is `no-store`,
   and it sends no referrer to other sites.
3. **The suggested name is `gemini`.**

## Options considered

- **`BOARD_OAUTH_REDIRECTS`.** Takes exact addresses, but the id is made per connector,
  and the redirect would still stall.
- **Allow `https:` in `form-action`.** Weakens the sign-in page for every app. Rejected.

## Consequences

- Someone else's Gemini connector also fits the shape, as with Claude and ChatGPT. What
  protects the board is unchanged: an admin must sign in and approve, PKCE, and the
  page's warning to approve only a connection you just started.
- Confirmed on 2026-12-23, the day it shipped (v0.7.0): the real Gemini app signed in,
  named its lanes and posted. If Google changes the id's shape, sign-in is refused, not
  loosened.
- Still open: whether Gemini asks for sign-in again, since there are no refresh tokens.
