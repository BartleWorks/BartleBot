"""migrate_duel_entry.py: every duel's combat_order becomes an entry list, in format 2 (#337)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import migrate_duel_entry as mde  # noqa: E402
from bartleby.shared.strategy_library import StrategyKind, kind_dir  # noqa: E402
from bartleby.shared.strategy_models import DuelCombatStrategy, EntryStep, one_at_a_time  # noqa: E402
from bartleby.shared.vendor import product_dir, vendor_dir  # noqa: E402

from bartlebot.combat.bot_strategy_models import BotCombatStrategy  # noqa: E402
from bartlebot.combat.strategy_store import bot_strategy_dir  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _old_duel(name: str, order: list[int] | None, **fields) -> dict:
    """A duel as a format-1 build saved it: ``combat_order`` written out, no ``format``."""
    duel = {"min_players": fields.pop("min_players", 1)}
    if order is not None:
        duel["combat_order"] = order
    duel.update(fields)
    duel.update(id=f"id-{name}", name=name)
    return duel


def _write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _library(tmp_path: Path) -> Path:
    return tmp_path / "duel"


def _targets(tmp_path: Path) -> mde.Targets:
    return mde.Targets(duel_dirs=[_library(tmp_path)], bot_strategy_dirs=[tmp_path / "bots"])


def test_an_order_becomes_one_player_per_step_in_format_2(tmp_path: Path):
    path = _write(_library(tmp_path) / "boss.json", _old_duel("Boss", [4, 3, 2, 1], history=["abc"]))

    (change,) = mde.migrate(_targets(tmp_path))

    data = json.loads(path.read_text(encoding="utf-8"))
    assert "combat_order" not in data
    assert data["entry"] == [{"players": [4]}, {"players": [3]}, {"players": [2]}, {"players": [1]}]
    assert data["format"] == 2
    assert data["history"] == ["abc"]  # a format change is not an edit, so nothing is recorded
    assert change.path == path and not change.problems
    assert change.duels == ["'Boss': combat_order [4, 3, 2, 1] -> P1 ← P2 ← P3 ← P4"]


def test_no_order_becomes_no_entry(tmp_path: Path):
    path = _write(_library(tmp_path) / "all.json", _old_duel("All", None))

    mde.migrate(_targets(tmp_path))

    data = json.loads(path.read_text(encoding="utf-8"))
    assert "entry" not in data and "combat_order" not in data
    assert data["format"] == 2


def test_a_null_order_becomes_no_entry(tmp_path: Path):
    path = _write(_library(tmp_path) / "all.json", {**_old_duel("All", None), "combat_order": None})

    mde.migrate(_targets(tmp_path))

    assert "entry" not in json.loads(path.read_text(encoding="utf-8"))


def test_every_migrated_duel_saves_byte_identical(tmp_path: Path):
    path = _write(_library(tmp_path) / "boss.json", _old_duel("Boss", [1, 2, 4, 3], min_players=4))
    mde.migrate(_targets(tmp_path))
    written = path.read_bytes()

    DuelCombatStrategy.load(path).save(path)

    assert path.read_bytes() == written


def test_the_duels_a_bot_combat_strategy_owns_are_migrated_and_nothing_else_in_it(tmp_path: Path):
    strategy = BotCombatStrategy(name="Farm", bot_id="bot-1", description="Kept", history=["h"]).file_dump()
    strategy["duel_strategies"] = [_old_duel("Own", [2, 1], max_players=2), _old_duel("Mob", None)]
    path = _write(tmp_path / "bots" / "farm.json", strategy)

    (change,) = mde.migrate(_targets(tmp_path))

    loaded = BotCombatStrategy.load(path)
    assert [d.entry for d in loaded.duel_strategies] == [one_at_a_time([2, 1]), []]
    assert [d.format for d in loaded.duel_strategies] == [2, 2]
    assert (loaded.description, loaded.history) == ("Kept", ["h"])
    assert len(change.duels) == 2 and not change.problems
    written = path.read_bytes()
    loaded.save(path)
    assert path.read_bytes() == written


def test_a_dry_run_lists_every_file_and_writes_nothing(tmp_path: Path):
    path = _write(_library(tmp_path) / "boss.json", _old_duel("Boss", [2, 1], max_players=2))
    before = path.read_bytes()

    changes = mde.migrate(_targets(tmp_path), dry_run=True)

    assert [c.path for c in changes] == [path]
    assert path.read_bytes() == before


def test_a_second_run_changes_nothing(tmp_path: Path):
    _write(_library(tmp_path) / "boss.json", _old_duel("Boss", [4, 3, 2, 1]))
    strategy = BotCombatStrategy(name="Farm", bot_id="bot-1").file_dump()
    strategy["duel_strategies"] = [_old_duel("Own", [1, 2], max_players=2)]
    _write(tmp_path / "bots" / "farm.json", strategy)
    assert len(mde.migrate(_targets(tmp_path))) == 2
    after_first = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}

    assert mde.migrate(_targets(tmp_path)) == []
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.json")} == after_first


def test_a_duel_that_would_not_enter_as_before_is_a_problem(tmp_path: Path):
    """A partial order walked only the players it named; the entry pads the rest in, so it is said."""
    _write(_library(tmp_path) / "partial.json", _old_duel("Partial", [2, 1], max_players=4))

    (change,) = mde.migrate(_targets(tmp_path), dry_run=True)

    assert change.problems == [
        "3 players walk in as P3 ← P1 ← P2, not as before",
        "4 players walk in as P4 ← P3 ← P1 ← P2, not as before",
    ]


def test_it_rewrites_the_shipped_duels_the_shared_library_and_the_bot_combat_strategies(monkeypatch):
    """Through store_roots, and developer mode, which makes the repo the user root, changes nothing."""
    monkeypatch.setenv("BARTLEBOT_DEV", "1")

    targets = mde.default_targets()

    assert targets.duel_dirs == [kind_dir(ROOT, StrategyKind.DUEL), kind_dir(vendor_dir(), StrategyKind.DUEL)]
    assert targets.bot_strategy_dirs == [bot_strategy_dir(product_dir("BartleBot"))]


def test_main_reports_each_file_and_its_duels(tmp_path: Path, monkeypatch, capsys):
    path = _write(_library(tmp_path) / "boss.json", _old_duel("Boss", [2, 1], max_players=2))
    monkeypatch.setattr(mde, "default_targets", lambda: _targets(tmp_path))

    assert mde.main(["--dry-run"]) == 0

    out = capsys.readouterr().out
    assert str(path) in out
    assert "'Boss': combat_order [2, 1] -> P1 ← P2" in out
    assert "1 file(s) would change, holding 1 duel(s)" in out


def test_main_exits_1_on_a_problem(tmp_path: Path, monkeypatch):
    _write(_library(tmp_path) / "partial.json", _old_duel("Partial", [2, 1], max_players=4))
    monkeypatch.setattr(mde, "default_targets", lambda: _targets(tmp_path))

    assert mde.main(["--dry-run"]) == 1


# ---------------------------------------------------------------------------
# The shipped six, as the migration left them
# ---------------------------------------------------------------------------

#: Each shipped duel's combat_order before the migration, by file.
_SHIPPED_ORDERS = {
    "default-solo-duel.json": None,
    "default-team-boss-duel-no-blades.json": [4, 3, 2, 1],
    "default-team-boss-duel-no-feints.json": [4, 3, 2, 1],
    "default-team-duel-everyone-attacks.json": None,
    "default-team-duel.json": [4, 3, 2, 1],
    "default-turn-1-scald-incindiate.json": [1, 2, 3, 4],
}


def test_the_six_shipped_duels_are_all_migrated():
    assert sorted(p.name for p in kind_dir(ROOT, StrategyKind.DUEL).glob("*.json")) == sorted(_SHIPPED_ORDERS)


@pytest.mark.parametrize(("name", "order"), _SHIPPED_ORDERS.items())
def test_each_shipped_duel_enters_exactly_as_before(name: str, order: list[int] | None):
    duel = DuelCombatStrategy.load(kind_dir(ROOT, StrategyKind.DUEL) / name)

    for n in range(duel.min_players, duel.max_players + 1):
        assert duel.accepts(n)
        expected = (
            [EntryStep(players=[p]) for p in order if p <= n] if order else [EntryStep(players=list(range(1, n + 1)))]
        )
        assert duel.entry_steps(n) == expected, n


@pytest.mark.parametrize("name", _SHIPPED_ORDERS)
def test_each_shipped_duel_is_in_format_2_and_saves_byte_identical(name: str, tmp_path: Path):
    path = kind_dir(ROOT, StrategyKind.DUEL) / name
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["format"] == 2 and "combat_order" not in data

    again = tmp_path / name
    DuelCombatStrategy.load(path).save(again)

    assert again.read_bytes() == path.read_bytes()
