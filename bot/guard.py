#!/usr/bin/env python3
# LANGUAGE RULE: this bot is ALWAYS in English. Every message, button, command
# description, log line and comment must be written in English, whatever language
# the user or developer writes in.
"""Risk rules for shell commands: pure functions, standard library only.

This protects against mistakes, not against intent: a shell offers endless ways around it.
"""
import os
import re

OK, CONFIRM, CRITICAL = "ok", "confirm", "critical"
_RANK = {OK: 0, CONFIRM: 1, CRITICAL: 2}

SYSTEM_DIRS = ("/etc", "/boot", "/usr")
OWNED_DIRS = SYSTEM_DIRS + ("/var", "/opt", "/root", "/bin", "/sbin", "/lib")
WIPE_TARGETS = ("/", "/etc", "/boot", "/usr", "/var", "/home", "/opt")
READERS = {"cat", "less", "more", "head", "tail", "grep", "egrep", "zgrep", "ls", "stat", "wc", "file",
           "diff", "md5sum", "sha256sum", "echo", "printf", "man", "find", "test", "[", "cd", "du", "realpath"}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "}"}
# Programs that run another program; the value lists their options that take an argument.
WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "--user", "--group"},
    "doas": {"-u", "-C"}, "env": {"-u", "-C", "--unset", "--chdir"}, "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "xargs": {"-I", "-n", "-P", "-d", "-a", "-E", "-L", "-s"}, "stdbuf": {"-i", "-o", "-e"},
    "watch": {"-n", "--interval"}, "systemd-run": {"-u", "-p", "--unit", "--property"},
    "nohup": set(), "setsid": set(), "time": set(), "command": set(), "exec": set(),
    "builtin": set(), "eval": set(), "busybox": set(),
}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
SIMPLE = {
    "fdisk": "Changes disk partitions", "sfdisk": "Changes disk partitions",
    "parted": "Changes disk partitions", "dd": "Writes raw data", "shred": "Destroys file contents",
    "truncate": "Cuts off file contents",
    "reboot": "Restarts the Pi", "shutdown": "Shuts down or restarts the Pi",
    "poweroff": "Shuts down the Pi", "halt": "Stops the Pi",
    "passwd": "Changes a password", "chpasswd": "Changes passwords", "userdel": "Deletes a user",
    "deluser": "Deletes a user", "usermod": "Changes a user", "visudo": "Changes sudo rules",
    "iptables": "Changes the firewall", "ip6tables": "Changes the firewall",
    "nft": "Changes the firewall", "ufw": "Changes the firewall", "nmcli": "Changes the network",
    "kill": "Ends processes", "pkill": "Ends processes", "killall": "Ends processes",
    "swapoff": "Turns off swap", "umount": "Unmounts a file system",
}


def normalise(command):
    """One line: no backslashes or quotes, line breaks become `;`, single spaces."""
    text = command.replace("\\\n", " ")
    text = re.sub(r"[\\'\"]", "", text).replace("\n", " ; ").replace("\r", " ")
    return " ".join(text.split())


def _path(word):
    if not word.startswith("/"):
        return word
    return "/" + os.path.normpath(word).lstrip("/")


def _under(word, roots):
    path = _path(word)
    return any(path == root or path.startswith(root + "/") for root in roots)


def _options(args, short, *long):
    """True if one of the short option letters or long options is present."""
    return any(a in long or (re.fullmatch(r"-[A-Za-z0-9]+", a) and set(a[1:]) & set(short)) for a in args)


def _unwrap(words, found):
    """Strip keywords, assignments and wrappers; return the words of the real command."""
    words = list(words)
    while words:
        first = words[0]
        name = os.path.basename(first) or first
        if first in KEYWORDS or re.match(r"[A-Za-z_]\w*\+?=", first):
            words.pop(0)
        elif name in WRAPPERS:
            words.pop(0)
            root_shell = False
            while words and (words[0].startswith("-") or re.match(r"[A-Za-z_]\w*=", words[0])):
                option = words.pop(0)
                if name == "sudo" and (option in ("--login", "--shell") or re.fullmatch(r"-[A-Za-z]*[is]", option)):
                    root_shell = True
                if option in WRAPPERS[name] and words:
                    words.pop(0)
            if root_shell:
                found(CONFIRM, "Opens a root shell")
            if name == "timeout" and words:
                words.pop(0)        # the duration
        elif name in SHELLS and any(re.fullmatch(r"-[a-z]*c[a-z]*", w) for w in words[1:]):
            index = next(i for i, w in enumerate(words) if i and re.fullmatch(r"-[a-z]*c[a-z]*", w))
            words = words[index + 1:]
        else:
            break
    return words


def _sensitive(name, args, targets, found):
    """Files that control who may do what on this machine."""
    text = " ".join(args + targets)
    if re.search(r"sudoers|authorized_keys|/etc/termbot\b", " ".join(targets)):
        found(CRITICAL, "Changes login or sudo rights, or the bot's secrets")
    reads = name in READERS and not (name == "find" and re.search(r"(^| )-(delete|exec)", text))
    if not reads and re.search(r"sudoers|authorized_keys|/etc/termbot\b", text):
        found(CRITICAL, "Changes login or sudo rights, or the bot's secrets")
    if re.search(r"/etc/termbot/(token|totp)|/etc/termbot/?\*", text) and name != "ls":
        found(CONFIRM, "Shows the bot's secrets in this chat")
    if "/etc/shadow" in text and name != "ls":
        found(CONFIRM, "Touches password hashes")
    if not reads and re.search(r"/etc/(ssh|passwd|fstab)", text):
        found(CONFIRM, "Touches login or mount settings")


def _segment(words, found):
    targets, rest = [], []
    iterator = iter(words)
    for word in iterator:
        if word in (">", ">>"):
            targets.append(_path(next(iterator, "")))
        else:
            rest.append(word)
    for target in targets:
        if _under(target, SYSTEM_DIRS) or re.match(r"/dev/(sd|mmcblk|nvme)", target):
            found(CONFIRM, "Overwrites a system file or disk")
    words = _unwrap(rest, found)
    if not words:
        _sensitive("", [], targets, found)
        return
    name, args = os.path.basename(words[0]) or words[0], words[1:]
    paths = [a for a in args if not a.startswith("-")]
    _sensitive(name, args, targets, found)

    if name.startswith("mkfs") or name in ("wipefs", "blkdiscard"):
        found(CRITICAL, "Erases a file system or disk")
    if name == "dd" and any(a.startswith("of=") and _under(a[3:], ("/dev",))
                            and _path(a[3:]) not in ("/dev/null", "/dev/zero") for a in args):
        found(CRITICAL, "Writes directly to a device")
    if name in SIMPLE:
        found(CONFIRM, SIMPLE[name])
    if name in ("init", "telinit") and set(args) & {"0", "6"}:
        found(CONFIRM, "Shuts down or restarts the Pi")
    if name == "rm":
        recursive = _options(args, "rR", "--recursive")
        if recursive or _options(args, "f", "--force"):
            found(CONFIRM, "Deletes files without asking")
        if recursive and any((_path(re.sub(r"/\*$", "", p) or "/")) in WIPE_TARGETS for p in paths):
            found(CRITICAL, "Deletes a whole system directory")
    if name in ("chmod", "chown", "chgrp"):
        if _options(args, "R", "--recursive"):
            found(CONFIRM, "Changes permissions recursively")
        if any(_under(p, OWNED_DIRS) or _path(p) in ("/", "/*", "/home") for p in paths[1:]):
            found(CONFIRM, "Changes permissions of system files")
    if name in ("cp", "ln", "install", "rsync", "mv", "tee") or (
            name == "sed" and any(a.startswith(("-i", "--in-place")) or re.match(r"-[nEr]+i", a) for a in args)):
        if name in ("cp", "ln", "install", "rsync"):
            written = paths[-1:]
            for i, a in enumerate(args):
                if a in ("-t", "--target-directory"):
                    written += args[i + 1:i + 2]
                elif a.startswith("--target-directory="):
                    written.append(a.split("=", 1)[1])
        else:
            written = paths
        if any(_under(p, SYSTEM_DIRS) for p in written):
            found(CONFIRM, "Changes system files")
    if name == "rsync" and any(a.startswith("--delete") for a in args):
        found(CONFIRM, "Deletes files at the destination")
    if name == "find":
        if "-delete" in args or any(a in ("-exec", "-execdir", "-ok") and
                                    os.path.basename(args[i + 1]) in ("rm", "shred")
                                    for i, a in enumerate(args[:-1])):
            found(CONFIRM, "Deletes the files it finds")
    if name in ("apt", "apt-get", "aptitude", "dpkg", "snap"):
        if set(args) & {"remove", "purge", "autoremove", "autopurge"} or (
                name == "dpkg" and _options(args, "rP", "--remove", "--purge")):
            found(CONFIRM, "Removes packages")
        if set(args) & {"upgrade", "full-upgrade", "dist-upgrade"}:
            found(CONFIRM, "Upgrades packages")
    if name == "ip" and any(a in ("link", "l") for a in paths[:1]):
        found(CONFIRM, "Changes the network")
    if name in ("systemctl", "service"):
        stops = {"stop", "disable", "mask"}
        if set(args) & (stops | {"isolate", "restart", "try-restart", "reload-or-restart",
                                 "try-reload-or-restart", "kill"}):
            found(CONFIRM, "Stops or restarts a service")
        if set(args) & {"reboot", "poweroff", "halt", "kexec"}:
            found(CONFIRM, "Shuts down or restarts the Pi")
        if set(args) & stops and any(re.fullmatch(r"termbot(\.service)?", a) for a in args):
            found(CRITICAL, "Switches off this bot: no more access from Telegram")
    if name == "crontab" and _options(args, "r"):
        found(CONFIRM, "Deletes all cron jobs")
    if name == "git":
        rest = list(args)
        while rest and rest[0].startswith("-"):
            if rest.pop(0) in ("-C", "-c") and rest:
                rest.pop(0)
        sub, options = (rest[0], rest[1:]) if rest else ("", [])
        if sub == "reset" and "--hard" in options:
            found(CONFIRM, "Discards local changes")
        if sub == "clean" and _options(options, "f", "--force"):
            found(CONFIRM, "Deletes untracked files")
        if sub == "push" and (_options(options, "f", "--force", "--delete") or
                              any(o.startswith("--force") for o in options)):
            found(CONFIRM, "Rewrites or deletes remote history")
    if name in ("docker", "podman", "docker-compose") and set(args) & {"rm", "rmi", "prune", "down", "remove"}:
        found(CONFIRM, "Removes containers or data")
    if name == "su":
        if "-c" in args:
            _segment(args[args.index("-c") + 1:], found)
        else:
            found(CONFIRM, "Opens a shell as another user")


def check(command):
    """(level, reason) of a command; the reason is empty for "ok"."""
    result = [OK, ""]

    def found(level, reason):
        if _RANK[level] > _RANK[result[0]]:
            result[:] = level, reason

    text = normalise(command)
    if re.search(r":\s*\(\s*\)\s*\{", text):
        found(CONFIRM, "Looks like a fork bomb")
    program = r"(sudo\s+(-\S+\s+)*)?(\S*/)?(\w*sh|python[0-9.]*|perl|ruby|node)\b"
    if (re.search(r"\b(curl|wget)\b[^;&]*\|\s*" + program, text)
            or re.search(r"(\w*sh|source|python[0-9.]*|(^|[;&|] )\.)( -\S+)* <\s*\(\s*(curl|wget)\b", text)
            or re.search(r"(\w*sh -\w*c|eval) \$\(\s*(curl|wget)\b", text)):
        found(CONFIRM, "Runs a downloaded script")
    text = re.sub(r"\d*>&\d+-?", " ", text).replace("&>", ">").replace(">|", ">")
    text = re.sub(r"\d*(>>|>)&?", r" \1 ", text)
    for part in re.split(r"\$\(|<\(|[;&|()`]", text):
        _segment(part.split(), found)
    return tuple(result)
