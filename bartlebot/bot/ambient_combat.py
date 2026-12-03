"""One ambient combat session: a fight no node started, from detection until the FSM resumes (#116).

``BotMachine._ambient_combat_watcher`` notices a client in battle, pauses the FSM, cancels the
running node and waits for the loop to park. Everything after that is here:

1. Players proven to share a fighter's realm are its **helpers**. Each records where it stands
   (zone, position, mob clearance) and walks to the fight's center, which pulls it in.
   Everyone else helps too, by **porting** to a fighter first -- which puts the porter on the
   fighter's realm -- unless the bot keeps its players to their own realms (Player Realms is
   Separate) or has no port routes. Then they are left where they are. A port that is
   refused leaves that player where it is too.
   A helper in a late step of the duel the fight resolves to (#353) waits its round instead:
   short of the fight if it walks, where it stands if it ports, and walks or ports in during
   that round's planning phase, watching the fight through the players already in it.
2. The fighter's first cast is **held** until its helpers are in, or have given up, or
   AMBIENT_HELP_HOLD has passed since the later of its first planning phase and the latest
   join (core's ``bartleby.runtime.combat.hold``). The game restarts its 30s planning timer
   on every join, so the fighter still casts in round one. A late helper is no part of that
   hold: each round's cast waits for the late helpers walking in during it (core's
   ``RoundHold``), and only for those joining its own fight.
3. **Every client seen in battle** gets its combat run with its own slot's strategy, whatever
   brought it there: a helper, a client that walked in, a bystander pulled into a second fight.
4. After a **won** fight, anyone low collects wisps, then helpers still in the zone they
   started in go back to where they started, and everyone else -- a helper that ported in from
   another zone included -- to the nearest spot a player has stood on without being pulled
   in, each walking there. Anyone whose walk fails, who stands within SAFE_RADIUS of a mob
   there, or who has nowhere to go, goes to the hub. Nobody moves before that: the ghost window
   after a fight lasts 30s only while a player keeps completely still, and only the players low
   on health or mana walk to the wisps.
5. After a **fled** fight the game has already put the players in their hub with empty mana,
   so they collect wisps there. A flee from the game's idle popup (#203) counts too: the
   machine's idle watcher clicks it and reports it here through :meth:`AmbientSession.note_fled`.

The session ends with the FSM told whether everyone is back in the zone it started in. If so
the interrupted state runs again; if not, the bot goes to its recovery state.

Crash recovery runs one too, once the crashed client is back (``BotMachine.settle_fights``). The
relaunched players are helpers like any other, but one that cannot get into the fight ends the
session at once: the players still in it are handed back for recovery to log out.

Players are named by number in every log line, never by name.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from bartleby.runtime.combat.dsl import parse_strategies
from bartleby.runtime.combat.fight import CombatRun, FightEnd, FightResult
from bartleby.runtime.combat.hold import FirstCastHold, RoundHold
from bartleby.runtime.combat.late_join import wait_for_planning
from bartleby.runtime.timing import (
    AMBIENT_COMBAT_MAX_DURATION,
    ENTER_COMBAT_TIMEOUT,
    POLL_INTERVAL,
    WISP_COLLECT_TIMEOUT,
)

from bartlebot.clients import port_map
from bartlebot.nodes import combat_runner, node_helpers, walking
from bartlebot.nodes.combat_and_healing import collect_wisps
from bartlebot.options import player_realms

logger = logging.getLogger(__name__)

#: Below this health or mana ratio a player collects wisps before it moves: collect_wisps'
#: default fail thresholds. A player defeated in a fight the group won is at 1 health.
WISP_BELOW = 0.5


@dataclass
class _Start:
    """Where a helper stood before it left to help."""

    zone: str | None
    position: object | None
    clearance: float
    """Distance to the nearest mob the helper had loaded there. Read before it leaves: after the
    fight everyone stands in the duel circle, which may be too far away to have those mobs loaded."""


@dataclass
class SessionEnd:
    """What the machine needs from a session."""

    fight: FightResult
    fled: int = 0
    """How many fights were fled; each counts toward the flee limit."""
    recover: bool = False
    """Someone is not in the zone it started in, or had to be sent to the hub: go to recovery."""
    log_out: list = field(default_factory=list)
    """The players still in a fight a relaunched player could not get back into, for crash
    recovery to log out. Empty outside crash recovery."""


@dataclass
class AmbientSession:
    """One fight session. Build one per detection and :meth:`run` it once.

    *may_move* is False when the watcher could not get the node out of the way (relog, which
    is never cancelled, or a node that would not stop): the session then fights for whoever is
    in battle and moves nobody, as the watcher did before #116.

    Crash recovery's session (``BotMachine.settle_fights``) sets the last two. *rejoining* are
    the players it relaunched: if one of them cannot get into the fight, the session stops
    fighting and hands back the players still in it, in ``SessionEnd.log_out``.
    *node_strategy*, when the fight is a handle_combat node's, is that node's
    ``use_default_strategy``, and the session fights with the node's strategy.

    A stopped bot ends the session at its next poll, and nobody is moved afterwards.
    """

    machine: object
    clients: list
    fighters: list
    may_move: bool = True
    rejoining: list = field(default_factory=list)
    node_strategy: bool | None = None
    helpers: dict = field(default_factory=dict)  # helper -> the fighter it helps
    late: dict = field(default_factory=dict)  # helper -> the round its duel's entry has it join in
    starts: dict = field(default_factory=dict)  # helper -> _Start
    start_zones: dict = field(default_factory=dict)  # client -> zone at detection
    participants: list = field(default_factory=list)  # every client that fought, in order seen
    joined_at: dict = field(default_factory=dict)  # helper -> when it read in battle
    force_recovery: bool = False
    log_out: list = field(default_factory=list)  # set once a rejoining player is stranded
    idle_fled: set = field(default_factory=set)  # player numbers fled from the idle popup
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self):
        self._slot = {c: i for i, c in enumerate(self.clients)}
        self._detected = self.clock()

    def note_fled(self, client) -> None:
        """Record a flee made outside the session's combat: the machine's idle watcher answering
        "You Are Idle" (#203). The fight then ends as a fled one, counted toward the flee limit.

        A client the session never had, one recovery brought back mid-fight, is no flee of its
        fights, and is ignored rather than raising into the idle watcher (#154)."""
        slot = self._slot.get(client)
        if slot is not None:
            self.idle_fled.add(slot + 1)

    def _p(self, client) -> str:
        return f"P{self._slot[client] + 1}"

    def _names(self, clients) -> str:
        return ", ".join(self._p(c) for c in clients)

    @staticmethod
    def _is(clients) -> str:
        return "is" if len(clients) == 1 else "are"

    def _log(self, message: str, level: int = logging.INFO) -> None:
        # The session runs in the watcher's task, so machine.log files it under the machine, never
        # under a node still running beside it when may_move is False.
        self.machine.log(f"Ambient combat: {message}", level)

    # ------------------------------------------------------------------ the session

    async def run(self) -> SessionEnd:
        machine, clients = self.machine, self.clients
        if self.node_strategy is None:
            resolved = combat_runner.resolve_combat(
                machine, use_default_strategy=True, num_clients=len(clients), ambient=True
            )
        else:
            resolved = combat_runner.resolve_combat(
                machine, use_default_strategy=self.node_strategy, num_clients=len(clients)
            )
        dsls, steps, order, source, _level = resolved
        self._log(f"DSL source={source!r}", logging.DEBUG)

        zones = await asyncio.gather(*(_zone(c) for c in clients))
        self.start_zones = dict(zip(clients, zones))
        centers = combat_runner.FightCenter(share=lambda a, b: machine.are_together([a, b]))
        apart = await self._find_helpers() if self.may_move else []
        porters = await self._find_porters(apart)
        for fighter in self.fighters:
            await centers.publish(machine, fighter, self._slot[fighter])
        self._find_late(steps)

        # A late helper is waited for only in the fight it joins: two fights are never in step.
        rounds = RoundHold(clock=self.clock, fight_of=lambda c: self._fight_of(centers, c)) if self.late else None
        for helper, round_num in self.late.items():
            rounds.expect(helper, round_num)
        # Its players sit in whatever order they arrive, so wizsprinter is handed the duel's order to count by.
        run = CombatRun(
            {c: self._slot[c] + 1 for c in clients},
            machine.log,
            AMBIENT_COMBAT_MAX_DURATION,
            hold=combat_runner.casting_hold(machine),
            order=order,
            round_hold=rounds,
        )
        await run.identify()
        holds = {
            f: FirstCastHold(
                [h for h, hf in self.helpers.items() if hf is f and h not in self.late],
                started=self._detected,
                clock=self.clock,
            )
            for f in self.fighters
        }
        team_porters = [p for p in porters if p not in self.late]
        ported = asyncio.create_task(self._port(team_porters)) if team_porters else None
        joins = {}
        for h in self.helpers:
            if h in self.late:
                joins[h] = asyncio.create_task(self._join_late(h, h in porters, ported, centers, rounds))
            elif h in porters:
                joins[h] = asyncio.create_task(self._port_and_join(h, ported, centers))
            else:
                joins[h] = asyncio.create_task(self._join(h, centers))
        try:
            await self._fight(run, centers, dsls, holds, joins, rounds)
        finally:
            for task in joins.values():
                task.cancel()
            if ported is not None:
                ported.cancel()
            run.cancel()
        result = run.result()
        for number, exc in result.errors:
            self._log(f"error on P{number}: {exc}", logging.DEBUG)
        if result.end is FightEnd.STUCK:
            self._log("the fight did not end after a flee was called for", logging.WARNING)
        if machine.is_stopped:
            return SessionEnd(result)  # the user has the clients now: nobody moves
        if self.log_out:
            return SessionEnd(result, recover=True, log_out=list(self.log_out))

        if self.participants:
            # In the background, so the FSM resumes as soon as the fight is over.
            combat_runner.start_combat_drop_poll(machine, self.participants, [self._slot[c] for c in self.participants])

        if not self.may_move:
            return SessionEnd(result, fled=int(result.end is FightEnd.FLED or bool(self.idle_fled)))
        if result.end is FightEnd.STUCK:
            return SessionEnd(result, recover=True)  # players still in battle: moving them does nothing
        fled = await self._leave(centers, run.watch.fled | self.idle_fled)
        return SessionEnd(result, fled=fled, recover=self.force_recovery or not await self._all_home())

    async def _find_helpers(self) -> list:
        """Every client not in battle that is proven to share a fighter's realm, and where it stands.

        Returns the rest of the clients not in battle: the ones that would have to port to help.
        """
        machine = self.machine
        await node_helpers.read_sightings(self.clients, machine)
        apart = []
        for client in self.clients:
            if client in self.fighters:
                continue
            fighter = next((f for f in self.fighters if machine.are_together([client, f])), None)
            if fighter is None:
                apart.append(client)
                continue
            await self._record_start(client)
            self.helpers[client] = fighter
        if self.helpers:
            self._log(f"{self._names(self.helpers)} {self._is(self.helpers)} joining the fight")
        return apart

    async def _find_porters(self, apart: list) -> list:
        """Which of *apart* help by porting to the first fighter (Phase B), recorded as its helpers.

        A friends-list port moves the porter onto the target's realm. That is what makes help
        across realms work, and what would break a Separate bot's split, so a Separate bot
        never ports. Without a port map there are no known routes to port along.
        """
        if not apart:
            return []
        why = None
        if player_realms.machine_is_separate(self.machine):
            why = f"this bot keeps its players to their own realms ({player_realms.OPTION})"
        elif self.machine.port_map is None:
            why = "there are no port routes to reach it by"
        if why is not None:
            where = "it is" if len(apart) == 1 else "they are"
            self._log(
                f"{self._names(apart)} {self._is(apart)} not known to share a fighter's realm, and {why};"
                f" left where {where}"
            )
            return []
        fighter = self.fighters[0]
        for client in apart:
            await self._record_start(client)
            self.helpers[client] = fighter
        self._log(f"{self._names(apart)} {self._is(apart)} porting to {self._p(fighter)} to join the fight")
        return list(apart)

    def _find_late(self, steps: list) -> None:
        """Which helpers wait for a round to join in, by the duel's entry (#353), logged.

        Only a helper has a join to wait with: a player in a late step that isn't helping is left
        out, since waiting for it would hold every round. A relaunched player in crash recovery
        joins at once, so a player that can't get back in is known at once. A fighter in a late
        step is already in: a join round can't undo an entry.
        """
        rounds = {n: step.round for step in steps if step.round for n in step.players}
        if not rounds:
            return
        for fighter in self.fighters:
            if (round_num := rounds.get(self._slot[fighter] + 1)) is not None:
                self._log(
                    f"{self._p(fighter)} is in the fight already, though its step joins in round {round_num};"
                    " it fights as it is",
                    logging.DEBUG,
                )
        for helper in self.helpers:
            round_num = rounds.get(self._slot[helper] + 1)
            if round_num is not None and helper not in self.rejoining:
                self.late[helper] = round_num
        for round_num in sorted(set(self.late.values())):
            joining = [h for h, r in self.late.items() if r == round_num]
            self._log(f"{self._names(joining)} {self._is(joining)} to join in round {round_num}")

    def _fight_of(self, centers, client):
        """The fight *client* is in, else the one its fighter is in: the one it joins."""
        if any(client in group for group in centers.groups()):
            return centers.fight_key(client)
        return centers.fight_key(self.helpers.get(client, client))

    async def _record_start(self, client) -> None:
        """Record where *client* stands, and how clear of mobs it is there, before it leaves to help."""
        position = await _position(client)
        clearance = 0.0
        if position is not None:
            try:
                clearance = await node_helpers.mob_clearance(client, position)
            except Exception:
                logger.debug("Could not read mobs around a helper", exc_info=True)
        self.starts[client] = _Start(self.start_zones.get(client), position, clearance)

    async def _port(self, porters: list) -> list:
        """Port *porters* to the first fighter, in waves. Returns the ones that landed on its realm."""
        fighter = self.fighters[0]
        try:
            left = await port_map.port_waves(self.machine, self.clients, porters, [fighter], self.machine.port_map)
        except Exception as exc:
            self._log(f"porting to {self._p(fighter)} failed ({exc!r})", logging.WARNING)
            left = porters
        if left:
            self._log(f"{self._names(left)} could not port to {self._p(fighter)}; the fight goes ahead without them")
        return [c for c in porters if c not in left]

    async def _port_and_join(self, helper, ported: asyncio.Task, centers) -> bool:
        # Shielded: every porter awaits the one port task, and cancelling one of them must not end it.
        if helper not in await asyncio.shield(ported):
            return False
        return await self._join(helper, centers)

    async def _join(self, helper, centers) -> bool:
        if await _in_battle(helper):
            # A port onto a fighter can land the helper straight in its duel circle.
            await centers.publish(self.machine, helper, self._slot[helper])
            joined = True
        else:
            joined = await combat_runner.join_fight(
                self.machine, helper, self._slot[helper], centers, ENTER_COMBAT_TIMEOUT
            )
        return self._joined(helper, joined)

    def _joined(self, helper, joined: bool) -> bool:
        if joined:
            self.joined_at[helper] = self.clock()
            self._log(f"{self._p(helper)} joined the fight")
        else:
            self._log(f"{self._p(helper)} did not get into the fight", logging.DEBUG)
        return joined

    async def _join_late(self, helper, ports: bool, ported: asyncio.Task | None, centers, rounds: RoundHold) -> bool:
        """Join *helper* in its round (#353), and tell *rounds* how it went: in, or given up.

        One that walks waits short of the fight (``combat_runner.wait_turn_near_spot``) and
        walks in through ``combat_runner.join_late``. One that ports waits where it stands, and
        ports in during its round, after the team's port wave, so two waves never run at once.
        Cancelled, once the fight is over or a flee is called for, it has given up.
        """
        joined = False
        try:
            if ports:
                joined = await self._port_late(helper, ported, centers, rounds)
            else:
                joined = await self._walk_late(helper, centers, rounds)
        finally:
            if joined:
                rounds.joined(helper)
            else:
                rounds.gave_up(helper)
        return joined

    async def _walk_late(self, helper, centers, rounds: RoundHold) -> bool:
        index = self._slot[helper]
        if (center := centers.center_for(helper)) is not None:
            await combat_runner.wait_turn_near_spot(self.machine, helper, index, center)
        end = await combat_runner.join_late(
            self.machine, helper, index, centers, self.late[helper], ENTER_COMBAT_TIMEOUT, hold=rounds
        )
        if end is combat_runner.LateJoin.OVER:
            return False
        return self._joined(helper, end is combat_runner.LateJoin.JOINED)

    async def _port_late(self, helper, ported: asyncio.Task | None, centers, rounds: RoundHold) -> bool:
        if ported is not None:
            # Shielded, as the team's porters await it: cancelling this join must not end their port.
            await asyncio.shield(ported)
        round_num = self.late[helper]
        fighter = self.helpers[helper]
        watching = asyncio.ensure_future(wait_for_planning(lambda: self._fight_members(centers, fighter), round_num))
        pulled = asyncio.ensure_future(_until_in_battle(helper))
        try:
            await asyncio.wait({watching, pulled}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (watching, pulled):
                task.cancel()
        if pulled.done() and not pulled.cancelled():
            await centers.publish(self.machine, helper, self._slot[helper])
            self._log(f"{self._p(helper)} was pulled into a fight before round {round_num}; fighting it")
            return self._joined(helper, True)
        now = watching.result() if watching.done() and not watching.cancelled() else None
        if now is None:
            self._log(f"{self._p(helper)}: the fight ended before round {round_num}; it stays out")
            return False
        rounds.walking_in(helper, now)
        late = "" if now == round_num else f" (it was due in round {round_num})"
        self._log(f"{self._p(helper)} ports in during round {now}'s planning phase{late}")
        if helper not in await self._port([helper]):
            return False
        return await self._join(helper, centers)

    @staticmethod
    def _fight_members(centers, fighter) -> list:
        """Every player seen in *fighter*'s fight, itself included."""
        return next((group for group in centers.groups() if fighter in group), [fighter])

    async def _fight(self, run, centers, dsls: list[str], holds: dict, joins: dict, rounds: RoundHold | None) -> None:
        """Start each client's combat once it is in battle, until no one is and every task is done.

        A late helper's join still pending once nobody of ours is in battle, or once a flee is
        called for, is called off: walking onto a circle a fight has left, or one being fled,
        would start a fight of its own.
        """
        await parse_strategies(dsls)
        seeded: set = set()
        while True:
            if self.machine.is_stopped:
                return
            flags = await asyncio.gather(*(c.in_battle() for c in self.clients), return_exceptions=True)
            in_battle = [c for c, flag in zip(self.clients, flags) if flag is True]
            stranded = self._stranded(in_battle, joins) if in_battle else []
            if stranded:
                self.log_out = in_battle
                self._log(
                    f"{self._names(stranded)} could not get back into the fight; {self._names(in_battle)}"
                    " log out so the team starts again together",
                    logging.WARNING,
                )
                return
            for client in in_battle:
                if run.fighting(client):
                    continue
                if not await self._still_in_battle(client):
                    continue  # its combat ended after the read above: the game said so first
                if client in holds and not await self._released(client, holds[client], joins):
                    continue
                if client in holds and rounds is not None and client not in seeded:
                    seeded.add(client)  # its first combat only: a later one is in a fight of its own
                    await self._seed(client, holds[client], rounds)
                await centers.publish(self.machine, client, self._slot[client])
                if client not in self.participants:
                    self.participants.append(client)
                    await combat_runner.seed_chat_baselines(self.machine, [client])
                run.start(client, dsls[self._slot[client]])
                self._log(f"{self._p(client)} is fighting", logging.DEBUG)
            if run.check_time_limit():
                return
            if run.watch.fleeing or (run.tasks and not run.busy and not in_battle):
                for helper in self.late:
                    joins[helper].cancel()  # nobody walks in now; a join already done ignores it
            if not in_battle and not run.busy and all(task.done() for task in joins.values()):
                return
            await asyncio.sleep(POLL_INTERVAL)

    @staticmethod
    async def _still_in_battle(client) -> bool:
        """*client* read again, before its combat is started.

        The poll's read of everyone can come just before a combat ends: the game takes the client
        out of battle first, so a read after the combat's end says whether it is in a fight still.
        """
        try:
            return await client.in_battle() is True
        except Exception:  # noqa: BLE001 - unread is out of battle for this poll, as in the gather
            return False

    def _stranded(self, in_battle: list, joins: dict) -> list:
        """Every rejoining player out of the fight with no way left in: never a helper, or its join gave up."""
        stranded = []
        for client in self.rejoining:
            if client in in_battle:
                continue
            task = joins.get(client)
            if task is None:
                stranded.append(client)
            elif task.done() and (task.cancelled() or task.exception() is not None or not task.result()):
                stranded.append(client)
        return stranded

    async def _released(self, fighter, hold: FirstCastHold, joins: dict) -> bool:
        """Whether *fighter* may start casting: its helpers are all settled, or the hold ran out."""
        if hold.released:
            return True
        if await hold.ready(fighter, lambda helper: joins[helper].done(), self.joined_at) and hold.joining:
            self._log(f"{self._p(fighter)} starts casting", logging.DEBUG)
        return hold.released

    async def _seed(self, fighter, hold: FirstCastHold, rounds: RoundHold) -> None:
        """Tell *rounds* when *fighter*'s round began, as its first-cast hold saw it.

        The round hold's first ask comes only once the first cast is released, so counting from
        then, two holds in a row could run past the game's 30s timer. The timer restarts at every
        join, so the anchor is the later of the planning phase and the latest join it waited for.
        """
        if hold.planning_at is None:
            return
        try:
            round_num = int(await fighter.duel.round_num())
        except Exception:
            return
        joins = [self.joined_at[h] for h in hold.joining if h in self.joined_at]
        rounds.planning_began(round_num, max([hold.planning_at, *joins]), fighter)

    # ------------------------------------------------------------------ afterwards

    async def _leave(self, centers, fled_numbers: set[int]) -> int:
        """Move everyone somewhere safe after the fight. Returns how many fights were fled."""
        fights = [[m for m in group if m in self.participants] for group in centers.groups()]
        fights = [f for f in fights if f]
        fled = [f for f in fights if any(self._slot[m] + 1 in fled_numbers for m in f)]
        won = [f for f in fights if f not in fled]
        fought = {m for f in fights for m in f}
        stayed_out = [h for h in self.helpers if h not in fought]
        await asyncio.gather(
            *(self._after_won(f) for f in won),
            *(self._after_fled(f) for f in fled),
            *(self._home_unless_there(h) for h in stayed_out),
        )
        return len(fled)

    async def _after_won(self, members: list) -> None:
        await self._wisps_if_low(members)
        await self._settle(members)

    async def _settle(self, members: list) -> None:
        """Move each of *members* somewhere safe: its own start if it can get there, else the nearest anchor."""
        bystanders = [c for c in self.clients if c not in self.participants and c not in self.helpers]
        to_hub = []
        moves = []
        for member in members:
            if await self._can_go_home(member):
                moves.append((member, self.starts[member].position, "its starting point"))
                continue
            anchor = await self._nearest_anchor(member, bystanders)
            if anchor is None:
                self._log(f"{self._p(member)} has no safe spot in its zone to go to; going to the hub")
                to_hub.append(member)
            else:
                moves.append((member, anchor, "the nearest safe spot"))
        results = await asyncio.gather(*(self._move(m, point, what) for m, point, what in moves))
        to_hub += [m for (m, _p, _w), ok in zip(moves, results) if not ok]
        if to_hub:
            await self._to_hub(to_hub)

    async def _after_fled(self, members: list) -> None:
        names = ", ".join(self._p(m) for m in members)
        self._log(f"{names} fled to the hub; collecting wisps there")
        await self._wisps_if_low(members)

    async def _home_unless_there(self, helper) -> None:
        """A helper that never got in goes somewhere safe, if it had left where it started."""
        start = self.starts[helper]
        if await _zone(helper) == start.zone:
            here = await _position(helper)
            if start.position is None or here is None:
                return
            if node_helpers.distance(here, start.position) <= node_helpers.POSITION_MARGIN:
                return
        await self._settle([helper])

    async def _can_go_home(self, member) -> bool:
        """Whether *member* is a helper still in the zone it started in, so it can walk back.

        A helper that ported in from another zone cannot: its starting point is coordinates in
        a zone it has left. A helper that ported from another realm of this zone can, and lands
        on the fighter's realm, which in a Together bot is the one it should be on anyway.
        """
        start = self.starts.get(member)
        return start is not None and start.position is not None and await _zone(member) == start.zone

    async def _wisps_if_low(self, members: list) -> None:
        ratios = await asyncio.gather(*(_ratios(m) for m in members))
        if not any(h < WISP_BELOW or m < WISP_BELOW for h, m in ratios):
            return
        await collect_wisps.collect_as_group(self.machine, members, 1.0, 1.0, WISP_COLLECT_TIMEOUT, True)

    async def _nearest_anchor(self, member, bystanders: list):
        """The nearest spot in *member*'s zone a player has stood on without being pulled into a fight.

        Candidates are this zone's helpers' starting points, and where any bystander in the
        zone stands now -- on any realm, since a walk keeps the player on its own. Either must
        be SAFE_RADIUS clear of mobs, as read by a client standing there.
        """
        zone = await _zone(member)
        here = await _position(member)
        if zone is None or here is None:
            return None
        candidates = [
            start.position
            for start in self.starts.values()
            if start.zone == zone and start.position is not None and start.clearance >= node_helpers.SAFE_RADIUS
        ]
        for bystander in bystanders:
            if self.start_zones.get(bystander) != zone or (spot := await _position(bystander)) is None:
                continue
            try:
                if await node_helpers.mob_clearance(bystander, spot) >= node_helpers.SAFE_RADIUS:
                    candidates.append(spot)
            except Exception:
                logger.debug("Could not read mobs around a bystander", exc_info=True)
        return min(candidates, key=lambda spot: node_helpers.distance(here, spot), default=None)

    async def _move(self, client, point, what: str) -> bool:
        """Walk *client* to *point*, then check it stands SAFE_RADIUS clear of every mob there."""
        try:
            walked = await walking.walk_clients(self.machine, [client], point, numbers=[self._slot[client] + 1])
            if not walked[0].ok:
                self._log(
                    f"{self._p(client)} could not walk to {what} ({walked[0].result.end.value}); going to the hub",
                    logging.WARNING,
                )
                return False
            clearance = await node_helpers.mob_clearance(client, point)
        except Exception as exc:
            self._log(f"{self._p(client)} could not move to {what} ({exc!r}); going to the hub", logging.WARNING)
            return False
        if clearance < node_helpers.SAFE_RADIUS:
            self._log(f"{self._p(client)} stands {clearance:.0f} units from a mob at {what}; going to the hub")
            return False
        self._log(f"{self._p(client)} moved to {what}", logging.DEBUG)
        return True

    async def _to_hub(self, players: list) -> None:
        """Send *players* to their world's hub. Any that cannot go send the bot to recovery all the same."""
        self.force_recovery = True
        by_hub: dict[str, list] = {}
        for player in players:
            hub = await _hub_of(player)
            if hub is None:
                self._log(f"{self._p(player)}'s world has no known hub; leaving it to recovery", logging.WARNING)
                continue
            by_hub.setdefault(hub, []).append(player)
        for hub, group in by_hub.items():
            if not await _go_to_hub(self.machine, group, hub):
                names = ", ".join(self._p(p) for p in group)
                self._log(f"{names} could not reach the hub; leaving it to recovery", logging.WARNING)

    async def _all_home(self) -> bool:
        """Whether every participant and helper is in the zone it started in."""
        moved = [*self.participants, *(h for h in self.helpers if h not in self.participants)]
        zones = await asyncio.gather(*(_zone(c) for c in moved))
        away = [c for c, zone in zip(moved, zones) if zone != self.start_zones.get(c)]
        if away:
            self._log(f"{', '.join(self._p(c) for c in away)} left the zone the interrupted state had them in")
        return not away


# ---------------------------------------------------------------------------
# Game reads and the hub trip, as seams for the tests
# ---------------------------------------------------------------------------


async def _zone(client) -> str | None:
    try:
        return await client.zone_name()
    except Exception:
        return None


async def _position(client):
    try:
        return await client.body.position()
    except Exception:
        return None


async def _in_battle(client) -> bool:
    try:
        return await client.in_battle() is True
    except Exception:
        return False


async def _until_in_battle(client) -> None:
    """Return once *client* reads in battle. An unreadable read is no evidence of a fight."""
    while not await _in_battle(client):
        await asyncio.sleep(POLL_INTERVAL)


async def _ratios(client) -> tuple[float, float]:
    """(health, mana) ratios; unreadable reads as full, so it never triggers a wisp run on its own."""
    try:
        return await client.calc_health_ratio(), await client.calc_mana_ratio()
    except Exception:
        return math.inf, math.inf


async def _hub_of(client) -> str | None:
    from bartlebot.game import zone_nav  # noqa: PLC0415

    zone = await _zone(client)
    world = zone_nav.load().world_of(zone) if zone else None
    return world.hub if world is not None else None


async def _go_to_hub(machine, players: list, hub: str) -> bool:
    """teleport_to_world_hub for *players*: waits out the button's cooldown, confirms a dungeon exit.

    Clicking the button is not movement, so the ghost window holds while it waits.
    """
    from bartlebot.nodes.teleportation import teleport_to_world_hub  # noqa: PLC0415

    return await teleport_to_world_hub.run(machine, players, {"zone": hub}) == "SUCCESS"
