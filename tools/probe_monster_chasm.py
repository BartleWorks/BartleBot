"""Diagnostic: what Monster Chasm's Bloop vs. Sinek minigame looks like from memory.

The minigame bot plans by position: the next token deposited lands at the end of Bloop's timeline
and faces Sinek's attack at the same position. To build it we need what nobody has read yet:

  - Bloop's timeline entities: their template names and where their five slots are;
  - whether Sinek's tokens move along the slots or are despawned and respawned at each shift;
  - how long a round really is, and how long the Ultimate's cutscene pauses the clock;
  - how long a professor is away for a normal token, which shows as the token spawning above its
    generator, and whether a professor despawns while away;
  - how fast the wizard walks here, and how long a trip between the posts takes.

It records the wizard's position, whether a dialogue is open, and every entity in the client's
entity list, every --interval seconds. An entity is written when first seen, when it moves, and
when it leaves the list, so a ten-minute run stays small. It writes nothing to the game: you play
the minigame by hand, and it watches.

HOW TO RUN
    1. Log one wizard in and walk into Monster Chasm, as far as the Anti-Bloop Device. Close
       BartleBot first: two programs hooking one client clash.
    2. Start it before you interact with the device, for ten minutes here:

         uv run --no-sync python tools/probe_monster_chasm.py --seconds 600

    3. Play the minigame the way the bot will: Tarrak on the Ultimate, Ione and Ignus on the rest,
       two requests per trip. Ctrl+C stops early and prints the summary.

Each run writes its samples to its own tools/probe_monster_chasm.<time>.local.csv (gitignored).
Re-read one without the game running:

         uv run --no-sync python tools/probe_monster_chasm.py --analyze tools/probe_monster_chasm.*.local.csv

The summary has five parts: the dialogues opened; Sinek's tokens (move or respawn, each round's
end and the attack it consumed); every other entity that spawned, left or moved, grouped by
template name, with the landmark it sits by (Bloop's timeline and the generator tokens are among
them); the same name coming back where it left (a professor's or a generator's absence); and the
wizard's stops by landmark, with the walks between them and the median walking speed.

The wizard's own entity is left out (whatever stands where the wizard stands), so no wizard name
or id is read or written. Template names and game ids are game data.

Distances are 2D, as a walk measures them.

OUTCOME, 2026-12-04: one solo win, played by hand (Tarrak on the Ultimate, Ione and Ignus on the
rest), 600 s recorded, no loss played.

  - Sinek's tokens move along the slots (47 of 49 seen in more than one). A round is 12.2 s,
    steady: the Ultimate's cutscene does not pause it. The cutscene reads as is_in_dialog() for
    7.0 s from the round that consumes the Ultimate, and the wizard is held still through it.
  - Bloop's timeline is AH-DARK_Player_ActionOne (Swipe), ActionTwo (Headbutt), ActionThree
    (Counter) and ActionSpecial (the Ultimate), mirroring Sinek's at y 1480, z 1744: the next at
    x -656, then -844 and -1032 (the run never queued more than three; 188 apart, so -1220 and
    -1408 for the rest). Each spawns at (-708, 4808, -3198), under the map, and rises to its slot.
  - Every round was scored by the user's counter table: 42 won, none lost, 3 with nothing queued
    (the first three, before the first tokens were made). Sinek fell at 576.3 s, after two
    Ultimates.
  - A professor's entity (AH-DARK-DungeonHelper-Ione, -Ignus, -Tarrak) leaves while it works:
    10.4 s for a move (10.1-12.2, once 15.5), 150.2-150.5 s for the Ultimate. The token
    (AH-DARK-Bloop-Swipe-Coin, -Headbutt-Coin, -Block-Coin for Counter) appears above its
    generator, at z 2100-2150, the moment the professor is back. Coins of the same names at z ~130,
    under the map, come and go with the professors and are not the generators'. The Ultimate has
    no coin: it is ready when Tarrak is back, with a short dialogue.
  - Using the Anti-Bloop Device, the game moves the wizard onto the platform, near
    (-196, 3620, 1856), and holds it about 19 s. AH-DARK-DUNGEON-ActionGoo (five) appears as the
    minigame starts, 25.8 s here, and the first round ends 11.7 s later.
  - At the win, all five ActionGoo, Tarrak and AH-Dark-Kaiju-SpecialObjective-Sound left at
    576.3 s, and AH_Kaiju_Evil_A_01 appeared at (566, 4201, 203). No dialogue read as open after
    it within the recording.
  - The wizard walks at 407 units/s (median of 93 walks). A professor's menu reads as two short
    dialogues, 0.5-0.8 s each.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import math
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

SAMPLE_INTERVAL = 0.25
#: Sinek's tokens' template names start with this; the rest of the name is the attack.
SINEK_PREFIX = "AH-DARK_Monster_Action"
#: Sinek's five slots, the next attack first (the user's reading, 2026-12-04).
SINEK_SLOTS = [(-100.0, 1480.0), (96.0, 1480.0), (292.0, 1480.0), (492.0, 1480.0), (696.0, 1480.0)]
#: A Sinek token within this of a slot sits in it.
SLOT_REACH = 60.0
#: Which of Bloop's moves beats each of Sinek's attacks, by the end of its template name.
COUNTERS = {
    "One": "Counter",
    "Two": "Swipe",
    "Three": "Headbutt",
    "Four": "Counter",
    "Five": "Swipe",
    "Six": "Headbutt",
}
#: Where the bot's skeleton interacts, by what is there.
LANDMARKS = {
    "Tarrak": (528.15, 3881.58),
    "Ignus": (847.29, 3246.51),
    "Ione": (899.33, 2825.35),
    "Swipe generator": (381.47, 2522.32),
    "Counter generator": (-62.2, 2758.82),
    "Headbutt generator": (-492.77, 2505.19),
    "Ultimate generator": (-978.26, 3040.99),
    "Transmitter": (-87.21, 2388.08),
    "Anti-Bloop Device": (2857.77, 1744.97),
}
#: A spot within this of a landmark is named by it.
AT_LANDMARK = 250.0
#: An entity within this of the wizard is the wizard's own, and never written.
SELF = 5.0
#: An entity is written again once it has moved more than this since it was last written.
MOVE_STEP = 1.0
#: An entity that went more than this from where it was first seen moved.
MOVED = 20.0
#: Seen this near the run's start or end: there before it began, or still there after.
EDGE = 1.0
#: Sinek's events within this of each other are one round's end.
TICK_WINDOW = 2.0
#: A round this much longer than the median was paused, by a cutscene or the end.
PAUSED = 1.3
#: The same name seen again within this of where it left came back.
COMEBACK_NEAR = 100.0
#: The wizard moving slower than this, in units a second, is standing.
STILL_SPEED = 30.0
#: A stand at least this long is a stop.
STOP_MIN = 0.75

CSV_FIELDS = ["t", "what", "id", "name", "x", "y", "z"]


def flat(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    return math.dist(a[:2], b[:2])


def landmark(at: tuple[float, ...]) -> str:
    """The landmark *at* is by, or its coordinates."""
    name, point = min(LANDMARKS.items(), key=lambda item: flat(at, item[1]))
    if flat(at, point) <= AT_LANDMARK:
        return name
    return f"({at[0]:.0f}, {at[1]:.0f}, {at[2]:.0f})"


def sinek_slot(at: tuple[float, ...]) -> int | None:
    """Which of Sinek's slots, 1 to 5, *at* is in, or None between them."""
    for i, point in enumerate(SINEK_SLOTS, start=1):
        if flat(at, point) <= SLOT_REACH:
            return i
    return None


def attack(name: str) -> str:
    return name.removeprefix(SINEK_PREFIX)


@dataclass
class Event:
    t: float
    kind: str
    at: tuple[float, float, float]


@dataclass
class Run:
    zone: str = ""
    end: float = 0.0
    wizard: list[tuple[float, tuple[float, float, float]]] = field(default_factory=list)
    dialogs: list[tuple[float, bool]] = field(default_factory=list)
    names: dict[int, str] = field(default_factory=dict)
    events: dict[int, list[Event]] = field(default_factory=lambda: defaultdict(list))


def read_csv(path: Path) -> Run:
    run = Run()
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            t = float(row["t"])
            run.end = max(run.end, t)
            at = (float(row["x"]), float(row["y"]), float(row["z"]))
            what = row["what"]
            if what == "zone":
                run.zone = row["name"]
            elif what == "wizard":
                run.wizard.append((t, at))
            elif what == "dialog":
                run.dialogs.append((t, row["name"] == "open"))
            else:
                gid = int(row["id"])
                run.names[gid] = row["name"]
                run.events[gid].append(Event(t, what, at))
    return run


# --- the summary ------------------------------------------------------------------------------


def dialogs(run: Run) -> list[str]:
    lines = ["Dialogue:"]
    opened: float | None = None
    for t, is_open in run.dialogs:
        if is_open:
            opened = t
        elif opened is not None:
            lines.append(f"  {opened:7.1f} s  open {t - opened:5.1f} s")
            opened = None
    if opened is not None:
        lines.append(f"  {opened:7.1f} s  still open at the end")
    if len(lines) == 1:
        lines.append("  none opened")
    return lines


def sinek(run: Run) -> list[str]:
    lines = ["Sinek's tokens:"]
    gids = [gid for gid, name in run.names.items() if name.startswith(SINEK_PREFIX)]
    if not gids:
        return [*lines, f"  none seen (no template name starting {SINEK_PREFIX})"]

    walked = 0
    for gid in gids:
        slots = [s for s in (sinek_slot(e.at) for e in run.events[gid] if e.kind != "gone") if s is not None]
        visited = [s for i, s in enumerate(slots) if i == 0 or s != slots[i - 1]]
        walked += len(visited) > 1
    lines.append(
        f"  {len(gids)} tokens seen; {walked} moved from one slot to another, "
        f"{len(gids) - walked} stayed in one: "
        + ("they move along the slots" if walked > len(gids) / 2 else "they are respawned at each shift")
    )

    # A round's end: a cluster of Sinek's tokens leaving or arriving.
    stamps = sorted(
        (e.t, gid, e)
        for gid in gids
        for e in run.events[gid]
        if e.kind in ("gone", "seen") and EDGE < e.t < run.end - EDGE
    )
    ticks: list[list[tuple[float, int, Event]]] = []
    for stamp in stamps:
        if ticks and stamp[0] - ticks[-1][-1][0] <= TICK_WINDOW:
            ticks[-1].append(stamp)
        else:
            ticks.append([stamp])
    if not ticks:
        return [*lines, "  no round ended while recording"]

    times = [tick[0][0] for tick in ticks]
    gaps = [b - a for a, b in zip(times, times[1:])]
    median = statistics.median(gaps) if gaps else 0.0
    lines.append(f"  {len(ticks)} rounds ended; median round {median:.1f} s")
    lines.append("     time   round  consumed (beaten by)")
    for i, tick in enumerate(ticks):
        gap = gaps[i - 1] if i else None
        consumed = [
            run.names[gid] for _, gid, e in tick if e.kind == "gone" and _last_slot_before(run.events[gid], e.t) == 1
        ]
        what = ", ".join(f"{attack(n)} ({COUNTERS.get(attack(n), '?')})" for n in consumed) or "-"
        mark = "  <- paused?" if gap is not None and median and gap > PAUSED * median else ""
        gap_text = f"{gap:5.1f} s" if gap is not None else "      -"
        lines.append(f"  {tick[0][0]:7.1f} s  {gap_text}  {what}{mark}")
    return lines


def _last_slot_before(events: list[Event], t: float) -> int | None:
    slot = None
    for e in events:
        if e.t >= t:
            break
        if e.kind != "gone":
            slot = sinek_slot(e.at) or slot
    return slot


def changes(run: Run) -> list[str]:
    """Every other entity that spawned, left or moved, by name."""
    lines = ["Everything else that changed, by template name:"]
    by_name: dict[str, list[int]] = defaultdict(list)
    for gid, name in run.names.items():
        if not name.startswith(SINEK_PREFIX):
            by_name[name].append(gid)
    shown = 0
    for name in sorted(by_name):
        spawned, left, moved, spots = [], [], 0, []
        for gid in by_name[name]:
            events = run.events[gid]
            first, last = events[0], events[-1]
            if first.t > EDGE:
                spawned.append(first.t)
            if last.kind == "gone" and last.t < run.end - EDGE:
                left.append(last.t)
            if any(flat(first.at, e.at) > MOVED for e in events):
                moved += 1
            spots.extend(e.at for e in events if e.kind == "seen")
        if not (spawned or left or moved):
            continue
        shown += 1
        places = sorted({landmark(at) for at in spots})
        lines.append(f"  {name}: {len(by_name[name])} seen, {len(spawned)} spawned, {len(left)} left, {moved} moved")
        lines.append(f"      at {', '.join(places[:8])}{' ...' if len(places) > 8 else ''}")
        if spawned:
            lines.append(f"      spawned at {_times(spawned)}")
        if left:
            lines.append(f"      left at    {_times(left)}")
    if not shown:
        lines.append("  nothing")
    return lines


def _times(ts: list[float]) -> str:
    ts = sorted(ts)
    text = ", ".join(f"{t:.1f}" for t in ts[:12])
    return text + (f" ... ({len(ts)} in all)" if len(ts) > 12 else "") + " s"


def comebacks(run: Run) -> list[str]:
    """A name leaving a place and coming back to it: a professor's or a generator's absence."""
    lines = ["Gone, then back where it left (same name):"]
    by_name: dict[str, list[int]] = defaultdict(list)
    for gid, name in run.names.items():
        if not name.startswith(SINEK_PREFIX):
            by_name[name].append(gid)
    found = 0
    for name in sorted(by_name):
        leaves = [
            (run.events[g][-1].t, run.events[g][-1].at) for g in by_name[name] if run.events[g][-1].kind == "gone"
        ]
        arrivals = [(run.events[g][0].t, run.events[g][0].at) for g in by_name[name] if run.events[g][0].t > EDGE]
        for t_left, at in sorted(leaves):
            back = [t for t, at2 in arrivals if t > t_left and flat(at, at2) <= COMEBACK_NEAR]
            if back:
                found += 1
                lines.append(
                    f"  {name} at {landmark(at)}: left {t_left:.1f} s, back {min(back):.1f} s, "
                    f"away {min(back) - t_left:.1f} s"
                )
    if not found:
        lines.append("  nothing")
    return lines


def wizard(run: Run) -> list[str]:
    lines = ["The wizard's stops:"]
    samples = run.wizard
    stops: list[tuple[float, float, tuple[float, float, float]]] = []
    start = None
    for (t0, a), (t1, b) in zip(samples, samples[1:]):
        still = t1 > t0 and flat(a, b) / (t1 - t0) < STILL_SPEED
        if still and start is None:
            start = (t0, a)
        elif not still and start is not None:
            if t0 - start[0] >= STOP_MIN:
                stops.append((start[0], t0, start[1]))
            start = None
    if start is not None and samples and samples[-1][0] - start[0] >= STOP_MIN:
        stops.append((start[0], samples[-1][0], start[1]))
    if not stops:
        return [*lines, "  none"]

    speeds = []
    lines.append("     from      for  at                    walk before it")
    for i, (t0, t1, at) in enumerate(stops):
        walk = ""
        if i:
            p0, p1, prev = stops[i - 1]
            seconds = t0 - p1
            path = sum(flat(a, b) for (ta, a), (tb, b) in zip(samples, samples[1:]) if p1 <= ta and tb <= t0)
            if seconds > 0:
                walk = f"{seconds:5.1f} s, {path:6.0f} units"
                if seconds >= 1.0:
                    speeds.append(path / seconds)
        lines.append(f"  {t0:7.1f} s  {t1 - t0:5.1f} s  {landmark(at):20}  {walk}")
    if speeds:
        lines.append(f"  median walking speed {statistics.median(speeds):.0f} units/s over {len(speeds)} walks")
    return lines


def summarize(run: Run) -> str:
    parts = [
        [f"Zone: {run.zone or '?'}, {run.end:.0f} s recorded"],
        dialogs(run),
        sinek(run),
        changes(run),
        comebacks(run),
        wizard(run),
    ]
    return "\n\n".join("\n".join(part) for part in parts)


# --- recording ----------------------------------------------------------------------------


async def record(client, writer, run: Run, seconds: float, interval: float) -> None:
    last: dict[int, tuple[float, float, float]] = {}
    in_dialog: bool | None = None
    started = time.monotonic()
    while (now := time.monotonic()) - started < seconds:
        t = round(now - started, 2)
        pos = await client.body.position()
        here = (pos.x, pos.y, pos.z)
        writer.writerow([f"{t:.2f}", "wizard", "", "", *here])
        dialog = await client.is_in_dialog()
        if dialog != in_dialog:
            writer.writerow([f"{t:.2f}", "dialog", "", "open" if dialog else "closed", 0, 0, 0])
            in_dialog = dialog

        present: set[int] = set()
        for entity in await client.get_base_entity_list():
            try:
                loc = await entity.location()
                at = (loc.x, loc.y, loc.z)
                if math.dist(at, here) <= SELF:
                    continue
                gid = await entity.global_id_full()
                if gid not in run.names:
                    template = await entity.object_template()
                    run.names[gid] = await template.object_name()
            except Exception:  # noqa: BLE001, S112 - freed while listing
                continue
            present.add(gid)
            if gid not in last:
                writer.writerow([f"{t:.2f}", "seen", gid, run.names[gid], *at])
                last[gid] = at
            elif math.dist(at, last[gid]) > MOVE_STEP:
                writer.writerow([f"{t:.2f}", "moved", gid, run.names[gid], *at])
                last[gid] = at
        for gid in [g for g in last if g not in present]:
            writer.writerow([f"{t:.2f}", "gone", gid, run.names[gid], *last.pop(gid)])

        sinek_count = sum(1 for g in present if run.names[g].startswith(SINEK_PREFIX))
        print(
            f"\r{t:6.1f} s  {len(present)} entities, {sinek_count} Sinek tokens"
            f"{', dialogue open' if dialog else ''}" + " " * 10,
            end="",
            flush=True,
        )
        await asyncio.sleep(max(0.0, interval - (time.monotonic() - now)))


async def main(args: argparse.Namespace) -> int:
    if args.analyze:
        paths = [Path(p) for pattern in args.analyze for p in sorted(glob.glob(pattern))]
        if not paths:
            print(f"No CSV matches {args.analyze}")
            return 2
        for path in paths:
            print(f"== {path.name}")
            print(summarize(read_csv(path)))
        return 0

    csv_path = Path(__file__).with_name(f"probe_monster_chasm.{time.strftime('%Y%m%d-%H%M%S')}.local.csv")
    from wizwalker.extensions.wizsprinter import WizSprinter  # noqa: PLC0415

    clients = WizSprinter().get_new_clients()
    if not clients:
        print("No Wizard101 clients found. Start the game and log a wizard in.")
        return 1
    if not 1 <= args.client <= len(clients):
        print(f"No client {args.client}; have {len(clients)}.")
        return 2
    client = clients[args.client - 1]

    run = Run()
    try:
        await client.activate_hooks()
        run.zone = await client.zone_name()
        print(f"Zone: {run.zone}")
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(CSV_FIELDS)
            writer.writerow(["0", "zone", "", run.zone, 0, 0, 0])
            try:
                await record(client, writer, run, args.seconds, args.interval)
            except asyncio.CancelledError:
                print("\n\nStopped by Ctrl+C.")
    finally:
        for c in clients:
            try:
                await c.close()
            except Exception:  # noqa: BLE001, S110 - closing on the way out; nothing to do about it
                pass

    print(f"\nSamples written to {csv_path}")
    print(summarize(read_csv(csv_path)))
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=600.0, help="How long to record (default 600).")
    parser.add_argument("--interval", type=float, default=SAMPLE_INTERVAL, help="Seconds between samples.")
    parser.add_argument("--client", type=int, default=1, help="Which client to read, 1-based (default 1).")
    parser.add_argument("--analyze", metavar="CSV", nargs="+", help="Summarize saved CSVs (globs allowed).")
    return parser.parse_args()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(_parse_args())))
