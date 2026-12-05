"""Deciding the player's next step in the Bloop vs. Sinek minigame, from what the world shows.

The planner is pure: a :class:`Snapshot` of the world and the player's :class:`Memory` in, one
:class:`Action` out, and no game call anywhere, so every rule here is tested without a client. The
node reads a snapshot, tells the memory, asks, does the action, tells the memory what it did, and
asks again. Nothing is planned past the next action: a step that took longer than estimated, a
round that ended, or a professor back early is folded in at the next ask.

THE RULE IT RESTS ON
    A token deposited lands at the end of Bloop's timeline, so with n tokens queued it faces
    Sinek's token at position n. Both timelines shift together as a round ends, so an open
    position keeps facing the same token of Sinek's, and moves past it only when Bloop's timeline
    is empty as that token is used. So the planner plans by position: ``needs[i]`` is the move
    that beats Sinek's token at position n + i, due before the round end that uses it.

COLLECTED IN DEPOSIT ORDER
    The player carries one token. One collected for a later position would fill the hands until
    every position before it was filled, so a token is collected only when its position is the
    next to fill, and the work near the transmitter (a deposit, a ready token) comes before a walk
    up to the professors, as the user plays it.

A POSITION THAT CANNOT BE FILLED IN TIME
    Losing its round is then certain. With Bloop's timeline empty, the round passes on its own and
    the next position becomes the first, so the planner simply plans from the one after. With
    tokens queued, the open position would not move until they had all been used, and every token
    made meanwhile would wait; so a filler, any token, goes in instead, losing that one round but
    keeping the rest in step.

ONE TOKEN ON A GENERATOR
    A generator holds one token, so a second of a move is asked for only when it will come back
    after the first was collected: the player waits at the professor for that, as the user does.

THE ULTIMATE
    Tarrak makes only the Ultimate, and is asked whenever he is free and the walk to him leaves the
    next deposit on time. It beats anything, so it fills the first position no other token covers.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from bartlebot.nodes.minigames.bloop_game import (
    CUTSCENE_SECONDS,
    DEPOSIT_SECONDS,
    GENERATOR_PLACES,
    MAKE_SECONDS,
    PICKUP_SECONDS,
    PROFESSOR_PLACES,
    REGULAR_PROFESSORS,
    REQUEST_SECONDS,
    ROUND_SECONDS,
    TIMELINE_LENGTH,
    TRANSMITTER,
    Move,
    Place,
    Professor,
    make_seconds,
    walk_seconds,
)

#: A deposit this close to the round end that uses its position may miss it.
DEPOSIT_MARGIN = 0.5
#: A second token of a move must come back at least this long after the first was collected.
SAME_MOVE_MARGIN = 1.5
#: A professor not seen leaving within this of being asked did not take the order.
LEAVE_GRACE = 3.0
#: How long to wait before asking again while nothing can change sooner, such as in a cutscene.
POLL_SECONDS = 0.25
#: How many times to rework the moment to ask for a second token of a move before giving up on
#: asking for it now.
_SETTLE_TRIES = 8


# --- what goes in ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """The minigame as the world shows it at one moment."""

    now: float
    #: The wizard, on the ground.
    at: tuple[float, float]
    #: The move that beats each of Sinek's queued tokens, the next first.
    sinek: tuple[Move, ...]
    #: Bloop's timeline, the next first.
    bloop: tuple[Move, ...]
    #: When the last round ended, or the minigame began.
    round_ended: float
    #: The professors away making a token.
    away: frozenset[Professor] = frozenset()
    #: The moves whose generator holds a token.
    coins: frozenset[Move] = frozenset()
    #: The Ultimate's cutscene is holding the player.
    cutscene: bool = False


@dataclass
class Order:
    move: Move | None
    asked_at: float
    ready_at: float
    #: Seen away since asked: a professor back after that has made it.
    left: bool = False

    def due(self, now: float) -> float:
        """When its token may be collected: never before the next look at the board.

        :attr:`ready_at` is an estimate, timed from the ask, and the professor leaves a little
        after he is asked, so it runs early. A token is ready only once it shows on its generator,
        which drops the order (:meth:`Memory.observe`), so until then it is always still to come.
        Trusting the estimate sent the player to collect a token Ione was still making, and the
        empty generator failed the step until the node gave up (Monster Chasm, 2026-12-04).
        """
        return max(self.ready_at, now + POLL_SECONDS)


@dataclass
class Memory:
    """What the player knows that the world does not show: what it holds, and what it asked for."""

    holding: Move | None = None
    orders: dict[Professor, Order] = field(default_factory=dict)
    #: Tarrak is back with the Ultimate, and nobody has collected it.
    ultimate_ready: bool = False

    def observe(self, snap: Snapshot) -> None:
        """Fold in what *snap* shows: professors leaving and coming back."""
        for professor in snap.away:
            if professor not in self.orders:
                # Away on an order this memory never saw, made before a rerun: Tarrak makes only the
                # Ultimate, and the others' tokens show on their generators when they are back.
                move = Move.ULTIMATE if professor is Professor.TARRAK else None
                self.orders[professor] = Order(move, snap.now, snap.now + make_seconds(move or Move.SWIPE), left=True)
            self.orders[professor].left = True
        for professor, order in list(self.orders.items()):
            if professor in snap.away:
                continue
            if order.left:
                del self.orders[professor]
                if order.move is Move.ULTIMATE:
                    self.ultimate_ready = True
            elif snap.now - order.asked_at > LEAVE_GRACE:
                del self.orders[professor]

    def requested(self, professor: Professor, move: Move, now: float) -> None:
        self.orders[professor] = Order(move, now, now + make_seconds(move))

    def collected(self, move: Move) -> None:
        self.holding = move
        if move is Move.ULTIMATE:
            self.ultimate_ready = False

    def deposited(self) -> None:
        self.holding = None


# --- what comes out -------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    """Ask *professor* for *move*, not before *not_before*."""

    professor: Professor
    move: Move
    why: str
    not_before: float = -math.inf


@dataclass(frozen=True)
class Collect:
    """Collect *move*'s token from its generator."""

    move: Move
    why: str


@dataclass(frozen=True)
class Deposit:
    """Deposit the token in hand. *filler* when it beats nothing it will face."""

    move: Move
    why: str
    filler: bool = False


@dataclass(frozen=True)
class Wait:
    """Stand at *place* (or where the player is, for None) until *until*, then ask again."""

    place: Place | None
    until: float
    why: str


Action = Request | Collect | Deposit | Wait


# --- deciding -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Supply:
    """A token the player can have: on a generator (ready now, or once its maker is back)."""

    move: Move
    ready_at: float
    maker: Professor | None = None


def decide(snap: Snapshot, memory: Memory) -> Action:
    """The player's next step. *memory* must have observed *snap* already."""
    plan = _Planner(snap, memory)
    return plan.decide()


class _Planner:
    def __init__(self, snap: Snapshot, memory: Memory) -> None:
        self.snap = snap
        self.memory = memory
        self.queued = len(snap.bloop)
        #: The moves for the open positions, the next first.
        self.needs: tuple[Move, ...] = snap.sinek[self.queued :]
        #: When the Ultimates already queued will hold the player still: from the round end that
        #: uses each.
        self.cutscenes = [
            (self.round_end(k + 1), self.round_end(k + 1) + CUTSCENE_SECONDS)
            for k, move in enumerate(snap.bloop)
            if move is Move.ULTIMATE
        ]

    # The clock.

    def elapse(self, t: float, seconds: float) -> float:
        """When *seconds* of the player's walking and pressing, started at *t*, are done: none of it
        happens in a cutscene. With no seconds, the first moment from *t* outside one."""
        for begins, ends in self.cutscenes:
            if ends <= t:
                continue
            if begins >= t + seconds:
                break
            if begins > t:
                seconds -= begins - t
            t = ends
        return t + seconds

    def round_end(self, k: int) -> float:
        """The *k*-th round end from now, 1 the next."""
        return self.snap.round_ended + ROUND_SECONDS * k

    def deadline(self, i: int) -> float:
        """By when the token for ``needs[i]`` must be in."""
        return self.round_end(self.queued + i + 1) - DEPOSIT_MARGIN

    # The decision.

    def decide(self) -> Action:
        snap, memory = self.snap, self.memory
        if snap.cutscene:
            return Wait(None, snap.now + POLL_SECONDS, "the Ultimate's cutscene holds the player")
        if self.queued >= TIMELINE_LENGTH:
            return Wait(TRANSMITTER, self.round_end(1), "Bloop's timeline is full")
        if not self.needs:
            return Wait(TRANSMITTER, snap.now + POLL_SECONDS, "no token of Sinek's to answer yet")
        if memory.holding is not None:
            return self._with_token(memory.holding)
        return self._empty_handed()

    def _with_token(self, held: Move) -> Action:
        needs = self.needs
        if held is Move.ULTIMATE or held is needs[0]:
            return Deposit(held, f"{held.value} beats Sinek's next token")
        if self.queued == 0 and len(needs) > 1 and held is needs[1]:
            return Wait(
                TRANSMITTER,
                self.round_end(1),
                f"Sinek's next token will pass unanswered; {held.value} beats the one after",
            )
        return Deposit(held, f"{held.value} beats neither of Sinek's next two tokens: a filler", filler=True)

    def _empty_handed(self) -> Action:
        supplies = self._supplies()
        start = 0
        first = _assign(self.needs, supplies, self._ultimate_fits)[0]
        if self._eta(first, self.needs[0]) > self.deadline(0):
            if self.queued == 0:
                start = 1  # The round passes on its own; plan from the position after.
            else:
                filler = self._filler(supplies)
                if filler is not None:
                    why = f"Sinek's next token can't be answered in time: {filler.move.value} goes in as a filler"
                    return Collect(filler.move, why)
                # Nothing to spare: go on with the late token, and the round it misses is lost.

        needs = self.needs[start:]
        if not needs:
            return Wait(TRANSMITTER, self.round_end(1), "waiting for Sinek's next token to show")
        plan = _assign(needs, supplies, lambda i: self._ultimate_fits(start + i))
        if plan[0] is not None and plan[0].ready_at <= self.snap.now:
            return Collect(plan[0].move, f"{plan[0].move.value} is ready for Sinek's next token")
        request = self._request(needs, plan, start, supplies)
        if request is not None:
            return request
        if plan[0] is not None:
            maker = plan[0].maker.name.title() if plan[0].maker else "a professor"
            return Wait(
                GENERATOR_PLACES[plan[0].move],
                plan[0].ready_at,
                f"waiting for {maker}'s {plan[0].move.value}",
            )
        returns = [o.due(self.snap.now) for o in self.memory.orders.values()]
        until = min([self.round_end(1), *returns])
        return Wait(TRANSMITTER, until, "every professor is busy")

    # What the player can have.

    def _supplies(self) -> list[_Supply]:
        now = self.snap.now
        supplies = [_Supply(move, now) for move in self.snap.coins]
        if self.memory.ultimate_ready:
            supplies.append(_Supply(Move.ULTIMATE, now))
        for professor, order in self.memory.orders.items():
            if order.move is not None:
                supplies.append(_Supply(order.move, order.due(now), professor))
        return supplies

    def _ultimate_fits(self, i: int):
        """Whether an Ultimate ready at a time can answer ``needs[i]`` in time."""
        fetch = PICKUP_SECONDS + _walk(GENERATOR_PLACES[Move.ULTIMATE], TRANSMITTER) + DEPOSIT_SECONDS
        return lambda ready_at: ready_at + fetch <= self.deadline(i)

    def _filler(self, supplies: list[_Supply]) -> _Supply | None:
        """A token ready now to spend on a round already lost: one no visible position needs if
        there is one, or else the one needed latest. Never the Ultimate."""
        ready = [s for s in supplies if s.ready_at <= self.snap.now and s.move is not Move.ULTIMATE]
        if not ready:
            return None

        def last_need(supply: _Supply) -> int:
            later = [i for i, move in enumerate(self.needs[1:], start=1) if move is supply.move]
            return later[-1] if later else len(self.needs) + 1

        return max(ready, key=last_need)

    # Timing a delivery.

    def _eta(self, supply: _Supply | None, need: Move) -> float:
        """When a token for *need* could be in, from *supply* or, with none, from a request."""
        snap = self.snap
        if supply is not None:
            return self._delivered(snap.now, snap.at, supply)
        free = self._free_regular()
        if not free:
            return math.inf
        best = math.inf
        for professor in free:
            place = PROFESSOR_PLACES[professor]
            asked = self.elapse(snap.now, walk_seconds(snap.at, place.ground) + REQUEST_SECONDS)
            made = _Supply(need, asked + make_seconds(need), professor)
            best = min(best, self._delivered(asked, place.ground, made))
        return best

    def _delivered(self, start: float, at: tuple[float, float], supply: _Supply) -> float:
        generator = GENERATOR_PLACES[supply.move]
        picked = self.elapse(max(self.elapse(start, walk_seconds(at, generator.ground)), supply.ready_at), 0.0)
        return self.elapse(picked, PICKUP_SECONDS + _walk(generator, TRANSMITTER) + DEPOSIT_SECONDS)

    def _pickups(self, start: float, at: tuple[float, float], plan: Sequence[_Supply | None]) -> dict[int, float]:
        """When each planned token would be collected, delivering in order from *at* at *start*."""
        t, here, picked = start, at, {}
        for i, supply in enumerate(plan):
            if supply is None:
                break
            generator = GENERATOR_PLACES[supply.move]
            t = self.elapse(max(self.elapse(t, walk_seconds(here, generator.ground)), supply.ready_at), 0.0)
            picked[i] = t
            t = self.elapse(t, PICKUP_SECONDS + _walk(generator, TRANSMITTER) + DEPOSIT_SECONDS)
            here = TRANSMITTER.ground
        return picked

    def _clashes(
        self,
        start: float,
        at: tuple[float, float],
        plan: Sequence[_Supply | None],
        supplies: Sequence[_Supply],
    ) -> set[Professor]:
        """The professors whose token on its way would come back to a generator still holding an
        earlier one of its move, delivering in order from *at* at *start*. Every token on its way
        counts, a position for it or not: a round let pass can leave one with none."""
        picked = self._pickups(start, at, plan)
        clashes = set()
        for later in supplies:
            if later.maker is None or later.move is Move.ULTIMATE:
                continue
            for i, earlier in enumerate(plan):
                if earlier is None or earlier is later or earlier.move is not later.move or i not in picked:
                    continue
                if earlier.ready_at <= later.ready_at and picked[i] + SAME_MOVE_MARGIN > later.ready_at:
                    clashes.add(later.maker)
        return clashes

    # Asking the professors.

    def _free_regular(self) -> list[Professor]:
        return [p for p in REGULAR_PROFESSORS if p not in self.snap.away and p not in self.memory.orders]

    def _tarrak_free(self) -> bool:
        memory = self.memory
        return (
            Professor.TARRAK not in self.snap.away
            and Professor.TARRAK not in memory.orders
            and not memory.ultimate_ready
            and memory.holding is not Move.ULTIMATE
        )

    def _request(
        self,
        needs: Sequence[Move],
        plan: Sequence[_Supply | None],
        start: int,
        supplies: Sequence[_Supply],
    ) -> Action | None:
        """The next professor to ask, on the shortest walk through every useful ask, or None.

        Each position nobody covers goes to a free professor, the earliest to the first visited,
        unless its move's token is waiting on its generator: a professor's menu offers no move whose
        generator is full. Tarrak goes on the walk while free, once a token waits on a generator:
        the Ultimate is the last of four entries on his menu, and shows only while one of the others
        is gone. A walk never brings a token back to a generator still holding one where walking
        straight back would not. Beyond that it must leave the next deposit on time, except that a
        walk with Tarrak on it goes anyway (the user's call: an Ultimate sooner is worth a round);
        failing that, it drops Tarrak, then all but its first stop."""
        snap = self.snap
        askable = [i for i, supply in enumerate(plan) if supply is None and needs[i] not in snap.coins]
        free = self._free_regular()[: len(askable)]
        stops = list(free) + ([Professor.TARRAK] if self._tarrak_free() else [])
        if not stops:
            return None
        if plan[0] is not None:
            end = GENERATOR_PLACES[plan[0].move]
        elif askable:
            end = GENERATOR_PLACES[needs[askable[0]]]
        else:
            end = TRANSMITTER
        made = [o.due(snap.now) for o in self.memory.orders.values() if o.move not in (None, Move.ULTIMATE)]
        #: When a token first waits on a generator, letting Tarrak be asked.
        first_coin = snap.now if snap.coins else min(made, default=math.inf)

        def walk(route: Sequence[Professor]) -> tuple[float, tuple[float, float]] | None:
            """When the last ask on *route* is done, and where, or None if Tarrak can't be asked."""
            t, here, coin = snap.now, snap.at, first_coin
            for professor in route:
                there = PROFESSOR_PLACES[professor].ground
                t, here = self.elapse(t, walk_seconds(here, there)), there
                if professor is Professor.TARRAK:
                    if coin == math.inf:
                        return None
                    t = self.elapse(max(t, coin), 0.0)
                t = self.elapse(t, REQUEST_SECONDS)
                if professor is not Professor.TARRAK:
                    coin = min(coin, t + MAKE_SECONDS)
            return t, here

        def length(route: Sequence[Professor]) -> float:
            done = walk(route)
            return math.inf if done is None else done[0] + walk_seconds(done[1], end.ground)

        def safe(route: Sequence[Professor]) -> bool:
            done = walk(route)
            return done is not None and self._clashes(*done, plan, supplies) <= baseline

        def on_time(route: Sequence[Professor]) -> bool:
            if not safe(route):
                return False
            return plan[0] is None or self._delivered(*walk(route), plan[0]) <= self.deadline(start)

        baseline = self._clashes(snap.now, snap.at, plan, supplies)
        options = [(stops, on_time)]
        if Professor.TARRAK in stops:
            options.append((stops, safe))
        options += [(free, on_time), *(([p], on_time) for p in sorted(free, key=lambda p: length([p])))]
        route = None
        for chosen, fits in options:
            if chosen:
                route = next((r for r in sorted(itertools.permutations(chosen), key=length) if fits(r)), None)
            if route:
                break
        if not route:
            return None

        # The first stop whose ask can be made: another's can't if its move would come back to a
        # generator still holding the last one, and Tarrak's can't with no token ever to wait for.
        order = [p for p in route if p is not Professor.TARRAK]
        for professor in route:
            if professor is Professor.TARRAK:
                if first_coin == math.inf:
                    continue
                if snap.coins:
                    return Request(professor, Move.ULTIMATE, "Tarrak is free to make the Ultimate")
                why = "Tarrak is free to make the Ultimate once a token waits on a generator"
                return Request(professor, Move.ULTIMATE, why, first_coin)
            i = askable[order.index(professor)]
            move = needs[i]
            not_before = self._not_before(professor, move, plan)
            if not_before is not None:
                why = f"{move.value} for Sinek's token {start + i + 1} from the next open position"
                return Request(professor, move, why, not_before)
        return None

    def _not_before(self, professor: Professor, move: Move, plan: Sequence[_Supply | None]) -> float | None:
        """The earliest moment to ask *professor* for *move* so that it comes back after every
        token of that move on its way has been collected, or None if no moment from here will do:
        one of them is collected only after a position nobody covers yet, the walk to collect it is
        longer than making a new one, or it would be back before the ask was made, taking the move
        off the menu (the user's way: ask for the second a little after the first, and collect the
        first the moment it is back).

        Waiting to ask delays the walk that collects the earlier token too, so the moment is
        found by trying again from the last answer until it holds."""
        earlier = [i for i, supply in enumerate(plan) if supply is not None and supply.move is move]
        if not earlier:
            return -math.inf
        place = PROFESSOR_PLACES[professor]
        arrive = self.elapse(self.snap.now, walk_seconds(self.snap.at, place.ground))
        first_back = min(plan[i].ready_at for i in earlier)
        not_before = -math.inf
        for _ in range(_SETTLE_TRIES):
            start = max(arrive, not_before)
            if self.elapse(start, REQUEST_SECONDS) >= first_back:
                return None
            picked = self._pickups(self.elapse(start, REQUEST_SECONDS), place.ground, plan)
            latest = max(picked.get(i, math.inf) for i in earlier)
            if latest == math.inf:
                return None
            needed = latest + SAME_MOVE_MARGIN - make_seconds(move) - REQUEST_SECONDS
            if start >= needed:
                return not_before
            not_before = needed
        return None


def _assign(
    needs: Sequence[Move],
    supplies: Sequence[_Supply],
    ultimate_fits,
) -> list[_Supply | None]:
    """Each position's token: the earliest of its move, or the Ultimate for the first position no
    other covers and that it reaches in time, or None."""
    pool = sorted(supplies, key=lambda s: s.ready_at)
    plan: list[_Supply | None] = []
    for i, move in enumerate(needs):
        pick = next((s for s in pool if s.move is move), None)
        if pick is None:
            fits = ultimate_fits(i)
            pick = next((s for s in pool if s.move is Move.ULTIMATE and fits(s.ready_at)), None)
        if pick is not None:
            pool.remove(pick)
        plan.append(pick)
    return plan


def _walk(a: Place, b: Place) -> float:
    return walk_seconds(a.ground, b.ground)
