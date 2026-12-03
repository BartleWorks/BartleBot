"""Running games that follow their tiles, during a run down to the run floor (Stages 3 and 6 of #301): ``controller/resizing.py``.

Two kinds of test. Most drive ``Resizing`` against a stand-in view and a stand-in resizer, which
record what they are told. The rest put it on a real ``GameView``, with stand-in game windows
and a resizer that applies at once, so a splitter drag, the resize it asks for and the tile
taking the game back in run end to end, as they do in the app.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future

import pytest
from bartleby.qt.game_embed import client_tile
from bartleby.qt.game_embed.game_view import GameView
from bartleby.runtime.arbiter import Arbiter, Owner
from bartleby.runtime.clients import client_resizer
from bartleby.runtime.clients.tile_slots import TileSlot
from bartleby.runtime.game.game_sizing import required_game_area
from bartleby.runtime.game.tile_layouts import ALL_EQUAL
from bartleby.runtime.launcher import launch_profile
from bartleby.runtime.testing.sim_client import SimClient
from bartleby.shared import game_dpi
from PyQt6.QtCore import QObject, pyqtSignal

from bartlebot.controller import resizing
from bartlebot.controller.resizing import Resizing
from bartlebot.gui.game_embed.game_view_panel import new_game_view
from tests.conftest import FakeClient


class _View(QObject):
    """What ``Resizing`` uses of ``GameView``, recorded."""

    game_size_wanted = pyqtSignal(object, object)
    window_detached = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self.layouts: list[tuple] = []
        self.floors: list[tuple] = []
        self.resizable: frozenset[int] = frozenset()
        self.resized: list[tuple[int, tuple[int, int]]] = []
        self.targets: dict[int, tuple[int, int]] = {}

    def set_layout(self, layout, played=(), *, by_rung=False, grow=True, floor=(), **_kwargs) -> None:
        self.layouts.append((layout, by_rung, grow))
        self.floors.append(tuple(floor))

    def game_targets(self) -> dict[int, tuple[int, int]]:
        return dict(self.targets)

    def set_resizable(self, hwnds) -> None:
        self.resizable = frozenset(hwnds)

    def game_resized(self, hwnd, size) -> None:
        self.resized.append((hwnd, size))

    @property
    def placed(self) -> tuple:
        return self.layouts[-1]


class _Resizer:
    """``ClientResizer``, recording what it is asked, and applying a resize at once when told to."""

    def __init__(self, arbiter, on_resized) -> None:
        self.on_resized = on_resized
        self.asked: list[tuple[int, tuple[int, int]]] = []
        self.prepared: list[list[int]] = []
        self.given_back: list[int] = []
        self.now: list[tuple[int, tuple[int, int]]] = []
        self.forgotten: list[int] = []
        self.stops = 0
        self.applies = False

    def prepare(self, clients) -> None:
        self.prepared.append([c.window_handle for c in clients])

    def resize(self, client, size) -> None:
        self.asked.append((client.window_handle, size))
        if self.applies:
            self.on_resized(client, size)

    async def give_back(self, client) -> None:
        self.given_back.append(client.window_handle)

    async def resize_now(self, client, size) -> None:
        self.now.append((client.window_handle, size))

    async def stop_all(self) -> None:
        self.stops += 1

    async def forget(self, client) -> None:
        self.forgotten.append(client.window_handle)


@pytest.fixture
def setting(monkeypatch):
    """Resize running games, as the test sets it."""
    state = {"on": True}
    monkeypatch.setattr(resizing, "ClientResizer", _Resizer)
    return state


def _resizing(view, clients, setting) -> Resizing:
    return Resizing(view, Arbiter(), lambda: clients, enabled=lambda: setting["on"])


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


# -- with a stand-in view -----------------------------------------------------------------------


def test_on_the_tiles_are_an_equal_grid_by_rung_that_never_grows_a_game(qapp, setting):
    view = _View()

    _resizing(view, [], setting)

    assert view.placed == (ALL_EQUAL, True, False)


def test_off_the_tiles_are_placed_as_they_always_were_and_nothing_is_asked(qapp, setting):
    setting["on"] = False
    view, client = _View(), FakeClient()
    sizing = _resizing(view, [client], setting)

    view.game_size_wanted.emit(client.window_handle, (534, 300))

    assert view.placed == (None, False, True)
    assert sizing.resizer.asked == []


def test_a_size_wanted_is_asked_of_the_resizer_after_every_client_s_scan_starts(qapp, setting):
    view, a, b = _View(), FakeClient(), FakeClient()
    sizing = _resizing(view, [a, b], setting)

    view.game_size_wanted.emit(b.window_handle, (534, 300))

    assert sizing.resizer.prepared == [[a.window_handle, b.window_handle]]
    assert sizing.resizer.asked == [(b.window_handle, (534, 300))]


def test_a_size_wanted_for_a_window_no_client_holds_asks_nothing(qapp, setting):
    view = _View()
    sizing = _resizing(view, [FakeClient()], setting)

    view.game_size_wanted.emit(12345, (534, 300))

    assert sizing.resizer.asked == []


def test_the_resizer_s_answer_goes_to_the_tile(qapp, setting):
    view, client = _View(), FakeClient()
    sizing = _resizing(view, [client], setting)

    sizing.resizer.on_resized(client, (640, 360))

    assert view.resized == [(client.window_handle, (640, 360))]


def test_only_the_hooked_clients_may_be_asked_for_a_size(qapp, setting):
    view, a, b = _View(), FakeClient(), FakeClient()
    sizing = _resizing(view, [a, b], setting)

    sizing.clients_changed([a, b])

    assert view.resizable == {a.window_handle, b.window_handle}


def test_a_run_places_the_tiles_by_rung_with_the_run_floor_and_asks_for_what_its_tiles_want(qapp, setting):
    view, client = _View(), FakeClient()
    sizing = _resizing(view, [client], setting)

    sizing.run_starting()
    view.game_size_wanted.emit(client.window_handle, (854, 480))

    assert view.placed == (ALL_EQUAL, True, False)
    assert view.floors[-1] == resizing.RUN_FLOOR == ((800, 600), (854, 480))
    assert sizing.resizer.asked == [(client.window_handle, (854, 480))]

    sizing.run_ended()

    assert view.placed == (ALL_EQUAL, True, False)
    assert view.floors[-1] == ()


async def test_a_run_starts_with_each_game_brought_straight_to_its_run_target(qapp, setting):
    view, a, b = _View(), FakeClient(), FakeClient()
    sizing = _resizing(view, [a, b], setting)
    sizing.run_starting()
    view.targets = {a.window_handle: (854, 480)}

    await sizing.fit_for_run()

    assert sizing.resizer.now == [(a.window_handle, (854, 480))]
    assert sizing.resizer.given_back == [b.window_handle], "a game with no target keeps its launch size"


async def test_with_resizing_off_a_run_starts_with_every_game_given_back(qapp, setting):
    setting["on"] = False
    view, a = _View(), FakeClient()
    sizing = _resizing(view, [a], setting)
    sizing.run_starting()
    view.targets = {a.window_handle: (854, 480)}

    await sizing.fit_for_run()

    assert sizing.resizer.now == []
    assert sizing.resizer.given_back == [a.window_handle]


async def test_a_relaunch_holds_resizing_from_its_settle_to_its_end(qapp, setting):
    view, client = _View(), FakeClient()
    sizing = _resizing(view, [client], setting)
    sizing.run_starting()

    async with sizing.holding_for_launch():
        assert sizing.resizer.stops == 1, "an apply under way ends before the launch reads the settings"
        view.game_size_wanted.emit(client.window_handle, (854, 480))
        assert sizing.held and view.placed == (None, False, True)

    assert not sizing.held and view.placed == (ALL_EQUAL, True, False)
    assert view.floors[-1] == resizing.RUN_FLOOR
    assert sizing.resizer.asked == []


async def test_a_relaunch_that_fails_still_lets_resizing_go(qapp, setting):
    sizing = _resizing(_View(), [], setting)

    with pytest.raises(RuntimeError):
        async with sizing.holding_for_launch():
            raise RuntimeError("the launch failed")

    assert not sizing.held


async def test_stopping_now_ends_the_waiting_resizes_at_the_next_wait(qapp, setting):
    sizing = _resizing(_View(), [], setting)

    stopping = sizing.stop_now()
    assert sizing.resizer.stops == 0, "nothing runs before the caller's next wait"
    await stopping

    assert sizing.resizer.stops == 1


def test_resizing_is_held_until_the_last_launch_batch_ends(qapp, setting):
    view, client = _View(), FakeClient()
    sizing = _resizing(view, [client], setting)

    sizing.launch_started()
    sizing.launch_started()
    sizing.launch_ended()
    view.game_size_wanted.emit(client.window_handle, (534, 300))

    assert sizing.held and view.placed == (None, False, True)
    assert sizing.resizer.asked == []

    sizing.launch_ended()

    assert not sizing.held and view.placed == (ALL_EQUAL, True, False)


def test_a_launch_during_a_run_holds_resizing(qapp, setting):
    view = _View()
    sizing = _resizing(view, [], setting)

    sizing.run_starting()
    sizing.launch_started()
    sizing.run_ended()

    assert sizing.held and view.placed == (None, False, True)


async def test_a_launch_waits_for_every_resize_under_way(qapp, setting):
    sizing = _resizing(_View(), [], setting)

    await sizing.settle_for_launch()

    assert sizing.resizer.stops == 1


async def test_turning_it_off_gives_every_game_back_and_places_the_tiles_as_before(qapp, setting):
    view, a, b = _View(), FakeClient(), FakeClient()
    sizing = _resizing(view, [a, b], setting)

    setting["on"] = False
    sizing.follow_setting()
    await _settle()

    assert view.placed == (None, False, True)
    assert sizing.resizer.given_back == [a.window_handle, b.window_handle]


async def test_ok_with_the_setting_unchanged_changes_nothing(qapp, setting):
    view = _View()
    sizing = _resizing(view, [FakeClient()], setting)
    placed = len(view.layouts)

    sizing.follow_setting()
    await _settle()

    assert len(view.layouts) == placed
    assert sizing.resizer.given_back == []


def test_turning_it_on_places_the_tiles_by_rung(qapp, setting):
    setting["on"] = False
    view = _View()
    sizing = _resizing(view, [], setting)

    setting["on"] = True
    sizing.follow_setting()

    assert view.placed == (ALL_EQUAL, True, False)


async def test_a_detached_game_is_given_back_its_size(qapp, setting):
    view, a, b = _View(), FakeClient(), FakeClient()
    sizing = _resizing(view, [a, b], setting)

    view.window_detached.emit(b.window_handle)
    await _settle()

    assert sizing.resizer.given_back == [b.window_handle]


async def test_giving_every_game_back_asks_for_each_hooked_client(qapp, setting):
    a, b = FakeClient(), FakeClient()
    sizing = _resizing(_View(), [a, b], setting)

    await sizing.give_back_all()

    assert sizing.resizer.given_back == [a.window_handle, b.window_handle]


# -- on a real game view ------------------------------------------------------------------------


class _Game:
    """``EmbeddedWindow`` with no window behind it, at the size its game runs at."""

    sizes: dict[int, tuple[int, int]] = {}
    is_embedded = True
    input_enabled = True

    def __init__(self, hwnd: int) -> None:
        self.game_size = self.sizes[hwnd]

    def embed(self, parent: int) -> None:
        pass

    def move(self, *args) -> None:
        pass

    def restore(self) -> None:
        self.is_embedded = False

    def focus(self) -> None:
        pass

    def is_focused(self) -> bool:
        return False

    def is_home(self) -> bool:
        return True

    def reembed(self, parent: int, x: int, y: int, width: int, height: int) -> None:
        self.game_size = (width, height)

    def set_input_enabled(self, enabled: bool) -> None:
        self.input_enabled = enabled

    def sync_input(self) -> None:
        pass


class _Pool:
    """``client_tile._refit_pool`` doing a refit's work at once, on the calling thread."""

    def submit(self, fn, *args) -> Future:
        future: Future = Future()
        future.set_result(fn(*args))
        return future


@pytest.fixture
def games(qapp, monkeypatch, setting):
    """A real game view of hooked clients launched at the given sizes, with Resizing on it."""
    monkeypatch.setattr(client_tile, "EmbeddedWindow", _Game)
    monkeypatch.setattr(client_tile, "_refit_pool", _Pool())
    monkeypatch.setattr(game_dpi, "window_is_scaled", lambda hwnd: False)
    monkeypatch.setattr(GameView, "devicePixelRatio", lambda self: 1.0)
    built = []

    def build(launches: list[tuple[int, int]], area=(1920, 971)):
        clients = [FakeClient() for _ in launches]
        _Game.sizes = {client.window_handle: size for client, size in zip(clients, launches)}
        view = new_game_view()
        view._focus_timer.stop()
        qapp.removeEventFilter(view)
        view.setMinimumSize(0, 0)
        view.resize(*area)
        view.sync_tiles(
            [TileSlot(slot=i, hwnd=c.window_handle, label=f"P{i + 1}", player=i) for i, c in enumerate(clients)]
        )
        sizing = _resizing(view, clients, setting)
        sizing.resizer.applies = True
        sizing.clients_changed(clients)
        built.append(view)
        return view, sizing, clients

    yield build
    for view in built:
        view.unembed_all()


def _drag_to(view: GameView, area: tuple[int, int]) -> None:
    """The splitter dragged to *area*, held there until the settle is over."""
    view.resize(*area)
    # A hidden widget's resize event waits for its show.
    view._recompute_geometry()
    view._ask_for_targets()


def _sizes(view: GameView, clients) -> list[tuple[int, int]]:
    tiles = {tile.hwnd: tile for tile in view._tiles.values()}
    return [tiles[client.window_handle].game_size for client in clients]


def test_a_small_tile_shrinks_its_game_and_room_brings_it_back_to_its_launch_size(games):
    view, sizing, clients = games([(746, 420), (746, 420)])

    _drag_to(view, required_game_area((534, 300), 2))
    assert _sizes(view, clients) == [(534, 300), (534, 300)]

    _drag_to(view, (3000, 971))
    assert _sizes(view, clients) == [(746, 420), (746, 420)]
    assert max(size for _hwnd, size in sizing.resizer.asked) == (746, 420)


def test_with_room_to_spare_no_game_is_grown_past_its_launch_size(games):
    view, sizing, clients = games([(640, 360), (640, 360)], area=(3000, 1500))

    _drag_to(view, (3000, 1500))

    assert sizing.resizer.asked == []
    assert _sizes(view, clients) == [(640, 360), (640, 360)]


def test_a_lone_client_is_never_resized(games):
    view, sizing, clients = games([(746, 420)])

    _drag_to(view, (600, 400))

    assert sizing.resizer.asked == []
    assert _sizes(view, clients) == [(746, 420)]


def test_while_on_the_view_s_floor_is_the_grid_at_the_smallest_rung(games):
    view, _sizing, _clients = games([(746, 420), (746, 420)])

    assert (view.minimumWidth(), view.minimumHeight()) == required_game_area((534, 300), 2)


def test_a_run_puts_the_floor_at_the_run_floor_s_grid_so_every_game_shows_whole(games):
    view, sizing, _clients = games([(1280, 720), (1280, 720)])

    sizing.run_starting()

    assert (view.minimumWidth(), view.minimumHeight()) == required_game_area((854, 480), 2)


def test_a_run_of_games_launched_below_the_floor_keeps_the_launch_grid(games):
    view, sizing, _clients = games([(746, 420), (746, 420)])

    sizing.run_starting()

    assert (view.minimumWidth(), view.minimumHeight()) == required_game_area((746, 420), 2)


def test_off_the_floor_and_the_asks_are_today_s(games, setting):
    setting["on"] = False
    view, sizing, clients = games([(746, 420), (746, 420)])

    _drag_to(view, required_game_area((534, 300), 2))

    assert (view.minimumWidth(), view.minimumHeight()) == required_game_area((746, 420), 2)
    assert sizing.resizer.asked == []
    assert _sizes(view, clients) == [(746, 420), (746, 420)]


def test_a_drag_during_a_run_shrinks_each_game_to_its_tile_and_never_below_the_floor(games):
    view, sizing, clients = games([(1280, 720), (1280, 720)])
    sizing.run_starting()

    _drag_to(view, required_game_area((960, 540), 2))
    assert _sizes(view, clients) == [(960, 540), (960, 540)]

    _drag_to(view, required_game_area((534, 300), 2))
    assert _sizes(view, clients) == [(854, 480), (854, 480)]
    assert min(size for _hwnd, size in sizing.resizer.asked) == (854, 480)


def test_a_game_launched_at_the_floor_is_never_resized_during_a_run(games):
    view, sizing, clients = games([(800, 600), (800, 600)])
    sizing.run_starting()

    _drag_to(view, required_game_area((480, 360), 2))

    assert sizing.resizer.asked == []
    assert _sizes(view, clients) == [(800, 600), (800, 600)]


def test_once_the_run_ends_a_game_may_go_below_the_floor_again(games):
    view, sizing, clients = games([(1280, 720), (1280, 720)])
    sizing.run_starting()
    _drag_to(view, required_game_area((534, 300), 2))

    sizing.run_ended()
    _drag_to(view, required_game_area((534, 300), 2))

    assert _sizes(view, clients) == [(534, 300), (534, 300)]


# -- with core's resizer, on SimClient ----------------------------------------------------------


@pytest.mark.parametrize("owner", [Owner.HOTKEY, Owner.COMBAT, Owner.RECOVERY])
async def test_during_a_run_no_resize_applies_while_a_client_is_held_above_it(qapp, monkeypatch, owner):
    """Done when of Stage 6: a press, a fight's round and a relog each go first, and the resize after."""
    monkeypatch.setattr(launch_profile, "capture_game_settings", lambda: 2)
    monkeypatch.setattr(client_resizer, "RESIZE_APPLY_POLL", 0.002)
    view, arbiter = _View(), Arbiter()
    held, other = SimClient(game_size=(1280, 720)), SimClient(game_size=(1280, 720))
    sizing = Resizing(view, arbiter, lambda: [held, other], enabled=lambda: True)
    sizing.run_starting()
    let_go, taken = asyncio.Event(), asyncio.Event()

    async def hold():
        async with arbiter.acquire(held, owner):
            taken.set()
            await let_go.wait()

    holder = asyncio.create_task(hold())
    await taken.wait()
    view.game_size_wanted.emit(held.window_handle, (854, 480))
    for _ in range(50):
        await asyncio.sleep(0.002)
    assert held.game_size == (1280, 720)
    assert not [i for i in held.inputs if i.kind in ("ui_size", "resolution", "pending")]

    let_go.set()
    await holder
    for _ in range(500):
        if held.game_size == (854, 480):
            break
        await asyncio.sleep(0.002)
    assert held.game_size == (854, 480)
    assert view.resized[-1] == (held.window_handle, (854, 480))
