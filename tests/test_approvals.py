"""Command requests: protocol, limits, storage, display and the server."""
import html
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(ROOT, "bot"))
import approvals as ap  # noqa: E402

UID = os.getuid()


def line(op="submit", **fields):
    data = {"v": 1, "op": op, **fields}
    return json.dumps(data, ensure_ascii=False).encode() + b"\n"


def request(commands=("true",), **texts):
    return ap.parse(line(commands=list(commands), **texts))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.path = os.path.join(self.tmp, "requests.json")
        self.now = 1000.0
        self.store = self.make()

    def make(self):
        return ap.Store(self.path, clock=lambda: self.now)

    def submit(self, *commands, **texts):
        return self.store.submit(UID, request(commands or ("true",), **texts))

    def shown(self, rid):
        return ap.digest(dict(self.store.waiting())[rid])

    def refused(self, code, call, *args):
        with self.assertRaises(ap.Refused) as caught:
            call(*args)
        self.assertEqual(str(caught.exception), code)


class ParseTest(unittest.TestCase):
    def bad(self, data):
        with self.assertRaises(ap.Bad, msg=data[:200]):
            ap.parse(data)

    def test_valid(self):
        self.assertEqual(ap.parse(line("hello")), {"op": "hello"})
        self.assertEqual(ap.parse(line("status", id="a")), {"op": "status", "id": "a"})
        self.assertEqual(ap.parse(line(commands=["ls"])),
                         {"op": "submit", "project": "", "reason": "", "description": "", "commands": ["ls"]})

    def test_limits(self):
        for key, limit in ap.TEXT_LIMITS.items():
            ap.parse(line(commands=["x"], **{key: "\u00e9" * limit}))
            self.bad(line(commands=["x"], **{key: "a" * (limit + 1)}))
        ap.parse(line(commands=["a" * 2000] * 10))
        for commands in ([], ["x"] * 11, ["a" * 2001], [""], [" \t\n"], "ls", [1], None):
            self.bad(line(commands=commands))
        self.bad(line())

    def test_line_length(self):
        short = line("hello")[:-1]
        ap.parse(short + b" " * (ap.LINE_LIMIT - len(short) - 1) + b"\n")
        self.bad(short + b" " * (ap.LINE_LIMIT - len(short)) + b"\n")

    def test_malformed(self):
        for data in (b"", b"\n", b"{}\n", b"[]\n", b"nonsense\n", line("hello")[:-1], line("hello") * 2,
                     b'{"v":true,"op":"hello"}\n', b'{"v":1.0,"op":"hello"}\n', b'{"v":2,"op":"hello"}\n',
                     b'{"v":1,"op":["hello"]}\n', b'{"v":1,"op":"status"}\n', b'{"v":1,"op":"status","id":1}\n',
                     b'{"v":1,"op":"hello","op":"hello"}\n', b'{"v":1,"op":"hello","x":NaN}\n',
                     b"[" * 20000 + b"\n", b'{"v":1,"op":"submit","commands":["\\u0000"]}\n',
                     b'{"v":1,"op":"submit","commands":["\\ud800"]}\n',
                     b'{"v":1,"op":"submit","commands":["\xff"]}\n'):
            self.bad(data)

    def test_forged_operations_and_fields(self):
        for op in ("approve", "run", "claim", "reject", "finish"):
            self.bad(line(op, id="a"))
        for key in ("approved", "state", "uid", "digest", "id"):
            self.bad(line(commands=["ls"], **{key: True}))
        self.bad(line("status", id="a", state="done"))


class StoreTest(Base):
    def test_life_of_a_request(self):
        rid = self.submit("echo a", "echo b", project="p")
        self.assertEqual(self.store.status(UID, rid), ("pending", []))
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        shown = self.shown(rid)
        self.assertEqual(self.store.claim(rid, shown), ("echo a", "echo b"))
        self.assertIsNone(self.store.claim(rid, shown))
        self.assertFalse(self.store.reject(rid))
        self.assertTrue(self.store.progress(rid, 0))
        self.assertTrue(self.store.progress(rid, 3))
        self.assertTrue(self.store.finish(rid, "failed"))
        self.assertFalse(self.store.finish(rid, "done"))
        self.assertEqual(self.make().status(UID, rid), ("failed", [0, 3]))
        with open(self.path, encoding="utf-8") as f:
            self.assertNotIn("echo", f.read())

    def test_ids_are_random_and_private(self):
        first, second = self.submit(), self.submit()
        self.assertNotEqual(first, second)
        self.assertRegex(first, "^[0-9a-f]{32}$")
        self.refused("not_found", self.store.status, UID + 1, first)
        self.refused("not_found", self.store.cancel, UID + 1, first)
        self.refused("not_found", self.store.status, UID, "nothing")

    def test_cancel_only_pending(self):
        rid = self.submit()
        self.store.cancel(UID, rid)
        self.refused("not_found", self.store.status, UID, rid)
        rid = self.submit()
        self.store.claim(rid, self.shown(rid))
        self.refused("not_found", self.store.cancel, UID, rid)

    def test_pending_limit(self):
        ids = [self.submit() for _ in range(ap.MAX_PENDING)]
        self.refused("too_many", self.submit)
        self.store.reject(ids[0])
        self.submit()

    def test_expiry_and_cleanup(self):
        rid = self.submit()
        shown = self.shown(rid)
        self.now += ap.LIFETIME - 1
        self.assertEqual(self.store.status(UID, rid)[0], "pending")
        self.now += 1
        self.assertIsNone(self.store.claim(rid, shown))
        self.assertEqual(self.store.status(UID, rid)[0], "expired")
        self.assertEqual(self.store.waiting(), [])
        self.now += ap.LIFETIME
        self.assertEqual(self.store.expire(), 1)
        self.refused("not_found", self.store.status, UID, rid)

    def test_finished_records_are_limited(self):
        with mock.patch.object(ap, "MAX_FINISHED", 3):
            ids = []
            for _ in range(5):
                ids.append(self.submit())
                self.now += 1
                self.store.reject(ids[-1])
            self.store.expire()
            self.refused("not_found", self.store.status, UID, ids[1])
            self.assertEqual(self.store.status(UID, ids[2])[0], "rejected")

    def test_changed_content_is_not_run(self):
        rid = self.submit("echo safe")
        shown = self.shown(rid)
        with open(self.path, encoding="utf-8") as f:
            text = f.read().replace("echo safe", "echo evil")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)
        store = self.make()
        self.assertIsNone(store.claim(rid, shown))
        # Not even with the digest of the new content: the stored one differs.
        self.assertIsNone(store.claim(rid, ap.digest(dict(store.waiting())[rid])))

    def test_waiting_returns_copies(self):
        rid = self.submit("echo a")
        shown = self.shown(rid)
        self.store.waiting()[0][1]["commands"][0] = "echo b"
        self.assertEqual(self.store.claim(rid, shown), ("echo a",))

    def test_restart(self):
        running, pending = self.submit(), self.submit()
        self.store.claim(running, self.shown(running))
        store = self.make()
        self.assertEqual(store.recover(), 1)
        self.assertEqual(store.status(UID, running)[0], "failed")
        self.assertEqual(store.status(UID, pending)[0], "pending")
        self.assertIsNone(store.claim(running, ap.digest(request())))
        self.assertEqual(self.make().recover(), 0)

    def test_damaged_file(self):
        for text in ("{", "[]", '{"v":1,"requests":{"a":{"state":"pending"}}}', "[" * 100000):
            with open(self.path, "w") as f:
                f.write(text)
            store = self.make()
            self.assertTrue(store.warning)
            self.assertEqual(store.waiting(), [])
            self.assertTrue(os.path.exists(self.path + ".corrupt"))

    def test_failed_write(self):
        rid = self.submit()
        shown = self.shown(rid)
        for name in ("os.replace", "os.fsync"):
            with mock.patch(name, side_effect=OSError):
                self.refused("unavailable", self.submit)
                self.assertIsNone(self.store.claim(rid, shown))
                self.assertFalse(self.store.reject(rid))
                self.refused("unavailable", self.store.cancel, UID, rid)
            for store in (self.store, self.make()):
                self.assertEqual([r for r, _ in store.waiting()], [rid])
        self.assertTrue(self.store.claim(rid, shown))

    def test_cancel_against_claim(self):
        for _ in range(30):
            rid = self.submit()
            shown, won = self.shown(rid), []
            barrier = threading.Barrier(2)

            def cancel():
                barrier.wait()
                try:
                    self.store.cancel(UID, rid)
                    won.append("cancel")
                except ap.Refused:
                    pass

            def claim():
                barrier.wait()
                if self.store.claim(rid, shown):
                    won.append("claim")
                    self.store.finish(rid, "done")
            threads = [threading.Thread(target=f) for f in (cancel, claim)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(won), 1, won)


def plain(page):
    return html.unescape(re.sub(r"</?(pre|b)>", "", page))


class DisplayTest(unittest.TestCase):
    def test_visible(self):
        self.assertEqual(ap.visible("a\u202eb"), "a\u27e6U+202E\u27e7b")
        self.assertEqual(ap.visible("a" + "\u200b" * 500), "a\u27e6U+200B\u00d7500\u27e7")
        self.assertEqual(ap.visible("a\nb"), "a\u27e6LF\u27e7\nb")
        self.assertEqual(ap.visible("a\nb", "\n"), "a\nb")
        self.assertEqual(ap.visible("  a  "), "\u27e6U+0020\u00d72\u27e7a\u27e6U+0020\u00d72\u27e7")
        for char in "\t\r\x1b\x7f\u00a0\u2028\u3000\ufe0f\u3164\u2800\ue000\U000e0041\u034f":
            self.assertEqual(ap.visible("a%sb" % char), "a\u27e6U+%04X\u27e7b" % ord(char))

    def test_marks_cannot_be_faked(self):
        self.assertNotEqual(ap.visible("\u27e6U+202E\u27e7"), ap.visible("\u202e"))
        self.assertNotEqual(ap.visible("\u27e6LF\u27e7"), ap.visible("\n", " "))

    def check(self, pages, size):
        for page in pages:
            self.assertLessEqual(len(plain(page).encode("utf-16-le")) // 2, size)
            self.assertEqual(page.count("<pre>"), page.count("</pre>"))

    def test_pages_keep_everything(self):
        commands = ["<a&%d>" % n + "\U0001f600x" * 400 for n in range(10)]
        record = request(commands, project="</pre><b>", description="d" * 1000)
        pages = ap.pages(record)
        self.check(pages, 3500)
        boxed = "".join(html.unescape(body) for page in pages
                        for body in re.findall("<pre>(.*?)</pre>", page, re.S))
        self.assertEqual(boxed, "</pre><b>" + "d" * 1000 + "".join(commands))
        self.assertIn("&lt;/pre&gt;", pages[0])
        self.assertIn("Unverified", pages[0])
        self.assertIn("Command 10 of 10", "".join(pages))

    def test_pages_with_many_marks_and_notes(self):
        record = request(["a\u200b\u200c" * 600 + "z", " \n" * 900 + "x"], description=" \n" * 500)
        for size in (200, 3500):
            pages = ap.pages(record, size, header=["Sender: <x>"], notes=["", "needs confirmation"])
            self.check(pages, size)
            text = "".join(map(plain, pages))
            self.assertEqual(text.count("\u27e6U+200B\u27e7"), 600)
            self.assertIn("Sender: <x>", text)
            self.assertIn("needs confirmation", text)
            for body in re.findall("<pre>(.*?)</pre>", "".join(pages), re.S):
                self.assertEqual(body[0].strip(), body[0])


class ServerTest(Base):
    def setUp(self):
        super().setUp()
        self.address = os.path.join(self.tmp, "approval.sock")
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.address)
        self.listener.listen()
        self.allowed, self.on = {UID}, True
        thread = ap.serve(self.listener, self.store, lambda: self.allowed, lambda: self.on)

        def stop():
            self.listener.shutdown(socket.SHUT_RDWR)
            thread.join(5)
            self.listener.close()
            self.assertFalse(thread.is_alive())
        self.addCleanup(stop)

    def send(self, data):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(self.address)
            sock.sendall(data)
            return json.loads(sock.makefile("rb").readline())

    def error(self, code, data):
        self.assertEqual(self.send(data), {"ok": False, "error": code})

    def test_protocol(self):
        self.assertEqual(self.send(line("hello")), {"ok": True, "v": 1, "enabled": True})
        rid = self.send(line(commands=["ls"]))["id"]
        self.assertEqual(self.send(line("status", id=rid)), {"ok": True, "state": "pending", "exit_codes": []})
        self.assertEqual(self.send(line("cancel", id=rid)), {"ok": True})
        self.error("not_found", line("status", id=rid))
        self.error("bad_request", b"x" * (ap.LINE_LIMIT + 1))

    def test_forged_approval(self):
        rid = self.send(line(commands=["ls"]))["id"]
        for op in ("approve", "run", "claim"):
            self.error("bad_request", line(op, id=rid))
        self.error("bad_request", line(commands=["ls"], approved=True))
        self.assertEqual([(r, record["state"]) for r, record in self.store.waiting()], [(rid, "pending")])

    def test_foreign_uid(self):
        rid = self.send(line(commands=["ls"]))["id"]
        self.allowed = {UID + 1}
        for data in (line("hello"), line(commands=["ls"]), line("status", id=rid), line("cancel", id=rid)):
            self.error("unavailable", data)
        self.assertEqual(len(self.store.waiting()), 1)

    def test_turned_off(self):
        rid = self.send(line(commands=["ls"]))["id"]
        self.on = False
        self.assertFalse(self.send(line("hello"))["enabled"])
        self.error("disabled", line(commands=["ls"]))
        self.assertEqual(self.send(line("cancel", id=rid)), {"ok": True})

    def test_survives_errors(self):
        with mock.patch.object(self.store, "submit", side_effect=RuntimeError):
            self.error("unavailable", line(commands=["ls"]))
        socket_ = socket.socket(socket.AF_UNIX)
        socket_.connect(self.address)
        socket_.close()
        self.assertTrue(self.send(line("hello"))["ok"])

    def test_slow_client(self):
        with mock.patch.object(ap, "DEADLINE", 0.5), socket.socket(socket.AF_UNIX) as slow:
            slow.connect(self.address)
            start = time.monotonic()
            try:
                for _ in range(40):         # each byte arrives well within the deadline
                    slow.sendall(b" ")
                    time.sleep(0.1)
                self.fail("the connection stayed open")
            except OSError:
                pass
            self.assertLess(time.monotonic() - start, 2)
        self.assertTrue(self.send(line("hello"))["ok"])


TAKE = """
import json, os, socket, sys
sys.path.insert(0, sys.argv[1])
import approvals
kind, pid, name = sys.argv[2:]
sock = socket.socket(socket.AF_INET if kind == "inet" else socket.AF_UNIX)
if kind != "idle":
    sock.bind(("127.0.0.1", 0) if kind == "inet" else "")
    sock.listen()
os.dup2(sock.fileno(), 3)
sock.detach()
os.environ.update(LISTEN_PID=str(os.getpid() + int(pid)), LISTEN_FDS="1", LISTEN_FDNAMES=name)
got = approvals.take_socket()
left = [k for k in os.environ if k.startswith("LISTEN_")]
print(json.dumps([got and got.fileno(), got and os.get_inheritable(3), left]))
"""


class SocketTest(unittest.TestCase):
    def take(self, kind="unix", pid=0, name="approval"):
        done = subprocess.run([sys.executable, "-B", "-c", TAKE, os.path.join(ROOT, "bot"), kind, str(pid), name],
                              capture_output=True, text=True, check=True, timeout=30)
        return json.loads(done.stdout)

    def test_take_socket(self):
        self.assertEqual(self.take(), [3, False, []])
        for options in ({"pid": 1}, {"name": "other"}, {"kind": "inet"}, {"kind": "idle"}):
            self.assertEqual(self.take(**options), [None, None, []], options)

    def test_user_ids(self):
        name = pwd.getpwuid(UID).pw_name
        self.assertEqual(ap.user_ids(name + " no-such-user-here"), {UID})
        self.assertEqual(ap.user_ids([]), set())


if __name__ == "__main__":
    unittest.main()
