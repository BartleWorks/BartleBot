"""Tests for the ambient combat watcher cancelling the running node (#116, Stage 2).

Pausing stops the run loop only at the next node boundary, so a node could go on moving a
client the watcher is fighting with. The watcher cancels it instead, and the loop runs that
state again from the start once the fight is over: no result, no transition, no counters.

Nodes are async stand-ins; no Wizard101 client is involved.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from bartleby.runtime.arbiter import Arbiter, Owner
from bartleby.runtime.clients import game_keys
from bartleby.runtime.combat import fight as core_fight
from bartleby.runtime.game.key_bindings import GameAction

from bartlebot.bot.machine import PRESS, BotMachine
from bartlebot.nodes import combat_runner
from tests.conftest import FakeClient
from tests.node_helper_patches import set_helper


def _config(node_type: str = "work") -> dict:
    return {
        "initial": "a",
        "states": [
            {"id": "a", "node_type": node_type, "params": {}},
            {"id": "b", "node_type": "done", "params": {}},
        ],
        "transitions": [
            {"trigger": "advance", "source": "a", "dest": "b", "conditions": []},
            {"trigger": "advance", "source": "b", "dest": "b", "conditions": []},
        ],
    }


class _Node:
    """A node that blocks on its first run until released, and returns at once after that."""

    def __init__(self):
        self.runs = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = 0

    async def __call__(self, *_args):
        self.runs += 1
        if self.runs == 1:
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return "SUCCESS"


async def _done_node(*_args):
    await asyncio.sleep(0.001)
    return "SUCCESS"


def _machine(node, node_type: str = "work", clients=None) -> tuple[BotMachine, list]:
    transitions: list[tuple[str, str, str]] = []
    machine = BotMachine(
        arbiter=Arbiter(),
        clients=clients or [],
        config=_config(node_type),
        node_registry={node_type: node, "done": _done_node},
        stop_grace_period=0.1,
        on_transition=lambda src, result, dst, _taken: transitions.append((src, result, dst)),
    )
    return machine, transitions


async def _until(predicate, timeout: float = 2.0) -> None:
    async def _wait():
        while not predicate():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_wait(), timeout)


async def _finish(machine: BotMachine, task: asyncio.Task) -> None:
    machine.stop()
    await asyncio.wait_for(task, timeout=2.0)


async def test_a_cancelled_node_runs_again_in_the_same_state_with_nothing_counted():
    node = _Node()
    machine, transitions = _machine(node)
    task = asyncio.create_task(machine.run())
    await node.started.wait()

    machine.pause()
    await machine._preempt_node()

    assert node.cancelled == 1
    assert await machine.wait_until_parked(1.0) is True
    assert machine.state == "a"
    assert machine.last_result is None
    assert transitions == []

    machine.resume()
    await _until(lambda: machine.state == "b")
    await _finish(machine, task)

    assert node.runs == 2
    assert transitions[0] == ("a", "SUCCESS", "b")


async def test_a_node_that_finishes_before_the_cancel_lands_is_not_run_again():
    """It swallowed the cancel and returned: the FSM has moved on, and the next state is right."""

    class _Stubborn(_Node):
        async def __call__(self, *_args):
            self.runs += 1
            self.started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                return "SUCCESS"
            return "SUCCESS"

    node = _Stubborn()
    machine, transitions = _machine(node)
    task = asyncio.create_task(machine.run())
    await node.started.wait()

    machine.pause()
    await machine._preempt_node()
    assert machine.state == "b"

    machine.resume()
    await _until(lambda: len(transitions) >= 2)
    await _finish(machine, task)

    assert node.runs == 1
    assert transitions[:2] == [("a", "SUCCESS", "b"), ("b", "SUCCESS", "b")]


async def test_a_stop_during_the_cancel_still_stops_the_run():
    node = _Node()
    machine, _transitions = _machine(node)
    task = asyncio.create_task(machine.run())
    await node.started.wait()

    machine.pause()
    preempt = asyncio.create_task(machine._preempt_node())
    await asyncio.sleep(0)  # the cancel is issued
    machine.stop()
    await asyncio.wait_for(task, timeout=2.0)
    await asyncio.wait_for(preempt, timeout=2.0)

    assert node.runs == 1


@pytest.mark.parametrize("node_type", ["relog", "handle_combat"])
async def test_relog_and_handle_combat_are_never_cancelled(node_type):
    node = _Node()
    machine, transitions = _machine(node, node_type)
    task = asyncio.create_task(machine.run())
    await node.started.wait()

    machine.pause()
    await machine._preempt_node()
    assert node.cancelled == 0

    node.release.set()
    assert await machine.wait_until_parked(1.0) is True
    machine.resume()
    await _until(lambda: machine.state == "b")
    await _finish(machine, task)

    assert node.runs == 1
    assert transitions[0] == ("a", "SUCCESS", "b")


async def test_an_ambient_fight_cancels_the_node_then_runs_it_again(monkeypatch):
    """End to end: the watcher run() starts takes the fight mid-node."""
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
    fights: list[tuple[int, bool]] = []
    node = _Node()
    battling = FakeClient()
    machine, transitions = _machine(node, clients=[battling])

    async def fight(client, _dsl, _watch, number=None):
        fights.append((node.runs, machine.is_paused))
        client.in_battle.return_value = False

    monkeypatch.setattr(combat_runner, "resolve_combat", MagicMock(return_value=(["dsl"], [], [], "test", None)))
    monkeypatch.setattr(combat_runner, "seed_chat_baselines", AsyncMock())
    monkeypatch.setattr(core_fight, "_run_combat", fight)
    monkeypatch.setattr(combat_runner, "poll_combat_drops", AsyncMock(return_value=[]))

    task = asyncio.create_task(machine.run())
    await node.started.wait()
    battling.in_battle.return_value = True
    await _until(lambda: machine.state == "b")
    await _finish(machine, task)

    assert node.cancelled == 1
    assert fights == [(1, True)]
    assert node.runs == 2
    assert transitions[0] == ("a", "SUCCESS", "b")


# ---------------------------------------------------------------------------
# Fresh logins: a relog node spares a player nothing has moved since its login
# ---------------------------------------------------------------------------


async def test_a_relog_node_sees_a_fresh_login_and_any_other_node_forgets_it():
    from types import SimpleNamespace

    player = SimpleNamespace(window_handle=5)
    seen: dict[str, bool] = {}

    async def relog_node(machine, *_args):
        seen["relog"] = machine.is_freshly_logged_in(player)
        return "SUCCESS"

    async def next_node(machine, *_args):
        seen["next"] = machine.is_freshly_logged_in(player)
        return "SUCCESS"

    machine = BotMachine(
        arbiter=Arbiter(), clients=[], config=_config("relog"), node_registry={"relog": relog_node, "done": next_node}
    )
    machine.pause()
    task = asyncio.create_task(machine.run())
    await asyncio.sleep(0)  # a run starts with no fresh logins; this one is held, as recovery holds it
    machine.note_logged_in([5])
    machine.resume()
    await _until(lambda: "next" in seen)
    await _finish(machine, task)

    assert seen == {"relog": True, "next": False}


class _LeasingNode:
    """A node whose first run holds a HOTKEY lease on its client until something takes it."""

    def __init__(self, client):
        self.client = client
        self.runs = 0
        self.holding = asyncio.Event()

    async def __call__(self, machine, _clients, _params):
        self.runs += 1
        if self.runs == 1:
            async with machine.arbiter.acquire(self.client, Owner.HOTKEY, detail="step"):
                self.holding.set()
                await asyncio.sleep(10)
        return "SUCCESS"


async def _take(machine: BotMachine, client, owner: Owner) -> None:
    async with machine.arbiter.acquire(client, owner, detail="taking"):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("owner", [Owner.COMBAT, Owner.RECOVERY])
async def test_a_step_a_fight_or_recovery_takes_runs_its_node_again_without_its_failure_edge(owner):
    """A Preempted reaching the loop is handled as ambient combat's cancel is (Stage 4 of #301)."""
    client = FakeClient()
    node = _LeasingNode(client)
    machine, transitions = _machine(node, clients=[client])
    task = asyncio.create_task(machine.run())
    await node.holding.wait()

    await _take(machine, client, owner)
    await _until(lambda: machine.state == "b")
    await _finish(machine, task)

    assert node.runs == 2
    assert transitions[0] == ("a", "SUCCESS", "b")
    assert "FAILURE" not in {result for _src, result, _dst in transitions}


async def test_a_step_whose_lease_is_revoked_mid_run_is_the_nodes_failure():
    """Only a fight or a recovery taking the client runs the node again: anything else that ends its lease is its failure."""
    client = FakeClient()
    node = _LeasingNode(client)
    machine, transitions = _machine(node, clients=[client])
    task = asyncio.create_task(machine.run())
    await node.holding.wait()

    await machine.arbiter.revoke(client)
    await _until(lambda: bool(transitions))
    await _finish(machine, task)

    assert transitions[0] == ("a", "FAILURE", "b")
    assert node.runs == 1


# --- a node's presses (Stage 5 of #301) -------------------------------------------------------


def _recording_keys(machine: BotMachine, client, *, slow: asyncio.Event | None = None) -> list:
    """Record, for each key *client* is sent, who held it then; with *slow*, the first key waits."""
    seen: list = []

    async def send_key(*_args, **_kwargs):
        lease = machine.arbiter.holder(client)
        seen.append(None if lease is None else (lease.owner, lease.detail))
        if slow is not None and len(seen) == 1:
            slow.set()
            await asyncio.sleep(10)

    client.send_key = AsyncMock(side_effect=send_key)
    return seen


async def test_every_press_a_node_makes_in_a_run_takes_a_lease_for_itself():
    """machine.press_hold, installed by run() for the node's task and those it starts."""
    client = FakeClient()

    async def presses(machine, _clients, _params):
        await game_keys.press(client, GameAction.INTERACT)
        await asyncio.create_task(game_keys.press(client, GameAction.INTERACT))
        assert machine.arbiter.holder(client) is None, "a press's lease outlived it"
        return "SUCCESS"

    machine, _ = _machine(presses, clients=[client])
    seen = _recording_keys(machine, client)
    task = asyncio.create_task(machine.run())
    await _until(lambda: machine.state == "b")
    await _finish(machine, task)

    assert seen == [(Owner.HOTKEY, PRESS), (Owner.HOTKEY, PRESS)]


async def test_a_press_a_fight_takes_runs_its_node_again():
    client = FakeClient()
    pressing = asyncio.Event()
    runs = 0

    async def presses(_machine, _clients, _params):
        nonlocal runs
        runs += 1
        await game_keys.press(client, GameAction.INTERACT)
        return "SUCCESS"

    machine, transitions = _machine(presses, clients=[client])
    seen = _recording_keys(machine, client, slow=pressing)
    task = asyncio.create_task(machine.run())
    await pressing.wait()

    await _take(machine, client, Owner.COMBAT)
    await _until(lambda: machine.state == "b")
    await _finish(machine, task)

    assert runs == 2
    assert transitions[0] == ("a", "SUCCESS", "b")
    assert len(seen) == 2


async def test_a_press_outside_a_run_takes_no_lease():
    """The hold is the run's: nothing is installed for code the run did not start."""
    client = FakeClient()
    machine, _ = _machine(_done_node, clients=[client])
    seen = _recording_keys(machine, client)

    await game_keys.press(client, GameAction.INTERACT)

    assert seen == [None]
