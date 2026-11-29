"""Handle Combat's late steps (#351): a player that joins in a later round waits at its hold point,
watches the fight through the players already in it, and walks in during its round's planning phase.

Each test drives the duel's round and phase itself (:class:`_Duel`), as every client in the fight
reads them, and stands in for each player's combat with :func:`_combat`, which runs until the
test ends the fight, holding each round's cast through the run's RoundHold as the watched combat
does. A walk to the hold point leaves a client where it is; any other walk takes it into the fight.
"""

import asyncio
import logging
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.combat import fight as core_fight
from bartleby.runtime.combat import hold as core_hold
from bartleby.runtime.combat import late_join
from bartleby.shared.combat_defaults import LAST_RESORT_DSL
from bartleby.shared.strategy_models import EntryStep, one_at_a_time
from wizwalker import XYZ
from wizwalker.memory import DuelPhase

import bartlebot.nodes.combat_and_healing.handle_combat as hc
from bartlebot.nodes import combat_runner
from tests.conftest import FakeClient, FakeEntity, FakeMachine, moves, see_each_other

_HOLD = XYZ(50.0, 100.0, 0.0)
_CENTER = (500.0, 600.0, 0.0)  # FakeClient's duel.position()
_PARAMS = {"enemy": "", "use_default_strategy": True}
_DEFAULT_TEAM_DUEL = [4, 3, 2, 1]


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """Every poll at a millisecond, so a test's fight runs in its own time; no ceiling is shortened."""
    monkeypatch.setattr(combat_runner, "COMBAT_DROP_MESSAGE_TIMEOUT", 0)
    monkeypatch.setattr(combat_runner, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(combat_runner, "COMBAT_TP_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(late_join, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(core_hold, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(core_fight, "POLL_INTERVAL", 0.001)


class _Duel:
    """The fight the test drives: its round and phase, read alike by every client in it."""

    def __init__(self, clients: list, round_num: int = 1, phase: DuelPhase = DuelPhase.pre_planning):
        self.round = round_num
        self.phase = phase
        self.over = asyncio.Event()
        for client in clients:
            client.duel.round_num = AsyncMock(side_effect=lambda: self.round)
            client.duel.duel_phase = AsyncMock(side_effect=lambda: self.phase)

    def planning(self, round_num: int) -> None:
        self.round, self.phase = round_num, DuelPhase.planning

    def executing(self) -> None:
        self.phase = DuelPhase.execution


def _team(size: int = 4) -> list[FakeClient]:
    clients = [FakeClient() for _ in range(size)]
    for client in clients:
        client.find_closest_mob.return_value = FakeEntity()
    return clients


def _walks(clients: list, duel: _Duel, walked_in: list, *, gates: dict | None = None, never: tuple = ()) -> None:
    """Every walk but to the hold point takes its client into the fight, recording the round and phase it went in at.

    A client in *gates* waits for its event before it gets there; one in *never* never gets in.
    """
    gates = gates or {}
    for number, client in enumerate(clients, start=1):

        async def _walk(target, number=number, client=client):
            if tuple(target) == tuple(_HOLD):
                return None
            if number in never:
                return None
            if number in gates:
                await gates[number].wait()
            walked_in.append((number, duel.round, duel.phase))
            client.in_battle.return_value = True
            return None

        client.walk_to.side_effect = _walk


def _wait_turn(gates: dict | None = None):
    """wait_turn_near that walks to the hold point; one in *gates* gets there only once its event is set."""
    gates = gates or {}

    async def _wait(machine, client, index, target):
        if index + 1 in gates:
            await gates[index + 1].wait()
        await client.walk_to(_HOLD)

    return _wait


def _combat(duel: _Duel, events: list):
    """Stands in for each player's watched combat: its start, and each round's cast once the hold lets it go."""

    async def _fight(client, _dsl, watch, number=None):
        events.append(("starts", number, duel.round))
        cast_in = 0
        while not duel.over.is_set():
            if duel.phase is DuelPhase.planning and duel.round > cast_in:
                await watch.hold_round(SimpleNamespace(client=client))
                cast_in = duel.round
                events.append(("casts", number, duel.round))
            await asyncio.sleep(0.001)
        client.in_battle.return_value = False

    return _fight


def _patches(steps: list[EntryStep], duel: _Duel, events: list, order=None, wait_gates=None, drops=None) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch.object(hc, "resolve_combat", return_value=([LAST_RESORT_DSL] * 4, steps, order or [], "test", None))
    )
    stack.enter_context(patch.object(core_fight, "_run_combat", _combat(duel, events)))
    stack.enter_context(patch("bartlebot.game.drop_detection.snapshot_chat", new=AsyncMock(return_value="")))
    stack.enter_context(patch.object(hc, "wait_turn_near", new=_wait_turn(wait_gates)))
    if drops is not None:
        stack.enter_context(patch.object(hc, "start_combat_drop_poll", side_effect=lambda _m, c, s: drops.append(s)))
    return stack


async def _until(condition, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


def _starters_in(clients: list, numbers) -> bool:
    return all(clients[n - 1].in_battle.return_value is True for n in numbers)


def _default_team_duel(p1_round: int) -> list[EntryStep]:
    return [*one_at_a_time([4, 3, 2]), EntryStep(players=[1], round=p1_round)]


# ---------------------------------------------------------------------------
# Walking in during the round's planning phase
# ---------------------------------------------------------------------------


async def test_p1_at_round_1_walks_in_during_its_planning_phase_once_p4_to_p2_are_in_and_planning():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    machine = FakeMachine()
    with _patches(_default_team_duel(1), duel, events, order=_DEFAULT_TEAM_DUEL):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        await asyncio.sleep(0.05)
        assert [n for n, *_ in walked_in] == [4, 3, 2]  # in battle, the fight not yet planning: P1 waits

        duel.planning(1)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        assert await node == "SUCCESS"

    assert walked_in == [
        (4, 1, DuelPhase.pre_planning),
        (3, 1, DuelPhase.pre_planning),
        (2, 1, DuelPhase.pre_planning),
        (1, 1, DuelPhase.planning),
    ]
    assert moves(clients[0]) == [tuple(_HOLD), _CENTER]
    assert ("P1 walks in during round 1's planning phase", logging.INFO) in machine.logs


async def test_p1_at_round_2_stays_out_of_round_1_and_walks_in_during_round_2s_planning_phase():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL):
        node = asyncio.create_task(hc.run(FakeMachine(), clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(1)
        await _until(lambda: sum(1 for e in events if e[0] == "casts") == 3)
        duel.executing()
        await asyncio.sleep(0.05)
        assert 1 not in [n for n, *_ in walked_in]

        duel.planning(2)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        assert await node == "SUCCESS"

    assert walked_in[-1] == (1, 2, DuelPhase.planning)


async def test_a_p1_at_its_hold_point_after_round_2s_planning_phase_walks_in_at_round_3s():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    there = asyncio.Event()
    machine = FakeMachine()
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL, wait_gates={1: there}):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(2)
        await asyncio.sleep(0.05)
        duel.executing()
        there.set()  # at its hold point now, with round 2's planning phase over
        await asyncio.sleep(0.05)
        assert 1 not in [n for n, *_ in walked_in]

        duel.planning(3)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        assert await node == "SUCCESS"

    assert walked_in[-1] == (1, 3, DuelPhase.planning)
    assert ("P1 walks in during round 3's planning phase (it was due in round 2)", logging.INFO) in machine.logs


async def test_three_walk_in_at_once_and_p4_during_round_2s_planning_phase():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    together = asyncio.Event()
    _walks(clients, duel, walked_in, gates={1: together, 2: together, 3: together})
    steps = [EntryStep(players=[1, 2, 3]), EntryStep(players=[4], round=2)]
    with _patches(steps, duel, events):
        node = asyncio.create_task(hc.run(FakeMachine(), clients, _PARAMS))
        # All three set off before any is in: they walk in together.
        await _until(lambda: sum(c.walk_to.await_count for c in clients[:3]) == 3)
        together.set()
        await _until(lambda: _starters_in(clients, [1, 2, 3]))
        duel.planning(1)
        await asyncio.sleep(0.05)
        assert 4 not in [n for n, *_ in walked_in]

        duel.planning(2)
        await _until(lambda: clients[3].in_battle.return_value is True)
        duel.over.set()
        assert await node == "SUCCESS"

    assert sorted(n for n, *_ in walked_in[:3]) == [1, 2, 3]
    assert walked_in[3] == (4, 2, DuelPhase.planning)


async def test_the_starters_fight_round_1_while_p1_waits_and_its_combat_starts_as_it_gets_in():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL):
        node = asyncio.create_task(hc.run(FakeMachine(), clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(1)
        await _until(lambda: sum(1 for e in events if e[0] == "casts") == 3)
        assert not any(e[1] == 1 for e in events)
        duel.executing()
        duel.planning(2)
        await _until(lambda: ("starts", 1, 2) in events)
        duel.over.set()
        assert await node == "SUCCESS"

    assert sorted(e[1] for e in events if e[0] == "starts" and e[2] == 1) == [2, 3, 4]
    p1_start = events.index(("starts", 1, 2))
    assert ("casts", 1, 2) in events[p1_start:]


# ---------------------------------------------------------------------------
# The round-2 casts wait for the round-2 joiners
# ---------------------------------------------------------------------------


async def test_round_2s_casts_wait_for_p1_and_go_once_it_is_in():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    arrives = asyncio.Event()
    _walks(clients, duel, walked_in, gates={1: arrives})
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL):
        node = asyncio.create_task(hc.run(FakeMachine(), clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(1)
        await _until(lambda: sum(1 for e in events if e[0] == "casts") == 3)  # round 1 holds for nobody
        duel.planning(2)
        await _until(lambda: clients[0].walk_to.await_count == 2)  # P1 is walking in
        await asyncio.sleep(0.05)
        assert not any(e[0] == "casts" and e[2] == 2 for e in events)

        arrives.set()
        await _until(lambda: all(("casts", n, 2) in events for n in (1, 2, 3, 4)))
        duel.over.set()
        assert await node == "SUCCESS"


async def test_round_2s_casts_go_once_p1s_join_gives_up_and_the_node_fails_after_the_fight(monkeypatch):
    monkeypatch.setattr(hc, "ENTER_COMBAT_TIMEOUT", 0.05)
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in, never=(1,))
    drops: list = []
    machine = FakeMachine()
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL, drops=drops):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(2)
        await _until(lambda: sum(1 for e in events if e[0] == "casts" and e[2] == 2) == 3)
        assert not node.done()  # the fight goes on without it
        duel.over.set()
        assert await node == "FAILURE"

    assert ("FAILURE: P1 could not join in round 2", logging.WARNING) in machine.logs
    assert drops == [[1, 2, 3]]  # the slots of the three who fought, polled before the failure


async def test_round_2s_casts_go_after_the_hold_runs_out(monkeypatch):
    monkeypatch.setattr(core_hold, "AMBIENT_HELP_HOLD", 0.05)
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in, gates={1: asyncio.Event()})  # P1 never gets there
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL):
        node = asyncio.create_task(hc.run(FakeMachine(), clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(2)
        await _until(lambda: sum(1 for e in events if e[0] == "casts" and e[2] == 2) == 3)
        duel.over.set()
        assert await node == "SUCCESS"  # its join was called off with the fight over: no failure

    assert 1 not in [n for n, *_ in walked_in]


# ---------------------------------------------------------------------------
# Timeouts and how the node ends
# ---------------------------------------------------------------------------


async def test_a_round_wait_longer_than_enter_combat_timeout_fails_nothing(monkeypatch):
    monkeypatch.setattr(hc, "ENTER_COMBAT_TIMEOUT", 0.02)
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL):
        node = asyncio.create_task(hc.run(FakeMachine(), clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(1)
        await asyncio.sleep(0.2)  # ten times ENTER_COMBAT_TIMEOUT
        duel.planning(2)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        assert await node == "SUCCESS"


async def test_max_duration_still_ends_the_node_while_p1_waits_for_its_round(monkeypatch):
    monkeypatch.setattr(core_fight, "FLEE_TIMEOUT", 0.05)
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    machine = FakeMachine()
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL):
        duel.planning(1)  # round 2 never comes, and the fight never ends
        result = await asyncio.wait_for(hc.run(machine, clients, {**_PARAMS, "max_duration": 0.3}), 5)

    assert result == "FAILURE"
    assert 1 not in [n for n, *_ in walked_in]
    assert any("max_duration" in msg for msg, level in machine.logs if level == logging.WARNING)


async def test_a_fight_won_before_p1s_round_succeeds_and_p1_never_walks_in():
    clients = _team()
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    drops: list = []
    machine = FakeMachine()
    with _patches(_default_team_duel(2), duel, events, order=_DEFAULT_TEAM_DUEL, drops=drops):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [4, 3, 2]))
        duel.planning(1)
        await asyncio.sleep(0.02)
        duel.over.set()
        assert await node == "SUCCESS"

    assert moves(clients[0]) == [tuple(_HOLD)]
    assert ("P1 never joined: the fight ended before round 2", logging.INFO) in machine.logs
    assert drops == [[1, 2, 3]]  # P2 to P4, by slot


async def test_a_failed_late_step_does_not_stop_the_steps_after_it(monkeypatch):
    monkeypatch.setattr(hc, "ENTER_COMBAT_TIMEOUT", 0.05)
    clients = _team(3)
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in, never=(2,))
    steps = [EntryStep(players=[3]), EntryStep(players=[2], round=1), EntryStep(players=[1], round=1)]
    machine = FakeMachine()
    with _patches(steps, duel, events):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [3]))
        duel.planning(1)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        assert await node == "FAILURE"

    assert [n for n, *_ in walked_in] == [3, 1]
    assert ("FAILURE: P2 could not join in round 1", logging.WARNING) in machine.logs


async def test_a_duel_with_no_late_step_enters_fights_and_logs_as_before():
    clients = _team(2)
    for client in clients:
        client.in_battle.return_value = True
    machine = FakeMachine()
    finished = core_fight.FightResult(core_fight.FightEnd.FINISHED, [])
    with (
        patch.object(
            hc, "resolve_combat", return_value=([LAST_RESORT_DSL] * 2, one_at_a_time([2, 1]), [2, 1], "t", None)
        ),
        patch.object(hc, "run_fight", AsyncMock(return_value=finished)) as fought,
        patch("bartlebot.game.drop_detection.snapshot_chat", new=AsyncMock(return_value="")),
        patch.object(hc, "wait_turn_near", new=AsyncMock()),
    ):
        assert await hc.run(machine, clients, _PARAMS) == "SUCCESS"

    assert fought.await_args.args[:3] == (clients, [LAST_RESORT_DSL] * 2, [1, 2])
    assert fought.await_args.kwargs["joins"] == {}
    assert fought.await_args.kwargs["round_hold"] is None
    assert ("All clients in combat — running SprintyCombat", logging.INFO) in machine.logs
    assert not [msg for msg, _level in machine.logs if "round" in msg and "join" in msg]


# ---------------------------------------------------------------------------
# No starter, a player pulled in early, and Player Realms
# ---------------------------------------------------------------------------


async def test_with_no_starter_the_first_step_joins_with_the_team_logged():
    """A pick run anyway past the pre-run fault: somebody has to start the fight."""
    clients = _team(2)
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    steps = [EntryStep(players=[2], round=1), EntryStep(players=[1], round=2)]
    machine = FakeMachine()
    with _patches(steps, duel, events):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [2]))
        assert walked_in == [(2, 1, DuelPhase.pre_planning)]
        duel.planning(2)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        assert await node == "SUCCESS"

    assert (
        "Nobody in this duel's entry joins with the team for 2 player(s), so P2 start(s) the fight instead of"
        " joining in round 1",
        logging.WARNING,
    ) in machine.logs


async def test_a_late_player_pulled_into_a_fight_before_its_round_fights_it_at_once():
    clients = _team(2)
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    machine = FakeMachine()
    with _patches([EntryStep(players=[2]), EntryStep(players=[1], round=3)], duel, events):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [2]))
        duel.planning(1)
        clients[0].in_battle.return_value = True  # a patrol came by its hold point
        await _until(lambda: any(e[:2] == ("starts", 1) for e in events))
        duel.over.set()
        assert await node == "SUCCESS"

    assert ("P1 was pulled into a fight before round 3; fighting it", logging.INFO) in machine.logs
    assert moves(clients[0]) == [tuple(_HOLD)]


async def test_a_late_player_pulled_into_another_duel_circle_is_a_split_repaired_after_the_fight():
    clients = _team(2)
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    clients[0].duel.position = AsyncMock(return_value=XYZ(9000.0, 9000.0, 0.0))  # a circle of its own
    machine = FakeMachine()
    with (
        _patches([EntryStep(players=[2]), EntryStep(players=[1], round=3)], duel, events),
        patch.object(
            hc.node_helpers, "ensure_together", AsyncMock(return_value=hc.node_helpers.TogetherOutcome.ALREADY)
        ) as ensure,
    ):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [2]))
        clients[0].in_battle.return_value = True
        await _until(lambda: any(e[:2] == ("starts", 1) for e in events))
        duel.over.set()
        assert await node == "SUCCESS"

    assert [c.kwargs.get("where") for c in ensure.await_args_list] == ["before the fight", "after the fight"]


async def test_a_separate_bots_late_player_with_no_fight_on_its_realm_walks_in_at_once():
    clients = _team(2)
    duel, events, walked_in = _Duel(clients), [], []
    _walks(clients, duel, walked_in)
    see_each_other(clients[0])
    see_each_other(clients[1])
    machine = FakeMachine(options={"Player Realms": "Separate"})
    with _patches([EntryStep(players=[2]), EntryStep(players=[1], round=2)], duel, events):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: clients[0].in_battle.return_value is True)
        assert duel.round == 1 and duel.phase is DuelPhase.pre_planning  # it never waited for round 2
        duel.over.set()
        assert await node == "SUCCESS"

    assert ("P1: no fight of ours on its realm to wait for; walking in now", logging.INFO) in machine.logs
    assert moves(clients[0])[-1] == (100.0, 200.0, 0.0)  # its own mob: no center on its realm


async def test_a_separate_bots_late_player_watches_its_own_realms_fight():
    clients = _team(3)
    duel, events, walked_in = _Duel(clients[:2]), [], []
    other = _Duel([clients[2]], phase=DuelPhase.planning)  # another realm's fight, already planning round 2
    other.round = 2
    _walks(clients, duel, walked_in)
    see_each_other(clients[0], clients[1])
    see_each_other(clients[2])
    machine = FakeMachine(options={"Player Realms": "Separate"})
    steps = [EntryStep(players=[2, 3]), EntryStep(players=[1], round=2)]
    with _patches(steps, duel, events):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [2, 3]))
        await asyncio.sleep(0.05)
        assert 1 not in [n for n, *_ in walked_in]  # P2's fight is in round 1

        duel.planning(2)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        other.over.set()
        assert await node == "SUCCESS"

    assert walked_in[-1] == (1, 2, DuelPhase.planning)


async def test_a_late_player_holds_only_the_fight_it_joins():
    """P3's fight, on another realm and already at round 2, casts without waiting for P1 (#353)."""
    clients = _team(3)
    duel, events, walked_in = _Duel(clients[:2]), [], []
    other = _Duel([clients[2]], phase=DuelPhase.planning)
    other.round = 2
    _walks(clients, duel, walked_in)
    see_each_other(clients[0], clients[1])
    see_each_other(clients[2])
    machine = FakeMachine(options={"Player Realms": "Separate"})
    steps = [EntryStep(players=[2, 3]), EntryStep(players=[1], round=2)]
    with _patches(steps, duel, events):
        node = asyncio.create_task(hc.run(machine, clients, _PARAMS))
        await _until(lambda: _starters_in(clients, [2, 3]))
        # Each combat casts when P2's fight plans; P3's hold reads its own fight's round, 2. Within
        # the test's 5 s, not after AMBIENT_HELP_HOLD: P1 is due by round 2, but not in P3's fight.
        duel.planning(1)
        await _until(lambda: ("casts", 3, 1) in events)
        assert 1 not in [n for n, *_ in walked_in]

        duel.planning(2)
        await _until(lambda: clients[0].in_battle.return_value is True)
        duel.over.set()
        other.over.set()
        assert await node == "SUCCESS"
