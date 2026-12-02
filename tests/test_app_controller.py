"""The app shell's one arbiter (Stage 2 of #301)."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import bartlebot
from bartlebot.app_controller import AppController

_PACKAGE = Path(bartlebot.__file__).parent


def test_the_app_makes_one_arbiter_and_nothing_else_in_bartlebot_makes_its_own():
    """The run and the authoring tools take the controller's; an Arbiter made anywhere else splits ownership."""
    made = []
    for path in _PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "Arbiter":
                made.append(path.relative_to(_PACKAGE).as_posix())
    assert made == ["app_controller.py"]


# -- each game's own size, before it leaves (Stage 3 of #301) -------------------------------------


class _Controller:
    """The controller's attributes as mocks that record, in one list, the order they were called in."""

    def __init__(self, clients=()) -> None:
        self.calls: list[str] = []
        calls = self.calls

        def recorder(name, result=None):
            async def record(*_args, **_kwargs):
                calls.append(name)
                return result

            return record

        self._authoring = SimpleNamespace(release=recorder("speed back"), shutdown=recorder("speed back"))
        self._resizing = SimpleNamespace(
            give_back=recorder("size back"),
            give_back_all=recorder("sizes back"),
            launch_started=lambda: calls.append("hold"),
            launch_ended=lambda: calls.append("release"),
            run_starting=lambda: calls.append("hold for the run"),
        )
        self._client_manager = SimpleNamespace(
            clients=list(clients),
            unhook_client=recorder("unhook"),
            unhook_all=recorder("unhook all"),
            shutdown=recorder("shutdown", result=[]),
            begin_launch=lambda usernames, _resolution=None: [u for u in usernames if u != "busy"],
            end_launch=lambda _usernames: calls.append("end"),
        )
        self._run = SimpleNamespace(stop_bot=lambda: calls.append("stop"))
        self._window = MagicMock()
        self._disarm_hotkeys = lambda: calls.append("disarm")


async def test_unhooking_a_client_gives_its_size_back_first():
    controller = _Controller(clients=[object()])

    await AppController._unhook_client(controller, 0)

    assert controller.calls == ["speed back", "size back", "unhook"]


async def test_unhooking_every_client_gives_every_size_back_first():
    controller = _Controller()

    await AppController._unhook_all(controller)

    assert controller.calls == ["speed back", "sizes back", "unhook all"]


async def test_quitting_gives_every_size_back_before_the_clients_are_released(qapp):
    controller = _Controller()

    await AppController._release_clients(controller, close_windows=False)

    assert controller.calls == ["stop", "speed back", "sizes back", "shutdown"]


def test_a_launch_holds_resizing_until_it_ends():
    controller = _Controller()

    assert AppController._begin_launch(controller, ["one"]) == ["one"]
    AppController._end_launch(controller, ["one"])

    assert controller.calls == ["hold", "end", "release"]


def test_a_launch_with_nothing_accepted_holds_nothing():
    controller = _Controller()

    assert AppController._begin_launch(controller, ["busy"]) == []

    assert controller.calls == []


def test_a_run_starting_disarms_the_hotkeys_and_holds_resizing():
    controller = _Controller()

    AppController._on_run_starting(controller)

    assert controller.calls == ["disarm", "hold for the run"]
