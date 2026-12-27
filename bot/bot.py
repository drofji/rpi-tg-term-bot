#!/usr/bin/env python3
# LANGUAGE RULE: this bot is ALWAYS in English. Every message, button, command
# description, log line and comment must be written in English, whatever language
# the user or developer writes in.
"""Telegram terminal for one user, protected by a TOTP second factor. Standard library only."""
import base64
import fcntl
import hashlib
import hmac
import html
import http.client
import json
import os
import pty
import pwd
import re
import secrets
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))   # python -I leaves it out
import approvals  # noqa: E402
import guard  # noqa: E402
import stats  # noqa: E402
import updates  # noqa: E402

__version__ = "0.2.0"
REQUIRES_SYSTEM = 2

NAME = "termbot"
UPDATER = "/usr/local/bin/termbot-update"
HOME = Path.home()
HASH = re.compile(r"[0-9a-f]{40}")

# Set by configure()
TOKEN = SECRET = ""
ALLOWED = 0
API = "https://api.telegram.org"
STATE_FILE = None

IDLE = 15 * 60           # lock after this much inactivity
MAX_UNLOCK = 4 * 3600    # lock at the latest after this
MAX_FAILS = 5
LOCKOUT = 15 * 60        # doubles with every further lockout
MAX_LOCKOUT = 4 * 3600
MAX_AGE = 120            # ignore messages older than this (e.g. after downtime)
CONFIRM_TTL = 60
REVIEW_TTL = 10 * 60     # how long the buttons under a request work
LATER_CODE_TTL = 120     # time for a second or further code of one request
KEEP = 2_000_000         # bytes of output kept per command
KEEP_RESULTS = 10
NOTICE_EVERY = 60
INSTALL_BLOCK = 300      # longest time an "installing" status holds back new commands

# Persistent keyboard: label -> view or command name
BUTTONS = {
    "📊 Status": "status", "🌡 Temperature": "temp", "📈 History": "stats",
    "🧮 Processes": "procs", "💾 Storage": "disk", "🌐 Network": "net",
    "🧩 Services": "services", "🔌 System": "system", "🔒 Lock": "lock",
}
# Labels of keyboards sent by earlier versions. They must never run as shell commands.
LEGACY_BUTTONS = {
    "🌡 Temperatur": "temp", "📈 Verlauf": "stats", "🧮 Prozesse": "procs", "💾 Speicher": "disk",
    "🌐 Netzwerk": "net", "🧩 Dienste": "services", "🔒 Sperren": "lock",
}
# Fixed commands behind the inline buttons: (command, ask first, note)
ACTIONS = {
    "check": ("sudo apt-get -q update && apt list --upgradable 2>/dev/null", False, ""),
    # NEEDRESTART_MODE=l: never restart this bot in the middle of an upgrade
    "upgrade": ("sudo apt-get -q update && sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l "
                "apt-get -q -y -o Dpkg::Options::=--force-confold upgrade", True, "Installs all updates."),
    "reboot": ("sudo systemctl reboot", True, "The Pi will reboot. The bots will be briefly offline."),
    "poweroff": ("sudo systemctl poweroff", True,
                 "The Pi will shut down. It can then only be turned on at the device itself."),
    "claude": ("sudo systemctl restart claudebot", True,
               "Restarts the Claude bot. Running Claude tasks will be aborted."),
    "logclaude": ("sudo journalctl -u claudebot -n 40 --no-pager -o short", False, ""),
    "logterm": ("sudo journalctl -u termbot -n 40 --no-pager -o short", False, ""),
    "routerstatus": ("router status", False, ""),
    "routerlog": ("router log", False, ""),
    "routerreboot": ("router reboot yes", True,
                     "The router will reboot. Internet and the bots will be offline for about 2 minutes."),
    "logerr": ("sudo journalctl -b -p err -n 40 --no-pager -o short", False, ""),
}

lock = threading.RLock()        # job, state and state file
watch_lock = threading.RLock()  # update notices
job = None                      # running Job
pending = {}                    # confirmation id -> (command, expiry, level, note)
results = {}                    # result id -> finished Job
unlocked_at = last_active = float("-inf")     # time.monotonic()
warned = logged = float("-inf")
noticed = float("-inf")
installing_since = None
polling = False
cwd = str(HOME)
state = {}
store = None                    # requests from programs; None without their socket
review = None                   # the request on screen that may be approved or rejected
batch = None                    # the approved request that is running


def configure():
    global TOKEN, SECRET, ALLOWED, API, STATE_FILE
    cred = Path(os.environ["CREDENTIALS_DIRECTORY"])
    TOKEN = (cred / "token").read_text("utf-8-sig").strip()
    SECRET = (cred / "totp").read_text().strip()
    ALLOWED = int(os.environ["ALLOWED_USER"])
    API = os.environ.get("TELEGRAM_API", API)
    STATE_FILE = Path(os.environ["STATE_DIRECTORY"]) / "state.json"


def log(*parts):
    text = " ".join(str(p) for p in parts)
    print(text.replace(TOKEN, "<token>") if TOKEN else text, flush=True)


def redact(command):
    """Hide the usual secrets before a command is logged."""
    text = re.sub(r"""(?i)((?:password|passwd|token|secret|api[_-]?key)\w*(?:=|:\s*)|--password\s+)"""
                  r"""("[^"]*"|'[^']*'|[^\s"'&;]+)""", r"\1***", command)
    text = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1***", text)
    return re.sub(r"(\w+://)[^/\s:@]*:[^/\s]*@", r"\1***@", text)


# ---------------------------------------------------------------- State

def defaults():
    return {"offset": 0, "last_counter": 0, "fails": 0, "blocked_until": 0, "lockouts": 0}


def read_state(path):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("not an object")
    merged = {**defaults(), **data}
    if not all(isinstance(merged[key], (int, float)) for key in defaults()):
        raise ValueError("wrong type")
    return merged


def load():
    """Read the state; return a warning if it had to be repaired."""
    backup = STATE_FILE.with_name(STATE_FILE.name + ".bak")
    damaged = False
    for path in (STATE_FILE, backup):
        try:
            data = read_state(path)
        except FileNotFoundError:
            continue
        except ValueError:
            damaged = True
            os.replace(path, path.with_name(path.name + ".corrupt"))
            continue
        state.clear()
        state.update(data)
        return "⚠️ The state file was damaged. The backup copy is in use." if damaged else ""
    state.clear()
    state.update(defaults())
    if not damaged:
        return ""
    # No record of used codes is left: accept none that could have been used before.
    state["last_counter"] = int(time.time() // 30) + 1
    save()
    return "⚠️ The state file was damaged and reset. Wait a minute before you unlock."


def write_file(path, text):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save():
    with lock:
        text = json.dumps(state)
        write_file(STATE_FILE, text)
        write_file(STATE_FILE.with_name(STATE_FILE.name + ".bak"), text)
        fd = os.open(STATE_FILE.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# ---------------------------------------------------------------- Telegram

def request(method, data, ctype, timeout):
    """Call the Bot API; every failure ends as a RuntimeError without the URL."""
    req = urllib.request.Request(f"{API}/bot{TOKEN}/{method}", data, {"Content-Type": ctype})
    attempts = 1 if method == "getUpdates" else 4
    for attempt in range(1, attempts + 1):
        wait = attempt * 2 - 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read() or b"{}")
                retry = body.get("parameters", {}).get("retry_after")
                reason = f"{e.code} {body.get('description')}"
            except (ValueError, AttributeError, OSError, http.client.HTTPException):
                retry, reason = None, str(e.code)      # for example an HTML error page
            wait = retry or (2 if e.code >= 500 else None)
            if wait is None or attempt == attempts:
                raise RuntimeError(f"{method}: {reason}") from None
        except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
            if attempt == attempts:
                raise RuntimeError(f"{method}: {type(e).__name__}") from None
        time.sleep(wait)


def api(method, _timeout=30, **params):
    return request(method, json.dumps(params).encode(), "application/json", _timeout)


def inline(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def markup(text, pre):
    body = html.escape(text, quote=False)
    return f"<pre>{body}</pre>" if pre else body


def send(text, rows=None, pre=False, raw=False):
    """`raw`: the text is ready-made HTML."""
    extra = {}
    if rows:
        extra["reply_markup"] = inline(rows)
    elif is_unlocked():
        names = list(BUTTONS)
        extra["reply_markup"] = {"keyboard": [[{"text": t} for t in names[i:i + 3]] for i in range(0, len(names), 3)],
                                 "resize_keyboard": True, "is_persistent": True}
    return api("sendMessage", chat_id=ALLOWED, text=text if raw else markup(text, pre), parse_mode="HTML",
               link_preview_options={"is_disabled": True}, **extra)


def edit(msg_id, text, rows=None, pre=False):
    """Change a message in place; send a new one if that is not possible."""
    if msg_id:
        try:
            return api("editMessageText", chat_id=ALLOWED, message_id=msg_id, text=markup(text, pre),
                       parse_mode="HTML", link_preview_options={"is_disabled": True},
                       reply_markup=inline(rows or []))
        except RuntimeError as e:
            if "not modified" in str(e):
                return None
    return send(text, rows, pre)


def delete(msg_id):
    try:
        api("deleteMessage", chat_id=ALLOWED, message_id=msg_id)
    except RuntimeError:
        pass


def send_file(name, data):
    b = uuid.uuid4().hex
    body = (f'--{b}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{ALLOWED}\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n").encode()
    request("sendDocument", body + data + f"\r\n--{b}--\r\n".encode(),
            f"multipart/form-data; boundary={b}", 60)


# ---------------------------------------------------------------- Second factor

def totp(counter, secret=None):
    mac = hmac.new(base64.b32decode(secret or SECRET), struct.pack(">Q", counter), hashlib.sha1).digest()
    o = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def check_code(code):
    """True, False, or the number of seconds the lockout still lasts."""
    now = time.time()
    with lock:
        if state["blocked_until"] > now:
            return int(state["blocked_until"] - now) + 1
        current = int(now // 30)
        for c in (current, current - 1, current + 1):
            # Each code works once: only counters newer than the last accepted one.
            if c > state["last_counter"] and hmac.compare_digest(totp(c), code):
                state.update(last_counter=c, fails=0, blocked_until=0, lockouts=0)
                save()
                return True
        state["fails"] += 1
        if state["fails"] >= MAX_FAILS:
            duration = min(LOCKOUT * 2 ** min(int(state["lockouts"]), 10), MAX_LOCKOUT)
            state.update(fails=0, blocked_until=now + duration, lockouts=state["lockouts"] + 1)
        save()
        return False


def is_unlocked():
    now = time.monotonic()
    return now - last_active < IDLE and now - unlocked_at < MAX_UNLOCK


def set_lock(locked):
    global unlocked_at, last_active, review
    unlocked_at = last_active = float("-inf") if locked else time.monotonic()
    pending.clear()
    review = None


def code_error(result):
    if result is False:
        log("AUDIT wrong code")
        left = state["blocked_until"] - time.time()
        return "❌ Wrong or already used code." + (
            f" Too many attempts, locked for {int(left + 59) // 60} minutes." if left > 0 else "")
    return f"⛔ Too many attempts. Locked for another {result // 60 + 1} min."


def unlock(code):
    result = check_code(code)
    if result is not True:
        return send(code_error(result))
    set_lock(False)
    log("AUDIT unlocked")
    send(f"🔓 Unlocked. Locks again after {IDLE // 60} minutes of inactivity.\n"
         "Send a command or use the buttons below.")
    if store and store.waiting():
        show_requests()


# ---------------------------------------------------------------- Commands

def units(text):
    """Length as Telegram counts it (UTF-16 units)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def head(text, size):
    if units(text) <= size:
        return text
    text = text[:size]
    while units(text) > size - 1:
        text = text[:-max((units(text) - size + 1) // 2, 1)]
    return text + "…"


def tail(text, size=3000):
    if units(text) <= size:
        return text
    cut = text[-size:]
    while units(cut) > size:
        cut = cut[max((units(cut) - size) // 2, 1):]
    return "…\n" + cut[cut.find("\n") + 1:] if "\n" in cut[:300] else "…" + cut


def clean(data):
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    text = re.sub(r"\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]", "", text)
    text = "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)


class Job:
    def __init__(self, command, ask=False, note="", title=None):
        self.command, self.ask, self.note = command, ask, note
        # A title is only given to commands of a request from a program.
        self.title, self.request = title or command, title is not None
        self.start, self.out = time.time(), bytearray()
        self.cut = self.stopped = self.closed = False
        self.head = ""
        self.io = threading.Lock()
        self.master, slave = pty.openpty()
        attr = termios.tcgetattr(slave)
        attr[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 100, 0, 0))
        os.set_blocking(self.master, False)
        self.cwd_r, cwd_w = os.pipe()
        env = stats.child_env()
        env.update(TERM="dumb", PAGER="cat", SYSTEMD_PAGER="cat", GIT_PAGER="cat", EDITOR="false")
        # Commands give up the bot's protection against the OOM killer.
        script = ('echo 0 2>/dev/null >/proc/$$/oom_score_adj; '
                  f'eval "$1"; c=$?; pwd >&{cwd_w}; exit $c')
        try:
            self.proc = subprocess.Popen(
                ["/bin/bash", "-c", script, "bash", command], cwd=cwd if os.path.isdir(cwd) else HOME,
                env=env, stdin=slave, stdout=slave, stderr=slave, pass_fds=[cwd_w], start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        except BaseException:
            os.close(self.master)
            os.close(self.cwd_r)
            raise
        finally:
            os.close(slave)
            os.close(cwd_w)

    def read(self, timeout):
        """Read available output; False once nothing more can arrive."""
        if not select.select([self.master], [], [], timeout)[0]:
            return True
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return True
        except OSError:
            return False
        self.out += data
        if len(self.out) > KEEP:
            del self.out[:len(self.out) - KEEP]
            self.cut = True
        return bool(data)

    def write(self, text):
        """Send input without ever blocking the bot; False if the program takes none."""
        data, deadline = text.encode("utf-8", "replace"), time.monotonic() + 2
        with self.io:
            while data and not self.closed:
                if time.monotonic() > deadline:
                    return False
                if select.select([], [self.master], [], 0.1)[1]:
                    try:
                        data = data[os.write(self.master, data):]
                    except BlockingIOError:
                        pass
                    except OSError:
                        return False
        return True

    def close(self):
        with self.io:
            self.closed = True
            os.close(self.master)
            os.close(self.cwd_r)

    def stop(self):
        """Ctrl+C first, then kill the whole session, root processes included."""
        self.stopped = True
        self.write("\x03")

        def kill():
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                subprocess.run(["sudo", "-n", "pkill", "-KILL", "-s", str(self.proc.pid)],
                               capture_output=True, env=stats.child_env())
        threading.Thread(target=kill, daemon=True).start()


def report_busy():
    """Tell the updater whether a command is running."""
    if polling:
        updates.notify(f"polling busy={int(job is not None or batch is not None)}")


def installing():
    """True while the updater is switching to another version."""
    global installing_since
    if not updates.installed(NAME) or (updates.read_status(NAME) or {}).get("state") != "installing":
        installing_since = None
        return False
    if installing_since is None:
        installing_since = time.monotonic()
    return time.monotonic() - installing_since < INSTALL_BLOCK


def start(command, ask=False, note=""):
    global job
    with lock:
        if job or batch:
            return send("A command is already running. /stop cancels it.")
        pending.clear()
        # Busy first, then the status: the updater reads them in the opposite order.
        if polling:
            updates.notify("polling busy=1")
        try:
            if installing():
                return send("An update is being installed. Try again in a minute.")
            log("AUDIT run", json.dumps(redact(command), ensure_ascii=False))
            job = Job(command, ask, note)
        finally:
            if job is None:
                report_busy()
    threading.Thread(target=follow, args=(job,), daemon=True).start()


def result_rows(rid):
    row = [("📄 Full output", f"full:{rid}")]
    if not results[rid].request:        # a request runs only once
        row.insert(0, ("🔁 Run again", f"again:{rid}"))
    return [row]


def follow(j):
    global job, cwd
    msg, shown, last, code = None, None, time.time(), None
    stop_row = [[("⛔ Stop", "stop")]]
    try:
        while j.read(0.3) and j.proc.poll() is None:
            now = time.time()
            if now - last < (3 if msg else 1.5):
                continue
            last = now
            text = f"⏳ {head(j.title, 200)}\n\n{tail(clean(bytes(j.out[-20000:])), 2500)}"
            if text == shown:
                continue
            shown = text
            try:
                if msg is None:
                    msg = send(text, stop_row, pre=True)
                else:
                    api("editMessageText", chat_id=ALLOWED, message_id=msg["message_id"],
                        text=markup(text, True), parse_mode="HTML", reply_markup=inline(stop_row))
            except RuntimeError as e:
                log("progress failed:", e)
        code = j.proc.wait()
        end = time.monotonic() + 1     # a background process may keep writing
        while time.monotonic() < end and select.select([j.master], [], [], 0.05)[0] and j.read(0):
            pass
        os.set_blocking(j.cwd_r, False)
        try:
            new = os.read(j.cwd_r, 4096).decode().rstrip("\n")
        except (OSError, UnicodeDecodeError):
            new = ""
        if new:
            cwd = new
    finally:
        j.close()
        with lock:
            job = None
            report_busy()
    log("AUDIT exit", code)
    icon = "⛔" if j.stopped else "✅" if code == 0 else f"⚠️ Code {code}"
    j.head = (f"{icon} {head(cwd, 200)} $ {head(j.title, 200)} ({time.time() - j.start:.0f} s)")
    rid = secrets.token_hex(8)
    with lock:
        results[rid] = j       # kept before sending, so /last works after a network failure
        while len(results) > KEEP_RESULTS:
            del results[next(iter(results))]
    if msg:
        delete(msg["message_id"])
    try:
        show_result(rid)
    except RuntimeError as e:
        log("result not delivered:", e)


def output_of(j):
    return clean(bytes(j.out)).strip("\n")


def send_output(j):
    text = output_of(j) or "(no output)"
    send_file("output.txt", (("[beginning truncated]\n" if j.cut else "") + text).encode())


def show_result(rid):
    j = results[rid]
    text = output_of(j)
    send(f"{j.head}\n\n{tail(text) or '(no output)'}", result_rows(rid), pre=True)
    if units(text) > 3000:
        send_output(j)


def show_last():
    if not results:
        return send("No output yet.")
    show_result(next(reversed(results)))


def claude_installed():
    return stats.has_unit("claudebot")


def extra_rows(view):
    router = shutil.which("router")
    if view == "status":
        return [[("🌡 Temperature", "v:temp"), ("📈 History", "v:stats")]]
    if view == "net" and router:
        return [[("📡 Router", "act:routerstatus"), ("📜 Outages", "act:routerlog")],
                [("🔁 Reboot router", "act:routerreboot")]]
    if view == "services":
        claude = claude_installed()
        rows = [[("🔁 Restart Claude bot", "act:claude")]] if claude else []
        logs = [("📜 Claude bot log", "act:logclaude")] if claude else []
        return rows + [logs + [("📜 Terminal log", "act:logterm")], [("📜 System errors", "act:logerr")]]
    return []


def show(view, msg_id=None):
    """Send a state view, or refresh the message it is already shown in."""
    text = head(f"{stats.VIEWS[view]()}\n\nUpdated {time.strftime('%H:%M:%S')}", 4000)
    edit(msg_id, text, extra_rows(view) + [[("🔄 Refresh", f"v:{view}")]], pre=True)


def show_system():
    middle = [("📄 Last output", "last")]
    if updates.installed(NAME):
        middle.insert(0, ("🤖 Bot updates", "upd"))
    rows = [[("🔎 Check updates", "act:check"), ("⬆️ Install updates", "act:upgrade")], middle]
    if store:
        rows.append([("📥 Requests from programs", "reqset:")])
    send("🔌 System", rows + [[("🔁 Reboot Pi", "act:reboot"), ("⏻ Shut down Pi", "act:poweroff")]])


def action(key):
    command, ask, note = ACTIONS[key]
    if key.startswith("router") and not shutil.which("router"):
        return send("Router tool is not installed.")
    if key in ("claude", "logclaude") and not claude_installed():
        return send("The Claude bot is not installed.")
    if key == "claude":
        count = stats.busy("claudebot")
        if count:
            note += f"\n{count} Claude task{'s are' if count > 1 else ' is'} running."
    submit(command, ask, note)


def submit(command, ask=False, note=""):
    global review
    if job or batch:
        return send("A command is already running. /stop cancels it.")
    level, reason = guard.check(command)
    pending.clear()
    if review and review["needed"]:     # another command ends the wait for a request's code
        review = None
    if level == guard.OK and not ask:
        return start(command, ask, note)
    cid = secrets.token_hex(8)
    pending[cid] = (command, time.monotonic() + CONFIRM_TTL, level, ask, note)
    why = note or (reason + "." if reason else "This could cause damage.")
    if units(command) > 3000:
        send_file("command.txt", command.encode("utf-8", "replace"))
        why += "\nThe full command is in the file above."
    if level == guard.CRITICAL:
        return send(f"🛑 {why}\nSend a new 6-digit code to run it.\n\n{head(command, 3000)}",
                    [[("Cancel", "cancel")]])
    send(f"⚠️ {why} Really run it?\n\n{head(command, 3000)}",
         [[("✅ Run", f"run:{cid}"), ("Cancel", "cancel")]])


def confirm_critical(code):
    """A code sent while a critical command waits for confirmation."""
    cid = next(c for c, p in pending.items() if p[2] == guard.CRITICAL)
    command, expiry, _, ask, note = pending[cid]
    if expiry < time.monotonic():
        pending.clear()
        return send("This confirmation has expired. Send the command again.")
    result = check_code(code)
    if result is True:
        pending.clear()
        return start(command, ask, note)
    if state["blocked_until"] > time.time():
        set_lock(True)
    send(code_error(result))


# ---------------------------------------------------------------- Requests from programs

REVIEW_ROW = [[("📥 Review", "req")]]
NOT_WAITING = "This request is no longer waiting. Nothing was run."


def waiting_text(count):
    return f"{count} request{'' if count == 1 else 's'} waiting" if count else "No requests waiting"


def more_rows():
    return REVIEW_ROW if store.waiting() else None


def request_uids():
    """Who may use the socket; never root or the user of this bot."""
    names = os.environ.get("REQUEST_USERS", approvals.DEFAULT_USERS).replace(",", " ").split()
    return approvals.user_ids([n for n in names if n not in ("root", NAME)]) - {0}


def requests_enabled():
    return bool(state.get("requests_enabled", True))


def shown_record(view):
    """True while the request on screen still waits with the content that was shown."""
    return any(rid == view["rid"] and approvals.digest(record) == view["digest"]
               for rid, record in store.waiting())


def remove_buttons(msg_id):
    try:
        api("editMessageReplyMarkup", chat_id=ALLOWED, message_id=msg_id, reply_markup=inline([]))
    except RuntimeError:
        pass


def show_requests():
    """Show the oldest waiting request completely; buttons only if every part arrived."""
    global review
    review = None
    if not store:
        return send("Requests from programs are not available.")
    waiting = store.waiting()
    if not waiting:
        return send("No requests waiting.")
    rid, record = waiting[0]
    digest = approvals.digest(record)
    try:
        sender = pwd.getpwuid(record["uid"]).pw_name
    except KeyError:
        sender = str(record["uid"])
    notes = []
    for command in record["commands"]:
        level, reason = guard.check(command)
        notes.append("" if level == guard.OK else
                     f"🛑 {reason}. Needs a new code." if level == guard.CRITICAL else f"⚠️ {reason}.")
    header = [f"Request 1 of {len(waiting)}", f"Sent by the account: {sender}",
              f"Starts in: {HOME}", f"Check value: {digest[:12]}"]
    parts = approvals.pages(record, header=header, notes=notes)
    token = secrets.token_hex(8)
    try:
        for part in parts[:-1]:
            send(part, raw=True)
        send(parts[-1], [[("✅ Run", f"reqrun:{token}"), ("❌ Reject", f"reqno:{token}")]], raw=True)
    except RuntimeError as e:
        log("request not shown:", e)
        return send("⚠️ The request could not be shown completely. Open it again.", REVIEW_ROW)
    review = {"token": token, "rid": rid, "digest": digest, "commands": tuple(record["commands"]),
              "expiry": time.monotonic() + REVIEW_TTL, "needed": [], "approved": set()}


def current_review(token):
    if review and review["token"] == token and review["expiry"] >= time.monotonic():
        return review
    send("This button has expired or was already used.", more_rows())
    return None


def reject_request(token, msg_id):
    global review
    if not store or not current_review(token):
        return
    with lock:
        rid, review = review["rid"], None
        done = store.reject(rid)
    remove_buttons(msg_id)
    if not done:
        return send("This request could not be rejected; it may not be waiting any more.", more_rows())
    log("AUDIT request rejected", rid)
    send("❌ Rejected.", more_rows())


def approve(token, msg_id):
    """The Run button: confirms everything except critical commands, which need codes."""
    global review
    if not store:
        return
    view = current_review(token)
    if not view:
        return
    if view["needed"]:
        return send("Waiting for your 6-digit code.", [[("Cancel", "cancel")]])
    if job or batch:
        return send("A command is already running. The request keeps waiting; tap Run again later.")
    if installing():
        return send("An update is being installed. Tap Run again later.")
    if not shown_record(view):
        review = None
        remove_buttons(msg_id)
        return send(NOT_WAITING, more_rows())
    view["approved"] = set()
    view["needed"] = [i for i, c in enumerate(view["commands"]) if guard.check(c)[0] == guard.CRITICAL]
    if view["needed"]:
        pending.clear()
        remove_buttons(msg_id)
        return ask_code(CONFIRM_TTL)
    if launch(view):
        remove_buttons(msg_id)


def ask_code(seconds):
    index = review["needed"][0]
    command = review["commands"][index]
    review["code_expiry"] = time.monotonic() + seconds
    text = approvals.visible(command)
    for start_at in range(0, len(text), 1500):      # in parts, never shortened
        send(text[start_at:start_at + 1500], pre=True)
    send(f"🛑 {guard.check(command)[1]}.\nSend a new 6-digit code to approve command {index + 1} of "
         f"{len(review['commands'])} (above). Nothing runs before every code is in.", [[("Cancel", "cancel")]])


def request_code(code):
    """A code sent while a request with critical commands waits for it."""
    global review
    view = review
    if view["code_expiry"] < time.monotonic():
        review = None
        return send("This confirmation has expired. Nothing was run.", more_rows())
    if not shown_record(view):          # checked first, so that no code is used up
        review = None
        return send(NOT_WAITING, more_rows())
    result = check_code(code)
    if result is not True:
        if state["blocked_until"] > time.time():
            set_lock(True)
        return send(code_error(result))
    view["approved"].add(view["needed"].pop(0))
    if view["needed"]:
        return ask_code(LATER_CODE_TTL)
    launch(view)


def launch(view):
    """Start the approved request; True if it started."""
    global batch, review
    with lock:
        if not is_unlocked():
            review = None
            send("🔒 Locked. Nothing was run.")
            return False
        if job or batch:
            review = None
            send("A command is already running. Nothing was run.", REVIEW_ROW)
            return False
        if polling:
            updates.notify("polling busy=1")
        run = None
        try:
            if installing():
                review = None
                send("An update is being installed. Nothing was run.", REVIEW_ROW)
                return False
            review = None
            commands = store.claim(view["rid"], view["digest"])
            if commands is None:
                send(NOT_WAITING, more_rows())
                return False
            if any(guard.check(c)[0] == guard.CRITICAL and i not in view["approved"]
                   for i, c in enumerate(commands)):
                store.finish(view["rid"], "failed")
                send("⚠️ A critical command has no code. Nothing was run.")
                return False
            pending.clear()
            log("AUDIT request approved", view["rid"], view["digest"][:12])
            run = batch = {"id": view["rid"], "stopped": False}
        finally:
            if run is None:
                report_busy()
    threading.Thread(target=run_request, args=(run, commands), daemon=True).start()
    return True


def run_request(run, commands):
    """Run the commands one after another; the first failure or Stop ends the run."""
    global job, batch, cwd
    rid, total, ran, outcome, j = run["id"], len(commands), 0, "failed", None
    before = cwd
    try:
        send(f"▶️ Approved. Running {total} command{'' if total == 1 else 's'}.", [[("⛔ Stop", "stop")]])
    except RuntimeError as e:
        log(e)
    try:
        cwd = str(HOME)
        for number, command in enumerate(commands, 1):
            with lock:
                if run["stopped"]:
                    break
                log("AUDIT run request", rid, number, json.dumps(redact(command)))
                job = j = Job(command, title=f"📥 {number}/{total} {approvals.visible(command, ' ')}")
            follow(j)
            code = j.proc.returncode
            ran = number
            if not store.progress(rid, code if code >= 0 else 128 - code):
                break
            if code or j.stopped or run["stopped"]:
                break
        else:
            outcome = "done"
    except Exception as e:
        log("request failed:", repr(e))
        if j and j.proc.poll() is None:
            j.stop()
    finally:
        cwd = before
        saved = store.finish(rid, outcome)
        with lock:
            batch = None
            report_busy()
    log("AUDIT request", rid, outcome)
    text = (f"✅ Request done: {total} of {total} commands ran." if outcome == "done" else
            f"⚠️ Request failed: {ran} of {total} commands ran.")
    if not saved:
        text += "\nThe result could not be saved."
    try:
        send(text, more_rows())
    except RuntimeError as e:
        log("result not delivered:", e)


def show_request_settings(msg_id):
    on = requests_enabled()
    text = (f"📥 Requests from programs: {'on' if on else 'off'}\n\nLocal programs can ask to run commands. "
            f"Nothing runs without your approval.\n{waiting_text(len(store.waiting()))}.")
    rows = [[("Turn off", "reqset:off") if on else ("Turn on", "reqset:on")]]
    edit(msg_id, text, rows + (more_rows() or []))


def set_requests(value, msg_id):
    if not store:
        return send("Requests from programs are not available.")
    if value in ("on", "off"):
        with lock:
            state["requests_enabled"] = value == "on"
            save()
        log("AUDIT requests", value)
        return show_request_settings(msg_id)
    show_request_settings(None)


def sync_notice():
    """Keep one message that says how many requests wait, and nothing else about them."""
    count = len(store.waiting())
    old = state.get("request_notice") or {}
    if count == old.get("count", 0):
        return
    msg_id, sent = old.get("id"), old.get("sent", 0)
    rows = REVIEW_ROW if count else []
    if msg_id and (old.get("count") or not count):
        try:
            # Not edit(): it would send a second message after any network error.
            api("editMessageText", chat_id=ALLOWED, message_id=msg_id, text=waiting_text(count),
                parse_mode="HTML", reply_markup=inline(rows))
        except RuntimeError as e:
            if ": 400" not in str(e):
                raise
            if "not modified" not in str(e):
                msg_id = None           # the message is gone
    elif count:
        msg_id = None
    if not msg_id and count:
        if 0 <= time.time() - sent < NOTICE_EVERY:
            return
        msg_id, sent = send(waiting_text(count), rows)["message_id"], time.time()
    with lock:
        state["request_notice"] = {"id": msg_id, "count": count, "sent": sent}
        save()


def watch_requests():
    while True:
        try:
            sync_notice()
        except Exception as e:
            log("request notice failed:", repr(e))
            time.sleep(5)
        time.sleep(1)


# ---------------------------------------------------------------- Bot updates

ROOT_STEPS = ("⚠️ System files changed. Updates never install them. Read the changes, then run:\n"
              "sudo git -C /root/term pull\nsudo sh /root/term/install.sh")


def listing(paths):
    return ", ".join(paths[:15]) + (f" and {len(paths) - 15} more" if len(paths) > 15 else "")


def update_view(status):
    """(text, buttons) describing the pending update."""
    candidate = status.get("candidate", "")
    if not HASH.fullmatch(candidate):
        lines = [f"🤖 Terminal bot {__version__}: no update."]
        if status.get("system_changed"):
            lines.append("\n" + ROOT_STEPS)
        if status.get("error"):
            lines.append("\nLast check failed: " + head(status["error"], 300))
        return "\n".join(lines), []
    version = head(status.get("candidate_version", "?"), 32)
    lines = ["🤖 Terminal bot update",
             f"Version: {status.get('installed_version', __version__)} → {version}",
             f"Commit: {candidate[:12]} {head(status.get('date', ''), 40)}",
             head(status.get("subject", ""), 100)]
    if status.get("files"):
        lines.append("Files: " + head(listing(status["files"]), 600))
    if status.get("other_files"):
        lines.append("Also changed: " + head(listing(status["other_files"]), 600))
    if status.get("rewritten"):
        lines.append("\n⚠️ The history was rewritten.")
    if status.get("failed") == candidate:
        lines.append("\n⚠️ This version failed before.")
    needs_root = status.get("state") == "needs_root"
    if status.get("system_changed") or needs_root:
        lines.append("\n" + ROOT_STEPS)
    rows = []
    if not needs_root:
        lines.append("\n⚠️ A confirmed update has root access. Read the changes first.")
        label = "Retry" if status.get("failed") == candidate else "Install"
        rows.append([(f"⬆️ {label} {version}", f"updyes:{candidate}")])
    rows.append([("📄 View changes", f"updview:{candidate}"), ("Skip", f"updskip:{candidate}")])
    return "\n".join(lines), rows


def mark_seen(status):
    state["notified"] = status.get("candidate")
    state["requested_seen"] = status.get("requested_at", 0)
    save()


def show_updates(msg_id=None):
    if not updates.installed(NAME):
        return send("The updater is not installed.")
    with watch_lock:
        answer = updates.request(NAME, "check")
        status = updates.read_status(NAME)
        if status is None:
            return edit(msg_id, "The update status cannot be read.")
        text, rows = update_view(status)
        error = answer.get("error")
        if error == "timeout":
            text += "\n\nThe check is still running."
        elif error and error != status.get("error"):
            text += "\n\nCheck failed: " + head(str(error), 200)
        edit(msg_id, text, rows)
        mark_seen(status)


def candidate_status(commit):
    """The status, if this commit is still the pending candidate."""
    status = updates.read_status(NAME) if HASH.fullmatch(commit) else None
    if not status or status.get("candidate") != commit:
        send("This update is no longer current. Open Bot updates again.")
        return None
    return status


def install_update(commit, msg_id):
    status = candidate_status(commit)
    if not status:
        return
    if status.get("state") == "needs_root":
        return send(ROOT_STEPS)
    if job or batch:
        return send("A command is running. Wait for it or /stop it, then install.")
    log("AUDIT install", commit)
    try:
        done = subprocess.run(["sudo", "-n", UPDATER, "install", commit], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=60,
                              env=stats.child_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        return send(f"⚠️ Could not start the installation: {type(e).__name__}")
    if done.returncode:
        return send("⚠️ Could not start the installation.\n" + tail((done.stderr or done.stdout).strip(), 500))
    edit(msg_id, f"⏳ Installing {head(status.get('candidate_version', '?'), 32)}. "
                 "The bot restarts and is locked afterwards.")


def result_message(status):
    result = status.get("result")
    version = head(status.get("installed_version", __version__), 32)
    return {
        "ok": f"✅ Updated to {version}",
        "ok_offline": f"✅ Updated to {version}",
        "rolled_back": "⚠️ Update failed, previous version restored.",
        "failed": "⚠️ Update failed.",
        "legacy": "⚠️ Update failed, the old bot was restored.",
        "manual_rollback": f"↩️ Rolled back to {version}.",
        "local_changes": "⚠️ Update not installed: the installed files were changed locally.",
        "timed_out": "⚠️ Update not installed: the bot stayed busy.",
        "busy": "⚠️ Update not installed: a command was running.",
        "interrupted": "⚠️ The update was interrupted.",
    }.get(result)


def check_updates():
    """Report results of installations and announce new updates."""
    global noticed
    with watch_lock:
        status = updates.read_status(NAME)
        if not status or status.get("state") in ("installing", "waiting"):
            return
        key = f"{status.get('result')}:{status.get('installed')}:{status.get('failed')}"
        message = result_message(status)
        if message and state.get("reported") != key:
            send(message)
            state["reported"] = key
            save()
        candidate = status.get("candidate")
        requested = status.get("requested_at", 0)
        asked = requested > state.get("requested_seen", 0)
        if not candidate:
            return
        fresh = candidate not in (state.get("notified"), state.get("skipped"), status.get("failed"))
        if not (fresh or (asked and time.monotonic() - noticed >= NOTICE_EVERY)):
            return
        if is_unlocked():
            send(*update_view(status))
        else:
            send(f"🔔 Terminal bot update {head(status.get('candidate_version', '?'), 32)}: "
                 f"{head(status.get('subject', ''), 100)}\nUnlock to review: System → Bot updates.")
        noticed = time.monotonic()
        mark_seen(status)


def watch():
    while True:
        try:
            check_updates()
        except Exception as e:
            log("update watcher failed:", repr(e))
        time.sleep(1)


# ---------------------------------------------------------------- Dispatch

HELP = ("🖥 Terminal for the Raspberry Pi\n\n"
        "Send the 6-digit code from your authenticator app to unlock, then just send commands.\n\n"
        "• Buttons below: status, history, services, updates, reboot\n"
        "• The working directory is kept (cd)\n"
        "• If a program asks something, just reply with a message\n"
        "• Risky commands ask first; the most dangerous need a new code\n"
        "• /stop cancels the running command\n"
        "• /enter sends just the Enter key\n"
        "• /last shows the last output again\n"
        "• /lock locks immediately\n"
        "• nano, vim, top and the like don't work here")


def reject(sender):
    global warned, logged
    now = time.monotonic()
    if now - logged >= 60:
        logged = now
        log("AUDIT rejected user", sender)
    if now - warned >= 3600:
        warned = now
        send(f"🚨 Unauthorized access attempt from Telegram ID {sender}. It was ignored.")


def cancel_confirmations():
    """Forget every open confirmation; a request keeps waiting."""
    global review
    pending.clear()
    if review and review["needed"]:
        review = None


def handle(update):
    global last_active
    cb = update.get("callback_query")
    msg = (cb.get("message") or {}) if cb else update.get("message")
    if not msg:
        return
    sender = (cb or msg).get("from", {}).get("id")
    chat = msg.get("chat", {})
    if sender != ALLOWED or chat.get("type") != "private" or chat.get("id") != ALLOWED:
        return reject(sender)

    msg_id = msg.get("message_id")
    if cb:
        try:
            api("answerCallbackQuery", callback_query_id=cb["id"])
        except RuntimeError:
            pass
        name, _, arg = cb.get("data", "").partition(":")
        text = ""
    else:
        if time.time() - msg.get("date", 0) > MAX_AGE:
            log("AUDIT ignored old message")
            return send("⌛ Old message ignored. Send the command again if needed.")
        text = (msg.get("text") or "").strip()
        m = re.fullmatch(r"/(start|help|lock|stop|enter|last)(@\w+)?", text)
        name, arg = (m[1] if m else BUTTONS.get(text) or LEGACY_BUTTONS.get(text, "")), ""

    if name in ("start", "help"):
        if is_unlocked():
            last_active = time.monotonic()
        return send(HELP)
    if name == "lock":
        set_lock(True)
        log("AUDIT locked")
        return send("🔒 Locked." + (" The running command continues." if job or batch else ""))

    code = text.replace(" ", "") if re.fullmatch(r"[0-9]{3} ?[0-9]{3}", text) else None
    if not is_unlocked():
        if code:
            delete(msg_id)
            return unlock(code)
        return send("🔒 Locked. Send the 6-digit code from your authenticator app.")

    last_active = time.monotonic()
    running = job                  # the other thread may clear `job` at any time
    if code and review and review["needed"]:
        delete(msg_id)
        return request_code(code)
    if code and any(p[2] == guard.CRITICAL for p in pending.values()):
        delete(msg_id)
        return confirm_critical(code)
    if code and not running:
        delete(msg_id)             # never a shell command, never in the log
        return send("That looks like a code. The bot is already unlocked; nothing was run.")
    if name == "stop":
        with lock:
            if batch:
                batch["stopped"] = True
            running = job
        if running:
            running.stop()
        elif batch:
            send("Stopping the request.")
        else:
            send("Nothing is running.")
    elif name == "enter":
        if running:
            running.write("\n")
    elif name == "last":
        show_last()
    elif name == "run" and cb:
        entry = pending.get(arg)
        if not entry or entry[1] < time.monotonic() or entry[2] == guard.CRITICAL:
            pending.pop(arg, None)
            return edit(msg_id, "This confirmation has expired. Send the command again.")
        if running or batch:
            return send("A command is already running. /stop cancels it.")
        del pending[arg]
        edit(msg_id, "▶️ Confirmed:\n\n" + head(entry[0], 3000))
        start(entry[0], entry[3], entry[4])
    elif name == "cancel" and cb:
        cancel_confirmations()
        edit(msg_id, "Not run.")
    elif name in ("again", "full") and cb:
        old = results.get(arg)
        if not old:
            return send("This output is no longer available.")
        if name == "full":
            send_output(old)
        elif old.request:
            send("A request runs only once.")
        else:
            submit(old.command, old.ask, old.note)
    elif name in stats.VIEWS and not cb:
        show(name)
    elif name == "v" and arg in stats.VIEWS:
        show(arg, msg_id)
    elif name == "system" and not cb:
        show_system()
    elif name == "act" and arg in ACTIONS:
        action(arg)
    elif name == "upd" and cb:
        show_updates(msg_id)
    elif name == "updyes" and cb:
        install_update(arg, msg_id)
    elif name == "updview" and cb:
        path = updates.diff_path(NAME)
        if candidate_status(arg):
            if path:
                send_file("changes.diff", Path(path).read_bytes())
            else:
                send("No changes file available.")
    elif name == "updskip" and cb:
        if candidate_status(arg):
            state["skipped"] = arg
            save()
            edit(msg_id, "Skipped. Bot updates still shows it.")
    elif name == "req" and cb:
        show_requests()
    elif name == "reqrun" and cb:
        approve(arg, msg_id)
    elif name == "reqno" and cb:
        reject_request(arg, msg_id)
    elif name == "reqset" and cb:
        set_requests(arg, msg_id)
    elif cb:
        return
    elif not text:
        send("I only understand text.")
    elif running:
        if not running.write(text + "\n"):
            send("The program is not reading input.")
    else:
        submit(text)


def main():
    global polling, store
    configure()
    sock = approvals.take_socket()      # before anything can start another program
    warning = load()
    interrupted = 0
    if sock:
        store = approvals.Store(STATE_FILE.with_name("requests.json"))
        interrupted = store.recover()   # before the first connection is answered
        approvals.serve(sock, store, request_uids, requests_enabled)
    updates.notify(ready=True)
    status = updates.read_status(NAME) or {}
    if status.get("state") == "installing":
        state.pop("reported", None)     # this start belongs to an installation: report its result
    stats.start(STATE_FILE.with_name("history.csv"))
    log("terminal bot", __version__, "started")
    while True:
        try:
            received = api("getUpdates", 70 if polling else 30, offset=state["offset"],
                        timeout=50 if polling else 0, allowed_updates=["message", "callback_query"])
        except RuntimeError as e:
            log(e)
            time.sleep(5)
            continue
        if not polling:
            polling = True
            report_busy()
            try:
                api("setMyCommands", commands=[
                    {"command": "stop", "description": "Cancel the running command"},
                    {"command": "enter", "description": "Send the Enter key"},
                    {"command": "last", "description": "Show the last output"},
                    {"command": "lock", "description": "Lock immediately"},
                    {"command": "help", "description": "Help"}])
                if warning:
                    send(warning)
                if store and store.warning:
                    send("⚠️ " + store.warning)
                if interrupted:
                    send(f"⚠️ A restart interrupted {interrupted} request{'' if interrupted == 1 else 's'}. "
                         "Marked as failed; nothing is run again.")
            except RuntimeError as e:
                log(e)
            threading.Thread(target=watch, daemon=True).start()
            if store:
                threading.Thread(target=watch_requests, daemon=True).start()
        for u in received:
            # Saved first, so a command such as "reboot" can never run twice.
            state["offset"] = u["update_id"] + 1
            save()
            try:
                handle(u)
            except Exception as e:
                log("handler failed:", repr(e))
                try:
                    send(f"⚠️ Error: {type(e).__name__}")
                except RuntimeError:
                    pass


if __name__ == "__main__":
    main()
