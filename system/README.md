# System files

`install.sh` installs these files as root. Updates never install them: when they
change, pull as root and run `install.sh` again (read the changes first).

- `termbot.service`: the bot.
- `termbot-approval.socket`: command requests from other local programs, started
  together with the bot.
- `termbot-update`: root updater and client (`/usr/local/bin`).
- `termbot-update.socket`, `termbot-update@.service`: requests from unprivileged users.
- `termbot-update-install@.service`: one installation, in its own cgroup.
- `termbot-update-check.service`, `.timer`: check 3 minutes after boot and every 12 hours;
  also finishes an installation that was interrupted.
- `termbot-2fa`: shows or renews the TOTP secret (installed to `/usr/local/sbin`).
  It refuses to run inside the Terminal bot.

## Paths (root owned)

- `/opt/termbot/releases/<commit>/`, `/opt/termbot/current`: installed Python files (last 3 kept).
- `/var/lib/termbot-update/`: `status.json`, `candidate.diff` (world readable);
  `private/` holds the bare clone, lock, transaction and the backup of the old unit.
- `/etc/termbot/config.env`: settings, mode 0600.
- `/run/termbot-update.sock`: mode 0660, owner `termbot`, group `claudebot`
  (set by `install.sh` in a drop-in; `root` where the user does not exist).
- `/run/termbot-approval.sock`: the same owner, group and mode. No network port.

## Commands

```
termbot-update status | check | update
sudo termbot-update install HASH | rollback | legacy
```

`rollback` returns to the previous release. `legacy` restores the service file that
existed before the first installation. `bootstrap` and `activate` are used by `install.sh`.

## Permissions

Only root may install. The unlocked Terminal bot does that with
`sudo -n /usr/local/bin/termbot-update install HASH`; the socket answers `not_allowed`.
The `claudebot` user can only ask for a check.

The socket takes one line: `check` or `install <40 hex>`. The answer is one JSON line.

## Command requests

Other local programs can ask the bot to run commands. They can only submit, query and
cancel a request; approving happens in Telegram. The bot also checks the sender's
user id: only the users in `REQUEST_USERS` in `config.env` (default `claudebot`) are
answered, not root and not `termbot`.

If the `claudebot` user is created after the installation, run `install.sh` again so
that its group gets access. Do not start the socket by hand while the bot runs:
systemd refuses that. Restart `termbot` instead.

## Updating

- Root never executes code from the repository. It copies only the files named in the
  updater's profile block, as regular files of at most 1 MB, UTF-8 encoded, and
  compiles them as `nobody` to check the syntax.
- A running command refuses the installation (`result=busy`).
- After the restart the bot must stay up for 20 seconds and report `polling`,
  otherwise the previous release comes back.
- `REQUIRES_SYSTEM` in `bot.py` above the updater's `SYSTEM_VERSION` blocks the
  installation until `install.sh` has been run again.

## Limits

The installed code is what was pushed to `main`. Whoever can push there decides what
runs after you confirm, so read the diff. A confirmed update of the Terminal bot is equivalent to root access, because the bot can use sudo.
