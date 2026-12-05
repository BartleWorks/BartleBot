"""Play Bloop Minigame: the board it reads, the round clock, its steps, and how a game ends."""

import itertools
import math
import time
from unittest.mock import AsyncMock

import pytest
from wizwalker import XYZ, Keycode

from bartlebot.nodes import node_helpers
from bartlebot.nodes.minigames import bloop_game, bloop_planner, play_bloop_minigame
from bartlebot.nodes.minigames.bloop_game import Move, Professor
from bartlebot.nodes.minigames.bloop_planner import Collect, Deposit, Request, Wait
from bartlebot.nodes.minigames.play_bloop_minigame import Board, RoundClock, _Game, board_from, run, snapshot
from tests.conftest import FakeClient, FakeMachine, moves

Y, Z = bloop_game.SLOT_Y, bloop_game.SLOT_Z
SINEK_ONE = "AH-DARK_Monster_ActionOne"  # beaten by Counter
SINEK_TWO = "AH-DARK_Monster_ActionTwo"  # beaten by Swipe
SWIPE_COIN = "AH-DARK-Bloop-Swipe-Coin"


class Entity:
    """An entry of the entity list, at a place the test may change."""

    def __init__(self, gid: int, name: str, at: tuple[float, float, float]):
        self.gid, self.name, self.at = gid, name, at

    async def global_id_full(self):
        return self.gid

    async def object_template(self):
        entity = self

        class _Template:
            async def object_name(self):
                return entity.name

        return _Template()

    async def location(self):
        return XYZ(*self.at)


class World:
    """The entities a FakeClient lists, which a test adds to and takes from."""

    def __init__(self, *entities: tuple[str, tuple[float, float, float]]):
        self.entities: list[Entity] = []
        self._gid = 100
        for name, at in entities:
            self.add(name, at)

    def add(self, name: str, at: tuple[float, float, float]) -> Entity:
        self._gid += 1
        entity = Entity(self._gid, name, at)
        self.entities.append(entity)
        return entity

    def remove(self, name: str) -> None:
        self.entities = [e for e in self.entities if e.name != name]

    def names(self) -> list[str]:
        return [e.name for e in self.entities]


def everyone() -> list[tuple[str, tuple[float, float, float]]]:
    return [(p.value, bloop_game.PROFESSOR_PLACES[p].interact) for p in Professor]


def playing(*more) -> World:
    """A game under way: the ActionGoo, every professor home, and Sinek's next two tokens."""
    return World(
        (bloop_game.RUNNING, (0.0, 0.0, 0.0)),
        *everyone(),
        (SINEK_ONE, (bloop_game.SINEK_SLOT_X[0], Y, Z)),
        (SINEK_TWO, (bloop_game.SINEK_SLOT_X[1], Y, Z)),
        *more,
    )


def client_in(world: World) -> FakeClient:
    client = FakeClient()
    client.zone_name = AsyncMock(return_value="TestZone")
    client.get_base_entity_list = AsyncMock(side_effect=lambda: list(world.entities))
    return client


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """Every wait in the node, short."""
    monkeypatch.setattr(bloop_planner, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(play_bloop_minigame, "PROMPT_WAIT", 0.05)
    monkeypatch.setattr(play_bloop_minigame, "MENU_WAIT", 0.3)
    monkeypatch.setattr(play_bloop_minigame, "TAKE_WAIT", 0.3)
    monkeypatch.setattr(play_bloop_minigame, "PRESS_INTERVAL", 0.05)
    monkeypatch.setattr(play_bloop_minigame, "LOSS_SETTLE", 0.05)
    monkeypatch.setattr(play_bloop_minigame, "ASK_GRACE", 0.2)
    monkeypatch.setattr(play_bloop_minigame, "LINE_WAIT", 0.05)
    monkeypatch.setattr(node_helpers, "advance_dialog_once", AsyncMock(return_value=False))


# --- the board ------------------------------------------------------------------------------


def _entities(*rows):
    return [(i, name, at) for i, (name, at) in enumerate(rows, start=1)]


def test_the_board_lists_each_timeline_next_first():
    board = board_from(
        _entities(
            (SINEK_TWO, (bloop_game.SINEK_SLOT_X[1], Y, Z)),
            (SINEK_ONE, (bloop_game.SINEK_SLOT_X[0], Y, Z)),
            ("AH-DARK_Player_ActionThree", (bloop_game.BLOOP_SLOT_X[1], Y, Z)),
            ("AH-DARK_Player_ActionOne", (bloop_game.BLOOP_SLOT_X[0], Y, Z)),
        )
    )
    assert [t.move for t in board.sinek] == [Move.COUNTER, Move.SWIPE]
    assert [t.move for t in board.bloop] == [Move.SWIPE, Move.COUNTER]


def test_a_bloop_token_still_rising_is_not_in_the_timeline_yet():
    board = board_from(_entities(("AH-DARK_Player_ActionOne", (-708.0, 4808.0, -3198.0))))
    assert board.bloop == () and len(board.bloop_ids) == 1


def test_only_a_coin_above_its_generator_counts():
    board = board_from(
        _entities((SWIPE_COIN, (381.0, 2522.0, 2120.0)), ("AH-DARK-Bloop-Block-Coin", (0.0, 0.0, 130.0)))
    )
    assert board.coins == {Move.SWIPE}


def test_the_board_says_who_is_home_and_where_tarrak_stands():
    tarrak = (1000.0, 3800.0, 1870.0)
    board = board_from(_entities((Professor.TARRAK.value, tarrak), (Professor.IONE.value, (0.0, 0.0, 0.0))))
    assert board.present == {Professor.TARRAK, Professor.IONE}
    assert board.tarrak == tarrak
    assert snapshot(board, 1.0, (0.0, 0.0), 0.0, cutscene=False).away == {Professor.IGNUS}


def test_the_board_sees_the_game_running_and_won():
    assert board_from(_entities((bloop_game.RUNNING, (0.0, 0.0, 0.0)))).running
    assert board_from(_entities((bloop_game.WON, (566.0, 4201.0, 203.0)))).won


# --- the round clock ------------------------------------------------------------------------


def test_a_round_ends_when_one_of_sineks_tokens_leaves():
    clock = RoundClock(100.0, saw_start=True)
    assert not clock.update(Board(sinek_ids=frozenset({1, 2, 3})), 101.0)
    assert not clock.update(Board(sinek_ids=frozenset({1, 2, 3, 4})), 102.0)
    assert clock.update(Board(sinek_ids=frozenset({2, 3, 4})), 110.0)
    assert clock.round_ended == 110.0


def test_a_round_end_seen_late_is_put_where_the_rounds_length_says():
    # Seen after a walk that read nothing: the end fell between the two reads, a round after the last.
    clock = RoundClock(100.0, saw_start=True)
    last = clock.round_ended
    clock.update(Board(sinek_ids=frozenset({1, 2})), 101.0)
    clock.update(Board(sinek_ids=frozenset({1, 2})), 105.0)
    assert clock.update(Board(sinek_ids=frozenset({2})), 116.0)
    assert clock.round_ended == pytest.approx(last + bloop_game.ROUND_SECONDS)
    assert clock.ends == 1


def test_a_round_end_is_never_put_before_the_read_that_had_not_seen_it():
    clock = RoundClock(100.0, saw_start=True)
    clock.update(Board(sinek_ids=frozenset({1, 2})), 101.0)
    clock.update(Board(sinek_ids=frozenset({1, 2})), 113.0)  # the length says 111.7: not yet, at 113
    assert clock.update(Board(sinek_ids=frozenset({2})), 113.5)
    assert clock.round_ended == 113.0


def test_two_round_ends_seen_at_once_are_two_rounds_on():
    clock = RoundClock(100.0, saw_start=True)
    last = clock.round_ended
    clock.update(Board(sinek_ids=frozenset({1, 2, 3})), 101.0)
    assert clock.update(Board(sinek_ids=frozenset({3})), last + 2 * bloop_game.ROUND_SECONDS + 1.0)
    assert clock.round_ended == pytest.approx(last + 2 * bloop_game.ROUND_SECONDS)


async def test_a_read_inside_a_step_feeds_the_round_clock():
    world = playing()
    client = client_in(world)
    game = await _game(world, client)
    game.clock = RoundClock(time.monotonic(), saw_start=True)
    await game.read()
    world.remove(SINEK_ONE)
    await game.coin_seen(Move.SWIPE)
    assert game.clock.ends == 1


def test_a_game_seen_starting_ends_its_first_round_as_recorded():
    clock = RoundClock(100.0, saw_start=True)
    assert clock.round_ended + bloop_game.ROUND_SECONDS == pytest.approx(100.0 + 11.7)


def test_a_game_already_running_is_taken_to_be_ending_a_round_now():
    assert RoundClock(100.0, saw_start=False).round_ended + bloop_game.ROUND_SECONDS == 100.0


# --- how a game ends ------------------------------------------------------------------------


async def test_it_refuses_more_than_one_player():
    world = playing()
    clients = [client_in(world), client_in(world)]
    assert await run(FakeMachine(), clients, {"zone": "TestZone"}) == "FAILURE"
    clients[0].get_base_entity_list.assert_not_awaited()


async def test_it_fails_when_the_game_never_starts():
    client = client_in(World(*everyone()))
    assert await run(FakeMachine(), [client], {"zone": "TestZone", "start_timeout": 0.05}) == "FAILURE"


async def test_the_boss_chest_is_a_win():
    client = client_in(playing((bloop_game.WON, (566.0, 4201.0, 203.0))))
    assert await run(FakeMachine(), [client], {"zone": "TestZone"}) == "SUCCESS"


async def test_the_goo_leaving_with_no_chest_is_a_loss():
    world = playing()
    client = client_in(world)
    reads = 0

    async def listing():
        nonlocal reads
        reads += 1
        if reads == 3:
            world.remove(bloop_game.RUNNING)
        return list(world.entities)

    client.get_base_entity_list = AsyncMock(side_effect=listing)
    assert await run(FakeMachine(), [client], {"zone": "TestZone"}) == "LOST"


async def test_a_game_past_its_time_limit_fails():
    client = client_in(playing())
    assert await run(FakeMachine(), [client], {"zone": "TestZone", "time_limit": 0.0}) == "FAILURE"


async def test_a_walk_that_fails_ends_the_node(monkeypatch):
    from bartleby.runtime.movement.walk import WalkEnd  # noqa: PLC0415

    client = client_in(playing())
    client.walk_to = AsyncMock(return_value=WalkEnd.NO_ROUTE)
    assert await run(FakeMachine(), [client], {"zone": "TestZone"}) == "FAILURE"


async def test_steps_that_keep_going_wrong_fail_the_node():
    client = client_in(playing())  # the prompt never shows
    assert await run(FakeMachine(), [client], {"zone": "TestZone"}) == "FAILURE"


async def test_a_step_that_went_wrong_is_retried_a_poll_later_not_at_once(monkeypatch):
    # Six instant retries once spent the whole failure budget in 30 ms on a token a second away.
    tried: list[float] = []

    async def wrong(_game, _action):
        tried.append(time.monotonic())
        return True

    monkeypatch.setattr(play_bloop_minigame._Game, "step", wrong)
    client = client_in(playing())
    assert await run(FakeMachine(), [client], {"zone": "TestZone"}) == "FAILURE"
    assert len(tried) == play_bloop_minigame.MAX_STEP_FAILURES
    gaps = [b - a for a, b in itertools.pairwise(tried)]
    assert min(gaps) >= bloop_planner.POLL_SECONDS * 0.9


# --- the steps ------------------------------------------------------------------------------


class Entry:
    """One entry of a professor's menu."""

    def __init__(self, text: str, shown: bool = True):
        self.text, self.shown = text, shown

    async def is_visible(self):
        return self.shown

    async def is_control_grayed(self):
        return False

    async def maybe_text(self):
        return self.text


#: A professor's menu with no generator full: the Ultimate is fourth, below the list.
ALL_FOUR = ["Swipe Action", "Headbutt Action", "Counter Action", "Ultimate Attack!"]
#: With the Counter generator full: its entry is hidden, and the Ultimate in view.
COUNTER_FULL = ["Swipe Action", "Headbutt Action", "Ultimate Attack!"]


class Menu:
    """A professor's menu: opened by X, closed by a click or Escape, its entries in tree order.

    *rows* is what each opening lists, the last for every opening after: a list of texts, or a list
    of such lists. Entries the menu doesn't list stay in its tree, hidden, as the game's do, and
    :data:`UNNAMED` buttons that read visible but name no move sit after the second, as Tarrak's
    did. The menu reads open for *lag* reads after Escape closes it, and an Escape with it closed
    opens the spellbook's settings, as the game's does. ``send_key`` holds a key by repeating its
    keydown, so an Escape sent through it for 0.1 s counts twice.
    """

    #: Visible option buttons naming no move, as Tarrak's menu held three.
    UNNAMED = 3

    def __init__(self, monkeypatch, client, rows, lag=0):
        self.open = False
        self.opens = 0
        self.escapes = 0
        self.options_opened = False
        self.spellbook_closes = 0
        self.lag, self._lagging = lag, 0
        self.rows = rows if rows and isinstance(rows[0], list) else [rows]
        self.clicked: list[str] = []
        client.send_key.side_effect = self._key
        client.send_hotkey.side_effect = self._hotkey

        async def visible(_client, path):
            if path != bloop_game.MENU_PATH:
                return False
            if self._lagging:
                self._lagging -= 1
                return True
            return self.open

        async def windows(_root, path):
            if not self.open or path != bloop_game.MENU_OPTION_PATH:
                return []
            shown = self.rows[min(self.opens, len(self.rows)) - 1]
            hidden = [t for t in bloop_game.MENU_TEXT.values() if t not in shown]
            listed = [Entry(t) for t in shown]
            listed[2:2] = [Entry("") for _ in range(self.UNNAMED)]
            return listed + [Entry(t, shown=False) for t in hidden]

        async def matches(window, needle, **_):
            return needle.lower() in window.text.lower()

        async def click(_client, entry):
            self.clicked.append(entry.text)
            self.open = False
            return True

        monkeypatch.setattr(node_helpers, "is_visible_by_path", visible)
        monkeypatch.setattr(node_helpers, "find_windows_by_path", windows)
        monkeypatch.setattr(node_helpers, "window_text_matches", matches)

        async def spellbook_open(_client):
            return self.options_opened

        async def close_spellbook(_client):
            self.options_opened = False
            self.spellbook_closes += 1
            return True

        monkeypatch.setattr(node_helpers, "click_window", click)
        monkeypatch.setattr(node_helpers, "is_spellbook_open", spellbook_open)
        monkeypatch.setattr(node_helpers, "close_spellbook", close_spellbook)

    async def _hotkey(self, modifiers, key):
        assert not modifiers
        await self._keydown(key)

    async def _key(self, key, seconds=0, **_kwargs):
        for _ in range(max(1, math.ceil(seconds / 0.05))):
            await self._keydown(key)

    async def _keydown(self, key):
        if key is Keycode.ESC:
            self.escapes += 1
            if not self.open and not self._lagging:
                self.options_opened = True
            elif self.open:
                self.open, self._lagging = False, self.lag
        elif not self.open:
            self.open = True
            self.opens += 1


async def _game(world: World, client: FakeClient) -> _Game:
    game = _Game(FakeMachine(), client)
    await game.read()
    return game


async def test_a_request_walks_to_the_professor_and_clicks_the_move(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(None, client)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test")) is None
    assert moves(client)[-1] == bloop_game.PROFESSOR_PLACES[Professor.IONE].interact
    assert menu.clicked == ["Swipe Action"]
    assert game.memory.orders[Professor.IONE].move is Move.SWIPE


async def test_tarrak_is_asked_where_his_entity_stands(monkeypatch):
    tarrak = (1010.0, 3850.0, 1872.0)
    world = playing((SWIPE_COIN, (381.0, 2522.0, 2120.0)))
    world.remove(Professor.TARRAK.value)
    world.add(Professor.TARRAK.value, tarrak)
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, COUNTER_FULL)
    game = await _game(world, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert moves(client)[-1] == tarrak
    assert menu.clicked == ["Ultimate Attack!"]


async def test_an_early_request_waits_at_the_professor_and_then_asks(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(None, client)
    asked_from = time.monotonic() + 0.1

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test", not_before=asked_from)) is None
    assert menu.clicked == ["Swipe Action"]
    assert game.memory.orders[Professor.IONE].asked_at >= asked_from


async def test_tarrak_waits_for_a_token_to_land_and_is_asked_before_anything_is_collected(monkeypatch):
    # The first game played: the next pass collected the token Tarrak was waiting for, every time.
    world = playing()
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, COUNTER_FULL)
    game = await _game(world, client)
    listing = client.get_base_entity_list.side_effect
    reads = 0

    def landing():
        nonlocal reads
        reads += 1
        if reads == 5:
            world.add(SWIPE_COIN, (381.0, 2522.0, 2120.0))
        return listing()

    client.get_base_entity_list.side_effect = landing
    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert menu.clicked == ["Ultimate Attack!"]
    assert reads >= 5


def _tarrak_at(world: World) -> tuple[float, float, float]:
    return next(e.at for e in world.entities if e.name == Professor.TARRAK.value)


async def test_tarrak_is_waited_for_out_of_reach_and_walked_up_to_once_a_token_lands(monkeypatch):
    # The user's finding after the third game played: his menu is what it was as his prompt came
    # up, so a wizard in reach as a token lands sees no Ultimate.
    world = playing()
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    Menu(monkeypatch, client, COUNTER_FULL)
    game = await _game(world, client)
    listing = client.get_base_entity_list.side_effect
    reads = 0
    walked_in_at: list[int] = []

    def landing():
        nonlocal reads
        reads += 1
        if reads == 5:
            world.add(SWIPE_COIN, (381.0, 2522.0, 2120.0))
        return listing()

    async def walk_to(target):
        walked_in_at.append(reads)

    client.get_base_entity_list.side_effect = landing
    client.walk_to.side_effect = walk_to
    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    tarrak = bloop_game.PROFESSOR_PLACES[Professor.TARRAK]
    assert moves(client) == [tarrak.reset, _tarrak_at(world)]
    assert walked_in_at[1] >= 5  # into his reach only after the token landed


async def test_a_token_landing_while_in_reach_steps_the_wizard_out_and_back_before_asking(monkeypatch):
    world = playing()
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, COUNTER_FULL)
    game = await _game(world, client)
    tarrak = bloop_game.PROFESSOR_PLACES[Professor.TARRAK]
    point = _tarrak_at(world)
    client.body.position = AsyncMock(return_value=XYZ(*point))
    await game.walk(tarrak, point, approach=True)  # standing in his reach
    world.add(SWIPE_COIN, (381.0, 2522.0, 2120.0))  # as a token lands
    await game.read()

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert moves(client) == [point, tarrak.reset, point]
    assert menu.clicked == ["Ultimate Attack!"]


async def test_the_professors_line_is_pressed_through_once_he_is_asked(monkeypatch):
    # Left to the dialogue watcher, it paused the walk after every ask (2026-12-04).
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    Menu(monkeypatch, client, ALL_FOUR)
    pages = [True, True, False]
    client.is_in_dialog = AsyncMock(side_effect=lambda: pages[0])
    pressed = AsyncMock(side_effect=lambda _client: pages.pop(0))
    monkeypatch.setattr(node_helpers, "advance_dialog_once", pressed)
    game = await _game(None, client)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test")) is None
    assert pressed.await_count == 3 and pages == []


async def test_a_professor_with_nothing_to_say_is_waited_on_only_the_line_wait(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(None, client)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test")) is None
    assert any(text.endswith("Ione said nothing once asked") for text, _ in game.machine.logs)


async def test_a_professor_leaving_is_logged_with_the_time_since_the_ask():
    world = playing()
    client = client_in(world)
    game = await _game(world, client)
    game.memory.requested(Professor.IONE, Move.SWIPE, time.monotonic() - 1.2)
    world.remove(Professor.IONE.value)
    await game.read()
    assert any(text.endswith("Ione left 1.2s after the ask") for text, _ in game.machine.logs)


async def test_an_ask_with_no_token_change_since_walking_in_does_not_step_out(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(None, client)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test")) is None
    assert moves(client) == [bloop_game.PROFESSOR_PLACES[Professor.IONE].interact]


async def test_an_entry_below_the_list_is_not_clicked_and_the_menu_is_opened_again(monkeypatch):
    # The third game played: Tarrak's menu still listed all four, the Ultimate below the list.
    client = client_in(playing((SWIPE_COIN, (381.0, 2522.0, 2120.0))))
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, [ALL_FOUR, COUNTER_FULL])
    game = await _game(None, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert menu.opens == 2 and menu.clicked == ["Ultimate Attack!"]
    assert bloop_game.PROFESSOR_PLACES[Professor.TARRAK].reset in moves(client)  # out and back between


async def test_an_entry_below_the_list_every_time_fails_the_step(monkeypatch):
    client = client_in(playing((SWIPE_COIN, (381.0, 2522.0, 2120.0))))
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(None, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is True
    assert menu.opens == play_bloop_minigame.MENU_TRIES and menu.clicked == [] and not menu.open
    assert not game.memory.orders


async def test_buttons_naming_no_move_do_not_push_an_entry_out_of_view(monkeypatch):
    # The fourth game: Tarrak's menu read Swipe, Headbutt, three unnamed buttons and the Ultimate,
    # and the Ultimate, third of the moves, was never clicked.
    client = client_in(playing((SWIPE_COIN, (381.0, 2522.0, 2120.0))))
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, COUNTER_FULL)
    game = await _game(None, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert menu.opens == 1 and menu.clicked == ["Ultimate Attack!"]


async def test_the_menu_is_closed_with_one_escape_however_long_it_reads_open(monkeypatch):
    # The fourth game: a second Escape, sent while the closed menu still read open, opened the
    # game's options menu over the board.
    client = client_in(playing((SWIPE_COIN, (381.0, 2522.0, 2120.0))))
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR, lag=3)
    game = await _game(None, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is True
    assert menu.escapes == play_bloop_minigame.MENU_TRIES and not menu.options_opened
    assert menu.spellbook_closes == 0


async def test_an_open_spellbook_is_clicked_shut_before_a_menu_is_opened(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR)
    menu.options_opened = True
    game = await _game(None, client)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test")) is None
    assert menu.spellbook_closes == 1 and menu.clicked == ["Swipe Action"]


async def test_tarrak_is_not_asked_when_no_token_lands_in_time(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(None, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert menu.clicked == [] and not game.memory.orders


async def test_an_ask_is_dropped_when_the_game_ends_while_waiting(monkeypatch):
    world = playing()
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ALL_FOUR)
    game = await _game(world, client)
    world.remove(bloop_game.RUNNING)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test", not_before=time.monotonic() + 5)) is None
    assert menu.clicked == []


async def test_a_menu_without_the_move_is_closed_and_the_step_retried(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, ["Headbutt Action", "Counter Action"])
    game = await _game(None, client)

    assert await game.request(Request(Professor.IGNUS, Move.SWIPE, "test")) is True
    assert not menu.open and menu.clicked == []
    assert not game.memory.orders


async def test_a_collect_presses_x_until_the_coin_leaves_its_generator():
    coin_at = (381.0, 2522.0, 2120.0)
    world = playing((SWIPE_COIN, coin_at))
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    client.send_key.side_effect = lambda *_a, **_k: world.remove(SWIPE_COIN)
    game = await _game(world, client)

    assert await game.collect(Collect(Move.SWIPE, "test")) is None
    assert moves(client)[-1] == bloop_game.GENERATOR_PLACES[Move.SWIPE].interact
    assert game.memory.holding is Move.SWIPE


async def test_a_prompt_that_does_not_show_steps_out_to_the_reset_point_and_back():
    # The first game played: a token landed with the wizard in the generator's reach, and its
    # prompt never showed where the wizard stood.
    world = playing((SWIPE_COIN, (381.0, 2522.0, 2120.0)))
    client = client_in(world)
    place = bloop_game.GENERATOR_PLACES[Move.SWIPE]
    client.is_in_npc_range = AsyncMock(side_effect=lambda: place.reset in moves(client))
    client.send_key.side_effect = lambda *_a, **_k: world.remove(SWIPE_COIN)
    game = await _game(world, client)

    assert await game.collect(Collect(Move.SWIPE, "test")) is None
    assert moves(client) == [place.interact, place.reset, place.interact]
    assert game.memory.holding is Move.SWIPE


async def test_a_prompt_that_never_shows_is_given_up_after_its_tries():
    world = playing((SWIPE_COIN, (381.0, 2522.0, 2120.0)))
    client = client_in(world)
    game = await _game(world, client)

    assert await game.collect(Collect(Move.SWIPE, "test")) is True
    place = bloop_game.GENERATOR_PLACES[Move.SWIPE]
    assert moves(client).count(place.reset) == play_bloop_minigame.PROMPT_TRIES - 1


async def test_a_collect_with_no_token_on_the_generator_presses_nothing():
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    game = await _game(None, client)

    assert await game.collect(Collect(Move.SWIPE, "test")) is True
    client.send_key.assert_not_awaited()
    assert game.memory.holding is None


async def test_one_read_that_misses_the_token_is_not_a_pickup():
    # The third game played: a single read missed the Counter token, and the node went to deposit
    # a token it never picked up.
    world = playing((SWIPE_COIN, (381.0, 2522.0, 2120.0)))
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    game = await _game(world, client)
    listing = client.get_base_entity_list.side_effect
    reads = 0

    def flicker():
        nonlocal reads
        reads += 1
        entities = listing()
        return [e for e in entities if e.name != SWIPE_COIN] if reads == 3 else entities

    client.get_base_entity_list.side_effect = flicker
    assert await game.collect(Collect(Move.SWIPE, "test")) is True
    assert game.memory.holding is None


async def test_a_collect_that_takes_nothing_is_retried():
    world = playing((SWIPE_COIN, (381.0, 2522.0, 2120.0)))
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    game = await _game(world, client)

    assert await game.collect(Collect(Move.SWIPE, "test")) is True
    assert game.memory.holding is None


async def test_the_ultimate_is_collected_once_its_prompt_goes():
    client = client_in(playing())
    prompt = [True]
    client.is_in_npc_range = AsyncMock(side_effect=lambda: prompt[0])
    client.send_key.side_effect = lambda *_a, **_k: prompt.__setitem__(0, False)
    game = await _game(None, client)

    assert await game.collect(Collect(Move.ULTIMATE, "test")) is None
    assert game.memory.holding is Move.ULTIMATE


async def test_a_deposit_goes_on_at_once_and_counts_the_rising_token_queued():
    # Standing for the token to rise into its slot took a median 1.9 s a deposit (2026-12-04).
    world = playing()
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    token = []

    def deposit(*_a, **_k):
        token.append(world.add("AH-DARK_Player_ActionOne", (-708.0, 4808.0, -3198.0)))

    client.send_key.side_effect = deposit
    game = await _game(world, client)
    game.memory.holding = Move.SWIPE

    assert await game.deposit(Deposit(Move.SWIPE, "test")) is None
    assert moves(client)[-1] == bloop_game.TRANSMITTER.interact
    assert game.memory.holding is None
    assert game.board.bloop == () and game.queued() == (Move.SWIPE,)

    token[0].at = (bloop_game.BLOOP_SLOT_X[0], Y, Z)
    await game.read()
    assert game.queued() == ()
    assert [t.move for t in game.board.bloop] == [Move.SWIPE]


async def test_a_rising_token_gone_from_the_list_is_no_longer_counted():
    world = playing()
    client = client_in(world)
    game = await _game(world, client)
    token = world.add("AH-DARK_Player_ActionOne", (-708.0, 4808.0, -3198.0))
    await game.read()
    game.rising[token.gid] = Move.SWIPE
    assert game.queued() == (Move.SWIPE,)

    world.remove("AH-DARK_Player_ActionOne")
    await game.read()
    assert game.queued() == ()


def test_a_rising_token_stands_last_in_bloops_queue():
    board = board_from(_entities(("AH-DARK_Player_ActionThree", (bloop_game.BLOOP_SLOT_X[0], Y, Z))))
    snap = snapshot(board, 1.0, (0.0, 0.0), 0.0, cutscene=False, rising=(Move.SWIPE,))
    assert snap.bloop == (Move.COUNTER, Move.SWIPE)


async def test_a_deposit_that_never_lands_is_retried():
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    game = await _game(None, client)
    game.memory.holding = Move.SWIPE

    assert await game.deposit(Deposit(Move.SWIPE, "test")) is True
    assert game.memory.holding is Move.SWIPE


async def test_no_prompt_at_the_transmitter_means_nothing_is_in_hand():
    # The third game played looped on depositing a token it never picked up.
    client = client_in(playing())
    game = await _game(None, client)
    game.memory.holding = Move.COUNTER

    assert await game.deposit(Deposit(Move.COUNTER, "test")) is True
    assert game.memory.holding is None
    client.send_key.assert_not_awaited()


async def test_a_wait_at_a_professor_stands_where_it_is_asked():
    client = client_in(playing())
    game = await _game(None, client)
    place = bloop_game.PROFESSOR_PLACES[Professor.IGNUS]

    assert await game.wait(Wait(place, 0.0, "test")) is None
    assert moves(client) == [place.interact]


async def test_a_wait_for_a_token_stands_out_of_the_generators_reach():
    client = client_in(playing())
    game = await _game(None, client)
    place = bloop_game.GENERATOR_PLACES[Move.COUNTER]

    assert await game.wait(Wait(place, 0.0, "test")) is None
    assert moves(client) == [place.reset]


def test_the_node_is_solo_and_unlisted():
    from bartlebot.nodes.registry import NODE_SPECS, NODE_TYPE_TO_CATEGORY, UNLISTED_NODES  # noqa: PLC0415

    assert NODE_SPECS["play_bloop_minigame"].solo
    assert "play_bloop_minigame" in UNLISTED_NODES and "play_bloop_minigame" not in NODE_TYPE_TO_CATEGORY
