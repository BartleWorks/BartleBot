"""Summarize a run trace: where a run's time went. See bartleby/runtime/run_trace.py.

A trace is written for every run started with BARTLEBOT_DEV set, to logs/trace/.

    uv run python tools/run_trace_report.py                   # the newest trace
    uv run python tools/run_trace_report.py logs/trace/run_2026-10-23_09-07-37.jsonl
    uv run python tools/run_trace_report.py --rounds 5        # detail for the five slowest rounds

Sections, in order:

- **Pre-run**: the span tree of the setup before the first node, then every input sent
  during it in order, and the same inputs counted by who sent them. A window opened,
  closed and opened again is the same key or button twice from two callers.
- **Nodes**: time per node type, with the reads, inputs and UI-tree walks each made.
- **Combat**: per fight, a row per round. Each player's column is the time its round
  took us (``handle_round``: deciding and casting); *ours* runs from the first player
  starting the round to the last one committing, *game* from that commit to the next
  round's planning phase, which is the game's animations and the server.
- **Slowest rounds**: each player's priorities in those rounds, split into casts,
  conditions and the rest, which is reads and fixed waits.
- **Moves**: every walk a run made, by how it ended. A fight a walk started that it was not
  walking into is unplanned, and a dungeon bot's passes should show none (Stage 5 of #322).
  Then what watching mobs cost the walks: the entity list read for mobs and gates, in all and
  at its longest.
- **Leases**: every input by the lease its sender held (owner and detail), then the inputs
  sent under none, by what and who sent them. Epic #301's bar is a run with none: Stage 4
  leased fights, the idle-popup flee, the dialogue watcher and the relog, and Stage 5 the
  nodes' own click steps. A relaunch's drive presses with none by decision.
- **Resizes**: every game resized during the run, its apply's time, and any key or click sent
  to the same player while its apply ran. Each apply holds its client's ``Owner.DISPLAY``
  lease, so a run with leased presses shows none; a click the game missed is matched against
  this list (Stage 6 of #301).
- **UI-tree walks**, **stalls** and **background reads**: the costs that land on the
  event loop itself.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from bartlebot.paths import project_root

INPUT_KINDS = ("key", "hotkey", "click")


@dataclass
class Span:
    id: int
    parent: int | None
    name: str
    slot: int | None
    t: float
    dur: float
    reads: int
    read_s: float
    attrs: dict
    children: list[Span] = field(default_factory=list)

    @property
    def end(self) -> float:
        return self.t + self.dur


@dataclass
class Trace:
    spans: dict[int, Span]
    events: list[dict]
    stalls: list[dict]
    ticks: list[dict]
    duration: float

    def named(self, prefix: str) -> list[Span]:
        return sorted((s for s in self.spans.values() if s.name.startswith(prefix)), key=lambda s: s.t)

    def descendants(self, span: Span) -> list[Span]:
        found, stack = [], list(span.children)
        while stack:
            child = stack.pop()
            found.append(child)
            stack.extend(child.children)
        return found

    def ids_under(self, span: Span) -> set[int]:
        return {span.id} | {s.id for s in self.descendants(span)}


def load(path: Path) -> Trace:
    spans: dict[int, Span] = {}
    events, stalls, ticks = [], [], []
    duration = 0.0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        kind = record["kind"]
        duration = max(duration, record.get("t", 0.0) + record.get("dur", 0.0))
        if kind == "span":
            spans[record["id"]] = Span(
                record["id"],
                record["parent"],
                record["name"],
                record["slot"],
                record["t"],
                record["dur"],
                record["reads"],
                record["read_s"],
                record.get("attrs", {}),
            )
        elif kind in INPUT_KINDS or kind == "walk":
            events.append(record)
        elif kind == "stall":
            stalls.append(record)
        elif kind == "tick":
            ticks.append(record)
    for span in spans.values():
        if span.parent in spans:
            spans[span.parent].children.append(span)
    for span in spans.values():
        span.children.sort(key=lambda s: s.t)
    events.sort(key=lambda e: e["t"])
    return Trace(spans, events, stalls, ticks, duration)


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.2f} s"


def _player(slot: int | None) -> str:
    return f"P{slot}" if slot is not None else "--"


def _describe_input(event: dict) -> str:
    if event["kind"] == "key":
        posted = " (posted)" if event.get("posted") else ""
        return f"key {event['key']}{posted}" + (f" (held {event['hold']} s)" if event.get("hold") else "")
    if event["kind"] == "hotkey":
        return f"hotkey {event['keys']}"
    if event.get("window"):
        return f"click {event['window']}"
    return f"click at {tuple(event['at'])}" if event.get("at") else "click (unnamed window)"


def _who(event: dict) -> str:
    who = event.get("caller") or "?"
    return f"{who} via {event['via']}" if event.get("via") else who


def summary(trace: Trace) -> list[str]:
    inputs = [e for e in trace.events if e["kind"] in INPUT_KINDS]
    walks = [e for e in trace.events if e["kind"] == "walk"]
    return [
        f"Run: {_ms(trace.duration)}, {len(trace.spans)} spans, {len(inputs)} inputs, "
        f"{len(walks)} UI-tree walks ({_ms(sum(w['dur'] for w in walks))}), "
        f"{len(trace.stalls)} stalls ({_ms(sum(s['dur'] for s in trace.stalls))})",
    ]


def _tree(span: Span, origin: float, depth: int = 0) -> list[str]:
    attrs = " ".join(f"{k}={v}" for k, v in span.attrs.items())
    line = (
        f"{'  ' * depth}{span.name:<{34 - 2 * depth}} {_player(span.slot):>3}  +{span.t - origin:7.2f}  "
        f"{_ms(span.dur):>9}  {span.reads:>6} reads ({_ms(span.read_s)})"
    )
    lines = [line + (f"  {attrs}" if attrs else "")]
    for child in span.children:
        lines += _tree(child, origin, depth + 1)
    return lines


def pre_run(trace: Trace) -> list[str]:
    roots = trace.named("pre_run")
    root = next((s for s in roots if s.name == "pre_run"), None)
    if root is None:
        return ["No pre-run span in this trace."]
    lines = _tree(root, root.t)
    inside = [e for e in trace.events if e["kind"] in INPUT_KINDS and root.t <= e["t"] <= root.end]
    lines += ["", f"Inputs during the pre-run, in order ({len(inside)}):"]
    for event in inside:
        lines.append(
            f"  +{event['t'] - root.t:7.2f}  {_player(event['slot']):>3}  {_describe_input(event):<28} {_who(event)}"
        )
    lines += ["", "The same, counted by player, input and caller:"]
    counts = Counter((e["slot"] or 0, _describe_input(e), _who(e)) for e in inside)
    for (slot, what, who), n in sorted(counts.items()):
        lines.append(f"  {n:>3}x  {_player(slot or None):>3}  {what:<28} {who}")
    return lines


def nodes(trace: Trace) -> list[str]:
    by_type: dict[str, list[Span]] = defaultdict(list)
    for span in trace.named("node."):
        by_type[span.name.removeprefix("node.")].append(span)
    if not by_type:
        return ["No node spans in this trace."]
    lines = [
        f"  {'node type':<28} {'runs':>5} {'total':>9} {'mean':>9} {'max':>9} {'reads':>9} {'inputs':>7} {'walks':>6}"
    ]
    rows = []
    for node_type, spans in by_type.items():
        ids = set().union(*(trace.ids_under(s) for s in spans))
        under = [e for e in trace.events if e["span"] in ids]
        reads = sum(trace.spans[i].reads for i in ids)
        total = sum(s.dur for s in spans)
        rows.append((total, node_type, spans, reads, under))
    for total, node_type, spans, reads, under in sorted(rows, reverse=True):
        lines.append(
            f"  {node_type:<28} {len(spans):>5} {_ms(total):>9} {_ms(total / len(spans)):>9} "
            f"{_ms(max(s.dur for s in spans)):>9} {reads:>9} {sum(e['kind'] in INPUT_KINDS for e in under):>7} "
            f"{sum(e['kind'] == 'walk' for e in under):>6}"
        )
    return lines


@dataclass
class Round:
    fight: int
    number: int
    spans: dict[int, Span]  # player -> its combat.round span
    ours: float
    game: float | None

    @property
    def last(self) -> int:
        return max(self.spans, key=lambda slot: self.spans[slot].end)


def _fights(trace: Trace) -> list[list[Span]]:
    """Every player's combat.fight spans, grouped into the fights they overlap in."""
    groups: list[list[Span]] = []
    for span in trace.named("combat.fight"):
        if groups and span.t <= max(s.end for s in groups[-1]):
            groups[-1].append(span)
        else:
            groups.append([span])
    return groups


def rounds(trace: Trace) -> list[Round]:
    found = []
    for index, fight in enumerate(_fights(trace), 1):
        by_number: dict[int, dict[int, Span]] = defaultdict(dict)
        for player_fight in fight:
            played = [c for c in player_fight.children if c.name == "combat.round"]
            for position, span in enumerate(played, 1):
                by_number[span.attrs.get("round", position)][span.slot or 0] = span
        numbers = sorted(by_number)
        fight_end = max(s.end for s in fight)
        for i, number in enumerate(numbers):
            spans = by_number[number]
            first = min(s.t for s in spans.values())
            committed = max(s.end for s in spans.values())
            if i + 1 < len(numbers):
                game = min(s.t for s in by_number[numbers[i + 1]].values()) - committed
            else:
                game = fight_end - committed
            found.append(Round(index, number, spans, committed - first, game))
    return found


def combat(trace: Trace) -> list[str]:
    all_rounds = rounds(trace)
    if not all_rounds:
        return ["No combat in this trace."]
    lines = []
    for fight in sorted({r.fight for r in all_rounds}):
        these = [r for r in all_rounds if r.fight == fight]
        players = sorted({slot for r in these for slot in r.spans})
        lines.append(
            f"Fight {fight}: {len(these)} rounds, ours {_ms(sum(r.ours for r in these))}, "
            f"game {_ms(sum(r.game or 0 for r in these))}"
        )
        lines.append("  round " + "".join(f"{_player(p):>9}" for p in players) + f"{'last':>6}{'ours':>10}{'game':>10}")
        for r in these:
            cells = "".join(f"{_ms(r.spans[p].dur) if p in r.spans else '':>9}" for p in players)
            lines.append(f"  {r.number:>5} {cells}{_player(r.last):>6}{_ms(r.ours):>10}{_ms(r.game or 0):>10}")
        lines.append("")
    return lines


def slowest_rounds(trace: Trace, count: int) -> list[str]:
    worst = sorted(rounds(trace), key=lambda r: r.ours, reverse=True)[:count]
    lines = []
    for r in worst:
        lines.append(f"Fight {r.fight}, round {r.number}: ours {_ms(r.ours)}, last to commit {_player(r.last)}")
        for slot, span in sorted(r.spans.items()):
            tried = [c for c in span.children if c.name == "combat.priority"]
            rest = span.dur - sum(c.dur for c in tried)
            lines.append(
                f"  {_player(slot)}  {_ms(span.dur)}, {span.reads} reads ({_ms(span.read_s)}) "
                f"before or between priorities, {_ms(rest)} outside them"
            )
            for p in tried:
                under = trace.descendants(p)
                casts = sum(c.dur for c in under if c.name == "combat.cast")
                conditions = sum(c.dur for c in p.children if c.name == "combat.condition")
                reads = p.reads + sum(c.reads for c in under)
                lines.append(
                    f"      #{p.attrs.get('n', '?'):<3} {_ms(p.dur):>9}  casts {_ms(casts):>8}  "
                    f"conditions {_ms(conditions):>8}  rest {_ms(p.dur - casts - conditions):>8}  "
                    f"{reads:>5} reads  -> {p.attrs.get('result', '?')}"
                )
        lines.append("")
    return lines or ["No combat in this trace."]


def moves(trace: Trace) -> list[str]:
    spans = [s for s in trace.named("walk") if s.name == "walk"]
    if not spans:
        return ["No walks in this trace."]
    ends = Counter(s.attrs.get("end", "?") for s in spans)
    into_fights = [s for s in spans if s.attrs.get("fight")]
    unplanned = [s for s in spans if s.attrs.get("end") == "a fight started" and not s.attrs.get("fight")]
    lines = [
        f"{len(spans)} walks ({_ms(sum(s.dur for s in spans))}), {len(into_fights)} of them into a fight: "
        + ", ".join(f"{n} {end}" for end, n in ends.most_common()),
        f"Fights started by a walk not into one (unplanned): {len(unplanned)}",
    ]
    for s in unplanned:
        lines.append(
            f"  +{s.t:8.2f}  {_player(s.slot)}  in {s.attrs.get('zone', '?')} toward {s.attrs.get('goal', '?')}"
        )
    reads = sum(s.attrs.get("mob_reads", 0) for s in spans)
    if reads:
        mob_s = sum(s.attrs.get("mob_read_s", 0.0) for s in spans)
        list_s = sum(s.attrs.get("list_read_s", 0.0) for s in spans)
        longest = max(s.attrs.get("mob_read_max", 0.0) for s in spans)
        walking_s = sum(s.dur for s in spans)
        lines.append(
            f"Watching mobs: {reads} reads, {_ms(mob_s)} in all ({mob_s / walking_s:.0%} of the time walking), "
            f"the longest {_ms(longest)}; of it, listing the entities {_ms(list_s)}"
        )
    return lines


def leases(trace: Trace) -> list[str]:
    """Every input by the lease its sender held, then those sent under none."""
    inputs = [e for e in trace.events if e["kind"] in INPUT_KINDS]
    if not inputs:
        return ["No inputs in this trace."]
    if not any("owner" in e for e in inputs):
        return ["This trace predates lease holders (bartleby-core 0.19.1): its inputs name no lease."]
    held = Counter((e["owner"], e.get("detail") or "") for e in inputs if e.get("owner"))
    unleased = [e for e in inputs if not e.get("owner")]
    lines = [f"{len(inputs) - len(unleased)} of {len(inputs)} inputs under a lease; {len(unleased)} under none"]
    for (owner, detail), count in held.most_common():
        lines.append(f"  {count:>5}  {owner}" + (f" ({detail})" if detail else ""))
    if unleased:
        lines.append("Under none, by what and who sent them:")
        by_who = Counter((_describe_input(e), _who(e)) for e in unleased)
        for (what, who), count in by_who.most_common():
            lines.append(f"  {count:>5}  {what}  {who}")
    return lines


def resizes(trace: Trace) -> list[str]:
    """Every apply, by player, and any input sent to that player while it ran."""
    applies = trace.named("resize.apply")
    if not applies:
        return ["No resizes in this trace."]
    total = sum(s.dur for s in applies)
    lines = [f"{len(applies)} applies, {_ms(total)} in all, the longest {_ms(max(s.dur for s in applies))}"]
    for span in applies:
        size = span.attrs.get("size")
        to = f"{size[0]}x{size[1]}" if size else "?"
        lines.append(f"  +{span.t:8.2f}  {_player(span.slot)}  to {to}  {_ms(span.dur)}")
    inputs = [e for e in trace.events if e["kind"] in INPUT_KINDS]
    inside = [
        (span, e) for span in applies for e in inputs if e.get("slot") == span.slot and span.t <= e["t"] <= span.end
    ]
    if not inside:
        lines.append("No input was sent to a game while it resized.")
        return lines
    lines.append(f"{len(inside)} inputs sent to a game while it resized:")
    for span, event in inside:
        held = event.get("owner") or "no lease"
        lines.append(f"  +{event['t']:8.2f}  {_player(span.slot)}  {_describe_input(event)}  {_who(event)}  ({held})")
    return lines


def walks(trace: Trace) -> list[str]:
    by_where: dict[tuple, list[dict]] = defaultdict(list)
    for event in trace.events:
        if event["kind"] == "walk":
            what = (
                f"name={event['name']}"
                if "name" in event
                else f"type={event['type']}"
                if "type" in event
                else "predicate"
            )
            by_where[(what, _who(event))].append(event)
    if not by_where:
        return ["No UI-tree walks in this trace."]
    lines = [f"  {'count':>5} {'total':>9} {'mean':>9}  looking for / by"]
    for (what, who), found in sorted(by_where.items(), key=lambda item: -sum(e["dur"] for e in item[1])):
        total = sum(e["dur"] for e in found)
        lines.append(f"  {len(found):>5} {_ms(total):>9} {_ms(total / len(found)):>9}  {what}  {who}")
    return lines


def stalls(trace: Trace, count: int = 10) -> list[str]:
    if not trace.stalls:
        return ["No stalls."]
    lines = [
        f"{len(trace.stalls)} stalls, {_ms(sum(s['dur'] for s in trace.stalls))} in all. The longest, "
        "with the innermost spans open while each held the loop:"
    ]
    for stall in sorted(trace.stalls, key=lambda s: -s["dur"])[:count]:
        # A stall's t is when the heartbeat should have woken, so the loop was held then.
        at = stall["t"]
        open_spans = [
            s for s in trace.spans.values() if s.t <= at <= s.end and not any(c.t <= at <= c.end for c in s.children)
        ]
        names = ", ".join(sorted(f"{s.name} {_player(s.slot)}" for s in open_spans)) or "none"
        lines.append(f"  +{at:8.2f}  {_ms(stall['dur']):>9}  {names}")
    return lines


def background(trace: Trace) -> list[str]:
    if not trace.ticks:
        return ["No background reads recorded."]
    reads = sum(t["reads"] for t in trace.ticks)
    read_s = sum(t["read_s"] for t in trace.ticks)
    # A tick holds what was read since the one before it, the first since the trace began.
    starts = [0.0] + [t["t"] for t in trace.ticks[:-1]]
    seconds = max(trace.ticks[-1]["t"], 1e-9)
    busiest, since = max(zip(trace.ticks, starts, strict=True), key=lambda pair: pair[0]["read_s"])
    return [
        f"{reads} reads outside any span ({_ms(read_s)}) in {_ms(seconds)}: about {reads / seconds:.0f} a second, "
        f"taking {read_s / seconds * 1000:.1f} ms of each second ({read_s / seconds:.1%} of the loop)",
        f"The busiest tick, at +{busiest['t']:.0f} s: {busiest['reads']} reads in {_ms(busiest['read_s'])} "
        f"over {_ms(busiest['t'] - since)}",
    ]


def report(trace: Trace, slow_rounds: int = 3) -> str:
    sections = [
        ("Summary", summary(trace)),
        ("Pre-run", pre_run(trace)),
        ("Nodes", nodes(trace)),
        ("Combat", combat(trace)),
        (f"The {slow_rounds} slowest rounds", slowest_rounds(trace, slow_rounds)),
        ("Moves", moves(trace)),
        ("Leases", leases(trace)),
        ("Resizes", resizes(trace)),
        ("UI-tree walks", walks(trace)),
        ("Stalls", stalls(trace)),
        ("Background reads", background(trace)),
    ]
    return "\n\n".join(f"== {title} ==\n" + "\n".join(lines) for title, lines in sections) + "\n"


def newest_trace() -> Path | None:
    # Only developer mode writes traces, and its logs are the repo's own.
    traces = sorted((project_root() / "logs" / "trace").glob("run_*.jsonl"), key=lambda p: p.stat().st_mtime)
    return traces[-1] if traces else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace", nargs="?", type=Path, help="a run_*.jsonl file; the newest when left out")
    parser.add_argument("--rounds", type=int, default=3, help="how many of the slowest rounds to break down")
    args = parser.parse_args(argv)
    path = args.trace or newest_trace()
    if path is None:
        print("No run traces found. Run a bot with BARTLEBOT_DEV=1 to write one.", file=sys.stderr)
        return 1
    print(f"{path}\n")
    sys.stdout.write(report(load(path), args.rounds))
    return 0


if __name__ == "__main__":
    sys.exit(main())
