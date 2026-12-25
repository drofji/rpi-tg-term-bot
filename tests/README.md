# Tests

No root and no network needed:

```
python3 -m unittest discover -s tests
```

- `test_updater.py`: the root updater with a local Git repository; paths, `systemctl`
  and the clock are passed to the constructor. Also the client side in `bot/updates.py`.
- `test_repo.py`: syntax, `systemd-analyze verify`, and a search for private data
  and non-English text.
- `fake_*.py` and the other tests: the bot itself, against local stand-ins.

Only a real installation can show: the socket, the service restart from inside the
sandbox, and the automatic rollback.
