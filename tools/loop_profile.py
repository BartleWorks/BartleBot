"""Measure what holds BartleBot's event loop: py-spy samples of the main thread, by group.

Every watcher, every node and all of the GUI share the one main thread (qasync runs asyncio
inside Qt's event loop), and their memory reads are synchronous ``ReadProcessMemory`` calls
on it. This samples that thread from outside the app with py-spy and says how much of the
loop's time each group took: the health monitor's five loops, the machine's three watchers,
the walks and ``MobWatch``, the client card refresh, fights, nodes, painting, and Qt's own
work. Measured for Stage 1 of epic #301 (#244).

    uv run python tools/loop_profile.py record --pid 1234 --seconds 600
    uv run python tools/loop_profile.py report logs/profile/loop_2026-12-02_11-00-00.txt
    uv run python tools/loop_profile.py report                # the newest recording

``--pid`` is the app's ``python.exe`` (the venv's launcher is fine: its child is followed).
Find it with ``Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object
CommandLine -like '*bartlebot.py*'``. Recording runs py-spy through ``uvx``, so it needs no
dependency of the app's.

It samples in py-spy's blocking mode, which pauses the app for each sample, at a modest 50 Hz.
``--nonblocking`` was tried first on the idle app with four clients hooked and undercounts:
it read the main thread 14% and 19% busy in two 10 s windows, where blocking read 26% both
times, and lost 4-5% of its samples to errors and more to torn stacks missing their outer
frames, which no rule can place. On a script busy half the time, blocking read 56%.

How a sample is counted:

- py-spy leaves out a thread's idle samples, the ones where it waits, so the main thread's
  samples are its busy time. Its whole time is the recording's length times the rate, which
  ``record`` writes beside the samples, in a ``.json`` of the same name.
- A busy sample goes to the first rule in ``RULES`` that any of its frames matches, so the
  order is the priority: a fight the ambient combat watcher started counts as combat, a
  walk inside a node as walking.
- A sample with no Python frame past the event loop's own is **Qt's own work**: painting,
  layout, input and window messages, all in C++.
- What no rule names is **other**, labeled by its outermost frame in BartleBot or core.
- *Reading memory* is the part of a group's samples that were inside pymem, which is where
  every ``ReadProcessMemory`` call is made.

The other threads' busy time is listed after, since a thread holding the GIL holds the loop
too; ``HeldKeyWatchdog`` runs on one of them.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from bartlebot.paths import project_root

PY_SPY = "py-spy@0.4.4"
DEFAULT_RATE = 50
MAIN_THREAD = "MainThread"

#: The event loop's own frames: a busy sample whose innermost frame is one of these was in Qt's C++.
LOOP_FRAMES = (("qasync/", "run_forever"), ("qasync/", "run_until_complete"), ("bartlebot.py", "main"))

QT_OWN = ("Qt's own work", "painting, layout, input and window messages")
OTHER = "other"


@dataclass(frozen=True)
class Rule:
    group: str
    label: str
    path: str  # a part of the frame's file path, with forward slashes
    function: str | None = None  # the function's name, a method's with or without its class

    def matches(self, frame: Frame) -> bool:
        return self.path in frame.path and (self.function is None or self.function in (frame.function, frame.name))


_MONITOR = "bartlebot/bot/client_health_monitor.py"
_MACHINE = "bartlebot/bot/machine.py"
_WALK = "bartleby/runtime/movement/walk.py"

RULES: tuple[Rule, ...] = (
    Rule("painting", "paintEvent", "", "paintEvent"),
    Rule("painting", "paint", "bartlebot/gui/", "paint"),
    Rule("dev tracers", "stall tracer", "bartlebot/gui/debug/stall_trace.py"),
    Rule("dev tracers", "game hang tracer", "bartlebot/gui/debug/game_hang_trace.py"),
    Rule("dev tracers", "repaint tracer", "bartlebot/gui/debug/repaint_trace.py"),
    Rule("dev tracers", "run trace heartbeat", "bartleby/runtime/run_trace.py", "run_heartbeat"),
    Rule("health monitor", "disconnect modal", _MONITOR, "_disconnect_dialog_watcher"),
    Rule("health monitor", "network link", _MONITOR, "_network_link_watcher"),
    Rule("health monitor", "client status", _MONITOR, "_client_status_watcher"),
    Rule("health monitor", "loading screen", _MONITOR, "_loading_screen_watcher"),
    Rule("health monitor", "restricted zone", _MONITOR, "_restricted_zone_watcher"),
    Rule("health monitor", "the rest", _MONITOR),
    Rule("combat", "node fights", "bartlebot/nodes/combat_runner.py"),
    Rule("combat", "ambient fights", "bartlebot/bot/ambient_combat.py"),
    Rule("combat", "core's combat", "bartleby/runtime/combat/"),
    Rule("walking", "MobWatch", _WALK, "MobWatch._run"),
    Rule("walking", "the walk's reads", _WALK),
    Rule("walking", "the rest of movement", "bartleby/runtime/movement/"),
    Rule("machine watchers", "ambient dialog", _MACHINE, "_ambient_dialog_watcher"),
    Rule("machine watchers", "ambient combat", _MACHINE, "_ambient_combat_watcher"),
    Rule("machine watchers", "combat idle", _MACHINE, "_combat_idle_watcher"),
    Rule("client refresh", "client cards", "bartlebot/gui/sidebar/sections/client_section.py"),
    Rule("client refresh", "core's client loop", "bartleby/runtime/clients/client_manager.py", "_client_loop"),
    Rule("client refresh", "relog watch", "bartlebot/clients/client_manager.py", "_relog_watch_loop"),
    Rule("nodes", "node code", "bartlebot/nodes/"),
    Rule("nodes", "core's actions", "bartleby/runtime/actions/"),
    Rule("nodes", "the machine", _MACHINE),
    Rule("GUI (Python)", "BartleBot's widgets", "bartlebot/gui/"),
    Rule("GUI (Python)", "core's widgets", "bartleby/qt/"),
)

#: The order groups are listed in, so two reports read side by side.
GROUPS = tuple(dict.fromkeys(rule.group for rule in RULES)) + (QT_OWN[0], OTHER)

_FRAME = re.compile(r"^(?P<function>.*) \((?P<path>.*):(?P<line>\d+)\)$")
_OURS = ("bartlebot/", "bartleby/", "bartlebot.py")


@dataclass(frozen=True)
class Frame:
    function: str  # as py-spy names it: a method as Class.method
    path: str

    @property
    def name(self) -> str:
        return self.function.rsplit(".", 1)[-1]

    @property
    def ours(self) -> bool:
        """In BartleBot or core; a checkout's folder may be named bartlebot, so a library's path says no."""
        if "site-packages/" in self.path:
            return "site-packages/bartleby/" in self.path
        return any(part in self.path for part in _OURS)


@dataclass
class Sample:
    thread: str
    frames: tuple[Frame, ...]  # outermost first
    count: int


def parse_frame(text: str) -> Frame | None:
    found = _FRAME.match(text)
    if found is None:
        return None
    return Frame(found["function"], found["path"].replace("\\", "/"))


def parse(text: str) -> list[Sample]:
    """py-spy's ``--format raw --threads`` output: a stack per line, its count last."""
    samples = []
    for line in text.splitlines():
        stack, _, count = line.rstrip().rpartition(" ")
        if not stack or not count.isdigit():
            continue
        parts = stack.split(";")
        at = next((i for i, part in enumerate(parts) if part.startswith("thread (")), None)
        if at is None:
            continue
        thread = parts[at].partition(": ")[2] or parts[at]
        frames = tuple(frame for frame in map(parse_frame, parts[at + 1 :]) if frame is not None)
        samples.append(Sample(thread, frames, int(count)))
    return samples


def classify(frames: tuple[Frame, ...]) -> tuple[str, str]:
    """The (group, label) a busy main-thread sample counts toward."""
    for rule in RULES:
        if any(rule.matches(frame) for frame in frames):
            return rule.group, rule.label
    if not frames or any(part in frames[-1].path and frames[-1].name == name for part, name in LOOP_FRAMES):
        return QT_OWN
    past_loop = [f for f in frames if not any(part in f.path for part, _ in LOOP_FRAMES)]
    outermost = next((f for f in past_loop if f.ours), past_loop[0] if past_loop else frames[-1])
    return OTHER, outermost.function


def reading(frames: tuple[Frame, ...]) -> bool:
    return any("pymem/" in frame.path for frame in frames)


@dataclass
class Profile:
    wall: int  # the samples a thread busy all the time would have
    groups: Counter = field(default_factory=Counter)  # group -> samples
    labels: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))  # group -> label -> samples
    reads: Counter = field(default_factory=Counter)  # group -> samples inside pymem
    threads: Counter = field(default_factory=Counter)  # every other thread -> busy samples

    @property
    def busy(self) -> int:
        return sum(self.groups.values())


def profile(samples: list[Sample], wall: int) -> Profile:
    result = Profile(wall)
    for sample in samples:
        if sample.thread != MAIN_THREAD:
            result.threads[sample.thread] += sample.count
            continue
        group, label = classify(sample.frames)
        result.groups[group] += sample.count
        result.labels[group][label] += sample.count
        if reading(sample.frames):
            result.reads[group] += sample.count
    return result


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:5.1f}%" if whole else "    -"


def report(result: Profile, seconds: float, rate: int, other_labels: int = 8) -> str:
    wall, busy = result.wall, result.busy
    lines = [
        f"Main thread: {seconds:g} s at {rate} Hz, {wall} samples; busy {busy} ({_pct(busy, wall).strip()} "
        f"of the loop's time), of it reading memory {sum(result.reads.values())} "
        f"({_pct(sum(result.reads.values()), wall).strip()})",
        "",
        f"  {'group':<44} {'of the loop':>11} {'of busy':>8} {'reading':>8}",
    ]
    for group in sorted(result.groups, key=lambda g: GROUPS.index(g) if g in GROUPS else len(GROUPS)):
        lines.append(
            f"  {group:<44} {_pct(result.groups[group], wall):>11} {_pct(result.groups[group], busy):>8} "
            f"{_pct(result.reads[group], wall):>8}"
        )
        labels = result.labels[group].most_common(other_labels if group == OTHER else None)
        if len(labels) > 1 or group == OTHER:
            for label, count in labels:
                lines.append(f"    {label[:42]:<42} {_pct(count, wall):>11} {_pct(count, busy):>8}")
    lines += ["", "Other threads, busy (a thread holding the GIL holds the loop as well):"]
    if not result.threads:
        lines.append("  none")
    for thread, count in result.threads.most_common():
        lines.append(f"  {thread[:44]:<44} {_pct(count, wall):>11}")
    return "\n".join(lines) + "\n"


def py_spy_command(pid: int, seconds: int, rate: int, out: Path) -> list[str]:
    uvx = shutil.which("uvx") or "uvx"
    return [
        uvx,
        PY_SPY,
        "record",
        "--pid",
        str(pid),
        "--subprocesses",  # the venv's python.exe is a launcher; the app is its child
        "--duration",
        str(seconds),
        "--rate",
        str(rate),
        "--threads",
        "--full-filenames",
        "--format",
        "raw",
        "-o",
        str(out),
    ]


def meta_path(raw: Path) -> Path:
    return raw.with_suffix(".json")


def record(pid: int, seconds: int, rate: int, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    raw = directory / f"loop_{stamp}.txt"
    meta_path(raw).write_text(
        json.dumps({"pid": pid, "seconds": seconds, "rate": rate, "started": stamp}), encoding="utf-8"
    )
    subprocess.run(py_spy_command(pid, seconds, rate, raw), check=True)
    return raw


def newest_recording(directory: Path) -> Path | None:
    found = sorted(directory.glob("loop_*.txt"), key=lambda p: p.stat().st_mtime)
    return found[-1] if found else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, default=project_root() / "logs" / "profile", help="where recordings go")
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="sample the running app with py-spy, then report")
    rec.add_argument("--pid", type=int, required=True)
    rec.add_argument("--seconds", type=int, default=600)
    rec.add_argument("--rate", type=int, default=DEFAULT_RATE)
    rep = commands.add_parser("report", help="group a recording's samples")
    rep.add_argument("raw", nargs="?", type=Path, help="a loop_*.txt; the newest when left out")
    rep.add_argument("--seconds", type=float, help="the recording's length, when it has no .json beside it")
    rep.add_argument("--rate", type=int, help="its rate, when it has no .json beside it")
    args = parser.parse_args(argv)

    if args.command == "record":
        raw = record(args.pid, args.seconds, args.rate, args.dir)
        seconds, rate = args.seconds, args.rate
    else:
        raw = args.raw or newest_recording(args.dir)
        if raw is None:
            print(f"No recordings in {args.dir}.", file=sys.stderr)
            return 1
        meta = json.loads(meta_path(raw).read_text(encoding="utf-8")) if meta_path(raw).exists() else {}
        seconds = args.seconds or meta.get("seconds")
        rate = args.rate or meta.get("rate", DEFAULT_RATE)
        if not seconds:
            print("The recording's length is unknown: pass --seconds.", file=sys.stderr)
            return 1
    result = profile(parse(raw.read_text(encoding="utf-8")), round(seconds * rate))
    print(f"{raw}\n")
    sys.stdout.write(report(result, seconds, rate))
    return 0


if __name__ == "__main__":
    sys.exit(main())
