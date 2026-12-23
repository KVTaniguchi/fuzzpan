# Updating the board from a phone: SSH hardening

Goal: run `fuzzpan-update` from a phone SSH app, with a key that never leaves
the phone, an account that can do almost nothing else, and SSH reachable only
over Tailscale.

This is the hardening. For just running an update from a phone, see
`docs/update-from-a-phone.md`.

The end state:

- **Key:** made inside the phone's secure hardware, unlocked with Face ID, never
  copied anywhere.
- **Account:** a normal user `deploy`, not in the `docker` group. Its only
  admin right is `sudo fuzzpan-update`, and that asks for its password.
- **sshd:** no root login, no passwords, only `deploy` may log in.
- **Firewall:** port 22 open only on the Tailscale interface. 80 and 443 stay
  public for the board.

Time: about 15 to 20 minutes.

> **Don't lock yourself out.** Keep one root SSH session open for the whole
> procedure, and test each step from a *second* session before closing the
> first. If you do get locked out, DigitalOcean's **Recovery Console** (in the
> droplet's Access page) logs in with a password, not SSH. The `deploy` password
> set in step 2 works there.

## 1. Install Tailscale (on the server, as root)

```sh
curl -fsSL https://tailscale.com/install.sh | sh   # or download with curl -fsSLO, read it, then run it
tailscale up                                       # open the printed link and approve the server
tailscale status                                   # note the server's MagicDNS name or 100.x address
```

Install Tailscale on the phone and sign in to the same account. Port 22 stays
public until step 6, so nothing can lock you out yet.

Use plain sshd over Tailscale, not "Tailscale SSH". That way the phone's own
key is still what lets you in, and your Tailscale account alone isn't enough.

## 2. Create the `deploy` user (on the server, as root)

```sh
adduser --gecos "" deploy          # set a strong password; sudo and the Recovery Console use it
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
```

Don't add `deploy` to the `docker` group or the `sudo` group. Either one gives
full root.

## 3. Allow exactly one admin command

```sh
visudo -f /etc/sudoers.d/fuzzpan-update
```

Put in these lines:

```
# deploy may run fuzzpan-update with these exact arguments and nothing else.
# It asks for deploy's password (no NOPASSWD): the phone key is the first
# factor, the password the second.
deploy ALL=(root) /usr/local/bin/fuzzpan-update "", /usr/local/bin/fuzzpan-update --yes, /usr/local/bin/fuzzpan-update --check
```

`""` means "no arguments". `--ref` and `--force` are left out on purpose, so a
stolen phone can't roll the board back to an old release. If you ever need
them, use the Recovery Console.

If the board isn't in `/opt/fuzzpan`, the rule must name its folder, since only these exact
arguments are allowed: replace `""` with `--dir /path/to/board`, and write the other two as
`--dir /path/to/board --yes` and `--dir /path/to/board --check`. Then type them in that order.
That folder must belong to root, not `deploy`: the update runs its files as root, so
whoever can edit them has full root.

Check it:

```sh
sudo -l -U deploy                  # should list only those three
```

## 4. Make the key on the phone

In your SSH app, create a new key of the kind kept in the phone's secure
hardware: in Blink Shell, a **Secure Enclave** key. If your app can't do that,
use an Ed25519 key protected with Face ID. Copy the **public** key only. It's
one line starting `ecdsa-sha2-nistp256` or `ssh-ed25519`.

On the server:

```sh
nano /home/deploy/.ssh/authorized_keys        # paste the public key line
chown deploy:deploy /home/deploy/.ssh/authorized_keys
chmod 600 /home/deploy/.ssh/authorized_keys
```

Add a second public key from another device you control, as a spare. If the
phone is lost, you then still have a way in that doesn't depend on the Recovery
Console.

**Test now,** from the phone over Tailscale: `ssh deploy@<server's tailscale name>`, then
`fuzzpan-update --check`. Don't continue until this works.

## 5. Lock down sshd

```sh
cat > /etc/ssh/sshd_config.d/10-hardening.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AllowUsers deploy
MaxAuthTries 3
X11Forwarding no
EOF
sshd -t && systemctl reload ssh
```

sshd uses the first value it finds, and `10-` sorts before cloud images'
`50-cloud-init.conf`, which sometimes turns passwords back on. Confirm what's
actually in effect:

```sh
sshd -T | grep -Ei '^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication|allowusers)'
```

Expected: `permitrootlogin no`, `passwordauthentication no`,
`kbdinteractiveauthentication no`, `allowusers deploy`.

**Test again** from the phone in a new session. Only then close the root session.

## 6. Close port 22 to the internet

```sh
ufw allow in on tailscale0 to any port 22 proto tcp
ufw delete allow 22/tcp
ufw status verbose        # expect: 22 on tailscale0 only; 80 and 443 from anywhere
```

**Test** from the phone over Tailscale once more.

If a DigitalOcean Cloud Firewall is attached to the droplet, remove its public
SSH rule as well. DigitalOcean's regular Droplet Console connects over SSH and
will stop working. The Recovery Console still works.

## Updating from the phone afterwards

```sh
ssh deploy@<server's tailscale name>
fuzzpan-update --check        # what's installed, what's newest
sudo fuzzpan-update           # asks, then backs up, upgrades, rolls back on failure
```

From a computer, the existing script works with the new user:
`BOARD_SSH=deploy@<server's tailscale name> scripts/update_remote.sh`.

## What this breaks, and what to do about it

- **`backup_pull.sh` as root stops working** once root login is off. It also
  needs Docker, which `deploy` deliberately can't use. When backups move to
  their new home, give them their own narrow rule. Use either a sudoers line
  for one backup wrapper script, or a separate key with `command=` in
  `authorized_keys`. Don't add `deploy` to the `docker` group.
- **`install.sh` notes that use `root@`** (its closing instructions) need
  `deploy@` plus `sudo`, or the Recovery Console.
