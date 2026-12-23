# Update the board from a phone

No computer needed. These steps updated a real board from v0.6.0 to v0.7.0 on an iPhone
(2026-12-23), using Termius and a DigitalOcean droplet. Menu names may differ.

This signs in as `root`. To limit what a stolen phone could do, follow
`docs/ssh-hardening.md` afterwards.

## Once: let the phone in

A provider's web console may not accept a paste, so the phone's public key goes through
GitHub, and only one short line has to be typed.

1. In your SSH app, make an ED25519 key and copy its **public** half. The private half
   never leaves the phone.
2. Add it at `github.com/settings/ssh/new` as an authentication key. Look over the
   others at `github.com/settings/keys`: **every one gets root on the server** in the
   next step, so first remove any you don't recognize or need.
3. In the provider's web console, signed in as root, type (with your GitHub name):

   ```sh
   ssh-import-id gh:YOUR-NAME
   ```

4. In the SSH app, add a host: the server's IP address, user `root`, that key, no
   password. Connect.
5. You can now delete the phone's key from GitHub. The server keeps its own copy.

## Each update

The release must be published on GitHub first; a merged pull request is not enough.

1. Find the board's folder, under `CONFIG FILES`:

   ```sh
   docker compose ls
   ```

2. Paste this with your folder in the first line. It says what is installed and what is
   newest, and changes nothing:

   ```sh
   BOARD=/opt/fuzzpan
   fuzzpan-update --check --dir "$BOARD"
   ```

   If you have edited `docker-compose.yml` or `Caddyfile` by hand, stop: an update replaces
   them. It keeps `.env` and your data.
3. Update. This runs in the background, so it carries on if the phone locks or the
   connection drops. It doesn't ask first:

   ```sh
   nohup fuzzpan-update --yes --dir "$BOARD" > /root/fuzzpan-update.log 2>&1 &
   tail -f /root/fuzzpan-update.log
   ```

   It backs up the database, rebuilds for a few minutes, and puts the old version back if
   the new one doesn't start. Wait for `== Upgraded`, then press Ctrl-C to stop watching.
   After a dropped connection, reconnect and run the `tail` line again.
4. Open the board and check it looks right. The log says how to delete the
   pre-upgrade backup, which holds the same secrets as the database.

That backup is on the server itself, so it doesn't help if the server is lost. See
`docs/break-glass.md` section 4 for backups that don't need a home computer.
