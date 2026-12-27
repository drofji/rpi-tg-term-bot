"""Checks on the repository itself: syntax, units, and nothing private or non-English."""
import glob
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE_ID = "123456789"
# Keyboard labels of earlier versions that the bots must still recognise.
LEGACY_LABELS = ("\u2630 Men\u00fc",)
PATTERNS = {
    "Cyrillic": "[\u0400-\u04ff]",
    "umlaut": "[\u00c4\u00d6\u00dc\u00e4\u00f6\u00fc\u00df]",
    "private IP": r"\b(10|192\.168|172\.(1[6-9]|2\d|3[01]))(\.\d{1,3}){2,3}\b",
    "local host name": r"\b[\w-]+\.local\b(?![/\w(])",
    "bot token": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "Telegram ID": r"(?<![\w.])\d{9,10}(?![\w.])",
}


def tracked_files():
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for name in files:
            if name == ".gitignore" or not name.startswith("."):
                yield os.path.join(folder, name)


class RepoTest(unittest.TestCase):
    def test_install_script_syntax(self):
        subprocess.run(["sh", "-n", os.path.join(ROOT, "install.sh")], check=True)

    def test_python_syntax(self):
        scripts = glob.glob(os.path.join(ROOT, "system", "*-update"))
        for path in scripts + [p for p in tracked_files() if p.endswith(".py")]:
            with open(path, "rb") as f:
                compile(f.read(), path, "exec")

    def test_approval_socket(self):
        def read(*path):
            with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
                return f.read()
        unit = read("system", "termbot-approval.socket")
        lines = unit.splitlines()
        self.assertIn("SocketMode=0660", lines)
        listen = [line for line in lines if line.startswith("Listen")]
        self.assertEqual(listen, ["ListenStream=/run/termbot-approval.sock"])     # no network port
        self.assertNotIn("[Install]", unit)
        self.assertIn("Sockets=termbot-approval.socket", read("system", "termbot.service").splitlines())
        install = read("install.sh")
        self.assertIn('"$name-approval.socket"', install)
        self.assertIn('socket_access "$name-approval"', install)
        self.assertNotRegex(install, r"systemctl (start|restart|enable)[^\n]*approval")

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is missing")
    def test_units(self):
        units = [p for pattern in ("*.service", "*.socket", "*.timer")
                 for p in glob.glob(os.path.join(ROOT, "system", pattern))]
        done = subprocess.run(["systemd-analyze", "verify", "--man=no", *units],
                              capture_output=True, text=True, timeout=60)
        # Programs and files that exist only after installation are expected to be missing.
        problems = [line for line in done.stderr.splitlines()
                    if any(os.path.basename(u).split("@")[0] in line for u in units)
                    and not re.search(r"is not executable|No such file", line)]
        self.assertEqual(problems, [])

    def test_nothing_private_and_english_only(self):
        found = []
        for path in tracked_files():
            with open(path, encoding="utf-8") as f:
                for number, line in enumerate(f, 1):
                    for allowed in (EXAMPLE_ID, *LEGACY_LABELS):
                        line = line.replace(allowed, "")
                    found += ["%s:%d: %s" % (os.path.relpath(path, ROOT), number, label)
                              for label, pattern in PATTERNS.items() if re.search(pattern, line)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
