"""BotMachine's ambient dialogue watcher, on core's advance_dialogue (Stage 4 of #301).

It presses only a client whose dialogue is open, under an ``Owner.HOTKEY`` lease, and skips a
client a fight or a relog holds until its next poll. The dialogue is a fake behind core's
helpers; no Wizard101 client is involved.
"""

import asyncio

import pytest
from bartleby.runtime import timing
from bartleby.runtime.actions import helpers
from bartleby.runtime.arbiter import Arbiter, Owner

from bartlebot.bot.machine import BotMachine
from tests.conftest import FakeClient
from tests.node_helper_patches import set_helper


class _Dialogue:
    """Which clients have dialogue open, and the holder of each press made."""

    def __init__(self, arbiter: Arbiter):
        self.arbiter = arbiter
        self.open: set = set()
        self.presses: list = []

    async def is_open(self, client) -> bool:
        return client in self.open

    async def advance(self, client, *, decline: bool = True) -> bool:
        if client not in self.open:
            return False
        holder = self.arbiter.holder(client)
        self.presses.append((client, holder.owner, holder.detail))
        self.open.discard(client)
        return True


@pytest.fixture
def machine(monkeypatch):
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(timing, "DIALOG_FAST_POLL_INTERVAL", 0.001)
    return BotMachine(
        arbiter=Arbiter(),
        clients=[FakeClient(), FakeClient()],
        config={"initial": "a", "states": [{"id": "a", "node_type": "x", "params": {}}], "transitions": []},
        node_registry={},
    )


@pytest.fixture
def dialogue(machine, monkeypatch) -> _Dialogue:
    fake = _Dialogue(machine.arbiter)
    monkeypatch.setattr(helpers, "_dialogue_open", fake.is_open)
    monkeypatch.setattr(helpers.node_helpers, "advance_dialog_once", fake.advance)
    return fake


async def _until(predicate, timeout: float = 2.0) -> None:
    async def _wait():
        while not predicate():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_wait(), timeout)


async def _watching(machine: BotMachine) -> asyncio.Task:
    return asyncio.create_task(machine._ambient_dialog_watcher())


async def _stop(machine: BotMachine, task: asyncio.Task) -> None:
    machine.stop()
    await asyncio.wait_for(task, 2.0)


async def test_open_dialogue_is_pressed_under_a_hotkey_lease(machine, dialogue):
    talker, _quiet = machine.clients
    dialogue.open.add(talker)
    task = await _watching(machine)
    await _until(lambda: dialogue.presses)
    await _stop(machine, task)

    assert dialogue.presses == [(talker, Owner.HOTKEY, "dialogue")]
    assert machine._ambient_dialog_last_seen > 0, "a press switches the watcher to its fast poll"


async def test_a_client_a_fight_holds_is_skipped_until_it_is_let_go(machine, dialogue):
    fighter, _other = machine.clients
    dialogue.open.add(fighter)
    casting, done = asyncio.Event(), asyncio.Event()

    async def round_():
        async with machine.arbiter.acquire(fighter, Owner.COMBAT, detail="casting"):
            casting.set()
            await done.wait()

    round_task = asyncio.create_task(round_())
    await casting.wait()
    task = await _watching(machine)
    await asyncio.sleep(0.05)
    assert dialogue.presses == [], "never waited for, never pressed through the fight's lease"

    done.set()
    await round_task
    await _until(lambda: dialogue.presses)
    await _stop(machine, task)
    assert dialogue.presses == [(fighter, Owner.HOTKEY, "dialogue")]


async def test_a_client_a_relog_holds_is_skipped(machine, dialogue):
    relogging, other = machine.clients
    dialogue.open.update({relogging, other})
    holding, done = asyncio.Event(), asyncio.Event()

    async def relog():
        async with machine.arbiter.acquire(relogging, Owner.RECOVERY, detail="relog"):
            holding.set()
            await done.wait()

    relog_task = asyncio.create_task(relog())
    await holding.wait()
    task = await _watching(machine)
    await _until(lambda: dialogue.presses)
    await asyncio.sleep(0.02)
    await _stop(machine, task)
    done.set()
    await relog_task

    assert [client for client, _owner, _detail in dialogue.presses] == [other]


async def test_nothing_is_pressed_while_the_run_is_paused(machine, dialogue):
    dialogue.open.update(machine.clients)
    machine.pause()
    task = await _watching(machine)
    await asyncio.sleep(0.03)
    pressed = list(dialogue.presses)
    await _stop(machine, task)

    assert pressed == []
