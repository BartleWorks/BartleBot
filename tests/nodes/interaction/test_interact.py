"""Unit tests for the interact node."""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.paths import ADVANCE_DIALOG_PATH, DECLINE_QUEST_PATH
from wizwalker import Keycode

import bartlebot.nodes.interaction.interact as ix
import bartlebot.nodes.node_helpers as _nh
from tests.conftest import FakeClient, FakeMachine, moves, zone_unreadable_at_first
from tests.node_helper_patches import patch_helper, set_helper


@pytest.fixture(autouse=True)
def _no_page_settle(monkeypatch):
    set_helper(monkeypatch, "DIALOG_PAGE_SETTLE", 0.0)


@pytest.fixture(autouse=True)
def _no_prompt_clear_settle(monkeypatch):
    """The node polls reach_prompt at the real POLL_INTERVAL, so the settle at reset_xyz
    would cost every test half a second; it still takes two reads to pass."""
    monkeypatch.setattr(_nh, "PROMPT_CLEAR_SETTLE", 0.0)


def _no_offer(visible):
    """*visible*, except that no page is a side quest offer: the DECLINE button never shows.

    Without this a fake answering every path alike would put DECLINE on every page, and
    advance_dialog_once would decline rather than press SPACEBAR.
    """

    async def _fake(c, path):
        if path == DECLINE_QUEST_PATH:
            return False
        return await visible(c, path)

    return _fake


_PARAMS = {
    "zone": "TestZone",
    "interact_xyz": {"x": 0.0, "y": 0.0, "z": 0.0},
    "reset_xyz": {"x": 1.0, "y": 0.0, "z": 0.0},
    "interact_clients": [1],
}


def _ready_client() -> FakeClient:
    """Client with no stale prompt, whose interact prompt shows at interact_xyz and nowhere else.

    X opens no dialogue and clears the prompt, as an object used up does.
    """
    c = FakeClient()
    _Npc(c, pages=0)
    return c


class _Npc:
    """An NPC or object at interact_xyz, as the interact node sees it, for each of *clients*.

    Its prompt shows while a client's last move was to interact_xyz (or before any move, with
    *initially*) and no dialogue is open. The first *dropped* X presses on each client are
    lost, as one sent while a window is still animating can be. A press that lands opens
    *pages* pages of dialogue *slow* seconds later, each closed by SPACEBAR; with no pages it
    opens none, and the prompt clears, unless *stays*.
    """

    _AT = (_PARAMS["interact_xyz"]["x"], _PARAMS["interact_xyz"]["y"], _PARAMS["interact_xyz"]["z"])

    def __init__(
        self,
        *clients,
        dropped: int = 0,
        slow: float = 0.0,
        pages: int = 1,
        stays: bool = False,
        initially: bool = False,
    ):
        self._state = {}
        for c in clients:
            self._state[id(c)] = {"dropped": dropped, "opens_at": None, "pages": pages, "cleared": False}
            c.send_key.side_effect = self._key_for(c, slow, stays)
            c.is_in_npc_range.side_effect = self._prompt_for(c, initially)

    def _dialogue_open(self, client) -> bool:
        st = self._state[id(client)]
        now = asyncio.get_running_loop().time()
        return st["opens_at"] is not None and now >= st["opens_at"] and st["pages"] > 0

    def _key_for(self, client, slow: float, stays: bool):
        st = self._state[id(client)]

        async def _key(key, _seconds):
            if key == Keycode.X:
                if st["dropped"] > 0:
                    st["dropped"] -= 1
                elif st["opens_at"] is None and not st["cleared"]:
                    if st["pages"]:
                        st["opens_at"] = asyncio.get_running_loop().time() + slow
                    else:
                        st["cleared"] = not stays
            elif key == Keycode.SPACEBAR and self._dialogue_open(client):
                st["pages"] -= 1

        return _key

    def _prompt_for(self, client, initially: bool):
        st = self._state[id(client)]

        async def _showing() -> bool:
            sent = moves(client)
            at = sent[-1] == self._AT if sent else initially
            return at and not st["cleared"] and not self._dialogue_open(client)

        return _showing

    async def _visible(self, client, path) -> bool:
        return path == ADVANCE_DIALOG_PATH and id(client) in self._state and self._dialogue_open(client)

    def patch(self):
        """is_visible_by_path, answering for the dialogue of every client this NPC serves."""
        return patch_helper("is_visible_by_path", side_effect=self._visible)


def _presses(client) -> int:
    return sum(1 for call in client.send_key.call_args_list if call.args[0] == Keycode.X)


async def test_success_no_dialog():
    """Happy path: prompt appears, X pressed, no dialogue window but the prompt clears — SUCCESS."""
    client = _ready_client()

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
    ):
        result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    # Reset first, whether or not a prompt showed (#152), then the one approach.
    assert [tuple(call.args[0]) for call in client.walk_to.call_args_list] == [(1.0, 0.0, 0.0), (0.0, 0.0, 0.0)]
    assert _presses(client) == 1


async def test_success_with_dialog():
    """Dialogue appears after X and is advanced with SPACE until dismissed."""
    client = FakeClient()
    npc = _Npc(client)

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("DIALOG_FAST_POLL_INTERVAL", 0),
        npc.patch(),
    ):
        result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert _presses(client) == 1
    assert Keycode.SPACEBAR in [call.args[0] for call in client.send_key.call_args_list]


async def test_success_multiple_clients():
    """Both clients must have their dialogue dismissed before SUCCESS."""
    c1 = FakeClient()
    c2 = FakeClient()
    clients = [c1, c2]
    npc = _Npc(c1, c2)

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("DIALOG_FAST_POLL_INTERVAL", 0),
        npc.patch(),
    ):
        result = await ix.run(FakeMachine(), clients, {**_PARAMS, "interact_clients": [1, 2]})

    assert result == "SUCCESS"
    for c in clients:
        calls = [call.args[0] for call in c.send_key.call_args_list]
        assert Keycode.X in calls
        assert Keycode.SPACEBAR in calls


async def test_prompt_never_appears_fails():
    """FAILURE when the interact prompt never shows after MAX_RETRIES attempts."""
    client = FakeClient()
    client.is_in_npc_range.return_value = False

    with patch.object(ix, "POLL_INTERVAL", 0):
        result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    # The first reset, then teleport(interact) + teleport(reset) for each attempt
    assert client.walk_to.call_count == 1 + ix.MAX_RETRIES * 2


async def test_prompt_retry_then_success():
    """Prompt times out on first attempt; appears after reset on second attempt."""
    client = FakeClient()
    reset_visited: list[bool] = []

    async def tracking_teleport(xyz):
        if xyz.x == 1.0:  # reset_xyz has x=1.0
            reset_visited.append(True)

    client.walk_to.side_effect = tracking_teleport

    async def npc_range():
        # Only at interact_xyz, and only once the client has been reset twice: the
        # reset every run starts with, and the one after the first miss.
        # Gone once X is pressed, as an object used up raises it no more.
        calls = client.walk_to.call_args_list
        at = bool(calls) and calls[-1].args[0].x == 0.0 and len(reset_visited) >= 2
        return at and not client.send_key.called

    client.is_in_npc_range.side_effect = npc_range

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
    ):
        result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert len(reset_visited) == 2
    assert client.walk_to.call_count == 4  # reset, interact, reset, interact


async def test_dialog_timeout_fails():
    """FAILURE when dialogue never clears within DIALOG_TIMEOUT."""
    client = _ready_client()

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch.object(ix, "DIALOG_TIMEOUT", 0.01),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", side_effect=_no_offer(AsyncMock(return_value=True))),
    ):
        result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_wrong_zone_fails():
    """Pre-condition failure: client is not in the expected zone."""
    client = FakeClient()
    client.zone_name.return_value = "WrongZone"

    result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    client.walk_to.assert_not_called()


async def test_a_zone_unreadable_at_first_is_waited_for_not_failed():
    """Just off a loading screen the zone reads None for a moment (#282)."""
    client = FakeClient()
    zone_unreadable_at_first(client, _PARAMS["zone"])

    # No interacting player, so the node succeeds as soon as its zone check passes.
    result = await ix.run(FakeMachine(), [client], {**_PARAMS, "interact_clients": []})

    assert result == "SUCCESS"


async def test_one_client_wrong_zone_fails():
    """Pre-condition failure: one of two clients is in the wrong zone."""
    good = FakeClient()  # zone_name defaults to "TestZone"
    bad = FakeClient()
    bad.zone_name.return_value = "WrongZone"

    result = await ix.run(FakeMachine(), [good, bad], _PARAMS)

    assert result == "FAILURE"
    good.walk_to.assert_not_called()
    bad.walk_to.assert_not_called()


async def test_stale_prompt_cleared_before_interaction():
    """A pre-existing interact prompt is dismissed via reset_xyz before the normal
    interaction loop runs, preventing an accidental interaction with the wrong object."""
    client = FakeClient()
    _Npc(client, pages=0, initially=True)  # stale on entry

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
    ):
        result = await ix.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    # First teleport must be to reset_xyz (x=1.0), second to interact_xyz (x=0.0).
    first_tp, second_tp = client.walk_to.call_args_list[:2]
    assert first_tp.args[0].x == 1.0  # reset_xyz
    assert second_tp.args[0].x == 0.0  # interact_xyz


async def test_all_clients_filtered_out_succeeds():
    """interact_clients=[5] with only 1 client → all filtered, returns SUCCESS immediately."""
    client = FakeClient()
    params = {**_PARAMS, "interact_clients": [5]}

    result = await ix.run(FakeMachine(), [client], params)

    assert result == "SUCCESS"
    client.walk_to.assert_not_called()
    client.send_key.assert_not_called()


async def test_interact_clients_subset():
    """Only the specified client interacts; the other is not touched."""
    c1 = FakeClient()  # should NOT interact
    c2 = _ready_client()  # should interact
    params = {**_PARAMS, "interact_clients": [2]}

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
    ):
        result = await ix.run(FakeMachine(), [c1, c2], params)

    assert result == "SUCCESS"
    c1.walk_to.assert_not_called()
    c1.send_key.assert_not_called()
    c2.walk_to.assert_called()
    assert any(call.args[0] == Keycode.X for call in c2.send_key.call_args_list)


async def test_out_of_range_client_numbers_skipped():
    """Client numbers beyond the connected count are silently skipped."""
    client = _ready_client()
    params = {**_PARAMS, "interact_clients": [1, 99]}

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
    ):
        result = await ix.run(FakeMachine(), [client], params)

    assert result == "SUCCESS"
    assert any(call.args[0] == Keycode.X for call in client.send_key.call_args_list)


async def test_empty_interact_clients_succeeds_immediately():
    """interact_clients=[] means no players interact — returns SUCCESS immediately without interaction."""
    c1 = FakeClient()
    c2 = FakeClient()
    params = {**_PARAMS, "interact_clients": []}

    result = await ix.run(FakeMachine(), [c1, c2], params)

    assert result == "SUCCESS"
    c1.walk_to.assert_not_called()
    c1.send_key.assert_not_called()
    c2.walk_to.assert_not_called()
    c2.send_key.assert_not_called()


async def test_has_dialogue_false_skips_dialogue_wait():
    """has_dialogue=False returns SUCCESS immediately after X, skipping the dialogue phase."""
    client = _ready_client()
    params = {**_PARAMS, "has_dialogue": False}

    with patch.object(ix, "POLL_INTERVAL", 0):
        result = await ix.run(FakeMachine(), [client], params)

    assert result == "SUCCESS"
    assert any(call.args[0] == Keycode.X for call in client.send_key.call_args_list)
    assert not any(call.args[0] == Keycode.SPACEBAR for call in client.send_key.call_args_list)


async def test_has_dialogue_true_explicit_behaves_as_default():
    """has_dialogue=True (explicit) is identical to the default — dialogue phase runs normally."""
    client = FakeClient()
    npc = _Npc(client)
    params = {**_PARAMS, "has_dialogue": True}

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("DIALOG_FAST_POLL_INTERVAL", 0),
        npc.patch(),
    ):
        result = await ix.run(FakeMachine(), [client], params)

    assert result == "SUCCESS"
    assert Keycode.SPACEBAR in [call.args[0] for call in client.send_key.call_args_list]  # dialogue phase ran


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


async def test_sequential_each_client_interacts_alone():
    """sequential=True: clients press X one at a time, never both in range at once."""
    c1, c2 = _positional_client(), _positional_client()
    clients = [c1, c2]
    params = {**_PARAMS, "interact_clients": [1, 2], "has_dialogue": False, "sequential": True}
    overlaps: list[bool] = []

    async def _record_overlap(key, delay):
        # Called on each X press: every other client must be parked at reset by then.
        overlaps.append(sum(c.at_interact["at_interact"] for c in clients) > 1)

    c1.send_key.side_effect = _record_overlap
    c2.send_key.side_effect = _record_overlap

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch.object(_nh, "OBJECT_USE_DELAY", 0),
    ):
        result = await ix.run(FakeMachine(), clients, params)

    assert result == "SUCCESS"
    assert overlaps == [False, False]
    assert c1.at_interact["at_interact"] is False  # parked again after its turn
    assert c2.at_interact["at_interact"] is False


async def test_sequential_advances_dialogue_per_client():
    """Each client's dialogue is advanced during its own turn, not after everyone has pressed X."""
    c1, c2 = _positional_client(), _positional_client()
    params = {**_PARAMS, "interact_clients": [1, 2], "sequential": True}
    dialog_open: dict[int, bool] = {}
    order: list[int] = []

    async def _visible(c, path):
        return dialog_open.get(id(c), False)

    def _bind(client, number):
        async def _key(key, delay):
            if key == Keycode.X:
                assert not any(dialog_open.values()), "a previous client was still in dialogue"
                dialog_open[id(client)] = True
                order.append(number)
            elif key == Keycode.SPACEBAR:
                dialog_open[id(client)] = False

        client.send_key.side_effect = _key

    _bind(c1, 1)
    _bind(c2, 2)

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("DIALOG_FAST_POLL_INTERVAL", 0),
        patch.object(_nh, "OBJECT_USE_DELAY", 0),
        patch_helper("is_visible_by_path", side_effect=_no_offer(_visible)),
    ):
        result = await ix.run(FakeMachine(), [c1, c2], params)

    assert result == "SUCCESS"
    assert order == [1, 2]


async def test_sequential_prompt_never_appears_fails():
    """FAILURE naming the client that never got the prompt, not a generic retry message."""
    good = _positional_client()
    bad = _positional_client()
    bad.is_in_npc_range.side_effect = None
    bad.is_in_npc_range.return_value = False
    machine = FakeMachine()
    params = {**_PARAMS, "interact_clients": [1, 2], "has_dialogue": False, "sequential": True}

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch.object(_nh, "OBJECT_USE_DELAY", 0),
    ):
        result = await ix.run(machine, [good, bad], params)

    assert result == "FAILURE"
    assert any("client(s) [2]" in msg for msg, _ in machine.logs)


async def test_sequential_respects_interact_clients_subset():
    """Only the selected client takes a turn; the other is never moved."""
    c1, c2 = FakeClient(), _positional_client()
    params = {**_PARAMS, "interact_clients": [2], "has_dialogue": False, "sequential": True}

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch.object(_nh, "OBJECT_USE_DELAY", 0),
    ):
        result = await ix.run(FakeMachine(), [c1, c2], params)

    assert result == "SUCCESS"
    c1.walk_to.assert_not_called()
    c1.send_key.assert_not_called()
    c2.send_key.assert_called()


async def test_sequential_wrong_zone_still_fails_first():
    """The zone pre-condition runs before sequential mode gets a chance to move anybody."""
    client = _positional_client()
    client.zone_name.return_value = "WrongZone"
    params = {**_PARAMS, "sequential": True}

    result = await ix.run(FakeMachine(), [client], params)

    assert result == "FAILURE"
    client.walk_to.assert_not_called()


async def test_late_dialog_caught_within_safety_window():
    """Dialog appearing after several polls (but before safety_delay expires) is caught and advanced."""
    client = _ready_client()
    call_count = 0

    async def _late_visible(c, path):
        nonlocal call_count
        call_count += 1
        # Each call takes real time so elapsed accumulates; dialog appears on 3rd poll.
        await asyncio.sleep(0.007)
        return call_count == 3

    machine = FakeMachine(options={"Safety Delay": 0.05})

    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("is_visible_by_path", side_effect=_no_offer(_late_visible)),
    ):
        result = await ix.run(machine, [client], _PARAMS)

    assert result == "SUCCESS"


# ---------------------------------------------------------------------------
# Animation Delay — additive on top of the resolved Safety Delay, before the first window only
# ---------------------------------------------------------------------------


def _capture_quiet(monkeypatch) -> list[tuple[float, float]]:
    """Record (quiet period, first-window wait) for each advance_dialogue_until_clear call."""
    seen: list[tuple[float, float]] = []

    async def _fake(clients, safety_delay, timeout, first_wait=None):
        seen.append((safety_delay, first_wait))
        return True

    set_helper(monkeypatch, "advance_dialogue_until_clear", _fake)
    return seen


async def test_animation_delay_is_added_to_the_wait_for_the_first_window_only(monkeypatch):
    """The two waits measure different things, so the first window's wait covers both; the
    animation plays once, so the wait after the last page is the Safety Delay alone."""
    seen = _capture_quiet(monkeypatch)
    client = _ready_client()

    with patch.object(ix, "POLL_INTERVAL", 0), patch_helper("POLL_INTERVAL", 0):
        result = await ix.run(
            FakeMachine(options={"Safety Delay": 3.0}),
            [client],
            {**_PARAMS, "animation_delay": 2.0},
        )

    assert result == "SUCCESS"
    assert seen == [(3.0, 5.0)]


async def test_no_animation_delay_leaves_the_quiet_period_at_the_safety_delay(monkeypatch):
    """Zero is the default, and it must not shift a bot that never opts in."""
    seen = _capture_quiet(monkeypatch)
    client = _ready_client()

    with patch.object(ix, "POLL_INTERVAL", 0), patch_helper("POLL_INTERVAL", 0):
        result = await ix.run(FakeMachine(options={"Safety Delay": 3.0}), [client], _PARAMS)

    assert result == "SUCCESS"
    assert seen == [(3.0, 3.0)]


async def test_animation_delay_applies_on_the_sequential_path_too(monkeypatch):
    """Sequential mode advances each client's dialogue itself, and pays the same wait."""
    seen = _capture_quiet(monkeypatch)
    client = _ready_client()

    async def _fake_take_turns(machine, clients, interact_xyz, reset_xyz, safety_delay, turn_fn, **kwargs):
        return [_nh.TurnResult(prompted=True, completed=bool(await turn_fn(c))) for c in clients]

    monkeypatch.setattr(_nh, "take_turns", _fake_take_turns)

    result = await ix.run(
        FakeMachine(options={"Safety Delay": 3.0}),
        [client],
        {**_PARAMS, "sequential": True, "animation_delay": 2.0},
    )

    assert result == "SUCCESS"
    assert seen == [(3.0, 5.0)]


async def test_animation_delay_costs_nothing_when_the_interaction_is_silent(monkeypatch):
    """has_dialogue=False returns before the quiet period is reached at all."""
    seen = _capture_quiet(monkeypatch)
    client = _ready_client()

    with patch.object(ix, "POLL_INTERVAL", 0), patch_helper("POLL_INTERVAL", 0):
        result = await ix.run(
            FakeMachine(options={"Safety Delay": 3.0}),
            [client],
            {**_PARAMS, "has_dialogue": False, "animation_delay": 2.0},
        )

    assert result == "SUCCESS"
    assert seen == []


async def test_the_object_use_delay_param_reaches_take_turns(monkeypatch):
    """The gap between uses was already a take_turns argument; the node now exposes it."""
    captured: dict = {}

    async def _fake_take_turns(machine, clients, interact_xyz, reset_xyz, safety_delay, turn_fn, **kwargs):
        captured.update(kwargs)
        return [_nh.TurnResult(prompted=True, completed=True) for _ in clients]

    monkeypatch.setattr(_nh, "take_turns", _fake_take_turns)

    result = await ix.run(FakeMachine(), [_ready_client()], {**_PARAMS, "sequential": True, "object_use_delay": 9.0})

    assert result == "SUCCESS"
    assert captured["object_use_delay"] == 9.0


async def test_an_unset_object_use_delay_leaves_take_turns_on_its_own_default(monkeypatch):
    """None, not 0.0 — take_turns reads the constant at call time so it stays patchable."""
    captured: dict = {}

    async def _fake_take_turns(machine, clients, interact_xyz, reset_xyz, safety_delay, turn_fn, **kwargs):
        captured.update(kwargs)
        return [_nh.TurnResult(prompted=True, completed=True) for _ in clients]

    monkeypatch.setattr(_nh, "take_turns", _fake_take_turns)

    result = await ix.run(FakeMachine(), [_ready_client()], {**_PARAMS, "sequential": True})

    assert result == "SUCCESS"
    assert captured["object_use_delay"] is None


# ---------------------------------------------------------------------------
# A dropped press: X is pressed again while neither dialogue nor a cleared prompt shows
# ---------------------------------------------------------------------------


@pytest.fixture
def _fast_polls():
    """Every poll as fast as the loop goes, so the Safety Delay alone spaces the presses."""
    with (
        patch.object(ix, "POLL_INTERVAL", 0),
        patch_helper("POLL_INTERVAL", 0),
        patch_helper("DIALOG_FAST_POLL_INTERVAL", 0),
    ):
        yield


async def test_a_dropped_press_is_pressed_again_after_the_safety_delay(_fast_polls):
    """One press and a wait used to report SUCCESS on nothing when the game dropped it."""
    client = FakeClient()
    npc = _Npc(client, dropped=1)

    with npc.patch():
        result = await ix.run(FakeMachine(options={"Safety Delay": 0.05}), [client], _PARAMS)

    assert result == "SUCCESS"
    assert _presses(client) == 2
    assert Keycode.SPACEBAR in [call.args[0] for call in client.send_key.call_args_list]


async def test_slow_dialogue_is_waited_for_without_a_second_press(_fast_polls):
    client = FakeClient()
    npc = _Npc(client, slow=0.03)

    with npc.patch():
        result = await ix.run(FakeMachine(options={"Safety Delay": 0.2}), [client], _PARAMS)

    assert result == "SUCCESS"
    assert _presses(client) == 1


async def test_presses_are_spaced_by_the_animation_delay_too(_fast_polls):
    """A press during an animation could start it over, so none goes out before it can end."""
    client = FakeClient()
    npc = _Npc(client, slow=0.1)

    with npc.patch():
        result = await ix.run(
            FakeMachine(options={"Safety Delay": 0.02}), [client], {**_PARAMS, "animation_delay": 0.2}
        )

    assert result == "SUCCESS"
    assert _presses(client) == 1


# A known flake (#368): fails under -n auto load, and passes alone.
# See tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_a_press_that_never_takes_fails_the_node_after_its_presses(_fast_polls):
    """Neither dialogue nor a cleared prompt: the interaction never happened, so no SUCCESS."""
    client = FakeClient()
    npc = _Npc(client, pages=0, stays=True)
    machine = FakeMachine(options={"Safety Delay": 0.05})

    with npc.patch():
        result = await ix.run(machine, [client], _PARAMS)

    assert result == "FAILURE"
    assert 1 < _presses(client) <= ix.MAX_RETRIES
    assert any(
        "never opened dialogue or cleared the interact prompt for client(s) [1]" in msg and level == logging.WARNING
        for msg, level in machine.logs
    )


# A known flake (#368): fails under -n auto load, and passes alone.
# See tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_only_the_client_whose_press_was_dropped_is_pressed_again(_fast_polls):
    c1, c2 = FakeClient(), FakeClient()
    npc = _Npc(c1)
    npc_dropping = _Npc(c2, dropped=1)

    async def _visible(client, path):
        return await (npc if client is c1 else npc_dropping)._visible(client, path)

    with patch_helper("is_visible_by_path", side_effect=_visible):
        result = await ix.run(
            FakeMachine(options={"Safety Delay": 0.05}), [c1, c2], {**_PARAMS, "interact_clients": [1, 2]}
        )

    assert result == "SUCCESS"
    assert (_presses(c1), _presses(c2)) == (1, 2)


async def test_a_client_whose_press_never_took_fails_after_the_others_dialogue_is_cleared(_fast_polls):
    """Nobody is left mid-dialogue by the failure, which the node's rerun would walk into."""
    talker, stuck = FakeClient(), FakeClient()
    npc = _Npc(talker)
    lever = _Npc(stuck, pages=0, stays=True)
    machine = FakeMachine(options={"Safety Delay": 0.05})

    async def _visible(client, path):
        return await (npc if client is talker else lever)._visible(client, path)

    with patch_helper("is_visible_by_path", side_effect=_visible):
        result = await ix.run(machine, [talker, stuck], {**_PARAMS, "interact_clients": [1, 2]})

    assert result == "FAILURE"
    assert Keycode.SPACEBAR in [call.args[0] for call in talker.send_key.call_args_list]
    assert not npc._dialogue_open(talker)
    assert any("client(s) [2]" in msg for msg, _ in machine.logs)


async def test_a_silent_interaction_is_pressed_once_even_when_its_prompt_stays(_fast_polls):
    """A head that turns again keeps its prompt: a second press would turn it past where it belongs."""
    client = FakeClient()
    _Npc(client, pages=0, stays=True)

    result = await ix.run(FakeMachine(options={"Safety Delay": 0.05}), [client], {**_PARAMS, "has_dialogue": False})

    assert result == "SUCCESS"
    assert _presses(client) == 1


# A known flake (#368): fails under -n auto load, and passes alone.
# See tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_sequential_a_dropped_press_is_pressed_again(_fast_polls):
    client = FakeClient()
    npc = _Npc(client, dropped=1)
    params = {**_PARAMS, "sequential": True}

    with npc.patch(), patch.object(_nh, "OBJECT_USE_DELAY", 0):
        result = await ix.run(FakeMachine(options={"Safety Delay": 0.05}), [client], params)

    assert result == "SUCCESS"
    assert _presses(client) == 2


# A known flake (#368): fails under -n auto load, and passes alone.
# See tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_sequential_a_press_that_never_takes_fails_that_client(_fast_polls):
    client = FakeClient()
    npc = _Npc(client, pages=0, stays=True)
    machine = FakeMachine(options={"Safety Delay": 0.05})
    params = {**_PARAMS, "sequential": True}

    with npc.patch(), patch.object(_nh, "OBJECT_USE_DELAY", 0):
        result = await ix.run(machine, [client], params)

    assert result == "FAILURE"
    assert 1 < _presses(client) <= ix.MAX_RETRIES
    assert any("Client 1: X never opened dialogue" in msg for msg, _ in machine.logs)
    assert any("X never took effect" in msg and "client(s) [1]" in msg for msg, _ in machine.logs)


async def test_sequential_a_silent_interaction_is_pressed_once(_fast_polls):
    client = FakeClient()
    _Npc(client, pages=0, stays=True)
    params = {**_PARAMS, "sequential": True, "has_dialogue": False}

    with patch.object(_nh, "OBJECT_USE_DELAY", 0):
        result = await ix.run(FakeMachine(options={"Safety Delay": 0.05}), [client], params)

    assert result == "SUCCESS"
    assert _presses(client) == 1
