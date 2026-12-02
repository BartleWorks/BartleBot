"""Unit tests for the interact_menu node."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from wizwalker import Keycode

import bartlebot.nodes.interaction.interact_menu as im
from bartlebot.nodes import node_helpers
from tests.conftest import FakeClient, FakeMachine, moves, prompt_at, zone_unreadable_at_first
from tests.node_helper_patches import patch_helper

_MENU_PATH = ["WorldView", "main"]

_PARAMS = {
    "zone": "TestZone",
    "interact_xyz": {"x": 0.0, "y": 0.0, "z": 0.0},
    "reset_xyz": {"x": 1.0, "y": 0.0, "z": 0.0},
    "menu_path": _MENU_PATH,
    "menu_timeout": 0.1,
    "interact_clients": [1],
}


@pytest.fixture(autouse=True)
def _no_prompt_clear_settle(monkeypatch):
    """The node polls reach_prompt at the real POLL_INTERVAL, so the settle at reset_xyz
    would cost every test half a second; it still takes two reads to pass."""
    monkeypatch.setattr(node_helpers, "PROMPT_CLEAR_SETTLE", 0.0)


def _ready_client() -> FakeClient:
    """Client with no stale prompt, whose interact prompt shows at interact_xyz and nowhere else."""
    c = FakeClient()
    prompt_at(c, _PARAMS["interact_xyz"])
    return c


class _Menu:
    """An NPC's menu at interact_xyz, as interact_menu sees it, for each of *clients*.

    Its prompt shows while a client's last move was to interact_xyz and the menu is closed.
    The first *dropped* X presses on each client are lost, as one sent while a window is
    still animating can be. A press that lands opens the menu *slow* seconds later; with
    *keeps_prompt* the prompt stays up while it opens.
    """

    _AT = (_PARAMS["interact_xyz"]["x"], _PARAMS["interact_xyz"]["y"], _PARAMS["interact_xyz"]["z"])

    def __init__(self, *clients, dropped: int = 0, slow: float = 0.0, keeps_prompt: bool = True):
        self._state = {}
        self._keeps_prompt = keeps_prompt
        for c in clients:
            self._state[id(c)] = {"dropped": dropped, "opens_at": None}
            c.send_key.side_effect = self._key_for(c, slow)
            c.is_in_npc_range.side_effect = self._prompt_for(c)

    def _open(self, client) -> bool:
        opens_at = self._state[id(client)]["opens_at"]
        return opens_at is not None and asyncio.get_running_loop().time() >= opens_at

    def _key_for(self, client, slow: float):
        st = self._state[id(client)]

        async def _key(key, _seconds):
            if key != Keycode.X:
                return
            if st["dropped"] > 0:
                st["dropped"] -= 1
            elif st["opens_at"] is None:
                st["opens_at"] = asyncio.get_running_loop().time() + slow

        return _key

    def _prompt_for(self, client):
        st = self._state[id(client)]

        async def _showing() -> bool:
            sent = moves(client)
            if not sent or sent[-1] != self._AT or self._open(client):
                return False
            return self._keeps_prompt or st["opens_at"] is None

        return _showing

    async def _visible(self, client, path) -> bool:
        return path == _MENU_PATH and self._open(client)

    def patch(self):
        """is_visible_by_path, answering for the menu of every client it serves."""
        return patch_helper("is_visible_by_path", side_effect=self._visible)


def _presses(client) -> int:
    return sum(1 for call in client.send_key.call_args_list if call.args[0] == Keycode.X)


async def test_success_menu_appears():
    """Happy path: prompt appears, X pressed, menu visible → SUCCESS."""
    client = FakeClient()
    menu = _Menu(client)

    with patch.object(im, "POLL_INTERVAL", 0), menu.patch():
        result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    # Reset first, whether or not a prompt showed (#152), then the one approach.
    assert [tuple(call.args[0]) for call in client.walk_to.call_args_list] == [(1.0, 0.0, 0.0), (0.0, 0.0, 0.0)]
    assert _presses(client) == 1


async def test_menu_never_appears_fails():
    """Menu path never becomes visible → FAILURE."""
    client = _ready_client()

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", AsyncMock(return_value=False)),
    ):
        result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_prompt_never_appears_fails():
    """NPC prompt never shows after MAX_RETRIES → FAILURE; menu check never reached."""
    client = FakeClient()
    client.is_in_npc_range.return_value = False

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", AsyncMock(return_value=True)),
    ):
        result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    # The first reset, then teleport(interact) + teleport(reset) for each attempt
    assert client.walk_to.call_count == 1 + im.MAX_RETRIES * 2


async def test_wrong_zone_fails():
    """Pre-condition failure: client is not in the expected zone."""
    client = FakeClient()
    client.zone_name.return_value = "WrongZone"

    result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    client.walk_to.assert_not_called()


async def test_a_zone_unreadable_at_first_is_waited_for_not_failed():
    """Just off a loading screen the zone reads None for a moment (#282)."""
    client = FakeClient()
    zone_unreadable_at_first(client, _PARAMS["zone"])

    # No interacting player, so the node succeeds as soon as its zone check passes.
    result = await im.run(FakeMachine(), [client], {**_PARAMS, "interact_clients": []})

    assert result == "SUCCESS"


async def test_one_client_wrong_zone_fails():
    """Pre-condition failure: one of two clients is in the wrong zone."""
    good = FakeClient()
    bad = FakeClient()
    bad.zone_name.return_value = "WrongZone"

    result = await im.run(FakeMachine(), [good, bad], _PARAMS)

    assert result == "FAILURE"
    good.walk_to.assert_not_called()
    bad.walk_to.assert_not_called()


async def test_stale_prompt_cleared():
    """A pre-existing prompt is dismissed via reset_xyz before the interaction loop."""
    client = FakeClient()
    prompt_at(client, _PARAMS["interact_xyz"], initially=True)  # stale on entry

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", AsyncMock(return_value=True)),
    ):
        result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    first_tp, second_tp = client.walk_to.call_args_list[:2]
    assert first_tp.args[0].x == 1.0  # reset_xyz
    assert second_tp.args[0].x == 0.0  # interact_xyz


async def test_prompt_retry_then_success():
    """Prompt times out on first attempt; appears after reset on second attempt → SUCCESS."""
    client = FakeClient()
    reset_visited: list[bool] = []

    async def tracking_teleport(xyz):
        if xyz.x == 1.0:
            reset_visited.append(True)

    client.walk_to.side_effect = tracking_teleport

    async def npc_range():
        # Only at interact_xyz, and only once the client has been reset twice: the
        # reset every run starts with, and the one after the first miss.
        calls = client.walk_to.call_args_list
        return bool(calls) and calls[-1].args[0].x == 0.0 and len(reset_visited) >= 2

    client.is_in_npc_range.side_effect = npc_range

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", AsyncMock(return_value=True)),
    ):
        result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert len(reset_visited) == 2
    assert client.walk_to.call_count == 4  # reset, interact, reset, interact


async def test_interact_clients_subset():
    """Only the specified client interacts; the other is not touched."""
    c1 = FakeClient()
    c2 = FakeClient()
    menu = _Menu(c2)
    params = {**_PARAMS, "interact_clients": [2]}

    with patch.object(im, "POLL_INTERVAL", 0), menu.patch():
        result = await im.run(FakeMachine(), [c1, c2], params)

    assert result == "SUCCESS"
    c1.walk_to.assert_not_called()
    c1.send_key.assert_not_called()
    c2.walk_to.assert_called()
    assert _presses(c2) == 1


async def test_all_clients_filtered_succeeds():
    """interact_clients resolves to empty → SUCCESS immediately, no interaction."""
    client = FakeClient()
    params = {**_PARAMS, "interact_clients": [5]}

    result = await im.run(FakeMachine(), [client], params)

    assert result == "SUCCESS"
    client.walk_to.assert_not_called()
    client.send_key.assert_not_called()


async def test_multiple_clients_both_must_see_menu():
    """Both active clients must have menu_path visible before SUCCESS."""
    c1 = _ready_client()
    c2 = _ready_client()
    seen: list[object] = []

    async def _visible(client, path):
        seen.append(client)
        return len(seen) >= 2

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", side_effect=_visible),
    ):
        result = await im.run(FakeMachine(), [c1, c2], {**_PARAMS, "interact_clients": [1, 2]})

    assert result == "SUCCESS"
    assert len(seen) >= 2


# ---------------------------------------------------------------------------
# Sequential mode
# ---------------------------------------------------------------------------


def _positional_client() -> FakeClient:
    """Client whose interact prompt shows at interact_xyz (x=0) and not at reset_xyz (x=1)."""
    c = FakeClient()
    state = {"at_interact": False}

    async def _teleport(xyz):
        state["at_interact"] = xyz.x == 0.0

    async def _in_range():
        return state["at_interact"]

    c.walk_to.side_effect = _teleport
    c.is_in_npc_range.side_effect = _in_range
    c.at_interact = state
    return c


async def test_sequential_each_client_opens_the_menu_alone():
    """sequential=True: no two clients are in range of the object at the same time."""
    c1, c2 = _positional_client(), _positional_client()
    clients = [c1, c2]
    params = {**_PARAMS, "interact_clients": [1, 2], "sequential": True}
    overlaps: list[bool] = []
    opened: set[int] = set()

    def _bind(client):
        async def _press(key, delay):
            overlaps.append(sum(c.at_interact["at_interact"] for c in clients) > 1)
            opened.add(id(client))

        client.send_key.side_effect = _press

    _bind(c1)
    _bind(c2)

    async def _visible(client, path):
        return id(client) in opened

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch.object(node_helpers, "OBJECT_USE_DELAY", 0),
        patch_helper("is_visible_by_path", side_effect=_visible),
    ):
        result = await im.run(FakeMachine(), clients, params)

    assert result == "SUCCESS"
    assert overlaps == [False, False]


async def test_sequential_menu_never_appears_reports_that_client():
    """A client whose menu never opens is reported as unfinished, not as a missing prompt."""
    client = _positional_client()
    machine = FakeMachine()
    params = {**_PARAMS, "sequential": True}

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch.object(node_helpers, "OBJECT_USE_DELAY", 0),
        patch_helper("is_visible_by_path", AsyncMock(return_value=False)),
    ):
        result = await im.run(machine, [client], params)

    assert result == "FAILURE"
    assert any("menu path not visible" in msg for msg, _ in machine.logs)
    assert not any("interact prompt never appeared" in msg for msg, _ in machine.logs)


async def test_sequential_prompt_never_appears_reports_that_client():
    """A client that never gets the prompt is reported as such, with its client number."""
    client = _positional_client()
    client.is_in_npc_range.side_effect = None
    client.is_in_npc_range.return_value = False
    machine = FakeMachine()
    params = {**_PARAMS, "sequential": True}

    with (
        patch.object(im, "POLL_INTERVAL", 0),
        patch.object(node_helpers, "OBJECT_USE_DELAY", 0),
        patch_helper("is_visible_by_path", AsyncMock(return_value=True)),
    ):
        result = await im.run(machine, [client], params)

    assert result == "FAILURE"
    assert any("interact prompt never appeared for client(s) [1]" in msg for msg, _ in machine.logs)


# ---------------------------------------------------------------------------
# A dropped press: X is pressed again while the prompt shows and the menu doesn't
# ---------------------------------------------------------------------------


@pytest.fixture
def _fast_polls():
    """Every poll as fast as the loop goes, so the Safety Delay alone spaces the presses."""
    with patch.object(im, "POLL_INTERVAL", 0), patch_helper("POLL_INTERVAL", 0):
        yield


async def test_a_dropped_press_is_pressed_again_after_the_safety_delay(_fast_polls):
    """One press and a wait used to fail the node when the game dropped it."""
    client = FakeClient()
    menu = _Menu(client, dropped=1)

    with menu.patch():
        result = await im.run(FakeMachine(options={"Safety Delay": 0.03}), [client], {**_PARAMS, "menu_timeout": 0.5})

    assert result == "SUCCESS"
    assert _presses(client) == 2


async def test_a_slow_menu_is_waited_for_without_a_second_press(_fast_polls):
    """X on a menu that is opening may close it, so none goes out before the Safety Delay."""
    client = FakeClient()
    menu = _Menu(client, slow=0.05)

    with menu.patch():
        result = await im.run(FakeMachine(options={"Safety Delay": 0.3}), [client], {**_PARAMS, "menu_timeout": 0.5})

    assert result == "SUCCESS"
    assert _presses(client) == 1


async def test_no_second_press_once_the_prompt_is_gone(_fast_polls):
    """The prompt gone says X landed: a menu slower than the Safety Delay is waited for, never pressed on."""
    client = FakeClient()
    menu = _Menu(client, slow=0.15, keeps_prompt=False)

    with menu.patch():
        result = await im.run(FakeMachine(options={"Safety Delay": 0.02}), [client], {**_PARAMS, "menu_timeout": 0.5})

    assert result == "SUCCESS"
    assert _presses(client) == 1


async def test_a_menu_already_open_is_not_pressed_on(_fast_polls):
    client = _ready_client()

    with patch_helper("is_visible_by_path", AsyncMock(return_value=True)):
        result = await im.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert _presses(client) == 0


# A known flake (#368): fails under -n auto load, and passes alone.
# See tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_presses_stop_at_menu_timeout(_fast_polls):
    client = FakeClient()
    menu = _Menu(client, dropped=100)
    machine = FakeMachine(options={"Safety Delay": 0.05})

    with menu.patch():
        result = await im.run(machine, [client], {**_PARAMS, "menu_timeout": 0.2})

    assert result == "FAILURE"
    assert 1 < _presses(client) <= 4  # 0.2 s of presses 0.05 s apart
    assert any("menu path not visible" in msg for msg, _ in machine.logs)


async def test_sequential_a_dropped_press_is_pressed_again(_fast_polls):
    client = FakeClient()
    menu = _Menu(client, dropped=1)
    params = {**_PARAMS, "sequential": True, "menu_timeout": 0.5}

    with menu.patch(), patch.object(node_helpers, "OBJECT_USE_DELAY", 0):
        result = await im.run(FakeMachine(options={"Safety Delay": 0.03}), [client], params)

    assert result == "SUCCESS"
    assert _presses(client) == 2
