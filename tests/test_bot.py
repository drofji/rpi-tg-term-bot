"""The bot as a subprocess against a local Telegram stand-in. Only harmless commands run."""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [TESTS, os.path.join(TESTS, "..", "bot")]
import bot  # noqa: E402
from fake_telegram import FakeTelegram  # noqa: E402

USER = 123456789
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"     # RFC 6238 test secret
BOT = os.path.join(TESTS, "..", "bot", "bot.py")
NEW, OLD = "a" * 40, "b" * 40


def code(offset=0):
    return bot.totp(int(time.time() // 30) + offset, SECRET)


class UnitTest(unittest.TestCase):
    """Functions that need no running bot."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bot.SECRET = SECRET
        bot.STATE_FILE = bot.Path(folder.name) / "state.json"
        bot.state.clear()
        bot.state.update(bot.defaults())

    def test_rfc_vectors(self):
        for seconds, expected in ((59, "287082"), (1_111_111_109, "081804"), (2_000_000_000, "279037")):
            self.assertEqual(bot.totp(seconds // 30, SECRET), expected)

    def test_replay_and_lockout(self):
        first = code()
        self.assertIs(bot.check_code(first), True)
        self.assertIs(bot.check_code(first), False)
        durations = []
        for _ in range(7):
            bot.state.update(blocked_until=0, fails=0)
            for _ in range(bot.MAX_FAILS):
                bot.check_code("x")
            durations.append(round((bot.state["blocked_until"] - time.time()) / 60))
        self.assertEqual(durations, [15, 30, 60, 120, 240, 240, 240])
        self.assertGreater(bot.check_code(code(1)), 1)       # even a valid code waits
        bot.state["blocked_until"] = 0
        self.assertIs(bot.check_code(code(1)), True)
        self.assertEqual(bot.state["lockouts"], 0)

    def test_locked_right_after_boot(self):
        bot.set_lock(True)
        self.assertFalse(bot.is_unlocked())

    def test_damaged_state(self):
        bot.state.update(offset=7, last_counter=5)
        bot.save()
        bot.STATE_FILE.write_text("{broken")
        self.assertIn("backup", bot.load())
        self.assertEqual((bot.state["offset"], bot.state["last_counter"]), (7, 5))
        bot.STATE_FILE.write_text("[]")
        bot.STATE_FILE.with_name("state.json.bak").write_text("")
        self.assertIn("reset", bot.load())
        self.assertGreater(bot.state["last_counter"], time.time() // 30)

    def test_old_state_keeps_its_values(self):
        bot.STATE_FILE.write_text('{"offset": 3, "last_counter": 9, "fails": 1, "blocked_until": 0}')
        self.assertEqual(bot.load(), "")
        self.assertEqual((bot.state["last_counter"], bot.state["fails"]), (9, 1))

    def test_redaction(self):
        for command in ("x password=hunter2", "TOKEN=hunter2 x", "mysql --password hunter2",
                        "curl -H 'Authorization: Bearer hunter2' u", "git clone https://me:hunter2@host/r",
                        "export CLIENT_SECRET='hunter2'"):
            self.assertNotIn("hunter2", bot.redact(command), command)
        self.assertEqual(bot.redact("ls -la"), "ls -la")

    def test_lengths_in_utf16(self):
        text = "\U0001F600" * 3000
        self.assertLessEqual(bot.units(bot.tail(text, 3000)), 3002)
        self.assertLessEqual(bot.units(bot.head(text, 200)), 200)


class BotCase(unittest.TestCase):
    router = False

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        for name in ("home", "state", "cred", "bin", "update/termbot-update", "sock"):
            os.makedirs(os.path.join(self.dir, name))
        self.write("cred/token", "111:TESTTOKEN")
        self.write("cred/totp", SECRET)
        # Stand-ins: nothing privileged or destructive can run.
        for name in ("sudo", "mkfs", "reboot", "ping", "vcgencmd"):
            self.program(name, 'echo "%s $*" >> "%s/calls"; echo fake-%s' % (name, self.dir, name))
        self.program("systemctl", 'case "$*" in *LoadState*) echo not-found;; *is-active*) echo active;; esac')
        self.program("termbot-update", "exit 1")     # present, so the bot offers updates
        if self.router:
            self.program("router", "echo fake-router")
        self.fake = FakeTelegram()
        self.addCleanup(self.fake.close)
        self.proc = None
        self.addCleanup(self.stop_bot)
        self.seen = 0

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def read(self, name):
        try:
            with open(os.path.join(self.dir, name)) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def program(self, name, body):
        self.write("bin/" + name, "#!/bin/sh\n" + body + "\n")
        os.chmod(os.path.join(self.dir, "bin", name), 0o755)

    def status(self, **values):
        self.write("update/termbot-update/status.tmp", json.dumps(values))
        os.replace(os.path.join(self.dir, "update/termbot-update/status.tmp"),
                   os.path.join(self.dir, "update/termbot-update/status.json"))

    def path(self):
        """The stand-ins, plus links to the few real tools, so that no installed router is found."""
        tools = os.path.join(self.dir, "tools")
        os.makedirs(tools, exist_ok=True)
        for name in ("bash", "sh", "cat", "sleep", "printf", "python3", "top", "df", "ip", "seq"):
            found = shutil.which(name, path="/usr/bin:/bin")
            if found and not os.path.exists(os.path.join(tools, name)):
                os.symlink(found, os.path.join(tools, name))
        return os.path.join(self.dir, "bin") + ":" + tools

    def start_bot(self, **extra):
        env = {"PATH": self.path(), "HOME": os.path.join(self.dir, "home"), "LANG": "C.UTF-8",
               "TELEGRAM_API": self.fake.url, "ALLOWED_USER": str(USER),
               "STATE_DIRECTORY": os.path.join(self.dir, "state"),
               "CREDENTIALS_DIRECTORY": os.path.join(self.dir, "cred"),
               "UPDATE_STATE_ROOT": os.path.join(self.dir, "update"),
               "UPDATE_BIN_DIR": os.path.join(self.dir, "bin"),
               "UPDATE_SOCKET_DIR": os.path.join(self.dir, "sock"), **extra}
        with open(os.path.join(self.dir, "log"), "a") as log:
            self.proc = subprocess.Popen([sys.executable, "-uI", BOT], env=env, stdout=log, stderr=log)
        polls = len(self.fake.of("getUpdates"))
        # The second poll means that the bot is up.
        self.until(lambda: len(self.fake.of("getUpdates")) >= polls + 2)

    def stop_bot(self):
        if self.proc:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait()
            self.proc = None

    def until(self, condition, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            value = condition()
            if value:
                return value
            time.sleep(0.02)
        self.fail("timeout\n%s\n%s" % (self.fake.texts(), self.read("log")))

    def say(self, text, user=USER, chat=None, kind="private", age=0):
        self.fake.push(message={"message_id": 50, "date": int(time.time() - age), "text": text,
                                "from": {"id": user}, "chat": {"id": chat or user, "type": kind}})

    def tap(self, data, user=USER, kind="private"):
        self.fake.push(callback_query={"id": "1", "data": data, "from": {"id": user},
                                       "message": {"message_id": 60, "chat": {"id": user, "type": kind}}})

    def expect(self, pattern, seconds=10):
        """The next message or edit matching the pattern, after those already expected."""
        def look():
            calls = [p for m, p in list(self.fake.calls) if m in ("sendMessage", "editMessageText")]
            for i in range(self.seen, len(calls)):
                if re.search(pattern, calls[i]["text"]):
                    self.seen = i + 1
                    return calls[i]
        return self.until(look, seconds)

    def button(self, message, prefix):
        for row in message["reply_markup"]["inline_keyboard"]:
            for item in row:
                if item["callback_data"].startswith(prefix):
                    return item["callback_data"]
        self.fail("no button " + prefix)

    def unlock(self):
        self.say(code())
        self.expect("Unlocked")

    def documents(self):
        return [p["body"] for p in self.fake.of("sendDocument")]


class BotTest(BotCase):
    def test_strangers_groups_old_messages_and_lock(self):
        self.start_bot()
        self.say(code(), user=5)
        self.expect("Unauthorized")
        self.say(code(), chat=-7, kind="group")
        self.tap("act:check", user=5)
        self.say("echo hi", age=600)
        self.expect("Old message")
        for data in ("run:x", "act:check", "v:status", "updyes:" + NEW, "stop"):
            self.tap(data)
            self.expect("Locked")
        self.say("echo hi")
        self.expect("Locked")
        self.assertNotIn("AUDIT unlocked", self.read("log"))
        self.assertEqual(self.read("calls"), "")

    def test_codes(self):
        self.start_bot()
        first = code()
        self.say(first)
        self.expect("Unlocked")
        self.say(code(1))                       # unlocked and idle: deleted, not run
        self.expect("looks like a code")
        self.assertEqual(len(self.fake.of("deleteMessage")), 2)
        self.assertNotIn("AUDIT run", self.read("log"))
        self.say("/lock")
        self.expect("Locked")
        self.say(first)
        self.expect("already used")

    def test_run_keeps_directory_and_environment(self):
        self.start_bot(NOTIFY_SOCKET=os.path.join(self.dir, "none"))
        self.unlock()
        self.say("mkdir_() { :; }; cd / && echo password=hunter2")
        result = self.expect("password=hunter2")
        self.assertNotIn("hunter2", self.read("log"))
        self.say("echo dir=$PWD env=$CREDENTIALS_DIRECTORY$STATE_DIRECTORY$NOTIFY_SOCKET$ALLOWED_USER$UPDATE_BIN_DIR.")
        self.expect(r"dir=/ env=\.")
        self.tap(self.button(result, "full:"))
        self.until(lambda: self.documents())
        self.tap(self.button(result, "again:"))
        self.expect("password=hunter2")
        self.say("/last")
        self.expect("password=hunter2")
        self.tap("last")
        self.expect("password=hunter2")

    def test_input_stop_and_busy(self):
        address = os.path.join(self.dir, "notify")
        sink = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(sink.close)
        sink.bind(address)
        sink.settimeout(5)
        self.start_bot(NOTIFY_SOCKET=address)
        self.assertEqual(sink.recv(200), b"READY=1")
        self.assertEqual(sink.recv(200), b"STATUS=polling busy=0")
        self.unlock()
        self.say("read x; echo got:$x")
        self.assertEqual(sink.recv(200), b"STATUS=polling busy=1")
        self.say("123456")                      # a running program gets the digits
        self.expect("got:123456")
        self.assertEqual(sink.recv(200), b"STATUS=polling busy=0")
        self.say("echo started; sleep 30")
        self.expect("started", 8)
        self.say("echo second")
        self.say("/stop")
        self.expect("⛔ ")

    def test_large_and_emoji_output(self):
        self.start_bot()
        self.unlock()
        self.say("""python3 -c 'print(chr(128512)*5000)'""")
        result = self.expect("Run|✅")
        self.assertLess(bot.units(result["text"]), 4096)
        self.until(lambda: self.documents())

    def test_confirm_cancel_and_old_buttons(self):
        self.start_bot()
        self.unlock()
        self.say("echo <b> && reboot")
        ask = self.expect("Restarts the Pi")
        self.assertIn("&lt;b&gt;", ask["text"])
        self.tap("cancel")
        self.assertEqual(self.expect("Not run")["reply_markup"], {"inline_keyboard": []})
        self.tap(self.button(ask, "run:"))
        self.expect("expired")
        self.say("reboot")
        self.tap(self.button(self.expect("Really run"), "run:"))
        self.assertEqual(self.expect("Confirmed")["reply_markup"], {"inline_keyboard": []})
        self.expect("fake-reboot")
        self.tap("act:reboot")
        self.expect("The Pi will reboot")
        self.tap("act:check")
        self.expect("fake-sudo")
        self.tap("act:claude")
        self.expect("Claude bot is not installed")
        self.tap("act:routerstatus")
        self.expect("Router tool is not installed")
        self.tap("v:services")
        services = self.expect("Services")
        self.assertNotIn("claude", json.dumps(services))
        self.say("🌐 Network")
        self.assertNotIn("act:router", json.dumps(self.expect("Network")))

    def test_critical_needs_a_new_code(self):
        self.start_bot()
        first = code()
        self.say(first)
        self.expect("Unlocked")
        self.say("mkfs /nonexistent")
        ask = self.expect("new 6-digit code")
        self.assertNotIn("run:", json.dumps(ask["reply_markup"]))
        self.say(first)
        self.expect("already used")
        self.assertNotIn("mkfs", self.read("calls"))
        self.say(code(1))
        self.expect("fake-mkfs")

    def test_every_old_keyboard_label(self):
        self.start_bot()
        self.unlock()
        for label in {**bot.BUTTONS, **bot.LEGACY_BUTTONS}:
            if bot.BUTTONS.get(label, bot.LEGACY_BUTTONS.get(label)) != "lock":
                self.say(label)
        self.say("/help")
        self.expect("Terminal for", 30)
        self.say("🔒 Sperren")
        self.expect("Locked")
        self.assertNotIn("AUDIT run", self.read("log"))

    def test_network_faults(self):
        self.fake.faults["setMyCommands"] = ["400"]
        self.fake.faults["getUpdates"] = ["502"]
        self.start_bot()
        self.fake.faults["sendMessage"] = ["502", "drop"]
        self.say("hello")
        self.expect("Locked", 15)
        self.assertNotIn("TESTTOKEN", self.read("log"))


class RouterTest(BotCase):
    router = True

    def test_router_buttons(self):
        self.start_bot()
        self.unlock()
        self.say("🌐 Netzwerk")
        self.assertIn("act:routerreboot", json.dumps(self.expect("Network")))
        self.tap("act:routerstatus")
        self.expect("fake-router")


class UpdateTest(BotCase):
    def candidate(self, **more):
        return {"state": "idle", "installed": OLD, "installed_version": "0.1.0", "candidate": NEW,
                "candidate_version": "0.2.0", "subject": "Fix <things>", "files": ["bot/bot.py"], **more}

    def test_result_is_reported_once(self):
        self.status(state="idle", result="ok", installed=OLD, installed_version="0.1.0")
        self.start_bot()                        # no stored state
        self.expect("Updated to 0.1.0")
        self.stop_bot()
        self.start_bot()
        self.status(state="idle", result="rolled_back", installed=OLD, failed=NEW)
        self.expect("previous version restored")
        self.assertEqual(sum("Updated to" in t for t in self.fake.texts()), 1)

    def test_notice_review_and_install(self):
        self.status(**self.candidate())
        with open(os.path.join(self.dir, "update/termbot-update/candidate.diff"), "w") as f:
            f.write("+new line\n")
        self.start_bot()
        notice = self.expect("Unlock to review")
        self.assertNotIn("inline_keyboard", json.dumps(notice))
        self.assertIn("Fix &lt;things&gt;", notice["text"])
        self.unlock()
        self.tap("upd")
        view = self.expect("0.1.0 → 0.2.0")
        self.tap(self.button(view, "updview:"))
        self.until(lambda: any("+new line" in d for d in self.documents()))
        for bad in ("c" * 40, NEW + ";reboot", ""):
            self.tap("updyes:" + bad)
            self.expect("no longer current")
        self.assertEqual(self.read("calls"), "")
        self.tap(self.button(view, "updyes:"))
        self.expect("Installing 0.2.0")
        self.assertEqual(self.read("calls"), "sudo -n /usr/local/bin/termbot-update install %s\n" % NEW)

    def test_requested_again_skip_and_installing(self):
        self.status(**self.candidate())
        self.write("state/state.json", json.dumps({"offset": 0, "last_counter": 0, "fails": 0,
                                                   "blocked_until": 0, "notified": NEW}))
        self.start_bot()
        self.unlock()
        self.assertEqual(len(self.fake.of("sendMessage")), 1)      # announced once per commit
        self.status(**self.candidate(requested_at=time.time()))
        asked = self.expect("0.2.0")
        self.tap(self.button(asked, "updskip:"))
        self.expect("Skipped")
        self.status(state="installing")
        self.say("echo blocked")
        self.expect("being installed")

    def test_needs_root_has_no_install_button(self):
        self.status(**self.candidate(state="needs_root", system_changed=True))
        self.start_bot()
        self.unlock()
        self.tap("upd")
        view = self.expect("install.sh")
        self.assertNotIn("updyes", json.dumps(view))
        self.tap("updyes:" + NEW)
        self.expect("install.sh")
        self.assertEqual(self.read("calls"), "")

    def test_check_goes_to_the_socket(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(os.path.join(self.dir, "sock", "termbot-update.sock"))
        server.listen()
        lines = []

        def serve():
            connection = server.accept()[0]
            with connection:
                lines.append(connection.recv(100))
                connection.sendall(b'{"ok": true}\n')
        threading.Thread(target=serve, daemon=True).start()
        self.status(state="idle")
        self.start_bot()
        self.unlock()
        self.say("🔌 System")
        self.assertIn('"upd"', json.dumps(self.expect("System")))
        self.tap("upd")
        self.expect("no update")
        self.assertEqual(lines, [b"check\n"])


if __name__ == "__main__":
    unittest.main()
