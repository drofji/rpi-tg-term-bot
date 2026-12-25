# bot/

The installed files. Standard library only; started as `python3 -uI bot.py`.

| File | Content |
|---|---|
| `bot.py` | Telegram loop, lock and TOTP, commands in a pseudo terminal, buttons, update notices; `__version__`, `REQUIRES_SYSTEM` |
| `guard.py` | Risk rules: `check(command)` returns `ok`, `confirm` or `critical` with a reason |
| `stats.py` | Read-only views of the Pi and the temperature history |
| `updates.py` | The bot side of the updater: status file, request socket, `sd_notify` |

A new file must also be added to `FILES` in `system/termbot-update`, which needs a new
system installation.

## State (`STATE_DIRECTORY`)

- `state.json`, `state.json.bak` (same content): `offset`, `last_counter` (newest used
  TOTP counter), `fails`, `blocked_until`, `lockouts`, and for updates `reported`,
  `notified`, `requested_seen`, `skipped`. Only add keys; never rename or remove them.
- A damaged file is renamed to `*.corrupt` and the backup is used. Without a usable
  backup no code is accepted for about a minute.
- `history.csv`: one sample a minute for seven days.

## Environment

| Variable | Meaning |
|---|---|
| `ALLOWED_USER` | numeric Telegram user ID |
| `CREDENTIALS_DIRECTORY` | files `token` and `totp` (systemd credentials) |
| `STATE_DIRECTORY` | state files |
| `TELEGRAM_API` | other Bot API address (tests) |
| `UPDATE_BIN_DIR`, `UPDATE_STATE_ROOT`, `UPDATE_SOCKET_DIR` | other updater paths (tests) |

None of them is passed on to commands. The installation command always uses the fixed
path `/usr/local/bin/termbot-update`.

## Compatibility

Callback data of old messages (`stop`, `cancel`, `run:`, `v:`, `act:`) and the labels of
old keyboards (`LEGACY_BUTTONS`) stay valid. An old label must never run as a command.
