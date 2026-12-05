"""The run request's reads: an elixir already active (#141), a player in a fight (#203), keys,
and Dblclick Go To Friend on.

The reads are async and what they feed is a blocking dialog, so the run sequence is split
around them: the reads run as a task and the dialogs run from its done callback, outside any task.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bartlebot.bot.schema import BotConfig
from bartlebot.controller import run as run_module
from bartlebot.gui.dialogs import safety_warning_dialog
from bartlebot.nodes.utility import handle_level_scaling
from tests.conftest import FakeClient


def _config(node_type: str) -> BotConfig:
    return BotConfig.model_validate(
        {
            "id": "test-bot",
            "name": "Test Bot",
            "initial": "s0",
            "recovery_state": "s0",
            "states": [{"id": "s0", "node_type": node_type}],
            "transitions": [],
            "options": [{"name": "Level Scaling Players", "type": "player_list", "default": [1, 2]}],
        }
    )


class _Controller:
    """Hosts the run methods under test, with every other pre-run check passing."""

    def __init__(self, node_type: str) -> None:
        from bartlebot.controller.run import Run  # noqa: PLC0415

        for name in (
            "on_run_requested",
            "_on_run_probe_done",
            "_refuse_while_fighting",
            "_refuse_unpressable_keys",
            "_finish_run_request",
        ):
            setattr(self, name, getattr(Run, name).__get__(self))
        self._client_manager = SimpleNamespace(clients=[FakeClient(), FakeClient()])
        self._documents = MagicMock(loaded_config=_config(node_type))
        self._window = None
        self._run_probe = None
        self._bot_task = None
        self._documents.recompose_before_run = lambda: True
        self._check_restricted_zones = lambda: True
        self._check_walking_maps = lambda: True
        self._check_hops = lambda: True
        self._check_player_realms = lambda: True
        self._check_solo = lambda: True
        self._check_variables = lambda: True
        self._confirm_combat = lambda: True
        self._confirm_recovery_gaps = lambda: True
        self.started = 0

    async def _start_bot(self) -> None:
        self.started += 1

    async def settle(self) -> None:
        """Let the read, its done callback and the run task all finish."""
        if self._run_probe is not None:
            await asyncio.wait([self._run_probe])
            await asyncio.sleep(0)
        if self._bot_task is not None:
            await self._bot_task


@pytest.fixture
def dialogs(monkeypatch):
    """Every safety dialog opened: its warnings, and whether a task was running when it blocked."""
    opened = SimpleNamespace(warnings=[], in_task=[], accept=True)

    class FakeDialog:
        def __init__(self, warnings, parent=None):
            opened.warnings.append(warnings)

        def exec(self) -> bool:
            opened.in_task.append(asyncio.current_task() is not None)
            return opened.accept

    monkeypatch.setattr(safety_warning_dialog, "SafetyWarningDialog", FakeDialog)
    return opened


def _elixirs(monkeypatch, result) -> AsyncMock:
    read = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
    monkeypatch.setattr(handle_level_scaling, "players_with_elixir", read)
    return read


async def test_an_elixir_already_active_warns_before_the_run_and_accepting_starts_it(dialogs, monkeypatch):
    read = _elixirs(monkeypatch, [2])
    controller = _Controller("handle_level_scaling")

    controller.on_run_requested()
    await controller.settle()

    assert read.await_args.args[1] == [1, 2]
    assert [w.details for w in dialogs.warnings[0]] == [[("Elixir already active", "Player 2")]]
    assert controller.started == 1


async def test_the_warning_blocks_outside_any_task(dialogs, monkeypatch):
    """A blocking dialog inside a task strands every other task under Python 3.13 (gui/CLAUDE.md)."""
    _elixirs(monkeypatch, [1])
    controller = _Controller("handle_level_scaling")

    controller.on_run_requested()
    await controller.settle()

    assert dialogs.in_task == [False]


async def test_cancelling_the_warning_does_not_start_the_run(dialogs, monkeypatch):
    _elixirs(monkeypatch, [1])
    dialogs.accept = False
    controller = _Controller("handle_level_scaling")

    controller.on_run_requested()
    await controller.settle()

    assert controller.started == 0


async def test_no_elixir_active_starts_the_run_with_no_dialog(dialogs, monkeypatch):
    _elixirs(monkeypatch, [])
    controller = _Controller("handle_level_scaling")

    controller.on_run_requested()
    await controller.settle()

    assert dialogs.warnings == []
    assert controller.started == 1


async def test_a_bot_that_never_level_scales_reads_no_elixir(dialogs, monkeypatch):
    read = _elixirs(monkeypatch, [1])
    controller = _Controller("sleep")

    controller.on_run_requested()
    await controller.settle()

    read.assert_not_awaited()
    assert controller.started == 1


async def test_a_read_that_fails_still_starts_the_run(dialogs, monkeypatch):
    """The warning is advice. A client that cannot be read must not make the bot unrunnable."""
    _elixirs(monkeypatch, RuntimeError("memory read failed"))
    controller = _Controller("handle_level_scaling")

    controller.on_run_requested()
    await controller.settle()

    assert dialogs.warnings == []
    assert controller.started == 1


async def test_a_second_press_during_the_read_does_not_start_two_runs(dialogs, monkeypatch):
    _elixirs(monkeypatch, [])
    controller = _Controller("handle_level_scaling")

    controller.on_run_requested()
    controller.on_run_requested()
    await controller.settle()

    assert controller.started == 1


@pytest.fixture
def refusals(monkeypatch):
    """Every refusal shown: its text, and whether a task was running when it blocked."""
    shown = SimpleNamespace(texts=[], in_task=[])

    class FakeBox:
        @staticmethod
        def warning(_parent, _title, text):
            shown.texts.append(text)
            shown.in_task.append(asyncio.current_task() is not None)

    monkeypatch.setattr(run_module, "QMessageBox", FakeBox)
    return shown


async def test_a_player_in_a_fight_refuses_the_run(dialogs, refusals, monkeypatch):
    read = _elixirs(monkeypatch, [1])
    controller = _Controller("handle_level_scaling")
    controller._client_manager.clients[1].in_battle.return_value = True

    controller.on_run_requested()
    await controller.settle()

    assert controller.started == 0
    assert refusals.in_task == [False]
    assert refusals.texts[0].startswith("Player 2 is in a fight.")
    assert dialogs.warnings == []  # refused before any question is asked
    read.assert_not_awaited()


async def test_nobody_in_a_fight_shows_no_refusal(dialogs, refusals, monkeypatch):
    controller = _Controller("sleep")

    controller.on_run_requested()
    await controller.settle()

    assert refusals.texts == []
    assert controller.started == 1


async def test_a_fight_that_cannot_be_read_does_not_refuse_the_run(dialogs, refusals, monkeypatch):
    controller = _Controller("sleep")
    controller._client_manager.clients[0].in_battle.side_effect = RuntimeError("memory read failed")

    controller.on_run_requested()
    await controller.settle()

    assert refusals.texts == []
    assert controller.started == 1


async def test_an_action_a_player_cannot_have_pressed_refuses_the_run(dialogs, refusals, monkeypatch):
    """Every action BartleBot presses is required, whatever the bot: here a bot that never interacts."""
    from bartleby.runtime.clients import game_keys  # noqa: PLC0415
    from bartleby.runtime.game.key_bindings import PREFIX, Binding, KeyMap  # noqa: PLC0415

    controller = _Controller("sleep")
    keys = [b for b in KeyMap.defaults().bindings if b.action != "NPCInteract"]
    keys.append(Binding("NPCInteract", PREFIX + "ctrl.x"))
    game_keys.use_map(controller._client_manager.clients[1], KeyMap(keys, source="memory"))

    controller.on_run_requested()
    await controller.settle()

    assert controller.started == 0
    assert refusals.in_task == [False]
    assert "Player 2: Interact is on Ctrl+X." in refusals.texts[0]
    assert dialogs.warnings == []


async def test_a_team_run_with_dblclick_go_to_friend_on_warns_before_it_starts(dialogs, monkeypatch):
    """A client started by hand keeps the option, and grouping then fails as "could not find P2"."""
    from bartlebot.clients import run_probe  # noqa: PLC0415

    monkeypatch.setattr(run_probe, "quick_teleport_players", lambda clients: (2,))
    controller = _Controller("sleep")

    controller.on_run_requested()
    await controller.settle()

    assert [w.details[0] for w in dialogs.warnings[0]] == [("Dblclick Go To Friend on", "Player 2")]
    assert dialogs.in_task == [False]
    assert controller.started == 1
