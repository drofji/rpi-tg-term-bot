"""Command requests from other local programs: protocol, storage and display.

Standard library only. Senders are not trusted: the socket can submit, ask about
and cancel a request. Nothing reachable from it approves or runs one.
"""
import errno
import hashlib
import html
import itertools
import json
import os
import pwd
import secrets
import socket
import struct
import threading
import time
import unicodedata

LINE_LIMIT = 32768
MAX_COMMANDS = 10
COMMAND_LIMIT = 2000
TEXT_LIMITS = {"project": 100, "reason": 200, "description": 1000}
MAX_PENDING = 20
MAX_FINISHED = 200
LIFETIME = 24 * 3600
DEADLINE = 3
DEFAULT_USERS = "claudebot"
STATES = ("pending", "running", "done", "failed", "rejected", "expired")
CONTENT = (*TEXT_LIMITS, "commands")
KEYS = {"hello": set(), "submit": set(CONTENT), "status": {"id"}, "cancel": {"id"}}


class Bad(ValueError):
    """A request line that does not follow the protocol."""


class Refused(Exception):
    """A request that cannot be carried out; the text is the error code."""


# ---------------------------------------------------------------- Socket

def take_socket():
    """The listening socket named "approval" that systemd passed to this process, or None.

    Removes the LISTEN_* variables and closes other passed descriptors, so that
    commands run by the bot inherit nothing.
    """
    env = {key: os.environ.pop(key) for key in list(os.environ) if key.startswith("LISTEN_")}
    try:
        if env.get("LISTEN_PID") != str(os.getpid()):
            return None
        count = int(env.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    names = env.get("LISTEN_FDNAMES", "").split(":")
    found = None
    for index in range(max(0, min(count, 64))):
        fd = 3 + index
        try:
            os.set_inheritable(fd, False)
            if found is None and names[index:index + 1] == ["approval"]:
                sock = socket.socket(fileno=fd)
                if (sock.family == socket.AF_UNIX and sock.type == socket.SOCK_STREAM
                        and sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                    found = sock
                else:
                    sock.close()
            else:
                os.close(fd)
        except OSError:
            pass
    return found


def user_ids(names):
    """UIDs of the user names (a string or a list); unknown names are skipped."""
    if isinstance(names, str):
        names = names.replace(",", " ").split()
    ids = set()
    for name in names:
        try:
            ids.add(pwd.getpwnam(name).pw_uid)
        except (KeyError, ValueError):
            pass
    return ids


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise Bad("duplicate key")
    return data


def _constant(name):
    raise Bad("not JSON")


def _string(value, limit):
    if not isinstance(value, str) or len(value) > limit or "\0" in value:
        raise Bad("bad text")
    try:
        value.encode()
    except UnicodeError:
        raise Bad("bad text") from None
    return value


def parse(line):
    """Check one request line (bytes with its newline) and return its fields; raises Bad."""
    if len(line) > LINE_LIMIT or line.find(b"\n") != len(line) - 1:
        raise Bad("not one line")
    try:
        data = json.loads(line.decode(), object_pairs_hook=_unique, parse_constant=_constant)
    except (ValueError, RecursionError) as e:
        raise Bad("not JSON") from e
    if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != 1:
        raise Bad("version")
    op = data.get("op")
    if not isinstance(op, str) or op not in KEYS or set(data) - KEYS[op] - {"v", "op"}:
        raise Bad("unknown operation or key")
    result = {"op": op}
    if op in ("status", "cancel"):
        result["id"] = _string(data.get("id"), 64)
    elif op == "submit":
        for key, limit in TEXT_LIMITS.items():
            result[key] = _string(data.get(key, ""), limit)
        commands = data.get("commands")
        if not isinstance(commands, list) or not 1 <= len(commands) <= MAX_COMMANDS:
            raise Bad("commands")
        result["commands"] = [_string(command, COMMAND_LIMIT) for command in commands]
        if not all(command.strip() for command in result["commands"]):
            raise Bad("blank command")
    return result


def _answer(store, uid, request, enabled):
    op = request["op"]
    if op == "hello":
        return {"ok": True, "v": 1, "enabled": bool(enabled())}
    if op == "submit":
        if not enabled():
            raise Refused("disabled")
        return {"ok": True, "id": store.submit(uid, request)}
    if op == "status":
        state, codes = store.status(uid, request["id"])
        return {"ok": True, "state": state, "exit_codes": codes}
    store.cancel(uid, request["id"])
    return {"ok": True}


def _handle(connection, store, uids, enabled):
    deadline = time.monotonic() + DEADLINE

    def limit():
        left = deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout()
        connection.settimeout(left)

    # Who is asking comes from the kernel, before anything the sender says.
    size = struct.calcsize("3i")
    uid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[1]
    line = b""
    while b"\n" not in line and len(line) <= LINE_LIMIT:
        limit()
        chunk = connection.recv(4096)
        if not chunk:
            break
        line += chunk
    try:
        if uid not in uids():
            raise Refused("unavailable")
        answer = _answer(store, uid, parse(line), enabled)
    except Bad:
        answer = {"ok": False, "error": "bad_request"}
    except Refused as e:
        answer = {"ok": False, "error": str(e)}
    except Exception:
        answer = {"ok": False, "error": "unavailable"}
    limit()
    connection.sendall(json.dumps(answer).encode() + b"\n")


def serve(sock, store, uids, enabled):
    """Answer requests on the listening socket in a daemon thread and return the thread.

    uids() gives the set of allowed UIDs and enabled() tells whether new requests
    are accepted. Both are asked for every connection. The thread ends only when
    the listening socket is shut down or closed.
    """
    def run():
        while True:
            try:
                connection = sock.accept()[0]
            except OSError as e:
                if e.errno in (errno.EBADF, errno.EINVAL, errno.ENOTSOCK):
                    return
                time.sleep(1)
                continue
            try:
                with connection:
                    _handle(connection, store, uids, enabled)
            except Exception:
                pass        # one bad client must not stop the others

    sock.settimeout(None)
    thread = threading.Thread(target=run, name="approvals", daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------- Storage

def digest(record):
    """SHA-256 over everything that is shown and run."""
    content = {key: record[key] for key in CONTENT}
    text = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _valid(record):
    if not isinstance(record, dict) or record.get("state") not in STATES:
        return False
    if type(record.get("uid")) is not int or not isinstance(record.get("digest"), str):
        return False
    if not all(isinstance(record.get(key), (int, float)) for key in ("created", "finished")):
        return False
    codes = record.get("exit_codes")
    if not isinstance(codes, list) or not all(type(code) is int for code in codes):
        return False
    if record["state"] not in ("pending", "running"):
        return True
    commands = record.get("commands")
    return (all(isinstance(record.get(key), str) for key in TEXT_LIMITS)
            and isinstance(commands, list) and all(isinstance(c, str) for c in commands))


def _finished(record, state, now):
    """The record without its texts."""
    kept = {key: record[key] for key in ("uid", "created", "exit_codes", "digest")}
    return dict(kept, state=state, finished=now)


class Store:
    """The requests, saved in one file. Every method is safe to call from any thread.

    A change counts only when it is on disk: if writing fails, memory stays as it was.
    `warning` is not empty if the file could not be used when it was loaded.
    """

    def __init__(self, path, clock=time.time):
        self.path, self.clock = str(path), clock
        self.warning = ""
        self._lock = threading.Lock()
        self._requests = {}
        self._broken = False
        self._load()

    def _load(self):
        try:
            with open(self.path, "rb") as f:
                data = json.loads(f.read())
            if not isinstance(data, dict) or data.get("v") != 1:
                raise ValueError("version")
            requests = data.get("requests")
            if not isinstance(requests, dict) or not all(map(_valid, requests.values())):
                raise ValueError("records")
            self._requests = requests
        except FileNotFoundError:
            pass
        except (ValueError, RecursionError):
            self.warning = "The request file was damaged. Waiting requests are lost."
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                self._broken = True
        except OSError:
            self.warning = "The request file cannot be read."
            self._broken = True

    def _write(self, requests):
        tmp = self.path + ".tmp"
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump({"v": 1, "requests": requests}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        folder = os.open(os.path.dirname(self.path) or ".", os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def _commit(self, requests):
        if self._broken:
            raise Refused("unavailable")
        try:
            self._write(requests)
        except OSError:
            try:
                self._write(self._requests)     # the new file may already be in place
            except OSError:
                pass
            raise Refused("unavailable") from None
        self._requests = requests

    def _change(self, rid, record):
        """Replace (or with None delete) one record; False if it could not be saved."""
        requests = dict(self._requests)
        if record is None:
            del requests[rid]
        else:
            requests[rid] = record
        try:
            self._commit(requests)
        except Refused:
            return False
        return True

    def _expired(self, record):
        return record["state"] == "pending" and self.clock() - record["created"] >= LIFETIME

    def _sweep(self):
        """Expire and remove old records; returns how many changed."""
        now, changed, requests = self.clock(), 0, {}
        for rid, record in self._requests.items():
            if self._expired(record):
                record, changed = _finished(record, "expired", now), changed + 1
            if record["state"] not in ("pending", "running") and now - record["finished"] >= LIFETIME:
                changed += 1
                continue
            requests[rid] = record
        done = sorted((r for r in requests if requests[r]["state"] not in ("pending", "running")),
                      key=lambda r: requests[r]["finished"])
        for rid in done[:max(0, len(done) - MAX_FINISHED)]:
            del requests[rid]
            changed += 1
        if changed:
            try:
                self._commit(requests)
            except Refused:
                return 0        # every operation checks the age itself as well
        return changed

    def _get(self, rid, state):
        record = self._requests.get(rid)
        if record and record["state"] == state and not self._expired(record):
            return record
        return None

    def submit(self, uid, data):
        """Save a new pending request and return its id."""
        with self._lock:
            self._sweep()
            pending = sum(r["state"] == "pending" and not self._expired(r)
                          for r in self._requests.values())
            if pending >= MAX_PENDING:
                raise Refused("too_many")
            record = {key: data[key] for key in TEXT_LIMITS}
            record["commands"] = list(data["commands"])
            record.update(uid=uid, created=self.clock(), finished=0, state="pending",
                          exit_codes=[], digest=digest(record))
            rid = secrets.token_hex(16)
            self._commit({**self._requests, rid: record})
            return rid

    def status(self, uid, rid):
        """(state, exit codes) of the sender's own request."""
        with self._lock:
            self._sweep()
            record = self._requests.get(rid)
            if not record or record["uid"] != uid:
                raise Refused("not_found")
            return "expired" if self._expired(record) else record["state"], list(record["exit_codes"])

    def cancel(self, uid, rid):
        """Delete the sender's own pending request."""
        with self._lock:
            self._sweep()
            record = self._get(rid, "pending")
            if not record or record["uid"] != uid:
                raise Refused("not_found")
            if not self._change(rid, None):
                raise Refused("unavailable")

    def waiting(self):
        """[(id, copy of the record)] of the pending requests, oldest first."""
        with self._lock:
            self._sweep()
            found = [(rid, dict(r, commands=list(r["commands"]), exit_codes=list(r["exit_codes"])))
                     for rid, r in self._requests.items()
                     if r["state"] == "pending" and not self._expired(r)]
        return sorted(found, key=lambda item: item[1]["created"])

    def claim(self, rid, shown):
        """Start a pending request whose content still has the digest that was shown.

        Returns the commands to run, or None. It succeeds once per request.
        """
        with self._lock:
            self._sweep()
            record = self._get(rid, "pending")
            if not record or not shown == record["digest"] == digest(record):
                return None
            commands = tuple(record["commands"])
            return commands if self._change(rid, dict(record, state="running")) else None

    def progress(self, rid, code):
        """Add the exit code of one command of a running request."""
        with self._lock:
            record = self._get(rid, "running")
            return bool(record) and self._change(
                rid, dict(record, exit_codes=record["exit_codes"] + [int(code)]))

    def finish(self, rid, state):
        """End a running request as "done" or "failed"."""
        with self._lock:
            record = self._get(rid, "running")
            return (bool(record) and state in ("done", "failed")
                    and self._change(rid, _finished(record, state, self.clock())))

    def reject(self, rid):
        with self._lock:
            self._sweep()
            record = self._get(rid, "pending")
            return bool(record) and self._change(rid, _finished(record, "rejected", self.clock()))

    def expire(self):
        """Expire and remove old records; returns how many changed."""
        with self._lock:
            return self._sweep()

    def recover(self):
        """After a start: running requests were interrupted and become failed.

        Returns their number. They are never pending again, even if saving fails.
        """
        with self._lock:
            now = self.clock()
            requests = {rid: _finished(r, "failed", now) if r["state"] == "running" else r
                        for rid, r in self._requests.items()}
            count = sum(r["state"] == "running" for r in self._requests.values())
            if count:
                try:
                    self._commit(requests)
                except Refused:
                    pass
            self._sweep()
            return count


# ---------------------------------------------------------------- Display

# Characters that are invisible or look like a space, beyond the categories below.
_HIDDEN = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0,
           *range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0),
           0x27E6}          # the opening bracket of the marks itself
_LONG_SPACES = 16
_LONG_BREAKS = 4


def _marked(char):
    if ord(char) in _HIDDEN:
        return True
    category = unicodedata.category(char)
    return category in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or (category == "Zs" and char != " ")


def _mark(name, count=1):
    return "\u27e6%s%s\u27e7" % (name, "\u00d7%d" % count if count > 1 else "")


def _name(char):
    return "LF" if char == "\n" else "U+%04X" % ord(char)


def _tokens(text, newline):
    """The text as pieces that must not be split."""
    for char, group in itertools.groupby(text):
        count = sum(1 for _ in group)
        if char == "\n":
            if newline == "\n" and count < _LONG_BREAKS:
                yield from [newline] * count
            else:
                yield _mark("LF", count) + ("\n" if "\n" in newline else "")
        elif char == " " and count >= _LONG_SPACES:
            yield _mark(_name(char), count)
        elif char != " " and _marked(char):
            yield _mark(_name(char), count)
        else:
            yield from [char] * count


def _edges(tokens):
    """Join the pieces; a space or line break at either end would not be seen."""
    tokens = list(tokens)
    for step in (1, -1):
        start = 0 if step == 1 else len(tokens) - 1
        if not tokens or tokens[start] not in (" ", "\n"):
            continue
        char, end = tokens[start], start
        while 0 <= end + step < len(tokens) and tokens[end + step] == char:
            end += step
        low, high = sorted((start, end))
        tokens[low:high + 1] = [_mark(_name(char), high - low + 1)]
    return "".join(tokens)


def visible(text, newline="\u27e6LF\u27e7\n"):
    """Plain text in which everything invisible or misleading is spelled out.

    `newline` says how line breaks look: the default marks each one and breaks the
    line, "\\n" keeps them, any other string without "\\n" keeps all on one line.
    """
    return _edges(_tokens(text, newline))


def _units(text):
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def pages(record, size=3500, header=(), notes=()):
    """The whole request as HTML messages of at most `size` UTF-16 units of text.

    `header` are trusted lines of the bot shown first, `notes` one trusted line (or
    "") for each command. Both are plain text. Nothing is shortened. `size` must be
    at least 200.
    """
    # (label, tokens, boxed): sender texts are boxed, so links and /commands are inactive.
    blocks = [("\u26a0\ufe0f Unverified text from another program", [], False)]
    blocks += [("", list(_tokens(line, "\n")), False) for line in header]
    for label, key, newline in (("Purpose: project", "project", " "), ("Purpose: reason", "reason", " "),
                                ("Description", "description", "\n")):
        tokens = list(_tokens(record[key], newline))
        blocks.append((label if tokens else label + ": (none)", tokens, True))
    total = len(record["commands"])
    for number, command in enumerate(record["commands"], 1):
        label = "Command %d of %d" % (number, total)
        if number <= len(notes) and notes[number - 1]:
            label += "\n" + visible(notes[number - 1], " ")
        if not command.isascii():
            label += "\n\u26a0\ufe0f Contains non-ASCII characters"
        blocks.append((label, list(_tokens(command, "\u27e6LF\u27e7\n")), True))

    result, parts, used = [], [], 0

    def flush():
        nonlocal parts, used
        if parts:
            result.append("\n".join(parts))
        parts, used = [], 0

    for label, tokens, boxed in blocks:
        position, title = 0, label
        while True:
            # 60 units are kept for the marks at the ends and the line breaks.
            room = size - used - _units(title) - 60
            end = position
            while end < len(tokens) and _units(tokens[end]) <= room:
                room -= _units(tokens[end])
                end += 1
            if parts and (room < 0 or (end == position and tokens)):
                flush()
                continue
            if end == position and tokens:
                raise ValueError("size is too small")
            text = [html.escape(title, quote=False)] if title else []
            if tokens:
                chunk = _edges(tokens[position:end]) if boxed else "".join(tokens[position:end])
                body = html.escape(chunk, quote=False)
                text.append("<pre>%s</pre>" % body if boxed else body)
                used += _units(chunk)
            used += _units(title) + 2
            parts.append("\n".join(text))
            position = end
            if position >= len(tokens):
                break
            flush()
            title = label.split("\n")[0] + " (continued)" if label else ""
    flush()
    return result
