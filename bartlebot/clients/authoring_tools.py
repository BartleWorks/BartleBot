"""Hands-on utilities for driving several clients while authoring a bot (#81).

Recording a bot means walking four wizards through a dungeon by hand, and moving each one
separately is most of the work. These are the utilities that take it away, much the set a
Deimos user reaches for while multiboxing:

* **TP to player** ports every other player to the source player through the friends list,
  which is the one that crosses zones and realms. It is ``teleport_to_friend``'s hooked-player
  half, run outside a bot.
* **Speed** multiplies every player's walking speed, up to 2.0x, and keeps it multiplied
  across zone changes -- the game rewrites the value on every door. It is core's
  ``SpeedBoost``.
* **Auto-combat** fights any battle a player is pulled into, with the open bot's default
  Duel Strategy, or the built-in one when it has none. It is core's ``CombatRun``, one for
  each fight session, as a run's ambient combat is: every round is cast under an
  ``Owner.COMBAT`` lease, and a fight none of our players in it can damage is fled by all of
  them together, never by one alone.
* **Auto-dialogue** advances every player's NPC dialogue as it opens, and declines any side
  quest offered on the way. It is core's ``AutoDialogue``, which presses under an
  ``Owner.HOTKEY`` lease and skips a player someone else holds until its next tick.
* **Speed-authoring** (#85) arms keys 1-0 inside a game window: each adds its hotbar node
  after the selected one and starts recording it, so a dungeon is recorded without leaving
  the game. ``BotCanvas.speed_insert`` places the node; the toggle only says when the keys
  are live, which ``slot_keys_armed`` decides.

**Going to a spot by hand** (:meth:`AuthoringTools.walk_to`, the param form's and the entity
browser's go-to buttons) walks every player there, under ``Owner.MOVEMENT`` leases. XYZ sync
and the client card's TP to Camera are gone: they wrote a position, and nothing but
``walking.hop`` does (Stage 7 of #322).

**Every press is leased** on the app's one arbiter, which the run's machine takes its own
leases on too (Stage 2 of #301), so no two of these press on one client at once. TP to player
holds each mover under ``Owner.HOTKEY`` while it clicks through the friends list, and lets go
before the loading screens. Speed, Auto-dialogue and Auto-combat are core's helpers, named
above; TP to player is BartleBot's own ``node_helpers.gather_at_player``, the port a run's
Teleport to Friend makes.

The *source* of TP to player is the game window that last had focus, falling back to
Player 1. "Last", because clicking a button in BartleBot takes the focus away from the game.

None of this belongs in a run. A run walks at the game's own speed -- its timeouts and a
recording's pacing assume it -- and fights with its own ``handle_combat`` nodes, which would
race an auto-combat task for the same cards, and advances dialogue with its own watcher. So a
run switches the toggles off before it starts (``suspend_for_run``), and every action refuses while one is in progress. A run
switches speed-authoring off too: its keys add nodes, and a run's canvas takes none.

Auto-combat refuses PvP exactly as a run does: ``restriction_for`` is the check the health
monitor's watcher makes, and a hit turns auto-combat off rather than fighting the duel.

Speed is switched off for now, behind :data:`SPEED_TOGGLE_ENABLED` (Stage 0 of #322).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from enum import StrEnum
from types import SimpleNamespace

from bartleby.runtime.actions.helpers import AutoDialogue, Member, SpeedBoost
from bartleby.runtime.arbiter import Arbiter, LeaseLost, Owner
from bartleby.runtime.combat.fight import CombatRun, FightEnd
from bartleby.runtime.game import wizard_names
from bartleby.runtime.timing import POLL_INTERVAL

from bartlebot.bot.client_health_monitor import restriction_for
from bartlebot.nodes import node_helpers, walking
from bartlebot.nodes.combat_runner import resolve_combat

logger = logging.getLogger(__name__)


class AuthoringAction(StrEnum):
    """The utilities, by the id their hotkey is stored under in settings.

    In Bar A's order, which is also the Settings tab's and the default F-keys': the moves,
    then the toggles that act on every player, then speed-authoring, which acts on the canvas.
    """

    TP_TO_FOCUSED = "tp_to_focused"
    TOGGLE_SPEED = "toggle_speed"
    TOGGLE_COMBAT = "toggle_combat"
    TOGGLE_DIALOGUE = "toggle_dialogue"
    TOGGLE_SPEED_AUTHORING = "toggle_speed_authoring"


#: Whether Speed can be switched on at all. Off until the user's go-ahead: how a boost above a
#: wizard's own speed affects the server's snapbacks is not understood yet, so nothing in
#: BartleBot writes one, as BartleBuddy's followers write none (``FOLLOWERS_WRITE_SPEED``).
#: While it is False, ``set_speed(True)`` turns nothing on, and the Speed button, its hotkey
#: and Settings › Authoring's Speed rows are left out. The saved multiplier and hotkey stay in
#: settings.json untouched, so setting it True brings Speed back as the user left it.
SPEED_TOGGLE_ENABLED = False


def shown_actions() -> tuple[AuthoringAction, ...]:
    """The actions a surface offers: every one, less Speed while it is switched off."""
    return tuple(a for a in AuthoringAction if SPEED_TOGGLE_ENABLED or a is not AuthoringAction.TOGGLE_SPEED)


def shown_hotkeys(bindings: dict[str, str]) -> dict[str, str]:
    """*bindings* less the actions :func:`shown_actions` leaves out, for registering."""
    shown = {a.value for a in shown_actions()}
    return {action: key for action, key in bindings.items() if action in shown}


#: What each action is called on a button and in a settings row.
ACTION_LABELS: dict[AuthoringAction, str] = {
    AuthoringAction.TP_TO_FOCUSED: "Teleport to player",
    AuthoringAction.TOGGLE_SPEED: "Speed",
    AuthoringAction.TOGGLE_COMBAT: "Auto-combat",
    AuthoringAction.TOGGLE_DIALOGUE: "Auto-dialogue",
    AuthoringAction.TOGGLE_SPEED_AUTHORING: "Speed-authoring",
}


#: The keys speed-authoring takes while it is on: the favorites bar's slots, 1-9 then 0.
SLOT_KEYS: tuple[str, ...] = tuple(str(n) for n in (*range(1, 10), 0))


def slot_keys_armed(*, speed_authoring: bool, game_focused: bool, editing: bool, run_active: bool) -> bool:
    """Whether speed-authoring's keys 1-0 should be registered (#85).

    Only while it is switched on, since while registered the digits are taken from the
    game's chat as well; only while a game window has the keyboard, as for every
    authoring key; and only while the canvas can take a node, in Edit mode with no run.
    """
    return speed_authoring and game_focused and editing and not run_active


def source_index(clients: list, hwnd: int | None) -> int:
    """The index of the client whose window is *hwnd*, or 0 (Player 1) when none is."""
    for i, client in enumerate(clients):
        if hwnd is not None and getattr(client, "window_handle", None) == hwnd:
            return i
    return 0


class _ModuleLog:
    """The one method ``node_helpers.gather_at_player`` needs from a machine: ``log``.

    Outside a run there is no machine and no node to file a record under, so the helper's
    reasons go to this module's logger instead.
    """

    @staticmethod
    def log(message: str, level: int = logging.INFO) -> None:
        logger.log(level, "TP to player: %s", message)


class _HandWalk:
    """What ``walking.walk_clients`` needs from a machine, for a walk by hand outside a run: the
    app's arbiter, the open bot's Avoid Mobs (or the app setting's with none open), and
    ``log``, to this module's logger."""

    def __init__(self, arbiter: Arbiter, bot_config) -> None:
        self.arbiter = arbiter
        self._config = bot_config

    def get_option(self, name: str, default=None):
        from bartlebot.options import option_values  # noqa: PLC0415 - keeps settings out of import time

        # The open bot's value first; with no bot open, or one without the option, the app setting's.
        value = option_values.UNSET
        if self._config is not None:
            value = option_values.option_value(self._config, name, option_values.UNSET)
        if value is option_values.UNSET:
            value = option_values.app_value(name)
        return default if value is option_values.UNSET else value

    @staticmethod
    def log(message: str, level: int = logging.INFO) -> None:
        logger.log(level, "Go to: %s", message)


#: The tools the app made, for a surface with no way to be handed them (the go-to buttons).
_current: AuthoringTools | None = None


def current() -> AuthoringTools | None:
    """The :class:`AuthoringTools` the app made, or None before it has (and in most tests)."""
    return _current


class AuthoringTools:
    """The state behind the utilities: four toggles, and at most one action in flight.

    *clients* and *bot_config* are getters rather than values, because both change under
    it: clients hook and unhook, and the open bot is swapped whenever a file is opened.
    *on_change* is called whenever a toggle flips or an action starts or ends, so a surface
    can redraw; it is guarded, since a GUI exception must not kill a toggle's task.
    *arbiter* is the app's one arbiter: every lease the tools take is taken on it.
    """

    def __init__(
        self,
        clients: Callable[[], list],
        bot_config: Callable[[], object | None],
        speed_multiplier: Callable[[], float],
        *,
        arbiter: Arbiter,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        global _current
        self._clients = clients
        self._bot_config = bot_config
        self._on_change = on_change
        self._run_active = False
        self._arbiter = arbiter

        self._speed = SpeedBoost(self._arbiter, self._members, speed_multiplier, on_change=self._changed)
        self._dialogue = AutoDialogue(self._arbiter, self._members, on_change=self._changed)

        self._combat_task: asyncio.Task | None = None
        # The fight session under way: its run, the players it was made for, and each
        # fighting player's combat task in it, by window handle.
        self._session: CombatRun | None = None
        self._session_players: set[int] = set()
        self._fights: dict[int, asyncio.Task] = {}

        self._action_task: asyncio.Task | None = None

        self._speed_authoring = False
        _current = self

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def speed_on(self) -> bool:
        return self._speed.on

    @property
    def combat_on(self) -> bool:
        return self._combat_task is not None

    @property
    def dialogue_on(self) -> bool:
        return self._dialogue.on

    def _members(self) -> list[Member]:
        """Every hooked client, by its player number."""
        return [Member(client, i + 1) for i, client in enumerate(self._clients())]

    @property
    def speed_authoring_on(self) -> bool:
        """Whether keys 1-0 add hotbar nodes from inside a game window (#85)."""
        return self._speed_authoring

    def set_speed_authoring(self, on: bool) -> None:
        if on == self._speed_authoring:
            return
        if on and self._refuse_during_run("Speed-authoring"):
            return
        self._speed_authoring = on
        logger.info("Speed-authoring %s", "on: keys 1-0 add hotbar nodes from a game window" if on else "off")
        self._changed()

    @property
    def busy(self) -> bool:
        """Whether a TP to player is in flight."""
        return self._action_task is not None and not self._action_task.done()

    @property
    def run_active(self) -> bool:
        return self._run_active

    def _changed(self) -> None:
        if self._on_change:
            try:
                self._on_change()
            except Exception:
                logger.exception("AuthoringTools on_change raised")

    def _refuse_during_run(self, what: str) -> bool:
        if self._run_active:
            logger.info("%s is not available while a bot is running", what)
            return True
        return False

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    async def perform(self, action: AuthoringAction, source_hwnd: int | None) -> None:
        """Do *action*, the way its button or hotkey asks for it."""
        if action is AuthoringAction.TP_TO_FOCUSED:
            await self.tp_to_player(source_hwnd)
        elif action is AuthoringAction.TOGGLE_SPEED:
            await self.set_speed(not self.speed_on)
        elif action is AuthoringAction.TOGGLE_COMBAT:
            await self.set_auto_combat(not self.combat_on)
        elif action is AuthoringAction.TOGGLE_SPEED_AUTHORING:
            self.set_speed_authoring(not self.speed_authoring_on)
        elif action is AuthoringAction.TOGGLE_DIALOGUE:
            await self.set_auto_dialogue(not self.dialogue_on)

    # ------------------------------------------------------------------
    # Speed
    # ------------------------------------------------------------------

    async def set_speed(self, on: bool) -> None:
        if on and not self.speed_on and not SPEED_TOGGLE_ENABLED:
            logger.info("Speed is switched off for now: every player walks at their own speed")
            return
        if on and not self.speed_on and self._refuse_during_run("Speed"):
            return
        await self._speed.set(on)

    # ------------------------------------------------------------------
    # Auto-combat
    # ------------------------------------------------------------------

    async def set_auto_combat(self, on: bool) -> None:
        if on == self.combat_on:
            return
        if on:
            if self._refuse_during_run("Auto-combat"):
                return
            self._combat_task = asyncio.create_task(self._combat_loop())
            logger.info("Auto-combat on")
        else:
            task, self._combat_task = self._combat_task, None
            await _cancel(task)
            await self._cancel_fights()
            logger.info("Auto-combat off")
        self._changed()

    async def _combat_loop(self) -> None:
        while True:
            self._end_session_if_over()
            clients = list(self._clients())
            for index, client in enumerate(clients):
                if self._fighting(client):
                    continue
                try:
                    if not await client.in_battle():
                        continue
                    hit = await restriction_for(client)
                except Exception:
                    continue
                if hit is not None:
                    logger.warning(
                        "Auto-combat off: P%d is in %s, which BartleBot does not automate",
                        index + 1,
                        hit.describe(),
                    )
                    # Off from inside its own task: drop the handle first so nothing awaits
                    # this task cancelling itself.
                    self._combat_task = None
                    await self._cancel_fights()
                    self._changed()
                    return
                await self._start_fight(clients, index)
            await asyncio.sleep(POLL_INTERVAL)

    def _fighting(self, client) -> bool:
        task = self._fights.get(client.window_handle)
        return task is not None and not task.done()

    async def _start_fight(self, clients: list, index: int) -> None:
        """Start player *index*'s combat, in the fight session under way or in a new one.

        A session spans every fight from the first player seen in battle until none of its
        players is fighting, as a run's ambient session does, so the players in one fight
        share one watch and flee it together. Its players are the ones hooked when it began;
        a player hooked later is fought for from the next session.
        """
        client = clients[index]
        if self._session is None:
            self._session = CombatRun(
                {c: i + 1 for i, c in enumerate(clients)},
                _combat_log,
                None,  # no time limit: the player is at the keyboard, as in a fight by hand
                hold=lambda c: self._arbiter.acquire(c, Owner.COMBAT, detail="casting"),
            )
            self._session_players = {c.window_handle for c in clients}
            await self._session.identify()
        if client.window_handle not in self._session_players:
            return
        if self._session.start(client, self._dsl_for(index, len(clients))):
            logger.info("Auto-combat: P%d is in a fight", index + 1)
            self._fights[client.window_handle] = self._session.tasks[-1]  # the task start just made

    def _end_session_if_over(self) -> None:
        """Close the fight session once none of its players is fighting, and say how it ended."""
        session = self._session
        if session is None or session.busy:
            return
        self._session = None
        self._fights.clear()
        result = session.result()
        for number, error in result.errors:
            logger.error("Auto-combat: P%d's fight could not be handled", number, exc_info=error)
        if result.end is FightEnd.FLED:
            logger.info("Auto-combat: no player in the fight could damage the enemies, so all of them fled")

    def _dsl_for(self, index: int, count: int) -> str:
        """Player *index*'s DSL from the open bot's default Duel Strategy, resolved as a run would."""
        stand_in = SimpleNamespace(bot_config=self._bot_config(), state="")
        dsls, _steps, _order, source, _level = resolve_combat(stand_in, True, count)
        logger.debug("Auto-combat: P%d fights with %s", index + 1, source)
        return dsls[index]

    async def _cancel_fights(self) -> None:
        fights = list(self._fights.values())
        self._fights.clear()
        self._session = None
        for task in fights:
            await _cancel(task)

    # ------------------------------------------------------------------
    # Auto-dialogue
    # ------------------------------------------------------------------

    async def set_auto_dialogue(self, on: bool) -> None:
        """Switch Auto-dialogue; core's ``AutoDialogue`` logs each switch and says side quests are declined."""
        if on and not self.dialogue_on and self._refuse_during_run("Auto-dialogue"):
            return
        await self._dialogue.set(on)

    # ------------------------------------------------------------------
    # Going somewhere: TP to player, and a walk by hand
    # ------------------------------------------------------------------

    def hold(self, client, detail: str):
        """``Owner.HOTKEY`` on *client*, for a click sequence one of the editor's surfaces sends.

        As the tools' own presses take it, on the app's one arbiter: the friend name field's
        read of a friends list. A game resizing to follow its tile waits for it, and Auto-combat
        may take the client from it.
        """
        return self._arbiter.acquire(client, Owner.HOTKEY, detail=detail)

    async def walk_to(self, clients: list, goal, *, approach: bool = False) -> bool:
        """Walk every one of *clients* to *goal*, as a node's walk would, and say whether all arrived.

        Refused while a bot runs, since the run's walks steer the same wizards. A fight met on
        the way is not waited out: Auto-combat, if it is on, takes the player from the walk
        at its first round, and the walk ends there. *approach* is ``walk_clients``':
        a goal inside an object the client lists is walked to its edge.
        """
        if self._refuse_during_run("Go to"):
            return False
        walked = await walking.walk_clients(
            _HandWalk(self._arbiter, self._bot_config()), clients, goal, approach=approach, wait_for_preempt=False
        )
        return all(w.ok for w in walked)

    async def tp_to_player(self, source_hwnd: int | None) -> None:
        """Port every other player to the source player through the friends list."""
        await self._run_action("TP to player", self._tp_to_player(source_hwnd))

    async def _run_action(self, what: str, work) -> None:
        if self.busy:
            logger.info("%s ignored: another one is still in progress", what)
            work.close()
            return
        if self._refuse_during_run(what):
            work.close()
            return
        self._action_task = asyncio.ensure_future(work)
        self._changed()
        try:
            await self._action_task
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s failed", what)
        finally:
            self._action_task = None
            self._changed()

    async def _tp_to_player(self, source_hwnd: int | None) -> None:
        clients = list(self._clients())
        if len(clients) < 2:
            logger.info("TP to player: there is no other player to port")
            return
        index = source_index(clients, source_hwnd)
        # Read from the cache ClientManager fills, never logged: a wizard name in a log ends
        # up in a bug report.
        name = wizard_names.cached_name(clients[index])
        if not name:
            logger.warning("TP to player: P%d's wizard name has not been detected yet", index + 1)
            return
        try:
            went = await node_helpers.gather_at_player(_ModuleLog, clients, index, name, hold=self._hold_movers)
        except LeaseLost as lost:
            # Auto-combat's round took a mover mid-click: that player is in a fight now.
            logger.info("TP to player: stopped, a player was taken (%s)", lost)
            return
        if went:
            logger.info("TP to player: every player is with P%d", index + 1)

    @contextlib.asynccontextmanager
    async def _hold_movers(self, movers: list):
        """``Owner.HOTKEY`` on every one of *movers*, taken in player order, for as long as TP clicks."""
        async with contextlib.AsyncExitStack() as stack:
            for client in movers:
                await stack.enter_async_context(self._arbiter.acquire(client, Owner.HOTKEY, detail="TP to player"))
            yield

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def suspend_for_run(self) -> None:
        """Switch everything off before a run, and refuse everything until it ends."""
        await _cancel(self._action_task)
        await self.set_speed(False)
        await self.set_auto_combat(False)
        await self.set_auto_dialogue(False)
        self.set_speed_authoring(False)
        self._run_active = True
        self._changed()

    def resume_after_run(self) -> None:
        self._run_active = False
        self._changed()

    async def release(self, client) -> None:
        """Give *client* its own speed back and stop its fight, before it is unhooked.

        After the unhook nothing can write to it, and a boost left behind lasts until the
        player's next zone change.
        """
        await self._speed.restore(client)
        task = self._fights.pop(client.window_handle, None)
        await _cancel(task)

    async def shutdown(self) -> None:
        """Switch everything off, for a quit or an unhook of every client."""
        await _cancel(self._action_task)
        await self.set_speed(False)
        await self.set_auto_combat(False)
        await self.set_auto_dialogue(False)
        self.set_speed_authoring(False)


def _combat_log(message: str, level: int = logging.INFO) -> None:
    """Where a fight session's lines go: this module's logger, as there is no run to file them under."""
    logger.log(level, "Auto-combat: %s", message)


async def _cancel(task: asyncio.Task | None) -> None:
    """Cancel *task* and wait for it to finish, unless it is the task doing the waiting."""
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
