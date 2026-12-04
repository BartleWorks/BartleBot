"""Node: play Monster Chasm's Bloop vs. Sinek minigame, alone, until Sinek falls.

The node is the planner's hands and eyes. Each pass it reads the entity list into a
:class:`Board`, turns that into the planner's :class:`~bloop_planner.Snapshot`, asks
:func:`bloop_planner.decide` for one step, and does it: a walk and a menu click at a professor, a
pickup at a generator, a deposit at the transmitter, or a short wait. Nothing is planned past that
step, so a step that went wrong costs only itself: the next pass reads the world again.

What each entity shows is ``bloop_game``'s, read from the probe's recording of a win
(``tools/probe_monster_chasm.py``). Two signals are guesses, since no loss was recorded: the game
is taken to have ended when the five ActionGoo leave, and to have been lost when the boss chest has
not appeared :data:`LOSS_SETTLE` after.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass

from bartleby.runtime.game.key_bindings import GameAction
from wizwalker import XYZ, Keycode

from bartlebot.nodes import node_helpers, walking
from bartlebot.nodes.help_text import ZONE_AT_START, seconds
from bartlebot.nodes.minigames import bloop_game, bloop_planner
from bartlebot.nodes.minigames.bloop_game import Move, Place, Professor
from bartlebot.nodes.minigames.bloop_planner import Action, Collect, Deposit, Memory, Request, Snapshot, Wait
from bartlebot.nodes.param_schema import SAFETY_DELAY_OPTION, NodeSpec, ParamField, ReturnSpec

#: How long the game may take to start once the node runs: the Anti-Bloop Device holds the wizard
#: about 19 s, and the ActionGoo appear about 26 s after it is used.
START_TIMEOUT = 30.0
#: How long one game may run. The recorded win took 9.6 minutes.
TIME_LIMIT = 900.0
#: After the ActionGoo leave, how long to wait for the boss chest before calling the game lost.
LOSS_SETTLE = 5.0
#: How long the interact prompt may take to show once a walk ends at a place.
PROMPT_WAIT = 2.0
#: How long a professor's menu may take to open after X, and to close after a click.
MENU_WAIT = 4.0
#: How long a pickup or deposit may take to show in the world.
TAKE_WAIT = 3.0
#: X again, this far apart, while the press showed nothing and the prompt still shows.
PRESS_INTERVAL = 1.5
#: Steps in a row that may go wrong (no prompt, no menu, nothing taken) before the node fails.
MAX_STEP_FAILURES = 6
#: The wizard within this of a place, on the ground, is there and needs no walk.
AT_PLACE = 150.0
#: The first round ends this long after the ActionGoo appear (11.7 s in the recording), so the
#: round "before" it ended this long before they did.
FIRST_ROUND_LEAD = bloop_game.ROUND_SECONDS - 11.7

PARAM_SCHEMA: list[ParamField] = [
    ParamField(
        key="zone",
        type="zone",
        label="Zone",
        help=ZONE_AT_START,
        default="",
        required=True,
    ),
    ParamField(
        key="start_timeout",
        type="float",
        label="Start Timeout (s)",
        help="How long to wait for the minigame to start once the node runs.",
        default=START_TIMEOUT,
        minimum=0.0,
        default_hint=seconds(START_TIMEOUT),
    ),
    ParamField(
        key="time_limit",
        type="float",
        label="Time Limit (s)",
        help="How long one game may run before the node gives up on it.",
        default=TIME_LIMIT,
        minimum=0.0,
        default_hint=seconds(TIME_LIMIT),
    ),
]

NODE_SPEC = NodeSpec(
    description=(
        "Plays Monster Chasm's Bloop vs. Sinek minigame until Sinek falls: asks the professors for "
        "tokens, collects them, and deposits each to beat Sinek's next move."
    ),
    params=PARAM_SCHEMA,
    returns=[
        ReturnSpec("SUCCESS", "Sinek fell, and the boss chest appeared."),
        ReturnSpec("LOST", "The minigame ended without the boss chest. Use the Anti-Bloop Device to play again."),
        ReturnSpec(
            "FAILURE",
            (
                "More than one player is in the bot, the player wasn't in Zone, the minigame didn't start "
                "within Start Timeout, a walk failed, steps kept going wrong, or Time Limit ran out."
            ),
        ),
    ],
    required_bot_options=[
        SAFETY_DELAY_OPTION,
        walking.AVOID_MOBS_OPTION,
    ],
    usage_notes=(
        "Place it right after the Interact that uses the Anti-Bloop Device. It plays alone: a bot holding "
        "it can't be run with more than one player. Tarrak makes only Ultimate tokens, and Ignus and Ione "
        "the rest."
    ),
    solo=True,
)


# --- reading the board ----------------------------------------------------------------------


@dataclass(frozen=True)
class Token:
    """One token on a timeline."""

    gid: int
    move: Move
    x: float


@dataclass(frozen=True)
class Board:
    """What one read of the entity list shows of the minigame."""

    #: Sinek's tokens in their timeline, the next first.
    sinek: tuple[Token, ...] = ()
    #: Every Sinek token in the list, in its timeline or not: one leaving is a round ending.
    sinek_ids: frozenset[int] = frozenset()
    #: Bloop's tokens in their timeline, the next first.
    bloop: tuple[Token, ...] = ()
    #: Every Bloop token in the list, the ones still rising into their slot included.
    bloop_ids: frozenset[int] = frozenset()
    coins: frozenset[Move] = frozenset()
    present: frozenset[Professor] = frozenset()
    #: Where Tarrak stands, while he is there.
    tarrak: tuple[float, float, float] | None = None
    running: bool = False
    won: bool = False


def _in_timeline(at: tuple[float, float, float]) -> bool:
    return (
        abs(at[1] - bloop_game.SLOT_Y) <= bloop_game.SLOT_REACH
        and abs(at[2] - bloop_game.SLOT_Z) <= bloop_game.SLOT_REACH
    )


def board_from(entities: list[tuple[int, str, tuple[float, float, float]]]) -> Board:
    """The board that ``(global id, template name, position)`` for each entity shows."""
    sinek: list[Token] = []
    bloop: list[Token] = []
    sinek_ids: set[int] = set()
    bloop_ids: set[int] = set()
    coins: set[Move] = set()
    present: set[Professor] = set()
    tarrak = None
    running = won = False
    professors = {p.value: p for p in Professor}
    for gid, name, at in entities:
        if (move := bloop_game.SINEK_TOKENS.get(name)) is not None:
            sinek_ids.add(gid)
            if _in_timeline(at):
                sinek.append(Token(gid, move, at[0]))
        elif (move := bloop_game.BLOOP_TOKENS.get(name)) is not None:
            bloop_ids.add(gid)
            if _in_timeline(at):
                bloop.append(Token(gid, move, at[0]))
        elif (move := bloop_game.COINS.get(name)) is not None:
            if at[2] >= bloop_game.COIN_MIN_Z:
                coins.add(move)
        elif (professor := professors.get(name)) is not None:
            present.add(professor)
            if professor is Professor.TARRAK:
                tarrak = at
        elif name == bloop_game.RUNNING:
            running = True
        elif name == bloop_game.WON:
            won = True
    return Board(
        # Sinek's next token has the lowest x of its timeline, and Bloop's, mirroring it, the highest.
        sinek=tuple(sorted(sinek, key=lambda t: t.x)),
        sinek_ids=frozenset(sinek_ids),
        bloop=tuple(sorted(bloop, key=lambda t: -t.x)),
        bloop_ids=frozenset(bloop_ids),
        coins=frozenset(coins),
        present=frozenset(present),
        tarrak=tarrak,
        running=running,
        won=won,
    )


async def read_board(client, names: dict[int, str]) -> Board:
    """Read the minigame from *client*'s entity list. *names* caches template names by global id."""
    entities = []
    for entity in await client.get_base_entity_list():
        try:
            gid = await entity.global_id_full()
            if gid not in names:
                template = await entity.object_template()
                names[gid] = await template.object_name()
            loc = await entity.location()
        except Exception:  # noqa: BLE001, S112 - an entity freed while the list is read
            continue
        entities.append((gid, names[gid], (loc.x, loc.y, loc.z)))
    return board_from(entities)


class RoundClock:
    """When the last round ended, from Sinek's tokens leaving the list.

    Sinek's next token leaves as its round is played, and nothing else of Sinek's leaves while the
    game runs. Before any has left, a game seen starting began :data:`FIRST_ROUND_LEAD` before the
    ActionGoo appeared; one already running when the node began is taken to be ending a round now,
    which can only make the planner hurry.
    """

    def __init__(self, now: float, *, saw_start: bool) -> None:
        self.round_ended = now - FIRST_ROUND_LEAD if saw_start else now - bloop_game.ROUND_SECONDS
        self._sinek: frozenset[int] | None = None

    def update(self, board: Board, now: float) -> bool:
        """Fold in *board*, read at *now*. Whether a round ended since the last."""
        ended = self._sinek is not None and bool(self._sinek - board.sinek_ids)
        if ended:
            self.round_ended = now
        self._sinek = board.sinek_ids
        return ended


def snapshot(board: Board, now: float, at: tuple[float, float], round_ended: float, *, cutscene: bool) -> Snapshot:
    return Snapshot(
        now=now,
        at=at,
        sinek=tuple(t.move for t in board.sinek),
        bloop=tuple(t.move for t in board.bloop),
        round_ended=round_ended,
        away=frozenset(Professor) - board.present,
        coins=board.coins,
        cutscene=cutscene,
    )


# --- playing --------------------------------------------------------------------------------


class _Game:
    """One player's game: what it has read, and the steps that change it."""

    def __init__(self, machine, client) -> None:
        self.machine = machine
        self.client = client
        self.names: dict[int, str] = {}
        self.memory = Memory()
        self.board = Board()
        self.at: tuple[float, float] = (0.0, 0.0)

    async def read(self) -> Board:
        self.board = await read_board(self.client, self.names)
        pos = await self.client.body.position()
        self.at = (pos.x, pos.y)
        return self.board

    def log(self, text: str, level: int = logging.INFO) -> None:
        self.machine.log(f"play_bloop_minigame: {text}", level)

    # --- moving ---

    async def go(self, place: Place, point: tuple[float, float, float] | None = None) -> bool:
        """Walk to *place*'s interact point (or *point*), unless already there. False if the walk failed."""
        point = point or place.interact
        if math.dist(self.at, point[:2]) <= AT_PLACE:
            return True
        walked = await walking.walk_clients(self.machine, [self.client], XYZ(*point), approach=True)
        if not walked[0].ok:
            self.log(f"FAILURE: could not walk to {place.name}", logging.WARNING)
            return False
        return True

    async def prompt(self, place: Place) -> bool:
        """Wait for the interact prompt at *place*. False, logged, if it never shows."""
        if await node_helpers.poll_until(self.client.is_in_npc_range, PROMPT_WAIT, bloop_planner.POLL_SECONDS):
            return True
        self.log(f"no interact prompt at {place.name}", logging.WARNING)
        return False

    async def press_until(self, shown) -> bool:
        """Press X until *shown()* reads True, again while the prompt still shows."""
        return await node_helpers.press_until_shown(
            self.client,
            GameAction.INTERACT,
            shown,
            interval=PRESS_INTERVAL,
            timeout=TAKE_WAIT,
            may_press=self.client.is_in_npc_range,
        )

    # --- the steps; each returns None when it went as it should, True when it went wrong in a way
    # --- the next pass can mend, and False when the node must fail.

    async def request(self, action: Request) -> bool | None:
        professor = action.professor
        place = bloop_game.PROFESSOR_PLACES[professor]
        point = self.board.tarrak if professor is Professor.TARRAK and self.board.tarrak else None
        if not await self.go(place, point):
            return False
        now = time.monotonic()
        if now < action.not_before:
            # Early: stand here, and ask again once the planner says it is time.
            await asyncio.sleep(min(action.not_before - now, bloop_planner.POLL_SECONDS))
            return None
        if not await self.prompt(place):
            return True
        if not await self.open_menu(place):
            return True
        text = bloop_game.MENU_TEXT[action.move]
        entry, count = await node_helpers.resolve_path_match(self.client, bloop_game.MENU_OPTION_PATH, match_text=text)
        if entry is None:
            self.log(f"{place.name}'s menu has no {text!r} among its {count} entries", logging.WARNING)
            await self.close_menu()
            return True
        if not await node_helpers.click_window(self.client, entry):
            self.log(f"{text!r} on {place.name}'s menu could not be clicked", logging.WARNING)
            await self.close_menu()
            return True
        self.memory.requested(professor, action.move, time.monotonic())
        if not await node_helpers.poll_until(self.menu_closed, MENU_WAIT, bloop_planner.POLL_SECONDS):
            await self.close_menu()
        return None

    async def menu_open(self) -> bool:
        return await node_helpers.is_visible_by_path(self.client, bloop_game.MENU_PATH)

    async def menu_closed(self) -> bool:
        return not await self.menu_open()

    async def open_menu(self, place: Place) -> bool:
        """Press X until the professor's menu shows, clicking through any dialogue before it."""

        async def shown() -> bool:
            if await self.menu_open():
                return True
            await node_helpers.advance_dialog_once(self.client)
            return False

        opened = await node_helpers.press_until_shown(
            self.client,
            GameAction.INTERACT,
            shown,
            interval=PRESS_INTERVAL,
            timeout=MENU_WAIT,
            may_press=self.client.is_in_npc_range,
        )
        if not opened:
            self.log(f"{place.name}'s menu did not open", logging.WARNING)
        return opened

    async def close_menu(self) -> None:
        """Close a professor's menu with Escape, pressed only while it shows."""
        if await self.menu_open():
            await node_helpers.press_key_until_gone(self.client, Keycode.ESC, self.menu_open, timeout=MENU_WAIT)

    async def collect(self, action: Collect) -> bool | None:
        place = bloop_game.GENERATOR_PLACES[action.move]
        if not await self.go(place):
            return False
        if not await self.prompt(place):
            return True
        if action.move is Move.ULTIMATE:
            # The Ultimate has no coin to watch leave: its prompt going is the pickup.
            async def taken() -> bool:
                return not await self.client.is_in_npc_range()
        else:

            async def taken() -> bool:
                return action.move not in (await read_board(self.client, self.names)).coins

        if not await self.press_until(taken):
            self.log(f"the {action.move.value} token was not taken at {place.name}", logging.WARNING)
            return True
        self.memory.collected(action.move)
        return None

    async def deposit(self, action: Deposit) -> bool | None:
        place = bloop_game.TRANSMITTER
        if not await self.go(place):
            return False
        if not await self.prompt(place):
            return True
        before = self.board.bloop_ids
        new: set[int] = set()

        async def landed() -> bool:
            board = await read_board(self.client, self.names)
            new.update(board.bloop_ids - before)
            return bool(new)

        if not await self.press_until(landed):
            self.log(f"the {action.move.value} token did not reach Bloop's timeline", logging.WARNING)
            return True
        self.memory.deposited()

        # A new token rises into its slot from under the map; until it is there the planner would
        # count the position as open, and fetch for it again.
        async def in_slot() -> bool:
            board = await read_board(self.client, self.names)
            return bool(new & {t.gid for t in board.bloop}) or not (new & board.bloop_ids)

        await node_helpers.poll_until(in_slot, TAKE_WAIT, bloop_planner.POLL_SECONDS)
        return None

    async def wait(self, action: Wait) -> bool | None:
        if action.place is not None and not await self.go(action.place):
            return False
        await asyncio.sleep(bloop_planner.POLL_SECONDS)
        return None

    async def step(self, action: Action) -> bool | None:
        match action:
            case Request():
                return await self.request(action)
            case Collect():
                return await self.collect(action)
            case Deposit():
                return await self.deposit(action)
            case Wait():
                return await self.wait(action)


def _describe(action: Action) -> str:
    match action:
        case Request():
            return f"ask {action.professor.name.title()} for {action.move.value} ({action.why})"
        case Collect():
            return f"collect {action.move.value} ({action.why})"
        case Deposit():
            return f"deposit {action.move.value}{' as a filler' if action.filler else ''} ({action.why})"
        case Wait():
            where = f" at {action.place.name}" if action.place else ""
            return f"wait{where} ({action.why})"


async def _await_start(game: _Game, timeout: float) -> bool | None:
    """Wait for the minigame to be running. Whether it was seen starting; None if it never ran."""
    board = await game.read()
    if board.running:
        return False
    if await node_helpers.poll_until(lambda: _running(game), timeout, bloop_planner.POLL_SECONDS):
        return True
    return None


async def _running(game: _Game) -> bool:
    return (await game.read()).running


async def run(machine, clients: list, params: dict) -> str:
    zone: str = params["zone"]
    start_timeout: float = params.get("start_timeout", START_TIMEOUT)
    time_limit: float = params.get("time_limit", TIME_LIMIT)

    if len(clients) != 1:
        machine.log(
            f"play_bloop_minigame: FAILURE: the minigame is played alone, and {len(clients)} players are in the bot",
            logging.WARNING,
        )
        return "FAILURE"
    client = clients[0]
    if not await node_helpers.in_expected_zone(machine, clients, zone):
        return "FAILURE"

    game = _Game(machine, client)
    saw_start = await _await_start(game, start_timeout)
    if saw_start is None:
        game.log(f"FAILURE: the minigame did not start within {start_timeout:.0f}s", logging.WARNING)
        return "FAILURE"
    started = time.monotonic()
    clock = RoundClock(started, saw_start=saw_start)
    game.log("the minigame is running" + ("" if saw_start else ", and was before the node began"))

    ended_at: float | None = None
    failures = 0
    last: str | None = None
    while True:
        board = await game.read()
        now = time.monotonic()
        if board.won:
            game.log("Sinek fell: SUCCESS")
            return "SUCCESS"
        if not board.running:
            ended_at = ended_at if ended_at is not None else now
            if now - ended_at >= LOSS_SETTLE:
                game.log("the minigame ended with no boss chest: LOST", logging.WARNING)
                return "LOST"
            await asyncio.sleep(bloop_planner.POLL_SECONDS)
            continue
        ended_at = None
        if now - started > time_limit:
            game.log(f"FAILURE: the game ran past Time Limit ({time_limit:.0f}s)", logging.WARNING)
            return "FAILURE"
        if clock.update(board, now):
            game.log(
                f"round ended: Sinek next {[t.move.value for t in board.sinek]}, Bloop {[t.move.value for t in board.bloop]}",
                logging.DEBUG,
            )

        cutscene = await client.is_in_dialog()
        if cutscene:
            # The Ultimate's cutscene, or Tarrak's word that the Ultimate is ready, which must be
            # closed before the player can move. A page pressed in the cutscene skips nothing it needs.
            await node_helpers.advance_dialog_once(client)
        snap = snapshot(board, now, game.at, clock.round_ended, cutscene=cutscene)
        game.memory.observe(snap)
        action = bloop_planner.decide(snap, game.memory)

        said = _describe(action)
        if said != last:
            game.log(said, logging.DEBUG if isinstance(action, Wait) else logging.INFO)
            last = said
        went = await game.step(action)
        if went is False:
            return "FAILURE"
        failures = failures + 1 if went else 0
        if failures >= MAX_STEP_FAILURES:
            game.log(f"FAILURE: {failures} steps in a row went wrong", logging.WARNING)
            return "FAILURE"
        if went:
            last = None  # say the step again when it is retried
