"""Unit tests for enter_zone_via_list: the step runner behind a planned list or gate step.

Not a node in the library since #36 -- every caller hands it a row it resolved itself, which
is what these params are.
"""

import asyncio
import contextlib
from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.paths import MESSAGE_BOX_CAPTION_PATH
from wizwalker import Keycode

import bartlebot.nodes.zone_entry.enter_zone_via_list as evl
from tests.conftest import FakeClient, FakeMachine, prompt_at
from tests.node_helper_patches import patch_helper, set_helper

_PARAMS = {
    "zone": "TestZone",
    "to_zone": "DestZone",
    "interact_xyz": {"x": 0.0, "y": 0.0, "z": 0.0},
    "reset_xyz": {"x": 1.0, "y": 0.0, "z": 0.0},
    "zone_list_entry": "Krokotopia",
}

_X = "X"
_NEXT = tuple(evl.UNIVERSE_NEXT_PAGE)
_TELEPORT = tuple(evl.UNIVERSE_TELEPORT_BUTTON)
_CANCEL = tuple(evl.UNIVERSE_CANCEL_BUTTON)


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    """Short ceilings, so a list that never answers gives up quickly.

    A cancel retries until WINDOW_CLOSE_TIMEOUT, and the X presses and the Next and Teleport
    clicks until TRIGGER_TIMEOUT. Resends are spaced by the Safety Delay, FakeMachine's 10 ms,
    floored at POLL_INTERVAL, cut here from 250 ms to match.
    """
    set_helper(monkeypatch, "WINDOW_CLOSE_TIMEOUT", 0.05)
    set_helper(monkeypatch, "WINDOW_CLOSE_RETRY_INTERVAL", 0.01)
    set_helper(monkeypatch, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(evl, "POLL_INTERVAL", 0)
    monkeypatch.setattr(evl, "TRIGGER_TIMEOUT", 0.3)
    monkeypatch.setattr(evl, "ZONE_CHANGE_TIMEOUT", 0.1)


class _ZoneList:
    """One client's zone list as the node sees it.

    It opens on an X press, shows `pages` of four rows, turns to the next on Next and wraps
    around, and closes on Teleport or Cancel. `lost` maps a send (`_X`, or a button's path as a
    tuple) to how many of them the game drops, as it drops one sent while a window is still
    animating open. A Teleport that lands closes the list `slow` seconds later, or with
    `raises_prompt` brings up the instance prompt in front of it instead. `grayed` buttons
    refuse their clicks, as click_by_path does for a missing or grayed window.

    The Teleport button reads visible exactly while the list is open, and nothing else does.
    """

    def __init__(
        self,
        client: FakeClient,
        *pages: list[str],
        is_open=False,
        lost: dict | None = None,
        slow: float = 0.0,
        raises_prompt=False,
        grayed=(),
        on_teleport=None,
    ):
        self.client = client
        self.pages = [list(p) + [""] * (4 - len(p)) for p in (pages or (["Krokotopia"],))]
        self.page = 0
        self.is_open = is_open
        self.closes_at: float | None = None
        self.lost = dict(lost or {})
        self.slow = slow
        self.raises_prompt = raises_prompt
        self.grayed = {tuple(g) for g in grayed}
        self.on_teleport = on_teleport
        self.caption = ""
        self.sent: list = []
        client.send_key.side_effect = self._key

    def _lose(self, what) -> bool:
        if self.lost.get(what, 0) > 0:
            self.lost[what] -= 1
            return True
        return False

    def open_now(self) -> bool:
        if self.closes_at is not None and asyncio.get_running_loop().time() >= self.closes_at:
            self.is_open, self.closes_at = False, None
        return self.is_open

    async def _key(self, key, _seconds):
        if key == Keycode.X:
            self.sent.append(_X)
            if not self._lose(_X):
                self.is_open = True

    def visible(self, path) -> bool:
        if path in (evl.UNIVERSE_TELEPORT_BUTTON, evl.UNIVERSE_LIST_PATH):
            return self.open_now()
        return False  # no dialog, nothing else on screen

    def text(self, path) -> str:
        if path == MESSAGE_BOX_CAPTION_PATH:
            return self.caption
        if self.open_now():
            for i in range(4):
                if path == evl.universe_zone_option_path(i):
                    return self.pages[self.page][i]
        return ""

    def click(self, path) -> bool:
        key = tuple(path)
        if key in self.grayed:
            return False
        self.sent.append(key)
        if self._lose(key):
            return True
        if key == _NEXT:
            self.page = (self.page + 1) % len(self.pages)
        elif key == _TELEPORT:
            if self.raises_prompt:
                self.caption = "You will lose all progress in this dungeon"
            else:
                self.closes_at = asyncio.get_running_loop().time() + self.slow
            if self.on_teleport is not None:
                self.on_teleport()
        elif key == _CANCEL:
            self.is_open = False
        return True

    def count(self, what) -> int:
        return self.sent.count(what)


@contextlib.contextmanager
def _screens(*lists: _ZoneList):
    """Patch the UI reads and clicks through to each client's own list."""
    by_client = {id(z.client): z for z in lists}

    async def visible(client, path):
        return by_client[id(client)].visible(path)

    async def text(client, path):
        return by_client[id(client)].text(path)

    async def click(client, path):
        return by_client[id(client)].click(path)

    with (
        patch_helper("is_visible_by_path", AsyncMock(side_effect=visible)),
        patch_helper("get_text_by_path", AsyncMock(side_effect=text)),
        patch_helper("click_by_path", AsyncMock(side_effect=click)),
    ):
        yield


def _ready_client(zone: str = "TestZone") -> FakeClient:
    """Client with no stale prompt, whose interact prompt shows at interact_xyz and nowhere else."""
    c = FakeClient()
    c.zone_name.return_value = zone
    prompt_at(c, _PARAMS["interact_xyz"])
    return c


def _arriving_client() -> FakeClient:
    """A ready client that reads From Zone at the zone check and DestZone after."""
    c = _ready_client()
    c.zone_name.side_effect = ["TestZone", "DestZone"]
    return c


async def test_a_cancel_is_clicked_again_until_the_list_is_gone():
    """Cancel is only sent on a failing path, but a list left up is on screen for the next turn."""
    client = FakeClient()
    screen = _ZoneList(client, is_open=True, lost={_CANCEL: 2})

    with _screens(screen):
        await evl._cancel_list(client)

    assert screen.count(_CANCEL) == 3


async def test_wrong_zone_fails():
    """Zone check: client not in expected zone → FAILURE before any teleport."""
    client = FakeClient()
    client.zone_name.return_value = "WrongZone"

    result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    client.walk_to.assert_not_called()


async def test_success_entry_on_first_page():
    """Happy path: X opens the list, the entry is on page 1, Teleport → SUCCESS."""
    client = _arriving_client()
    screen = _ZoneList(client, ["Krokotopia"])

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.sent == [_X, tuple(evl.universe_zone_option_path(0)), _TELEPORT]


async def test_a_zone_unreadable_at_first_is_waited_for_not_failed():
    """Just off a loading screen the zone reads None for a moment (#282)."""
    client = _ready_client()
    client.zone_name.side_effect = [None, "TestZone", "DestZone"]

    with _screens(_ZoneList(client)):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"


async def test_success_entry_on_second_page():
    """Entry not on page 1; after one page turn it appears on page 2 → SUCCESS."""
    client = _arriving_client()
    screen = _ZoneList(client, ["Wizard City", "Marleybone", "Mooshu", "Dragonspyre"], ["Krokotopia"])

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_NEXT) == 1


async def test_fuzzy_match_partial_name():
    """Entry 'Krokotopia' matches list text 'Krokotopian Oasis' via substring containment."""
    client = _arriving_client()

    with _screens(_ZoneList(client, ["Krokotopian Oasis"])):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"


async def test_an_exact_match_on_a_later_page_beats_a_fuzzy_hit_on_an_earlier_one():
    """ "Inner Athanor" must not select "Outer Athanor" just because it scores 0.77 on the fuzzy
    ratio (Empyrea's real list: both are real, distinct zones on the same network). The
    substring-only first pass has to reach the later page before any fuzzy match is allowed
    to fire, or the false positive on page 1 wins before page 2 is ever read."""
    client = _arriving_client()
    screen = _ZoneList(client, ["Outer Athanor"], ["Inner Athanor"])

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], {**_PARAMS, "zone_list_entry": "Inner Athanor"})

    assert result == "SUCCESS"
    clicks = [s for s in screen.sent if s != _X]
    # The first click must be Next (page 1's false-positive-shaped entry was never clicked);
    # the option-0 click (page 2's real match) comes after it.
    assert clicks[:2] == [_NEXT, tuple(evl.universe_zone_option_path(0))]


def test_substring_match_rejects_the_paired_qualifier_that_fuzzy_match_would_accept():
    """Documents the bug directly: "outer athanor" scores 0.77 on _fuzzy_match's own 0.75
    threshold against a query for "inner athanor" — no threshold separates that from a real
    near-duplicate spelling, which is why the exact-first pass uses containment only."""
    queries = evl._queries("Inner Athanor", None)

    assert evl._fuzzy_match("Outer Athanor", queries) is True
    assert evl._substring_match("Outer Athanor", queries) is False
    assert evl._substring_match("Inner Athanor", queries) is True


async def test_circular_detection_fails_when_no_match():
    """Entry absent from all pages; wrap-around detected via repeated page signature → cancel → FAILURE."""
    client = _ready_client()
    screen = _ZoneList(client, ["A", "B", "C", "D"], ["E", "F", "G", "H"])

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    assert _CANCEL in screen.sent
    # Each pass turns both pages once and stops on seeing page 1 again.
    assert screen.count(_NEXT) == 4


async def test_a_list_of_one_page_without_the_entry_cancels_and_fails():
    """Next never changes a list of one page, so it reads as every page seen once Next gives up."""
    client = _ready_client()
    screen = _ZoneList(client, ["A", "A", "A", "A"])

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    assert _CANCEL in screen.sent


async def test_prompt_never_appears_fails():
    """Interact prompt never shows after MAX_RETRIES → FAILURE."""
    client = FakeClient()
    client.is_in_npc_range.return_value = False

    result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    # The first reset, then teleport(interact) + teleport(reset) for each attempt
    assert client.walk_to.call_count == 1 + evl.MAX_RETRIES * 2


async def test_zone_list_never_opens_fails():
    """The prompt shows but every X press is dropped → FAILURE, naming the player."""
    client = _ready_client()
    machine = FakeMachine()
    screen = _ZoneList(client, lost={_X: 1000})

    with _screens(screen):
        result = await evl.run(machine, [client], _PARAMS)

    assert result == "FAILURE"
    assert screen.count(_X) > 1
    assert any("never opened for player(s) [1]" in msg for msg, _ in machine.logs)


async def test_zone_change_timeout_fails():
    """Entry found, teleport clicked, but clients never reach to_zone → FAILURE."""
    client = _ready_client()  # never reaches DestZone

    with _screens(_ZoneList(client)):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_stale_prompt_cleared():
    """Pre-existing prompt is cleared via reset_xyz before the retry loop starts."""
    client = FakeClient()
    prompt_at(client, _PARAMS["interact_xyz"], initially=True)  # stale on node entry
    client.zone_name.side_effect = ["TestZone", "DestZone"]

    with _screens(_ZoneList(client)):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    first_tp = client.walk_to.call_args_list[0]
    assert first_tp.args[0].x == 1.0  # reset_xyz


async def test_resets_before_approaching_even_with_no_prompt_showing_yet():
    """#152: off a World Gate into Outsider's Camp, the spiral door's prompt is not up yet
    when the node starts, and arrives a moment later. An approach straight from the spawn
    point carried it to the Tamed Demox and opened the World Gate list. Every run stands at
    reset_xyz first, so a late prompt appears and clears there instead."""
    client = _arriving_client()

    with _screens(_ZoneList(client)):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert [tuple(call.args[0]) for call in client.walk_to.call_args_list] == [(1.0, 0.0, 0.0), (0.0, 0.0, 0.0)]


# ---------------------------------------------------------------------------
# Resending a dropped press or click
# ---------------------------------------------------------------------------


async def test_a_dropped_x_press_is_pressed_again_until_the_list_opens():
    """One press with a Safety Delay's wait used to fail the node on a dropped press."""
    client = _arriving_client()
    screen = _ZoneList(client, lost={_X: 2})

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_X) == 3


async def test_x_is_not_pressed_when_the_list_is_already_open():
    """A press on an open list would land on it."""
    client = _arriving_client()
    screen = _ZoneList(client, is_open=True)

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_X) == 0


async def test_x_is_not_pressed_again_once_the_prompt_has_gone():
    """A press with the prompt gone lands on whatever stands behind it."""
    client = _ready_client()
    screen = _ZoneList(client, lost={_X: 1000})
    real_press = screen._key

    async def press_and_lose_the_prompt(key, seconds):
        await real_press(key, seconds)
        client.is_in_npc_range.side_effect = None
        client.is_in_npc_range.return_value = False

    client.send_key.side_effect = press_and_lose_the_prompt

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
    assert screen.count(_X) == 1


async def test_a_dropped_next_click_is_clicked_again_until_the_page_turns():
    """An unchanged page read as every page seen, failing on a page never turned to."""
    client = _arriving_client()
    screen = _ZoneList(client, ["Wizard City"], ["Krokotopia"], lost={_NEXT: 2})

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_NEXT) == 3


async def test_a_row_that_cannot_be_clicked_is_not_counted_as_selected():
    """click_by_path's False means nothing was clicked; Teleport would teleport nowhere."""
    client = _ready_client()
    machine = FakeMachine()
    screen = _ZoneList(client, grayed=[evl.universe_zone_option_path(0)])

    with _screens(screen):
        result = await evl.run(machine, [client], _PARAMS)

    assert result == "FAILURE"
    assert _TELEPORT not in screen.sent
    assert _CANCEL in screen.sent


async def test_a_dropped_teleport_click_is_clicked_again():
    """A dropped click used to cost the whole zone-change wait, then recovery."""
    client = _arriving_client()
    screen = _ZoneList(client, lost={_TELEPORT: 2})

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_TELEPORT) == 3


async def test_a_slow_teleport_is_waited_for_without_a_second_click():
    """A click that landed is seen before another goes out on top of it."""
    client = _arriving_client()
    screen = _ZoneList(client, slow=0.05)

    with _screens(screen):
        result = await evl.run(FakeMachine(options={"Safety Delay": 0.2}), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_TELEPORT) == 1


async def test_teleport_is_not_clicked_again_under_the_instance_prompt():
    """From inside a dungeon the exit prompt comes up over a list that is still open."""
    client = _arriving_client()
    screen = _ZoneList(client, raises_prompt=True)
    answer = AsyncMock(return_value=None)

    with _screens(screen), patch_helper("answer_instance_prompts", answer):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert screen.count(_TELEPORT) == 1
    answer.assert_awaited_once()


async def test_a_teleport_that_never_takes_cancels_the_list_and_fails():
    machine = FakeMachine()
    client = _ready_client()
    screen = _ZoneList(client, lost={_TELEPORT: 1000})
    arrival = AsyncMock(return_value=None)

    with _screens(screen), patch_helper("wait_for_zone_with_recovery", arrival):
        result = await evl.run(machine, [client], _PARAMS)

    assert result == "FAILURE"
    assert screen.count(_TELEPORT) > 1
    assert _CANCEL in screen.sent
    arrival.assert_not_awaited()
    assert any("Teleport never took for player(s) [1]" in msg for msg, _ in machine.logs)


async def test_a_teleport_that_never_takes_for_one_player_is_left_to_the_arrival_check():
    """The one that teleported is on its way, and the arrival check can bring the other to it."""
    machine = FakeMachine()
    c1, c2 = _ready_client(), _ready_client()
    took, stuck = _ZoneList(c1), _ZoneList(c2, lost={_TELEPORT: 1000})
    arrival = AsyncMock(return_value=None)

    with _screens(took, stuck), patch_helper("wait_for_zone_with_recovery", arrival):
        result = await evl.run(machine, [c1, c2], _PARAMS)

    assert result == "SUCCESS"
    assert _CANCEL in stuck.sent and _CANCEL not in took.sent
    arrival.assert_awaited_once()
    assert any("player(s) [2]" in msg and "arrival check" in msg for msg, _ in machine.logs)


# ---------------------------------------------------------------------------
# Dungeon exit warning
# ---------------------------------------------------------------------------


async def test_instance_prompt_is_answered_after_the_teleport_click():
    """Using a zone list from inside a dungeon raises the exit prompt, which holds the port.

    Blocking on the answer is safe here only because what follows waits on the arrival
    zone, which stays true once it happens — unlike an is_loading() wait, which can be
    missed entirely if the node spends the Safety Delay elsewhere first.
    """
    clients = [_arriving_client(), _arriving_client()]
    answer = AsyncMock(return_value=None)

    with _screens(*[_ZoneList(c) for c in clients]), patch_helper("answer_instance_prompts", answer):
        result = await evl.run(FakeMachine(), clients, _PARAMS)

    assert result == "SUCCESS"
    answer.assert_awaited_once()
    assert answer.await_args[0][0] == clients


async def test_a_refused_teleport_fails_instead_of_waiting_for_a_zone_change():
    """A gauntlet will not let anyone change areas, so the arrival wait cannot succeed."""
    from bartleby.runtime.game import dialog_captions

    client = _ready_client()
    machine = FakeMachine()

    with (
        _screens(_ZoneList(client)),
        patch_helper("answer_instance_prompts", AsyncMock(return_value=dialog_captions.GAUNTLET_NO_ZONE_CHANGE)),
    ):
        result = await evl.run(machine, [client], _PARAMS)

    assert result == "FAILURE"
    assert any("in a Gauntlet" in msg or "gauntlet" in msg for msg, _lvl in machine.logs)


# ---------------------------------------------------------------------------
# Sequential mode
# ---------------------------------------------------------------------------


def _positional_client() -> FakeClient:
    """Client whose interact prompt shows at interact_xyz (x=0) and not at reset_xyz (x=1)."""
    c = FakeClient()
    state = {"at_interact": False, "gone": False}

    async def _teleport(xyz):
        state["at_interact"] = xyz.x == 0.0

    async def _in_range():
        return state["at_interact"] and not state["gone"]

    async def _zone():
        return "DestZone" if state["gone"] else "TestZone"

    c.walk_to.side_effect = _teleport
    c.is_in_npc_range.side_effect = _in_range
    c.zone_name.side_effect = _zone
    c.state = state
    return c


def _sequential_list(client: FakeClient, *pages, holders=None, clients=None, **kwargs) -> _ZoneList:
    """A list whose Teleport sends the client on its way, recording who held the object when."""

    def leave():
        if holders is not None:
            # The client releases the object here, so exactly one may be mid-turn.
            assert holders.count(clients.index(client)) == 0
            holders.append(clients.index(client))
        client.state["gone"] = True

    return _ZoneList(client, *pages, on_teleport=leave, **kwargs)


@pytest.fixture
def _no_object_use_delay():
    with patch_helper("OBJECT_USE_DELAY", 0):
        yield


@pytest.mark.usefixtures("_no_object_use_delay")
async def test_sequential_each_client_uses_the_list_alone():
    """sequential=True: a client holds the list from its keypress to its Teleport click."""
    c1, c2 = _positional_client(), _positional_client()
    clients = [c1, c2]
    holders: list[int] = []

    with _screens(*[_sequential_list(c, holders=holders, clients=clients) for c in clients]):
        result = await evl.run(FakeMachine(), clients, {**_PARAMS, "sequential": True})

    assert result == "SUCCESS"
    assert holders == [0, 1]  # in order, one at a time


@pytest.mark.usefixtures("_no_object_use_delay")
async def test_sequential_resends_a_dropped_x_press_and_teleport_click():
    """take_turns never reruns a turn, so a dropped send has to be resent inside it."""
    client = _positional_client()
    screen = _sequential_list(client, lost={_X: 1, _TELEPORT: 1})

    with _screens(screen):
        result = await evl.run(FakeMachine(), [client], {**_PARAMS, "sequential": True})

    assert result == "SUCCESS"
    assert screen.count(_X) == 2
    assert screen.count(_TELEPORT) == 2


@pytest.mark.usefixtures("_no_object_use_delay")
async def test_sequential_teleport_that_never_takes_cancels_the_list():
    client = _positional_client()
    machine = FakeMachine()
    screen = _sequential_list(client, lost={_TELEPORT: 1000})

    with _screens(screen):
        result = await evl.run(machine, [client], {**_PARAMS, "sequential": True})

    assert result == "FAILURE"
    assert _CANCEL in screen.sent
    assert any("could not open the zone list or select" in msg for msg, _ in machine.logs)


@pytest.mark.usefixtures("_no_object_use_delay")
async def test_sequential_entry_not_found_cancels_and_fails():
    """A client that cannot find its entry cancels the list rather than leaving it open."""
    client = _positional_client()
    machine = FakeMachine()
    screen = _sequential_list(client, ["Wizard City"])

    with _screens(screen), patch.object(evl, "_MAX_PAGES", 2):
        result = await evl.run(machine, [client], {**_PARAMS, "sequential": True})

    assert result == "FAILURE"
    assert _CANCEL in screen.sent
    assert any("could not open the zone list or select" in msg for msg, _ in machine.logs)


@pytest.mark.usefixtures("_no_object_use_delay")
async def test_sequential_prompt_never_appears_fails():
    """A client that never gets the prompt is named, and the list is never opened."""
    client = _positional_client()
    client.is_in_npc_range.side_effect = None
    client.is_in_npc_range.return_value = False
    machine = FakeMachine()
    screen = _sequential_list(client)

    with _screens(screen):
        result = await evl.run(machine, [client], {**_PARAMS, "sequential": True})

    assert result == "FAILURE"
    assert screen.sent == []
    assert any("interact prompt never appeared for client(s) [1]" in msg for msg, _ in machine.logs)


@pytest.mark.usefixtures("_no_object_use_delay")
async def test_sequential_turn_that_fails_for_one_client_is_left_to_the_arrival_check():
    """One player's failed turn is not the group's: the one that teleported is already on its way,
    so the arrival check -- not the turn -- decides, and the player left behind is named."""
    c1, c2 = _positional_client(), _positional_client()
    c2.is_in_npc_range.side_effect = None
    c2.is_in_npc_range.return_value = False  # never gets the prompt
    machine = FakeMachine()
    arrival = AsyncMock(return_value=["DestZone", "TestZone"])

    with _screens(_sequential_list(c1), _sequential_list(c2)), patch_helper("wait_for_zone_with_recovery", arrival):
        result = await evl.run(machine, [c1, c2], {**_PARAMS, "sequential": True})

    assert result == "FAILURE"
    arrival.assert_awaited_once()
    assert any("did not use the list" in msg and "[2]" in msg for msg, _ in machine.logs)


# ══════════════════════════════════════════════════════════════════════════════
# Zone List Aliases — the same entry under another locale's spelling
# ══════════════════════════════════════════════════════════════════════════════


def test_queries_dedupes_and_puts_the_primary_entry_first():
    assert evl._queries("Wizard City", ["Sorcelleville", "  wizard city  ", ""]) == [
        "wizard city",
        "sorcelleville",
    ]


def test_queries_survives_a_missing_alias_list():
    assert evl._queries("Krokotopia", None) == ["krokotopia"]


def test_fuzzy_match_hits_on_an_alias_not_just_the_primary():
    queries = evl._queries("Dragonspyre", ["Drachenfels", "Roc du dragon"])

    assert evl._fuzzy_match("Drachenfels", queries) is True
    assert evl._fuzzy_match("Roc du dragon", queries) is True
    assert evl._fuzzy_match("Krokotopia", queries) is False


async def test_alias_is_selected_when_the_list_is_in_another_locale():
    """A German client lists 'Drachenfels'; the English entry alone would never match."""
    client = _arriving_client()
    params = {**_PARAMS, "zone_list_entry": "Dragonspyre", "zone_list_aliases": ["Drachenfels"]}

    with _screens(_ZoneList(client, ["Drachenfels"])):
        result = await evl.run(FakeMachine(), [client], params)

    assert result == "SUCCESS"


async def test_no_aliases_behaves_exactly_as_before():
    """The param is additive: a bot that never sets it must be unaffected."""
    client = _arriving_client()

    # _PARAMS asks for "Krokotopia" and carries no aliases, so the German row must miss.
    # Every page reads the same, so the visited-signature check wraps and gives up.
    with _screens(_ZoneList(client, ["Drachenfels"] * 4)):
        result = await evl.run(FakeMachine(), [client], _PARAMS)

    assert result == "FAILURE"
