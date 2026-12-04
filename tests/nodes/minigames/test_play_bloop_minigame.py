"""Play Bloop Minigame: the board it reads, the round clock, its steps, and how a game ends."""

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


# --- the steps ------------------------------------------------------------------------------


class Menu:
    """A professor's menu: opened by X, its entries by text, closed by a click or Escape."""

    def __init__(self, monkeypatch, client, entries: set[str]):
        self.open = False
        self.entries = entries
        self.clicked: list[str] = []
        client.send_key.side_effect = self._key

        async def visible(_client, path):
            return self.open and path == bloop_game.MENU_PATH

        async def resolve(_client, path, *, match_text="", **_):
            return (match_text if self.open and match_text in self.entries else None), len(self.entries)

        async def click(_client, entry):
            self.clicked.append(entry)
            self.open = False
            return True

        monkeypatch.setattr(node_helpers, "is_visible_by_path", visible)
        monkeypatch.setattr(node_helpers, "resolve_path_match", resolve)
        monkeypatch.setattr(node_helpers, "click_window", click)

    async def _key(self, key, *_args, **_kwargs):
        if key is Keycode.ESC:
            self.open = False
        else:
            self.open = True


async def _game(world: World, client: FakeClient) -> _Game:
    game = _Game(FakeMachine(), client)
    await game.read()
    return game


async def test_a_request_walks_to_the_professor_and_clicks_the_move(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, set(bloop_game.MENU_TEXT.values()))
    game = await _game(None, client)

    assert await game.request(Request(Professor.IONE, Move.SWIPE, "test")) is None
    assert moves(client)[-1] == bloop_game.PROFESSOR_PLACES[Professor.IONE].interact
    assert menu.clicked == ["Swipe Action"]
    assert game.memory.orders[Professor.IONE].move is Move.SWIPE


async def test_tarrak_is_asked_where_his_entity_stands(monkeypatch):
    tarrak = (1010.0, 3850.0, 1872.0)
    world = playing()
    world.remove(Professor.TARRAK.value)
    world.add(Professor.TARRAK.value, tarrak)
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, set(bloop_game.MENU_TEXT.values()))
    game = await _game(world, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test")) is None
    assert moves(client)[-1] == tarrak
    assert menu.clicked == ["Ultimate Attack!"]


async def test_an_early_request_waits_at_the_professor_and_asks_nothing(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, set(bloop_game.MENU_TEXT.values()))
    game = await _game(None, client)

    assert await game.request(Request(Professor.TARRAK, Move.ULTIMATE, "test", not_before=1e12)) is None
    assert menu.clicked == [] and not game.memory.orders


async def test_a_menu_without_the_move_is_closed_and_the_step_retried(monkeypatch):
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    menu = Menu(monkeypatch, client, {"Headbutt Action", "Counter Action"})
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


async def test_a_deposit_waits_for_the_new_token_to_reach_its_slot():
    world = playing()
    client = client_in(world)
    client.is_in_npc_range = AsyncMock(return_value=True)
    token = []

    def deposit(*_a, **_k):
        token.append(world.add("AH-DARK_Player_ActionOne", (-708.0, 4808.0, -3198.0)))

    client.send_key.side_effect = deposit
    game = await _game(world, client)
    game.memory.holding = Move.SWIPE

    reads = 0
    listing = client.get_base_entity_list.side_effect

    def rising():
        nonlocal reads
        reads += 1
        if token and reads > 4:
            token[0].at = (bloop_game.BLOOP_SLOT_X[0], Y, Z)
        return listing()

    client.get_base_entity_list.side_effect = rising
    assert await game.deposit(Deposit(Move.SWIPE, "test")) is None
    assert moves(client)[-1] == bloop_game.TRANSMITTER.interact
    assert game.memory.holding is None
    assert [t.move for t in (await game.read()).bloop] == [Move.SWIPE]


async def test_a_deposit_that_never_lands_is_retried():
    client = client_in(playing())
    client.is_in_npc_range = AsyncMock(return_value=True)
    game = await _game(None, client)
    game.memory.holding = Move.SWIPE

    assert await game.deposit(Deposit(Move.SWIPE, "test")) is True
    assert game.memory.holding is Move.SWIPE


async def test_a_wait_walks_to_its_place_once():
    client = client_in(playing())
    game = await _game(None, client)
    place = bloop_game.PROFESSOR_PLACES[Professor.IGNUS]

    assert await game.wait(Wait(place, 0.0, "test")) is None
    assert moves(client) == [place.interact]


def test_the_node_is_solo_and_unlisted():
    from bartlebot.nodes.registry import NODE_SPECS, NODE_TYPE_TO_CATEGORY, UNLISTED_NODES  # noqa: PLC0415

    assert NODE_SPECS["play_bloop_minigame"].solo
    assert "play_bloop_minigame" in UNLISTED_NODES and "play_bloop_minigame" not in NODE_TYPE_TO_CATEGORY
