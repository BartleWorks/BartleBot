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
from bartleby.runtime.press_leases import press_lease
from wizwalker import XYZ, Keycode

from bartlebot.nodes import node_helpers, walking
from bartlebot.nodes.help_text import ZONE_AT_START, seconds
from bartlebot.nodes.minigames import bloop_game, bloop_planner
from bartlebot.nodes.minigames.bloop_game import Move, Place, Professor
from bartlebot.nodes.minigames.bloop_planner import Action, Collect, Deposit, Memory, Request, Snapshot, Wait
from bartlebot.nodes.param_schema import SAFETY_DELAY_OPTION, NodeSpec, ParamField, ReturnSpec

logger = logging.getLogger(__name__)

#: How long the game may take to start once the node runs: the Anti-Bloop Device holds the wizard
#: about 19 s, and the ActionGoo appear about 26 s after it is used.
START_TIMEOUT = 30.0
#: How long one game may run. The recorded win took 9.6 minutes.
TIME_LIMIT = 900.0
#: After the ActionGoo leave, how long to wait for the boss chest before calling the game lost.
LOSS_SETTLE = 5.0
#: How long the interact prompt may take to show once a walk ends at a place, and how many times
#: to try for it, stepping out to the place's reset point and back between tries.
PROMPT_WAIT = 2.0
PROMPT_TRIES = 3
#: How long a professor's line may take to show once he is asked, and to be pressed through.
LINE_WAIT = 1.5
#: How long past the moment an ask may go to wait for it at the professor: for the Ultimate, for a
#: token to land on a generator, which a professor brings back 10.1 to 15.5 s after being asked.
ASK_GRACE = 6.0
#: How many times to open a professor's menu for an entry that isn't in view, stepping out of his
#: reach and back between tries.
MENU_TRIES = 3
#: The entries a professor's menu shows without scrolling. A fourth is below the list, and a click
#: aimed at it lands on whatever is there (the spellbook's button, the third game played).
MENU_ROWS = 3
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

    A round end is seen only at the next read, and a walk reads nothing, so it can be seen seconds
    late: taken as the time it was seen, the ends of one game drifted by up to 6 s, gaps of 17.6 s
    then 7.6 s where every round is 12.2 s, and every deadline the planner set moved late with them
    (Monster Chasm, 2026-12-04). So an end is put where the rounds' length says it fell, kept
    between the read before, which had not seen it, and the read that did. An end put wrong is put
    less wrong at every end after, since each is kept within the span its own reads allow.
    """

    def __init__(self, now: float, *, saw_start: bool) -> None:
        self.round_ended = now - FIRST_ROUND_LEAD if saw_start else now - bloop_game.ROUND_SECONDS
        #: How many round ends have been seen.
        self.ends = 0
        self._sinek: frozenset[int] | None = None
        self._read_at = now

    def update(self, board: Board, now: float) -> bool:
        """Fold in *board*, read at *now*. Whether a round ended since the last."""
        ended = self._sinek is not None and bool(self._sinek - board.sinek_ids)
        if ended:
            rounds = max(1, round((now - self.round_ended) / bloop_game.ROUND_SECONDS))
            due = self.round_ended + rounds * bloop_game.ROUND_SECONDS
            self.round_ended = min(now, max(self._read_at, due))
            self.ends += 1
        self._sinek = board.sinek_ids
        self._read_at = now
        return ended


def snapshot(
    board: Board,
    now: float,
    at: tuple[float, float],
    round_ended: float,
    *,
    cutscene: bool,
    rising: tuple[Move, ...] = (),
) -> Snapshot:
    """What the planner sees. *rising* are tokens deposited and not yet in their slots, which
    stand at the end of Bloop's queue: the planner counts them as in it."""
    return Snapshot(
        now=now,
        at=at,
        sinek=tuple(t.move for t in board.sinek),
        bloop=tuple(t.move for t in board.bloop) + rising,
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
        #: When the tokens on the generators last changed, and when the wizard last walked into
        #: reach of where it stands: a professor's menu is what it was as his prompt came up.
        self.coins_changed = 0.0
        self.entered = 0.0
        #: The round clock, once the game is seen running: every read inside a step feeds it too.
        self.clock: RoundClock | None = None
        #: Tokens deposited here and not yet seen in their slots, by global id (:meth:`queued`).
        self.rising: dict[int, Move] = {}

    async def read(self) -> Board:
        """Read the board, and fold it into what is known: the round clock, the coins, who left."""
        previous = self.board
        self.board = await read_board(self.client, self.names)
        now = time.monotonic()
        if self.board.coins != previous.coins:
            self.coins_changed = now
        for professor in previous.present - self.board.present:
            if (order := self.memory.orders.get(professor)) is not None and not order.left:
                name = bloop_game.PROFESSOR_PLACES[professor].name
                self.log(f"{name} left {now - order.asked_at:.1f}s after the ask", logging.DEBUG)
        if self.clock is not None and self.clock.update(self.board, now):
            self.log(
                f"round ended: Sinek next {[t.move.value for t in self.board.sinek]}, "
                f"Bloop {[t.move.value for t in self.board.bloop]}",
                logging.DEBUG,
            )
        pos = await self.client.body.position()
        self.at = (pos.x, pos.y)
        return self.board

    def queued(self) -> tuple[Move, ...]:
        """The tokens deposited here still rising into their slots, the last of Bloop's queue.

        One is dropped once it reads in its slot, or out of the list.
        """
        in_slot = {t.gid for t in self.board.bloop}
        self.rising = {
            gid: move for gid, move in self.rising.items() if gid in self.board.bloop_ids and gid not in in_slot
        }
        return tuple(self.rising.values())

    def log(self, text: str, level: int = logging.INFO) -> None:
        self.machine.log(f"play_bloop_minigame: {text}", level)

    # --- moving ---

    async def go(self, place: Place, point: tuple[float, float, float] | None = None, *, approach: bool = True) -> bool:
        """Walk to *place*'s interact point (or *point*), unless already there. False if the walk failed."""
        point = point or place.interact
        if math.dist(self.at, point[:2]) <= AT_PLACE:
            return True
        return await self.walk(place, point, approach=approach)

    async def walk(self, place: Place, point: tuple[float, float, float], *, approach: bool) -> bool:
        """Walk to *point*, near *place*, wherever the wizard stands. False, logged, if the walk failed."""
        walked = await walking.walk_clients(self.machine, [self.client], XYZ(*point), approach=approach)
        if not walked[0].ok:
            self.log(f"FAILURE: could not walk to {place.name}", logging.WARNING)
            return False
        pos = await self.client.body.position()
        self.at = (pos.x, pos.y)
        self.entered = time.monotonic()
        return True

    async def prompt(self, place: Place, point: tuple[float, float, float] | None = None) -> bool | None:
        """Wait for the interact prompt at *place*, as a step returns: None once it shows.

        A generator's prompt shows only on walking into its reach, so one whose token arrived with
        the wizard already in reach never shows where it stands. So a prompt that doesn't show
        sends the wizard out to *place*'s reset point and back, :data:`PROMPT_TRIES` times in all,
        as Interact's reset does.
        """
        for attempt in range(1, PROMPT_TRIES + 1):
            if await node_helpers.poll_until(self.client.is_in_npc_range, PROMPT_WAIT, bloop_planner.POLL_SECONDS):
                return None
            if attempt == PROMPT_TRIES:
                break
            self.log(f"no interact prompt at {place.name}; out to its reset point and back", logging.DEBUG)
            if not await self.walk(place, place.reset, approach=False):
                return False
            if not await self.walk(place, point or place.interact, approach=True):
                return False
        self.log(f"no interact prompt at {place.name}", logging.WARNING)
        return True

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
        # The Ultimate's entry shows only in a menu whose prompt came up while a token waited, so
        # Tarrak is waited for out of his reach, and walked up to once one does.
        early = action.move is Move.ULTIMATE and not self.board.coins
        if not await self.go(place, place.reset if early else point, approach=not early):
            return False
        if not await self.await_turn(action):
            return None
        if early and not await self.walk(place, point or place.interact, approach=True):
            return False
        if self.coins_changed > self.entered and not await self.reenter(place, point):
            return False
        if (went := await self.prompt(place, point)) is not None:
            return went
        text = bloop_game.MENU_TEXT[action.move]
        for attempt in range(1, MENU_TRIES + 1):
            if not await self.open_menu(place):
                return True
            entry, rows = await self.menu_entry(text)
            if entry is not None:
                break
            self.log(f"{place.name}'s menu shows no {text!r} in view (it lists {rows}, try {attempt})", logging.WARNING)
            await self.close_menu()
            if attempt == MENU_TRIES:
                return True
            if not await self.reenter(place, point):
                return False
        if not await node_helpers.click_window(self.client, entry):
            self.log(f"{text!r} on {place.name}'s menu could not be clicked", logging.WARNING)
            await self.close_menu()
            return True
        self.memory.requested(professor, action.move, time.monotonic())
        if not await node_helpers.poll_until(self.menu_closed, MENU_WAIT, bloop_planner.POLL_SECONDS):
            await self.close_menu()
        await self.close_line(place)
        return None

    async def close_line(self, place: Place) -> None:
        """Press through the line a professor says once asked, before walking on.

        Left to the dialogue watcher, it was pressed about 0.6 s after the click, pausing the walk
        already under way (26 of 26 asks, 2026-12-04); and a professor who leaves only once his
        line is closed would make every token that much later. A professor with nothing to say
        costs :data:`LINE_WAIT`.
        """
        if not await node_helpers.poll_until(self.client.is_in_dialog, LINE_WAIT, bloop_planner.POLL_SECONDS):
            self.log(f"{place.name} said nothing once asked", logging.DEBUG)
            return
        give_up = time.monotonic() + LINE_WAIT
        while await node_helpers.advance_dialog_once(self.client) and time.monotonic() < give_up:
            pass

    async def await_turn(self, action: Request) -> bool:
        """Stand at the professor until *action* may be asked. False if the moment never came.

        The planner chose this ask knowing the moment it may go, so it is carried through, as the
        simulator plays it, rather than weighed again every pass: once the token Tarrak waits for
        lands, the next pass would collect it first, and he would never be asked (the first game
        played, 2026-12-04). The Ultimate's entry shows only while a token waits on a generator, so
        Tarrak is asked once one does. Given up, for the next pass to decide again, if the game stops
        or :data:`ASK_GRACE` passes the moment with nothing waiting.
        """
        give_up = max(action.not_before, time.monotonic()) + ASK_GRACE
        while True:
            board = await self.read()
            if board.won or not board.running:
                return False
            now = time.monotonic()
            if now >= action.not_before and (action.move is not Move.ULTIMATE or board.coins):
                return True
            if now >= give_up:
                self.log(
                    f"gave up waiting to ask {bloop_game.PROFESSOR_PLACES[action.professor].name} for {action.move.value}",
                    logging.DEBUG,
                )
                return False
            await asyncio.sleep(bloop_planner.POLL_SECONDS)

    async def menu_entry(self, text: str) -> tuple[object | None, list[str]]:
        """The open menu's entry reading *text*, if it is in view, and what each visible entry reads.

        In view is among the first :data:`MENU_ROWS` named entries: the list shows that many
        without scrolling. The Ultimate, last of four, is in view only once a token on a generator
        has taken its move's entry away, in a menu whose prompt came up after it landed
        (:meth:`reenter`). A hidden entry stays in the menu's tree, so visibility is read for each.
        The menu also holds option buttons that read visible but name no move; they are not rows
        of the list, so they never push an entry out of view, and what they read is listed in
        quotes for the log.
        """
        found = None
        rows: list[str] = []
        named = 0
        for window in await node_helpers.find_windows_by_path(self.client.root_window, bloop_game.MENU_OPTION_PATH):
            if not await window.is_visible():
                continue
            label = None
            for candidate in bloop_game.MENU_TEXT.values():
                if await node_helpers.window_text_matches(window, candidate):
                    label = candidate
                    break
            if label is None:
                rows.append(f"?{await _window_text(window)!r}")
                continue
            if label == text and named < MENU_ROWS and not await window.is_control_grayed():
                found = window
            named += 1
            rows.append(label)
        return found, rows

    async def reenter(self, place: Place, point: tuple[float, float, float] | None) -> bool:
        """Step out of *place*'s reach, to its reset point, and back, for a prompt that comes up anew.

        A professor's menu lists what it would have as his prompt came up: a wizard who stays in
        reach while a token lands sees the menu of before, which hides the Ultimate (the user's
        finding, 2026-12-04, after the third game played). False if a walk failed.
        """
        self.log(f"out of {place.name}'s reach and back, for a menu of now", logging.DEBUG)
        return await self.walk(place, place.reset, approach=False) and await self.walk(
            place, point or place.interact, approach=True
        )

    async def menu_open(self) -> bool:
        return await node_helpers.is_visible_by_path(self.client, bloop_game.MENU_PATH)

    async def close_spellbook(self) -> None:
        """Close the spellbook if it is open: its settings over the board block every prompt.

        A stray Escape opens it, and so does a click that misses the menu. Clicked shut by its
        close button, the one way that cannot open it again.
        """
        if await node_helpers.is_spellbook_open(self.client):
            self.log("the spellbook is open over the board; closing it", logging.WARNING)
            await node_helpers.close_spellbook(self.client)

    async def menu_closed(self) -> bool:
        return not await self.menu_open()

    async def open_menu(self, place: Place) -> bool:
        """Press X until the professor's menu shows, clicking through any dialogue before it."""
        await self.close_spellbook()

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
        """Close a professor's menu with one Escape, sent only while it shows.

        One keydown and one keyup, never more: an Escape with nothing open opens the spellbook's
        settings over the board, which blocks every prompt after it. ``send_key`` holds a key by
        repeating its keydown every 0.05 s, so even a 0.1 s press is two Escapes, and the second
        opened the settings each time (Monster Chasm, 2026-12-04). ``send_hotkey`` with no
        modifiers sends the one pair. The menu can also read open a moment after it has closed,
        so it is waited for, never pressed again; :meth:`close_spellbook` is the net under both.
        """
        if not await self.menu_open():
            return
        async with press_lease(self.client):
            await self.client.send_hotkey([], Keycode.ESC)
        if not await node_helpers.poll_until(self.menu_closed, MENU_WAIT, bloop_planner.POLL_SECONDS):
            self.log(f"a professor's menu still reads open {MENU_WAIT}s after Escape", logging.WARNING)

    async def collect(self, action: Collect) -> bool | None:
        place = bloop_game.GENERATOR_PLACES[action.move]
        if not await self.go(place):
            return False
        if (went := await self.prompt(place)) is not None:
            return went
        if action.move is Move.ULTIMATE:
            # The Ultimate has no coin to watch leave: its prompt going is the pickup.
            async def taken() -> bool:
                return not await self.client.is_in_npc_range()
        else:
            # One read of the entity list can miss an entity freed or moved while it is read, and a
            # pickup once counted on a single missing read took nothing (the third game played,
            # 2026-12-04). So the token must be seen here first, and missed twice in a row after.
            if not await self.coin_seen(action.move):
                self.log(f"no {action.move.value} token on {place.name}", logging.WARNING)
                return True
            misses = 0

            async def taken() -> bool:
                nonlocal misses
                misses = misses + 1 if not await self.coin_seen(action.move) else 0
                return misses >= 2

        if not await self.press_until(taken):
            self.log(f"the {action.move.value} token was not taken at {place.name}", logging.WARNING)
            return True
        self.memory.collected(action.move)
        return None

    async def coin_seen(self, move: Move) -> bool:
        """Whether *move*'s token reads on its generator now."""
        return move in (await self.read()).coins

    async def deposit(self, action: Deposit) -> bool | None:
        place = bloop_game.TRANSMITTER
        if not await self.go(place):
            return False
        if (went := await self.prompt(place)) is not None:
            if went:
                # The transmitter showed no prompt to empty hands in the third game played, which
                # looped here on a pickup that took nothing: none after every try is taken to mean
                # nothing is in hand, whatever was thought collected.
                self.log(f"no {action.move.value} token in hand after all; planning without it", logging.WARNING)
                self.memory.deposited()
            return went
        before = self.board.bloop_ids
        new: set[int] = set()

        async def landed() -> bool:
            board = await self.read()
            new.update(board.bloop_ids - before)
            return bool(new)

        if not await self.press_until(landed):
            self.log(f"the {action.move.value} token did not reach Bloop's timeline", logging.WARNING)
            return True
        self.memory.deposited()
        # The new token rises into its slot from under the map, which took a median 1.9 s a deposit
        # standing here (43 s of a 298 s game, 2026-12-04). The planner counts it in Bloop's queue
        # from now (queued), so the player goes on at once rather than fetch for its position again.
        self.rising.update(dict.fromkeys(new, action.move))
        return None

    async def wait(self, action: Wait) -> bool | None:
        """Wait at a professor where it is asked, and anywhere else at the reset point, out of reach:
        a generator's prompt shows only on walking in, so a token waited for in reach shows none."""
        place = action.place
        if place is not None:
            at_professor = place in bloop_game.PROFESSOR_PLACES.values()
            point = place.interact if at_professor else place.reset
            if not await self.go(place, point, approach=at_professor):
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


async def _window_text(window) -> str:
    """What one window reads, for the log; '' when it has no text the game lets us read."""
    try:
        return node_helpers.strip_html(await window.maybe_text() or "")
    except Exception:
        logger.debug("Could not read a menu entry's text", exc_info=True)
        return ""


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
    game.clock = RoundClock(started, saw_start=saw_start)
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
        await game.close_spellbook()
        cutscene = await client.is_in_dialog()
        if cutscene:
            # The Ultimate's cutscene, or Tarrak's word that the Ultimate is ready, which must be
            # closed before the player can move. A page pressed in the cutscene skips nothing it needs.
            await node_helpers.advance_dialog_once(client)
        snap = snapshot(board, now, game.at, game.clock.round_ended, cutscene=cutscene, rising=game.queued())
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
            # A step mended by the next pass is retried after a look at the board, never at once: six
            # instant retries once spent MAX_STEP_FAILURES in 30 ms on a token a second away.
            await asyncio.sleep(bloop_planner.POLL_SECONDS)
