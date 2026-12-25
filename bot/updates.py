"""Bot side of the updater: status file, request socket, sd_notify.

Standard library only. No function here raises.
"""
import json
import os
import re
import socket
import time

TIMEOUT = 10
LIMIT = 65536
STATES = ("idle", "waiting", "installing", "needs_root")
_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_HASH = re.compile(r"[0-9a-f]{40}")


def _root(variable, default):
    # Overridable for tests only. The root updater never reads the environment.
    return os.environ.get(variable) or default


def _valid_name(name):
    return isinstance(name, str) and _NAME.fullmatch(name) is not None


def notify(status=None, ready=False):
    """Tell systemd about readiness and status. Does nothing without NOTIFY_SOCKET."""
    try:
        address = os.environ.get("NOTIFY_SOCKET")
        lines = ["READY=1"] if ready else []
        if status is not None:
            lines.append("STATUS=" + " ".join(str(status).splitlines()))
        if not address or not lines:
            return
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(1)
            sock.sendto("\n".join(lines).encode(), address)
    except Exception:
        pass


def installed(name):
    """True if the updater of this bot is installed."""
    try:
        return _valid_name(name) and os.path.exists(
            os.path.join(_root("UPDATE_BIN_DIR", "/usr/local/bin"), name + "-update"))
    except Exception:
        return False


def _text(value):
    return isinstance(value, str) and len(value) <= 500


def _hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _flag(value):
    return isinstance(value, bool)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _paths(value):
    return isinstance(value, list) and len(value) <= 200 and all(map(_text, value))


_KEYS = {
    "state": lambda v: v in STATES,
    "installed": _hash, "installed_version": _text,
    "candidate": _hash, "candidate_version": _text,
    "subject": _text, "date": _text,
    "files": _paths, "other_files": _paths,
    "system_changed": _flag, "rewritten": _flag,
    "requested_at": _number, "checked_at": _number,
    "result": _text, "failed": _hash, "error": _text,
}


def read_status(name):
    """The updater's status.json, reduced to known and well-formed keys; None if unreadable."""
    try:
        if not _valid_name(name):
            return None
        path = os.path.join(_root("UPDATE_STATE_ROOT", "/var/lib"), name + "-update", "status.json")
        with open(path, "rb") as f:
            data = json.loads(f.read(LIMIT * 4))
        if not isinstance(data, dict):
            return None
        return {key: data[key] for key, valid in _KEYS.items() if key in data and valid(data[key])}
    except Exception:
        return None


def request(name, line):
    """Send one request line to the updater socket and return its JSON answer."""
    try:
        if not _valid_name(name):
            return {"error": "bad_name"}
        path = os.path.join(_root("UPDATE_SOCKET_DIR", "/run"), name + "-update.sock")
        deadline = time.monotonic() + TIMEOUT
        answer = b""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(TIMEOUT)
            sock.connect(path)
            sock.sendall(line.encode("ascii") + b"\n")
            while b"\n" not in answer and len(answer) < LIMIT:
                sock.settimeout(max(deadline - time.monotonic(), 0.01))
                chunk = sock.recv(4096)
                if not chunk:
                    break
                answer += chunk
        data = json.loads(answer.split(b"\n", 1)[0])
        return data if isinstance(data, dict) else {"error": "bad_answer"}
    except socket.timeout:
        return {"error": "timeout"}
    except ValueError:
        return {"error": "bad_answer"}
    except Exception as e:
        return {"error": "unavailable: " + type(e).__name__}


def diff_path(name):
    """Path of the diff of the pending update, or None."""
    try:
        if not _valid_name(name):
            return None
        path = os.path.join(_root("UPDATE_STATE_ROOT", "/var/lib"), name + "-update", "candidate.diff")
        return path if os.path.isfile(path) else None
    except Exception:
        return None
