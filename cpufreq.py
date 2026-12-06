#!/usr/bin/env python3
"""Live per-core CPU frequency monitor with an ASCII chart.

Data source: /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq.
If cpufreq is not available, the script reads "cpu MHz" from /proc/cpuinfo.

Usage:
    cpufreq.py                 update every 1 second
    cpufreq.py -i 0.5          update every 0.5 seconds
    cpufreq.py --ascii         use only ASCII characters
    cpufreq.py --once          print one snapshot and exit

Keys:
    q          quit (Ctrl+C also works)
    + / -      longer / shorter update interval
"""

import argparse
import glob
import os
import re
import select
import shutil
import signal
import sys
import time
from collections import deque
from datetime import datetime

try:
    import termios
    import tty
except ImportError:  # Not a POSIX system.
    termios = tty = None

SYS_CPU = "/sys/devices/system/cpu"
INTERVALS = [0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0]
TICK_STEPS = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]

# 256-color palette from green (low frequency) to red (high frequency).
GRADIENT = [46, 82, 118, 154, 190, 226, 220, 214, 208, 202, 196]
DIM = "38;5;240"
EMPTY = "38;5;236"
LABEL = "38;5;245"
ACCENT = "1;38;5;81"
MARK = "1;38;5;213"

SYMBOLS = {
    "unicode": dict(v=" ▁▂▃▄▅▆▇█", h=" ▏▎▍▌▋▊▉█", empty="░", corner="└",
                    hline="─", tick="┤", vline="│", dot="•"),
    "ascii": dict(v=" .,-~=+*#", h=" ..::++##", empty=".", corner="+",
                  hline="-", tick="+", vline="|", dot="o"),
}


# ---------------------------------------------------------------- helpers

def clamp(x, lo=0.0, hi=1.0):
    return lo if x < lo else hi if x > hi else x


def grad(frac):
    """Return the SGR color for a fraction in [0, 1]."""
    idx = min(len(GRADIENT) - 1, int(clamp(frac) * len(GRADIENT)))
    return f"38;5;{GRADIENT[idx]}"


def read_text(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def fmt_age(seconds):
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"-{seconds // 3600}h"
    if seconds < 60:
        return f"-{seconds}s"
    if seconds % 60 == 0:
        return f"-{seconds // 60}m"
    return f"-{seconds // 60}m{seconds % 60}s"


class Line:
    """One screen line with colors and a hard width limit."""

    def __init__(self, width, use_color):
        self.width = max(0, width)
        self.used = 0
        self.parts = []
        self.style = None
        self.use_color = use_color

    def add(self, text, style=None):
        room = self.width - self.used
        if room <= 0 or not text:
            return self
        text = text[:room]
        if self.use_color and style != self.style:
            self.parts.append(f"\x1b[0;{style}m" if style else "\x1b[0m")
            self.style = style
        self.parts.append(text)
        self.used += len(text)
        return self

    def __str__(self):
        text = "".join(self.parts)
        return text + "\x1b[0m" if self.use_color and self.style else text


# ------------------------------------------------------------ system data

def online_cpus():
    cpus = []
    for path in glob.glob(f"{SYS_CPU}/cpu[0-9]*"):
        match = re.search(r"cpu(\d+)$", path)
        if match and read_text(f"{path}/online", "1") == "1":
            cpus.append(int(match.group(1)))
    return sorted(cpus)


def cpuinfo_mhz():
    """Return {cpu: GHz} from /proc/cpuinfo."""
    result, cpu = {}, None
    for line in (read_text("/proc/cpuinfo", "") or "").splitlines():
        key, _, val = line.partition(":")
        key = key.strip()
        if key == "processor":
            cpu = int(val)
        elif key == "cpu MHz" and cpu is not None:
            result[cpu] = float(val) / 1000
    return result


def cpu_model():
    for line in (read_text("/proc/cpuinfo", "") or "").splitlines():
        key, _, val = line.partition(":")
        if key.strip() in ("model name", "Model", "Hardware"):
            return " ".join(val.split())
    return os.uname().machine


def read_stat():
    """Return {cpu: (idle_ticks, total_ticks)} from /proc/stat."""
    stats = {}
    for line in (read_text("/proc/stat", "") or "").splitlines():
        if line.startswith("cpu") and line[3:4].isdigit():
            fields = line.split()
            vals = [int(v) for v in fields[1:9]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            stats[int(fields[0][3:])] = (idle, sum(vals))
    return stats


def turbo_state():
    val = read_text(f"{SYS_CPU}/intel_pstate/no_turbo")
    if val in ("0", "1"):
        return "off" if val == "1" else "on"
    val = read_text(f"{SYS_CPU}/cpufreq/boost")
    if val in ("0", "1"):
        return "on" if val == "1" else "off"
    return None


# ---------------------------------------------------------------- monitor

class Monitor:
    def __init__(self, history):
        self.cpus = online_cpus() or sorted(cpuinfo_mhz())
        if not self.cpus:
            sys.exit("cpufreq: no CPU frequency data found")
        self.model = cpu_model()
        lows, highs = [], []
        for cpu in self.cpus:
            base = f"{SYS_CPU}/cpu{cpu}/cpufreq"
            lo = read_text(f"{base}/cpuinfo_min_freq")
            hi = read_text(f"{base}/cpuinfo_max_freq")
            if lo and lo.isdigit():
                lows.append(int(lo) / 1e6)
            if hi and hi.isdigit():
                highs.append(int(hi) / 1e6)
        self.fmin = min(lows) if lows else 0.0
        self.fmax = max(highs) if highs else None
        self.hist = {cpu: deque(maxlen=history) for cpu in self.cpus}
        self.avg_hist = deque(maxlen=history)
        self.max_hist = deque(maxlen=history)
        self.times = deque(maxlen=history)
        self.freqs, self.loads = {}, {}
        self.peak = 0.0
        self.prev_stat = read_stat()
        self.refresh_info()

    def refresh_info(self):
        base = f"{SYS_CPU}/cpu{self.cpus[0]}/cpufreq"
        self.driver = read_text(f"{base}/scaling_driver")
        self.governor = read_text(f"{base}/scaling_governor")
        self.epp = read_text(f"{base}/energy_performance_preference")
        self.turbo = turbo_state()

    def sample(self):
        freqs = {}
        for cpu in self.cpus:
            val = read_text(f"{SYS_CPU}/cpu{cpu}/cpufreq/scaling_cur_freq")
            if val and val.isdigit():
                freqs[cpu] = int(val) / 1e6  # kHz -> GHz
        if len(freqs) < len(self.cpus):
            fallback = cpuinfo_mhz()
            for cpu in self.cpus:
                freqs.setdefault(cpu, fallback.get(cpu, 0.0))

        stat = read_stat()
        loads = {}
        for cpu in self.cpus:
            if cpu in stat and cpu in self.prev_stat:
                d_idle = stat[cpu][0] - self.prev_stat[cpu][0]
                d_total = stat[cpu][1] - self.prev_stat[cpu][1]
                loads[cpu] = 100 * (1 - d_idle / d_total) if d_total > 0 else 0.0
        self.prev_stat = stat

        self.freqs, self.loads = freqs, loads
        for cpu, freq in freqs.items():
            self.hist[cpu].append(freq)
        values = list(freqs.values())
        self.avg_hist.append(sum(values) / len(values))
        self.max_hist.append(max(values))
        self.times.append(time.monotonic())
        self.peak = max(self.peak, max(values))
        self.refresh_info()

    def scale(self):
        if self.fmax:
            return self.fmin, self.fmax
        return 0.0, max(self.peak * 1.05, 0.1)

    # ------------------------------------------------------------ drawing

    def render(self, cols, rows, interval, sym, use_color, graph_height):
        width = cols - 1
        lo, hi = self.scale()
        span = (hi - lo) or 1.0

        def frac(freq):
            return clamp((freq - lo) / span)

        def new_line():
            return Line(width, use_color)

        lines = [new_line().add(" " + self.model, ACCENT)]

        info = new_line().add(" ")
        for key, val in (("driver", self.driver), ("governor", self.governor),
                         ("epp", self.epp), ("turbo", self.turbo)):
            if val:
                info.add(key + " ", LABEL).add(val + "  ", "1")
        info.add("range ", LABEL).add(f"{lo:.2f}-{hi:.2f} GHz", "1")
        lines.append(info)

        summary = new_line().add(" ")
        values = [self.freqs[c] for c in self.cpus if c in self.freqs]
        if values:
            avg, low, high = sum(values) / len(values), min(values), max(values)
            for key, val, unit in (("avg", avg, " GHz"), ("min", low, ""),
                                   ("max", high, ""), ("peak", self.peak, "")):
                summary.add(key + " ", LABEL).add(f"{val:.2f}{unit}  ", "1;" + grad(frac(val)))
        if self.loads:
            load = sum(self.loads.values()) / len(self.loads)
            summary.add("load ", LABEL).add(f"{load:.0f}%  ", "1")
        summary.add("every ", LABEL).add(f"{interval:g}s  ", "1")
        summary.add(datetime.now().strftime("%H:%M:%S"), "1")
        summary.add("   q quit  +/- interval", DIM)
        lines.append(summary)
        lines.append(new_line())

        # Per-core rows: " cpuN  x.xx GHz <bar>  NN%  <sparkline>"
        name_w = max(len(f"cpu{c}") for c in self.cpus)
        rest = width - (name_w + 18)
        bar_w = max(5, min(40, rest * 2 // 5))
        spark_w = rest - bar_w
        if spark_w < 4:
            bar_w, spark_w = max(3, rest), 0
        for cpu in self.cpus:
            freq = self.freqs.get(cpu, 0.0)
            line = new_line().add(" " + f"cpu{cpu}".ljust(name_w) + " ", LABEL)
            line.add(f"{freq:4.2f} GHz", "1;" + grad(frac(freq))).add(" ")
            self._bar(line, frac(freq), bar_w, sym)
            load = self.loads.get(cpu)
            line.add(f" {load:3.0f}%" if load is not None else "    -", LABEL)
            if spark_w:
                line.add("  ")
                self._spark(line, self.hist[cpu], spark_w, frac, sym)
            lines.append(line)

        if graph_height > 0:
            height = min(graph_height, rows - len(lines) - 3)
            if height >= 3:
                lines.append(new_line())
                lines.extend(self._chart(new_line, width, height, lo, hi, frac,
                                         interval, sym))
        return [str(line) for line in lines[:rows]]

    @staticmethod
    def _bar(line, fr, width, sym):
        cells = fr * width
        full = int(cells)
        part = int((cells - full) * 8)
        for i in range(width):
            style = grad(i / max(1, width - 1))
            if i < full:
                line.add(sym["h"][8], style)
            elif i == full and part:
                line.add(sym["h"][part], style)
            else:
                line.add(sym["empty"], EMPTY)

    @staticmethod
    def _spark(line, hist, width, frac, sym):
        values = list(hist)[-width:]
        line.add(" " * (width - len(values)))
        for val in values:
            fr = frac(val)
            line.add(sym["v"][max(1, round(fr * 8))], grad(fr))

    def _chart(self, new_line, width, height, lo, hi, frac, interval, sym):
        plot_w = width - 7
        n = min(plot_w, len(self.avg_hist))
        avgs = list(self.avg_hist)[-n:] if n else []
        maxs = list(self.max_hist)[-n:] if n else []
        times = list(self.times)[-n:] if n else []
        out = []

        title = new_line().add(" avg ", "1").add(sym["v"][8] * 2, grad(0.5))
        title.add("   max core ", "1").add(sym["dot"], MARK)
        if len(times) > 1:
            title.add(f"   last {times[-1] - times[0]:.0f}s, GHz", DIM)
        out.append(title)

        row_h = (hi - lo) / height
        step = max(1, height // 4)
        for r in range(height):
            upper = hi - r * row_h
            lower = upper - row_h
            line = new_line()
            if r % step == 0:
                line.add(f" {upper:4.1f} ", LABEL).add(sym["tick"], DIM)
            else:
                line.add(" " * 6).add(sym["vline"], DIM)
            line.add(" " * (plot_w - n))
            style = grad(frac((lower + upper) / 2))
            bottom = r == height - 1
            for avg, top in zip(avgs, maxs):
                if avg >= upper:
                    line.add(sym["v"][8], style)
                    continue
                level = int((avg - lower) / row_h * 8) if avg > lower else 0
                if bottom:
                    level = max(1, level)  # Keep a visible baseline.
                if level > 0:
                    line.add(sym["v"][level], style)
                elif lower < top <= upper or (r == 0 and top > upper):
                    line.add(sym["dot"], MARK)
                else:
                    line.add(" ")
            out.append(line)

        # X axis with time labels that end at their column.
        axis = [(sym["hline"], DIM)] * plot_w
        labels = [(plot_w - 1, "now")]
        if len(times) > 1:
            tick = next((s for s in TICK_STEPS if s / interval >= 12), TICK_STEPS[-1])
            half = interval / 2
            mark = tick
            for i in range(n - 2, -1, -1):
                age = times[-1] - times[i]
                if age >= mark - half:
                    k = int((age + half) // tick)
                    labels.append((plot_w - n + i, fmt_age(k * tick)))
                    mark = (k + 1) * tick
        free_until = plot_w
        for x, text in labels:
            text = f" {text}"
            start = x - len(text) + 1
            if start < 0 or x >= free_until - 1 and x != plot_w - 1:
                continue
            for j, ch in enumerate(text):
                axis[start + j] = (ch, LABEL)
            free_until = start
        line = new_line().add(" " * 6 + sym["corner"], DIM)
        for ch, style in axis:
            line.add(ch, style)
        out.append(line)
        return out


# ------------------------------------------------------------------- main

def step_interval(current, direction):
    idx = min(range(len(INTERVALS)), key=lambda i: abs(INTERVALS[i] - current))
    return INTERVALS[clamp(idx + direction, 0, len(INTERVALS) - 1)]


def run(mon, args, sym, use_color):
    out = sys.stdout
    interval = args.interval
    fd = sys.stdin.fileno() if termios and sys.stdin.isatty() else None
    saved = termios.tcgetattr(fd) if fd is not None else None

    # A self-pipe wakes select() on SIGWINCH, so a resize redraws at once.
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    signal.signal(signal.SIGWINCH, lambda *_: None)

    out.write("\x1b[?1049h\x1b[?25l")
    out.flush()
    try:
        if fd is not None:
            tty.setcbreak(fd)
        next_t = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= next_t:
                mon.sample()
                next_t += interval
                if next_t < now:  # Resync after a suspend or a long stall.
                    next_t = now + interval
            cols, rows = shutil.get_terminal_size()
            frame = mon.render(cols, rows, interval, sym, use_color, args.graph_height)
            out.write("\x1b[H" + "\x1b[K\n".join(frame) + "\x1b[K\x1b[J")
            out.flush()

            watch = [wake_r] + ([fd] if fd is not None else [])
            timeout = max(0.0, next_t - time.monotonic())
            ready, _, _ = select.select(watch, [], [], timeout)
            if wake_r in ready:
                try:
                    os.read(wake_r, 512)
                except BlockingIOError:
                    pass
            if fd is not None and fd in ready:
                keys = os.read(fd, 64).decode(errors="ignore")
                if "q" in keys.lower() or keys == "\x1b":
                    return
                if "+" in keys or "=" in keys:
                    interval = step_interval(interval, +1)
                    next_t = time.monotonic() + interval
                elif "-" in keys or "_" in keys:
                    interval = step_interval(interval, -1)
                    next_t = time.monotonic() + interval
    finally:
        if fd is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        signal.set_wakeup_fd(-1)
        out.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        out.flush()


def main():
    parser = argparse.ArgumentParser(
        description="Live per-core CPU frequency monitor with an ASCII chart.")
    parser.add_argument("-i", "--interval", type=float, default=1.0,
                        help="update interval in seconds (default: 1)")
    parser.add_argument("-g", "--graph-height", type=int, default=20,
                        help="maximum chart height in rows, 0 hides it (default: 20)")
    parser.add_argument("-n", "--history", type=int, default=2000,
                        help="number of samples to keep (default: 2000)")
    parser.add_argument("--ascii", action="store_true",
                        help="use only ASCII characters")
    parser.add_argument("--no-color", action="store_true", help="disable colors")
    parser.add_argument("--once", action="store_true",
                        help="print one snapshot and exit")
    args = parser.parse_args()
    args.interval = max(0.05, args.interval)

    use_color = (not args.no_color and "NO_COLOR" not in os.environ
                 and sys.stdout.isatty())
    sym = SYMBOLS["ascii" if args.ascii else "unicode"]
    mon = Monitor(max(10, args.history))
    time.sleep(0.2)  # Give /proc/stat time to accumulate a load delta.

    if args.once:
        mon.sample()
        cols, rows = shutil.get_terminal_size()
        print("\n".join(mon.render(cols, 10_000, args.interval, sym, use_color, 0)))
        return
    try:
        run(mon, args, sym, use_color)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
