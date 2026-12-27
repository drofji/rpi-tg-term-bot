"""The root updater, run without root: paths and system calls are passed to the constructor."""
import glob
import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(ROOT, "bot"))
import updates  # noqa: E402


def load_updater():
    path = glob.glob(os.path.join(ROOT, "system", "*-update"))[0]
    loader = importlib.machinery.SourceFileLoader("updater", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("updater", loader))
    loader.exec_module(module)
    return module


up = load_updater()


def bot(version, requires=1, extra=""):
    return '__version__ = "%s"\nREQUIRES_SYSTEM = %d\n%s' % (version, requires, extra)


class Service:
    """Stands in for systemctl and the clock."""

    def __init__(self, case):
        self.case, self.now, self.calls, self.pid = case, 1000.0, [], 10
        self.bad = set()            # releases that crash
        self.offline = False
        self.busy = []              # busy counts to report, then 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def __call__(self, *args, **_):
        self.calls.append(args)
        out = ""
        if args[0] == "restart":
            self.pid += 1
        if args[0] == "show":
            release = self.case.updater.installed()
            bad = release in self.bad
            busy = self.busy.pop(0) if self.busy else 0
            text = "starting" if self.offline else "polling busy=%d" % busy
            out = "ActiveState=%s\nMainPID=%d\nNRestarts=0\nStatusText=%s\n" % (
                "activating" if bad else "active", 0 if bad else self.pid, text)
        return subprocess.CompletedProcess(args, 0, out, "")


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.source = self.dir("source")
        self.units = self.dir("units")
        self.git("init", "-q", "-b", "main")
        self.service = Service(self)
        self.updater = self.make()

    def dir(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def make(self, **options):
        s = self.service
        options.setdefault("may_install", True)
        options.setdefault("wait_for_idle", True)
        return up.Updater(url=self.source, opt=self.dir("opt"), state=self.dir("state"), unit_dir=self.units,
                          protocols="file", systemctl=s, clock=s.clock, sleep=s.sleep,
                          reachable=lambda: not s.offline, drop=(), **options)

    def git(self, *args):
        return subprocess.run(["git", "-C", self.source, "-c", "user.name=test",
                               "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(self, path, text):
        path = os.path.join(self.source, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def commit(self, version="1.0.0", message="change", files=None, amend=False):
        for name in up.FILES:
            path = os.path.join(self.source, "bot", name)
            if os.path.islink(path):
                os.unlink(path)
            self.write("bot/" + name, bot(version) if name == "bot.py" else "X = 1\n")
        for path, text in (files or {}).items():
            self.write(path, text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, *(["--amend"] if amend else []))
        return self.git("rev-parse", "HEAD")

    def check(self, updater=None):
        self.service.now += 60
        return (updater or self.updater).check()

    def installed_first(self):
        first = self.commit("1.0.0")
        self.updater.bootstrap(first)
        return first

    def candidate(self, version="1.1.0", **kw):
        new = self.commit(version, **kw)
        self.assertEqual(self.check(), {"ok": True, "checked": True})
        self.assertEqual(self.updater.status()["candidate"], new)
        return new

    def test_bootstrap_and_install(self):
        first = self.installed_first()
        self.assertEqual(self.updater.installed(), first)
        new = self.candidate(message="Better\x1b[31m things")
        status = self.updater.status()
        self.assertEqual(status["files"], ["bot/bot.py"])
        self.assertEqual(status["subject"], "Better [31m things")
        self.assertFalse(status["rewritten"])
        with open(os.path.join(self.updater.state, "candidate.diff")) as f:
            self.assertIn('+__version__ = "1.1.0"', f.read())
        self.assertEqual(self.updater.run_install(new), "ok")
        status = self.updater.status()
        self.assertEqual((status["installed"], status["installed_version"], status["state"]),
                         (new, "1.1.0", "idle"))
        self.assertNotIn("candidate", status)
        release = os.path.join(self.updater.releases, new)
        self.assertEqual(sorted(os.listdir(release)), sorted(up.FILES))
        self.assertEqual(os.stat(os.path.join(release, "bot.py")).st_mode & 0o777, 0o644)

    def test_status_is_readable_by_the_bot(self):
        self.installed_first()
        new = self.candidate()
        root = self.dir("lib")
        shutil.copytree(self.updater.state, os.path.join(root, "x-update"))
        with mock.patch.dict(os.environ, UPDATE_STATE_ROOT=root):
            self.assertEqual(updates.read_status("x")["candidate"], new)
            self.assertTrue(updates.diff_path("x").endswith("candidate.diff"))
            self.assertIsNone(updates.read_status("../x"))

    def test_bootstrap_needs_a_published_commit(self):
        self.commit()
        with self.assertRaisesRegex(up.Refused, "not pushed"):
            self.updater.bootstrap("0" * 40)
        self.assertIsNone(self.updater.installed())

    def rejected(self, text):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "bad")
        self.assertIn(text, self.check()["error"])
        self.assertNotIn("candidate", self.updater.status())

    def test_symlink(self):
        self.installed_first()
        path = os.path.join(self.source, "bot", "updates.py")
        os.unlink(path)
        os.symlink("/etc/passwd", path)
        self.rejected("not a regular file")

    def test_submodule(self):
        first = self.installed_first()
        self.git("rm", "-q", "--cached", "bot/updates.py")
        os.unlink(os.path.join(self.source, "bot", "updates.py"))
        self.git("update-index", "--add", "--cacheinfo", "160000,%s,bot/updates.py" % first)
        self.git("commit", "-q", "-m", "bad")
        self.assertIn("not a regular file", self.check()["error"])

    def test_too_large(self):
        self.installed_first()
        self.write("bot/updates.py", "#" * (up.MAX_FILE + 1))
        self.rejected("too large")

    def test_syntax_error(self):
        self.installed_first()
        self.write("bot/updates.py", "def (:\n")
        self.rejected("syntax error")

    def test_other_encoding(self):
        self.installed_first()
        self.write("bot/updates.py", "# coding: utf-7\nX = 1\n")
        self.rejected("not UTF-8")

    def test_missing_version(self):
        self.installed_first()
        self.write("bot/bot.py", "X = 2\n")
        self.rejected("__version__")

    def test_attributes_cannot_hide_the_diff(self):
        self.installed_first()
        self.candidate(files={".gitattributes": "*.py -diff\n"})
        with open(os.path.join(self.updater.state, "candidate.diff")) as f:
            self.assertIn('+__version__ = "1.1.0"', f.read())

    def test_needs_root(self):
        self.installed_first()
        new = self.commit(files={"bot/bot.py": bot("2.0.0", up.SYSTEM_VERSION + 1), "system/x": "1"})
        self.check()
        status = self.updater.status()
        self.assertEqual((status["state"], status["system_changed"]), ("needs_root", True))
        with self.assertRaisesRegex(up.Refused, "needs_root"):
            self.updater.run_install(new)

    def test_request_module_is_installed(self):
        self.assertIn("approvals.py", up.FILES)

    def test_readme_change_is_no_update(self):
        self.installed_first()
        self.commit(files={"README.md": "text"})
        self.check()
        self.assertNotIn("candidate", self.updater.status())

    def test_wrong_hash(self):
        self.installed_first()
        old = self.candidate("1.1.0")
        self.candidate("1.2.0")
        for value in (old, "f" * 40, "HEAD"):
            with self.assertRaisesRegex(up.Refused, "not_candidate"):
                self.updater.run_install(value)

    def test_rewritten_history(self):
        self.installed_first()
        self.updater.run_install(self.candidate())
        new = self.commit("1.2.0", amend=True)
        self.check()
        self.assertTrue(self.updater.status()["rewritten"])
        self.assertEqual(self.updater.run_install(new), "ok")

    def test_waits_while_busy(self):
        self.installed_first()
        new = self.candidate()
        self.service.busy = [1, 1, 0, 1, 0, 0]
        start = self.service.now
        self.assertEqual(self.updater.run_install(new), "ok")
        self.assertGreater(self.service.now - start, 15)
        self.assertFalse(self.service.busy)

    def test_busy_too_long(self):
        first = self.installed_first()
        new = self.candidate()
        self.service.busy = [1] * 10000
        self.assertEqual(self.updater.run_install(new), "timed_out")
        self.assertEqual((self.updater.installed(), self.updater.status()["state"]), (first, "idle"))

    def test_terminal_refuses_while_a_command_runs(self):
        self.updater = self.make(wait_for_idle=False)
        self.installed_first()
        new = self.candidate()
        self.service.busy = [1] * 100
        self.assertEqual(self.updater.run_install(new), "busy")

    def test_health_failure(self):
        first = self.installed_first()
        new = self.candidate()
        self.service.bad = {new}
        self.assertEqual(self.updater.run_install(new), "rolled_back")
        status = self.updater.status()
        self.assertEqual((self.updater.installed(), status["failed"], status["result"]),
                         (first, new, "rolled_back"))

    def test_offline(self):
        self.installed_first()
        new = self.candidate()
        self.service.offline = True
        self.assertEqual(self.updater.run_install(new), "ok_offline")
        self.assertEqual(self.updater.installed(), new)

    def test_fetch_failure_keeps_candidate(self):
        self.installed_first()
        new = self.candidate()
        self.updater.url = os.path.join(self.tmp, "gone")
        self.assertIn("error", self.check())
        self.assertEqual(self.updater.status()["candidate"], new)

    def test_check_cooldown(self):
        self.installed_first()
        self.check()
        self.assertEqual(self.updater.handle(b"check\n"), {"ok": True, "checked": False})
        self.assertEqual(self.updater.status()["requested_at"], self.service.now)

    def test_local_changes(self):
        self.installed_first()
        new = self.candidate()
        with open(os.path.join(self.updater.current, "bot.py"), "a") as f:
            f.write("# edited\n")
        self.assertEqual(self.updater.run_install(new), "local_changes")

    def test_interrupted_installation(self):
        first = self.installed_first()
        new = self.candidate()
        self.service.bad = {new}
        with mock.patch.object(self.updater, "restart", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.updater.run_install(new)
        self.assertEqual(self.updater.installed(), new)
        with self.updater.lock():
            self.updater.recover()
        self.assertEqual((self.updater.installed(), self.updater.status()["result"]), (first, "rolled_back"))

    def test_first_activation_failure_restores_old_unit(self):
        os.makedirs(self.updater.backup)
        with open(os.path.join(self.updater.backup, up.NAME + ".service"), "w") as f:
            f.write("old unit")
        first = self.installed_first()
        self.service.bad = {first}
        self.assertEqual(self.updater.activate(), "legacy")
        with open(os.path.join(self.units, up.NAME + ".service")) as f:
            self.assertEqual(f.read(), "old unit")
        # A second attempt never falls back to the release that did not start.
        second = self.commit("1.0.1")
        self.updater.bootstrap(second)
        self.assertIsNone(self.updater.previous())

    def test_rollback_and_legacy(self):
        first = self.installed_first()
        new = self.candidate()
        self.updater.run_install(new)
        self.updater.rollback()
        self.assertEqual((self.updater.installed(), self.updater.status()["failed"]), (first, new))
        with self.assertRaisesRegex(up.Refused, "no saved"):
            self.updater.legacy()

    def test_old_releases_are_removed(self):
        self.installed_first()
        for minor in range(1, 6):
            self.updater.run_install(self.candidate("1.%d.0" % minor))
        self.assertEqual(len(os.listdir(self.updater.releases)), up.KEEP_RELEASES)

    def test_bad_protocol_lines(self):
        for line in (b"", b"check", b"CHECK\n", b"check \n", b"install x\n", b"install " + b"A" * 40 + b"\n",
                     b"rollback\n", b"check\ncheck\n", b"install " + b"a" * 40 + b" --force\n"):
            self.assertEqual(self.updater.handle(line), {"error": "bad_request"}, line)
        self.assertEqual(self.service.calls, [])

    def test_socket_install_permission(self):
        self.updater = self.make(may_install=False)
        self.installed_first()
        new = self.candidate()
        line = b"install %s\n" % new.encode()
        self.assertEqual(self.updater.handle(line), {"error": "not_allowed"})
        self.assertEqual(self.service.calls, [])
        self.assertTrue(self.updater.request_install(new, root=True)["started"])
        self.assertIn("--no-block", self.service.calls[-1])

    def test_profile_permission(self):
        self.assertEqual(up.SOCKET_MAY_INSTALL, up.NAME == "claudebot")
        self.assertEqual(up.WAIT_FOR_IDLE, up.NAME == "claudebot")

    def test_environment_is_ignored(self):
        first = self.commit()
        with mock.patch.dict(os.environ, GIT_DIR="/nonexistent", GIT_CONFIG_PARAMETERS="'a.b=c'"):
            self.updater.bootstrap(first)
        self.assertEqual(self.updater.installed(), first)


class ClientTest(unittest.TestCase):
    def test_request_and_notify(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, UPDATE_SOCKET_DIR=tmp, UPDATE_BIN_DIR=tmp,
                NOTIFY_SOCKET="@updates-test-%d" % os.getpid()):
            self.assertIn("error", updates.request("x", "check"))
            self.assertFalse(updates.installed("x"))
            server = socket.socket(socket.AF_UNIX)
            server.bind(os.path.join(tmp, "x-update.sock"))
            server.listen()

            def answer():
                connection = server.accept()[0]
                line = connection.recv(100).decode().strip()
                connection.sendall(json.dumps({"got": line}).encode() + b"\n")
                connection.close()
            thread = threading.Thread(target=answer)
            thread.start()
            self.assertEqual(updates.request("x", "check"), {"got": "check"})
            thread.join()
            server.close()
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.bind("\0updates-test-%d" % os.getpid())
                sock.settimeout(2)
                updates.notify("polling busy=0", ready=True)
                self.assertEqual(sock.recv(100), b"READY=1\nSTATUS=polling busy=0")


if __name__ == "__main__":
    unittest.main()
