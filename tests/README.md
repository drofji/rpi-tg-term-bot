# Tests

No root and no network needed:

```
python3 -m unittest discover -s tests
```

- `test_updater.py`: the root updater with a local Git repository; paths, `systemctl`
  and the clock are passed to the constructor. Also the client side in `bot/updates.py`.
- `test_approvals.py`: command requests (`bot/approvals.py`): protocol, limits, storage,
  display and the server on a real Unix socket.
- `test_repo.py`: syntax, `systemd-analyze verify`, and a search for private data
  and non-English text.
- `test_bot.py`: the bot itself against local stand-ins, including requests from programs
  with a socket passed the way systemd does it.
- `fake_telegram.py`: the Telegram stand-in.

Only a real installation can show: the socket, the service restart from inside the
sandbox, and the automatic rollback.
