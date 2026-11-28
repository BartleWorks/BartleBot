"""Rewrite every duel's ``combat_order`` as an entry list, in format 2 (Stage 1 of #337).

    uv run python tools/migrate_duel_entry.py [--dry-run]

A duel's ``combat_order`` is gone: ``DuelConfig.entry``, a list of steps, says how its players
walk in, and every duel file is written in format 2, so a build that knows only format 1 opens
one read-only. There is no converter at load time, since every duel that existed was on the
author's machine, and this rewrites them once: ``[4, 3, 2, 1]`` becomes one player per step and
``null``, or no order, no entry. A file the migration missed loads with no entry, and its
players enter at once, with a WARNING naming it.

It rewrites three places, each found through ``store_roots`` and never ``BARTLEBOT_DEV``, so
developer mode can't point the user's library at the repo:

- the shipped duels, the repo's ``strategies/duel/``;
- the user's shared library, ``%APPDATA%/Bartleby/strategies/duel/``;
- the duels each Bot Combat Strategy owns, under ``%APPDATA%/Bartleby/BartleBot/bot_strategies/``.

Each file is written through its model's ``save``, so it is in the form every later save
writes, and with no history entry: a format change is not an edit. Each rewritten duel must
enter exactly as it did, every team size it takes walked in by the same steps, and its file
must save byte-identical once loaded, or the tool says so and exits 1. ``--dry-run`` lists the
files it would change and writes nothing. A second run changes nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bartleby.runtime.combat.strategy_summary import format_entry  # noqa: E402
from bartleby.shared.strategy_library import StrategyKind, kind_dir  # noqa: E402
from bartleby.shared.strategy_models import DUEL_FORMAT, DuelCombatStrategy, EntryStep  # noqa: E402
from bartleby.shared.vendor import product_dir, vendor_dir  # noqa: E402

from bartlebot.combat.bot_strategy_models import BotCombatStrategy  # noqa: E402
from bartlebot.combat.strategy_store import bot_strategy_dir  # noqa: E402
from bartlebot.content.store_roots import resolve_bot_strategy_roots, resolve_shared_roots  # noqa: E402
from bartlebot.packaging.product import NAME as PRODUCT  # noqa: E402


@dataclass
class Targets:
    """The folders it rewrites: duel files, and Bot Combat Strategy files that own duels."""

    duel_dirs: list[Path] = field(default_factory=list)
    bot_strategy_dirs: list[Path] = field(default_factory=list)


def default_targets(project: Path = ROOT) -> Targets:
    """The repo's shipped duels, the user's shared library and the user's Bot Combat Strategies.

    The roots are named to ``store_roots`` outright, so developer mode, which makes the repo the
    user root, changes nothing here.
    """
    shipped, library = resolve_shared_roots(project, vendor_dir())
    _, bots = resolve_bot_strategy_roots(project, product_dir(PRODUCT))
    return Targets(
        duel_dirs=[kind_dir(shipped, StrategyKind.DUEL), kind_dir(library, StrategyKind.DUEL)],
        bot_strategy_dirs=[bot_strategy_dir(bots)],
    )


def needs_migrating(duel: dict) -> bool:
    """Whether a duel as stored still holds ``combat_order``, or predates format 2."""
    return "combat_order" in duel or duel.get("format", 1) < DUEL_FORMAT


def migrated(duel: dict) -> dict:
    """*duel* as stored, its ``combat_order`` made an entry of one player per step; the format is the model's."""
    out = dict(duel)
    order = out.pop("combat_order", None)
    if order:
        out["entry"] = [{"players": [p]} for p in order]
    return out


def old_steps(order: list[int] | None, players: int) -> list[EntryStep]:
    """How a duel with *order* walked *players* in before: Handle Combat's sequential and simultaneous paths."""
    if not order:
        return [EntryStep(players=list(range(1, players + 1)))]
    return [EntryStep(players=[p]) for p in dict.fromkeys(order) if 1 <= p <= players]


def entry_problems(before: dict, after: DuelCombatStrategy) -> list[str]:
    """Each team size *after* takes that it walks in differently from *before*'s combat order."""
    order = before.get("combat_order")
    return [
        f"{n} players walk in as {format_entry(after.entry_steps(n))}, not as before"
        for n in range(after.min_players, after.max_players + 1)
        if after.entry_steps(n) != old_steps(order, n)
    ]


def _saves_byte_identical(path: Path, model) -> bool:
    loaded = model.load(path)
    with tempfile.TemporaryDirectory() as tmp:
        again = Path(tmp) / path.name
        loaded.save(again)
        return again.read_bytes() == path.read_bytes()


@dataclass
class Change:
    """One file the migration rewrote, or would."""

    path: Path
    duels: list[str]
    problems: list[str] = field(default_factory=list)


def _describe(before: dict, after: DuelCombatStrategy) -> str:
    order = before.get("combat_order")
    was = f"combat_order {order}" if order else "no combat order"
    return f"{after.name!r}: {was} -> {format_entry(after.entry)}"


def migrate_duel_file(path: Path, *, dry_run: bool) -> Change | None:
    """Rewrite one duel file, or None when it needs nothing."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not needs_migrating(raw):
        return None
    duel = DuelCombatStrategy.model_validate(migrated(raw))
    change = Change(path, [_describe(raw, duel)], entry_problems(raw, duel))
    if not dry_run:
        duel.save(path)
        if not _saves_byte_identical(path, DuelCombatStrategy):
            change.problems.append("does not save byte-identical once loaded")
    return change


def migrate_bot_strategy_file(path: Path, *, dry_run: bool) -> Change | None:
    """Rewrite the duels one Bot Combat Strategy owns, or None when none needs it."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    duels = raw.get("duel_strategies", [])
    if not any(needs_migrating(d) for d in duels):
        return None
    out = dict(raw)
    out["duel_strategies"] = [migrated(d) for d in duels]
    strategy = BotCombatStrategy.model_validate(out)
    change = Change(path, [])
    for before, after in zip(duels, strategy.duel_strategies):
        if needs_migrating(before):
            change.duels.append(_describe(before, after))
            change.problems.extend(f"{after.name!r}: {p}" for p in entry_problems(before, after))
    if not dry_run:
        strategy.save(path)
        if not _saves_byte_identical(path, BotCombatStrategy):
            change.problems.append("does not save byte-identical once loaded")
    return change


def migrate(targets: Targets, *, dry_run: bool = False) -> list[Change]:
    """Rewrite every duel under *targets*; return what changed, or would."""
    changes: list[Change] = []
    for folder, migrate_file in [
        *((d, migrate_duel_file) for d in targets.duel_dirs),
        *((d, migrate_bot_strategy_file) for d in targets.bot_strategy_dirs),
    ]:
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            if (change := migrate_file(path, dry_run=dry_run)) is not None:
                changes.append(change)
    return changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="list what would change, and write nothing")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # the arrows of an order, on a cp1252 console
            stream.reconfigure(encoding="utf-8", errors="replace")

    changes = migrate(default_targets(), dry_run=args.dry_run)
    for change in changes:
        print(change.path)
        for duel in change.duels:
            print(f"  {duel}")
        for problem in change.problems:
            print(f"  PROBLEM: {problem}", file=sys.stderr)
    duels = sum(len(c.duels) for c in changes)
    verb = "would change" if args.dry_run else "rewritten"
    print(f"{len(changes)} file(s) {verb}, holding {duels} duel(s)")
    return 1 if any(c.problems for c in changes) else 0


if __name__ == "__main__":
    sys.exit(main())
