# rpi-tg-term-bot

A terminal for a Raspberry Pi in a private Telegram chat, for one user, locked with a
second factor. No open ports: the bot only calls Telegram.

## Features

- Send shell commands and get the output; live progress, input to running programs,
  Stop, kept working directory, full output as a file.
- Buttons for status, temperature, history, processes, storage, network, services,
  system updates, reboot and shutdown.
- Confirmation before risky commands; a new code for the most dangerous ones.
- Updates of the bot itself, reviewed and confirmed in the chat, with automatic rollback.
- Buttons for a local `router` program and for
  [rpi-tg-claude-bot](https://github.com/drofji/rpi-tg-claude-bot), only if they exist.

## Requirements

- Raspberry Pi OS or another Debian-like system with systemd (made for the Raspberry Pi 5)
- `git`, `python3`, `sudo`, `setpriv` (util-linux); optional `qrencode` for the QR code
- Python standard library only, no packages to install

## Before you install

1. In Telegram, ask `@BotFather` for `/newbot` and keep the token. Use a token that no
   other bot uses.
2. Find your numeric Telegram user ID.
3. Install an authenticator app (any TOTP app) on your phone.
4. Make sure you can reach the Pi with a sudo user by SSH or console. That is the way
   back if the bot ever stops answering.

## Install

Clone as root, to a place only root can write to, and run the script:

```
sudo git clone https://github.com/drofji/rpi-tg-term-bot /root/term
sudo sh /root/term/install.sh
```

It asks for what is missing (token, user ID), shows the QR code for the authenticator
app, creates the user `termbot`, **gives it passwordless sudo** unless a rule exists,
and starts the service. It can be run again at any time and keeps existing secrets.
Wait for "Updated", then unlock the bot with a code.

## Configuration

`/etc/termbot/config.env` (root, mode 0600), see `config.env.example`:

```
ALLOWED_USER=123456789
```

The token and the TOTP secret are in `/etc/termbot/token` and `/etc/termbot/totp`.
`sudo termbot-2fa` shows the QR code again, `sudo termbot-2fa new` creates a new secret
(not from inside the bot).

## Buttons and commands

Send the 6-digit code to unlock. The bot locks after 15 minutes without activity, after
4 hours at the latest, and on every restart.

- Keyboard: Status, Temperature, History, Processes, Storage, Network, Services,
  System, Lock.
- System: check and install system updates, Bot updates, Last output, reboot, shut down.
- Under a result: Run again, Full output.
- `/stop` cancels, `/enter` sends the Enter key, `/last` repeats the last output,
  `/lock` locks, `/help` explains.

Full-screen programs such as `nano`, `vim` or `top` do not work.

## Updates

The system checks for a new version 3 minutes after boot and every 12 hours, or when
you ask: System, Bot updates, or `termbot-update check`. The bot tells you about each
new version once. Open Bot updates, read the changes, and confirm. Nothing is installed
without that. If the new version does not come up, the previous one returns.

If system files changed (`system/`, `install.sh`), updates do not install them. Read the
changes, then:

```
sudo git -C /root/term pull
sudo sh /root/term/install.sh
```

Details: [system/README.md](system/README.md).

## Way back

```
sudo termbot-update rollback   # previous version
sudo termbot-update legacy     # service file from before the first installation
```

## Security model and its limits

- Only your user ID in your private chat is served; other senders are ignored and
  reported.
- A TOTP code unlocks. Every code works once. After 5 wrong codes the bot waits 15
  minutes, then twice as long each time, up to 4 hours.
- Messages older than 2 minutes are ignored.
- The unlocked bot is a shell with sudo: **whoever controls your Telegram account and
  your codes controls the Pi.**
- The confirmation of risky commands protects **against mistakes, not against intent**.
  Scripts, aliases, variables and many other ways get around it.
- **A confirmed update is equivalent to root access.** It installs what was pushed to
  `main`; read the diff first.
- Telegram bot chats are not end-to-end encrypted. Commands and output pass through
  Telegram. Do not type or print secrets. The journal hides common password and token
  forms in commands, not all of them.

## Development

```
python3 -m unittest discover -s tests
```

No root and no network needed; see [tests/README.md](tests/README.md). Layout:
[bot/](bot/README.md), [system/](system/README.md), `install.sh`, `tests/`.
Everything in this repository is in English.
