# LANGUAGE RULE: this bot is ALWAYS in English. Every message, button, command
# description, log line and comment must be written in English, whatever language
# the user or developer writes in.
"""Raspberry Pi 5 state and history for the terminal bot. Read-only, no sudo needed."""
import glob
import os
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

FLAGS = {0: "Undervoltage", 1: "Freq capped", 2: "Throttled", 3: "Temp limit"}
SERVICES = ("claudebot", "termbot", "ssh")
# The bot's own settings, not passed on to other programs.
PRIVATE_ENV = ("CREDENTIALS_DIRECTORY", "STATE_DIRECTORY", "ALLOWED_USER", "TELEGRAM_API", "NOTIFY_SOCKET",
               "REQUEST_USERS")
INTERVAL = 60
history = deque(maxlen=7 * 24 * 60)    # (time, temp, cpu %, memory %, throttle flags)


def child_env():
    return {k: v for k, v in os.environ.items() if k not in PRIVATE_ENV and not k.startswith("UPDATE_")}


def has_unit(name):
    return sh("systemctl", "show", name, "-p", "LoadState", "--value") == "loaded"


def busy(name):
    """Number of running tasks a bot reports to systemd."""
    m = re.search(r"\bbusy=(\d+)", sh("systemctl", "show", name, "-p", "StatusText", "--value"))
    return int(m[1]) if m else 0


def services():
    return [s for s in SERVICES if s != "claudebot" or has_unit(s)]


def sh(*cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, env=child_env()).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def read(path, default=""):
    try:
        return Path(path).read_text(errors="replace").replace("\0", "").strip()
    except OSError:
        return default


def size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def bar(percent, width=10):
    full = max(0, min(width, round(percent / 100 * width)))
    return "█" * full + "░" * (width - full)


def temp():
    return int(read("/sys/class/thermal/thermal_zone0/temp", "0")) / 1000


def throttled():
    """Raw flags, or None if the firmware cannot be asked."""
    m = re.search(r"0x([0-9a-fA-F]+)", sh("vcgencmd", "get_throttled"))
    return int(m[1], 16) if m else None


def flag_names(value, shift=0):
    return [name for bit, name in FLAGS.items() if value >> (bit + shift) & 1]


def cpu_times():
    v = [int(x) for x in read("/proc/stat").splitlines()[0].split()[1:9]]
    return sum(v), v[3] + v[4]


def cpu_percent(before, after):
    total = after[0] - before[0]
    return 100 * (1 - (after[1] - before[1]) / total) if total else 0.0


def cpu_now(delay=0.5):
    before = cpu_times()
    time.sleep(delay)
    return cpu_percent(before, cpu_times())


def memory():
    m = {k: int(v.split()[0]) * 1024 for k, v in
         (line.split(":", 1) for line in read("/proc/meminfo").splitlines())}
    return (m["MemTotal"] - m["MemAvailable"], m["MemTotal"],
            m["SwapTotal"] - m["SwapFree"], m["SwapTotal"])


def power():
    """Watts measured by the power chip (board only, without USB devices)."""
    amps, volts = {}, {}
    for name, kind, value in re.findall(r"(\w+)_([AV]) \w+\(\d+\)=([\d.]+)", sh("vcgencmd", "pmic_read_adc")):
        (amps if kind == "A" else volts)[name] = float(value)
    return sum(a * volts.get(n, 0) for n, a in amps.items()), volts.get("EXT5V", 0)


def uptime():
    s = int(float(read("/proc/uptime", "0").split()[0]))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return (f"{d} d " if d else "") + f"{h} h {m} min"


# ---------------------------------------------------------------- History

def load_history(path):
    cut = time.time() - 7 * 86400
    for line in read(path).splitlines():
        try:
            t, a, b, c, f = line.split(",")
            if float(t) > cut:
                history.append((float(t), float(a), float(b), float(c), int(f)))
        except ValueError:
            pass
    if history:
        Path(path).write_text("".join(map(row, history)))


def row(s):
    return f"{s[0]:.0f},{s[1]:.1f},{s[2]:.1f},{s[3]:.1f},{s[4]}\n"


def sampler(path):
    """One sample a minute, written every ten minutes to spare the SD card."""
    before, unsaved = cpu_times(), []
    while True:
        time.sleep(INTERVAL)
        try:
            after = cpu_times()
            used, total, _, _ = memory()
            s = (time.time(), temp(), cpu_percent(before, after), 100 * used / total, throttled() or 0)
            before = after
            history.append(s)
            unsaved.append(s)
            if len(unsaved) >= 10:
                with open(path, "a") as f:
                    f.write("".join(map(row, unsaved)))
                unsaved.clear()
        except Exception as e:
            print("sampler failed:", repr(e))


def start(path):
    load_history(path)
    threading.Thread(target=sampler, args=(path,), daemon=True).start()


def spark(column, low=None, high=None):
    """24 characters, one per hour, oldest on the left."""
    now, buckets = time.time(), [[] for _ in range(24)]
    for s in list(history):
        age = int((now - s[0]) // 3600)
        if 0 <= age < 24:
            buckets[23 - age].append(s[column])
    means = [sum(b) / len(b) if b else None for b in buckets]
    known = [m for m in means if m is not None]
    if not known:
        return "·" * 24
    low = min(known) if low is None else low
    span = max((max(known) if high is None else high) - low, 5)
    return "".join("·" if m is None else "▁▂▃▄▅▆▇█"[max(0, min(7, int((m - low) / span * 8)))] for m in means)


def summary(column, hours):
    v = [s[column] for s in list(history) if s[0] > time.time() - hours * 3600]
    return f"{min(v):.0f} / {sum(v) / len(v):.0f} / {max(v):.0f}" if v else "no data yet"


# ---------------------------------------------------------------- Views

def throttle_line():
    t = throttled()
    if t is None:
        return "❔ Throttling: unreadable"
    if flag_names(t):
        return "🔴 Now: " + ", ".join(flag_names(t))
    if flag_names(t, 16):
        return "🟡 Throttling: not now, but since boot: " + ", ".join(flag_names(t, 16))
    return "🟢 No throttling since boot"


def view_status():
    c, t = cpu_now(), temp()
    used, total, sused, stotal = memory()
    st = os.statvfs("/")
    dtotal, dfree = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    d = 100 * (1 - dfree / dtotal)
    freq = int(read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "0")) / 1e6
    watts, _ = power()
    icon = "🟢" if t < 65 else "🟡" if t < 80 else "🔴"
    down = [s for s in services() if sh("systemctl", "is-active", s) != "active"]
    return (f"📊 {read('/proc/device-tree/model')}\n\n"
            f"{icon} Temperature  {t:.1f} °C\n"
            f"CPU   {bar(c)} {c:3.0f} %  {freq:.1f} GHz\n"
            f"RAM   {bar(100 * used / total)} {100 * used / total:3.0f} %  {size(used)} / {size(total)}\n"
            f"Disk  {bar(d)} {d:3.0f} %  free {size(dfree)}\n"
            f"Swap  {size(sused)} / {size(stotal)}\n"
            f"Load  {' '.join(f'{x:.2f}' for x in os.getloadavg())} ({os.cpu_count()} cores)\n"
            f"Power {watts:.1f} W (board only)\n"
            f"Up    {uptime()}\n\n"
            f"{throttle_line()}\n"
            + (f"🔴 Service down: {', '.join(down)}" if down else "🟢 Bots and SSH are running"))


def view_temp():
    t, value = temp(), throttled()
    rp1 = next((read(f"{os.path.dirname(n)}/temp1_input") for n in glob.glob("/sys/class/hwmon/*/name")
                if read(n) == "rp1_adc"), "")
    fan = next(iter(glob.glob("/sys/devices/platform/cooling_fan/hwmon/*/fan1_input")), None)
    watts, volts = power()
    lines = [f"🌡 CPU: {t:.1f} °C (throttles at 80–85 °C)"]
    if rp1:
        lines.append(f"RP1 chip: {int(rp1) / 1000:.1f} °C")
    lines.append(f"Fan: {read(fan)} rpm" if fan else "Fan: none detected")
    lines.append(f"Power supply: {volts:.2f} V, board {watts:.1f} W\n")
    if value is None:
        lines.append("Throttling: unreadable")
    else:
        lines.append("Throttling          now    since boot")
        for bit, name in FLAGS.items():
            now, ever = value >> bit & 1, value >> (bit + 16) & 1
            lines.append(f"{name:<19} {'🔴' if now else '🟢'}     {'🟡' if ever else '🟢'}")
    return "\n".join(lines)


def view_stats():
    day = [s for s in list(history) if s[0] > time.time() - 86400]
    bad = sum(1 for s in day if s[4] & 15)
    out = ["📈 History (min / avg / max)\n"]
    for name, col, unit in (("Temperature", 1, "°C"), ("CPU", 2, "%"), ("RAM", 3, "%")):
        out.append(f"{name} in {unit}")
        out += [f"  {label:<8}{summary(col, h)}" for label, h in (("1 h", 1), ("24 h", 24), ("7 days", 168))]
        out.append(f"  {spark(col) if col == 1 else spark(col, 0, 100)}\n")
    out.append("Bars: last 24 hours, now is on the right")
    out.append(f"Minutes with throttling (24 h): {bad}")
    return "\n".join(out)


def view_procs():
    # Second round of top: real current load instead of the average since start.
    text = sh("top", "-b", "-n", "2", "-d", "0.7", "-w", "200").split("\ntop - ")[-1]
    rows = [l.split(None, 11) for l in text.splitlines() if re.match(r"\s*\d+ ", l)]
    rows = [r for r in rows if len(r) == 12 and r[11].split()[0] != "top"]

    def table(items):
        return "\n".join(f"{r[8]:>5} {r[9]:>5}  {r[0]:>6} {r[11][:18]}" for r in items)
    num = lambda x: float(x.replace(",", "."))
    head = " CPU%  RAM%     PID Name\n"
    return ("🧮 By CPU (100 % = 1 core)\n" + head + table(sorted(rows, key=lambda r: -num(r[8]))[:8])
            + "\n\nBy RAM\n" + head + table(sorted(rows, key=lambda r: -num(r[9]))[:8]))


def view_disk():
    df = sh("df", "-h", "--output=target,size,used,avail,pcent", "-x", "tmpfs", "-x", "devtmpfs", "-x", "efivarfs")
    io = read("/sys/block/mmcblk0/stat").split()
    text = f"💾 Storage\n\n{df}"
    if len(io) > 6:
        text += (f"\n\nSD card since boot\nread {size(int(io[2]) * 512)}, "
                 f"written {size(int(io[6]) * 512)}")
    return text


def view_net():
    out = ["🌐 Network\n"]
    for line in sh("ip", "-br", "-4", "addr").splitlines():
        name, state, *addr = line.split()
        if name == "lo":
            continue
        rx, tx = (int(read(f"/sys/class/net/{name}/statistics/{d}_bytes", "0")) for d in ("rx", "tx"))
        out.append(f"{name}: {addr[0].split('/')[0] if addr else state}\n  ↓ {size(rx)}  ↑ {size(tx)} since boot")
    for line in read("/proc/net/wireless").splitlines()[2:]:
        dbm = float(line.split()[3])
        out.append(f"Wi-Fi signal: {dbm:.0f} dBm ({'good' if dbm > -60 else 'fair' if dbm > -72 else 'weak'})")
    ping = re.search(r"= [\d.]+/([\d.]+)/", sh("ping", "-c", "3", "-i", "0.2", "-W", "2", "api.telegram.org"))
    out.append(f"Ping to Telegram: {ping[1]} ms" if ping else "Ping to Telegram: no reply")
    return "\n".join(out)


def view_services():
    out = ["🧩 Services\n"]
    for s in services():
        active = sh("systemctl", "is-active", s)
        since = sh("systemctl", "show", s, "-p", "ActiveEnterTimestamp", "--value")
        out.append(f"{'🟢' if active == 'active' else '🔴'} {s}: {active}\n   since {since or '-'}")
    failed = [l.split()[0] for l in sh("systemctl", "--failed", "--plain", "--no-legend").splitlines()]
    out.append("\nFailed:\n" + "\n".join("🔴 " + f for f in failed) if failed else "\n🟢 No failed services")
    return "\n".join(out)


VIEWS = {"status": view_status, "temp": view_temp, "stats": view_stats, "procs": view_procs,
         "disk": view_disk, "net": view_net, "services": view_services}
