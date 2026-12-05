"""The minigame planner: one rule per test, then whole games against a simulated Sinek."""

import math
import random

import pytest

from bartlebot.nodes.minigames import bloop_game
from bartlebot.nodes.minigames.bloop_game import (
    GENERATOR_PLACES,
    MAKE_SECONDS,
    PROFESSOR_PLACES,
    REQUEST_SECONDS,
    ROUND_SECONDS,
    TRANSMITTER,
    Move,
    Professor,
    walk_seconds,
)
from bartlebot.nodes.minigames.bloop_planner import (
    DEPOSIT_MARGIN,
    LEAVE_GRACE,
    POLL_SECONDS,
    SAME_MOVE_MARGIN,
    Collect,
    Deposit,
    Memory,
    Request,
    Snapshot,
    Wait,
    decide,
)

S, H, C, U = Move.SWIPE, Move.HEADBUTT, Move.COUNTER, Move.ULTIMATE
NOW = 100.0


def snap(**kwargs) -> Snapshot:
    """A snapshot just after a round ended, the wizard at the transmitter, two tokens queued so
    the next position is due in three rounds, and every professor in."""
    values = {
        "now": NOW,
        "at": TRANSMITTER.ground,
        "sinek": (S, H, C, S, H),
        "bloop": (S, H),
        "round_ended": NOW,
    }
    values.update(kwargs)
    return Snapshot(**values)


def ask(s: Snapshot, memory: Memory | None = None):
    memory = memory or Memory()
    memory.observe(s)
    return decide(s, memory)


def busy(*professors: Professor, move: Move = S, ready_in: float = 5.0, memory: Memory | None = None) -> Memory:
    """A memory with *professors* away making *move*, back in *ready_in*. A snapshot taken with it
    must show them away, or the memory reads them back."""
    memory = memory or Memory()
    for professor in professors:
        memory.requested(professor, move, NOW - 1.0)
        memory.orders[professor].ready_at = NOW + ready_in
        memory.orders[professor].left = True
    return memory


def tarrak_away(memory: Memory | None = None) -> Memory:
    """Tarrak away on a long Ultimate, so the professor tests are about the other two."""
    return busy(Professor.TARRAK, move=U, ready_in=100.0, memory=memory)


TARRAK = frozenset({Professor.TARRAK})


# --- what stops everything --------------------------------------------------------------------


def test_in_the_cutscene_it_only_waits():
    action = ask(snap(cutscene=True), Memory(holding=S))
    assert isinstance(action, Wait)
    assert action.place is None


def test_with_bloops_timeline_full_it_waits_at_the_transmitter_for_the_round_end():
    action = ask(snap(bloop=(S, H, C, S, H)), Memory(holding=S))
    assert action == Wait(TRANSMITTER, NOW + ROUND_SECONDS, "Bloop's timeline is full")


# --- a token in hand ------------------------------------------------------------------------


def test_a_token_that_beats_the_next_open_position_is_deposited():
    # Two queued: the next deposit faces Sinek's third token, a Counter's.
    action = ask(snap(), Memory(holding=C))
    assert isinstance(action, Deposit)
    assert not action.filler


def test_the_ultimate_is_deposited_whatever_it_faces():
    action = ask(snap(), Memory(holding=U))
    assert isinstance(action, Deposit)
    assert action.move is U
    assert not action.filler


def test_with_bloops_timeline_empty_a_token_for_the_position_after_waits_for_the_round():
    # The Swipe was late for Sinek's next token, but beats the one after: let the round pass.
    action = ask(snap(bloop=(), sinek=(H, S, C)), Memory(holding=S))
    assert isinstance(action, Wait)
    assert action.place == TRANSMITTER
    assert action.until == NOW + ROUND_SECONDS


def test_a_token_that_beats_neither_next_position_goes_in_as_a_filler():
    action = ask(snap(bloop=(), sinek=(H, C, S)), Memory(holding=S))
    assert isinstance(action, Deposit)
    assert action.filler


# --- empty-handed ---------------------------------------------------------------------------


def test_the_next_positions_token_is_collected_when_ready():
    action = ask(snap(coins=frozenset({C})))
    assert action == Collect(C, "Counter is ready for Sinek's next token")


def test_a_ready_token_is_collected_before_any_professor_is_asked():
    # Every professor is free, but the work beside the transmitter comes first.
    action = ask(snap(coins=frozenset({C, S})))
    assert isinstance(action, Collect)
    assert action.move is C


def test_a_token_ready_only_for_a_later_position_is_left_on_its_generator():
    # The Swipe is for the position after next; the Counter must go in first.
    action = ask(snap(coins=frozenset({S})))
    assert not isinstance(action, Collect)


def test_free_professors_are_asked_for_the_open_positions_in_order():
    memory = tarrak_away()
    s = snap(at=PROFESSOR_PLACES[Professor.IONE].ground, away=TARRAK)
    first = ask(s, memory)
    assert isinstance(first, Request)
    assert first.professor in bloop_game.REGULAR_PROFESSORS
    # The first asked makes the next position's move.
    assert first.move is C


def test_the_second_professor_is_asked_for_the_following_position():
    memory = tarrak_away()
    s = snap(at=PROFESSOR_PLACES[Professor.IONE].ground, away=TARRAK)
    first = ask(s, memory)
    memory.requested(first.professor, first.move, NOW)
    second = ask(snap(at=s.at, away=TARRAK | {first.professor}), memory)
    assert isinstance(second, Request)
    assert second.professor is not first.professor
    assert second.move is S


def test_tarrak_is_asked_for_the_ultimate_on_a_trip_with_time_to_spare():
    memory = Memory()
    asked = []
    s = snap()
    for _ in range(3):
        action = ask(s, memory)
        if not isinstance(action, Request):
            break
        asked.append((action.professor, action.move))
        memory.requested(action.professor, action.move, NOW)
        s = snap(at=PROFESSOR_PLACES[action.professor].ground)
    assert (Professor.TARRAK, U) in asked


def _deadline_between_ignus_and_tarrak() -> tuple[Memory, float]:
    """Ione's Counter, for the next position, back in 5 s, and a deadline the walk through Ignus
    makes and the walk through Ignus and Tarrak doesn't."""
    memory = busy(Professor.IONE, move=C, ready_in=5.0)
    here = TRANSMITTER.ground
    ignus, tarrak = PROFESSOR_PLACES[Professor.IGNUS].ground, PROFESSOR_PLACES[Professor.TARRAK].ground
    generator = GENERATOR_PLACES[C].ground
    fetch = 1.0 + walk_seconds(generator, TRANSMITTER.ground) + 1.0
    via_ignus = walk_seconds(here, ignus) + REQUEST_SECONDS + walk_seconds(ignus, generator) + fetch
    via_both = min(
        walk_seconds(here, a) + walk_seconds(a, b) + walk_seconds(b, generator) + 2 * REQUEST_SECONDS + fetch
        for a, b in ((ignus, tarrak), (tarrak, ignus))
    )
    assert via_ignus < via_both
    deadline = NOW + (via_ignus + via_both) / 2
    # Two queued: the next position is used at the third round end.
    return memory, deadline + DEPOSIT_MARGIN - 3 * ROUND_SECONDS


def test_tarrak_goes_on_a_trip_even_when_it_makes_the_next_deposit_late():
    memory, round_ended = _deadline_between_ignus_and_tarrak()
    s = snap(round_ended=round_ended, away=frozenset({Professor.IONE}), coins=frozenset({S}))
    asked = []
    for _ in range(2):
        action = ask(s, memory)
        assert isinstance(action, Request)
        asked.append(action.professor)
        memory.requested(action.professor, action.move, NOW)
        s = snap(
            round_ended=round_ended,
            at=PROFESSOR_PLACES[action.professor].ground,
            away=s.away | {action.professor},
            coins=s.coins,
        )
    assert Professor.TARRAK in asked


def test_without_tarrak_a_professor_whose_ask_would_make_the_next_deposit_late_is_left_for_later():
    memory, round_ended = _deadline_between_ignus_and_tarrak()
    # Ignus alone is on time here; delay the deadline's making by moving the player farther off.
    tarrak_away(memory)
    s = snap(round_ended=round_ended - 3.0, away=frozenset({Professor.IONE, Professor.TARRAK}))
    action = ask(s, memory)
    assert action == Wait(GENERATOR_PLACES[C], NOW + 5.0, "waiting for Ione's Counter")


def test_a_move_whose_token_waits_on_its_generator_is_not_asked_for():
    # The next position's Counter waits, and the one after needs a Counter too: no menu offers one.
    memory = tarrak_away()
    s = snap(sinek=(S, H, C, C, C), coins=frozenset({C}), at=PROFESSOR_PLACES[Professor.IONE].ground, away=TARRAK)
    action = ask(s, memory)
    assert not isinstance(action, Request)


def test_tarrak_is_asked_at_once_while_a_token_waits_on_a_generator():
    # The next position's Swipe is on its way and the Headbutt after it waits on its generator.
    memory = busy(Professor.IONE, Professor.IGNUS, move=S, ready_in=8.0)
    away = frozenset({Professor.IONE, Professor.IGNUS})
    s = snap(at=PROFESSOR_PLACES[Professor.TARRAK].ground, coins=frozenset({H}), sinek=(S, H, S, H, C), away=away)
    action = ask(s, memory)
    assert action == Request(Professor.TARRAK, U, "Tarrak is free to make the Ultimate")


def test_tarrak_waits_to_be_asked_until_the_first_token_is_back():
    # Nothing waits on a generator, so his menu shows no Ultimate until Ione's Swipe is back.
    memory = busy(Professor.IONE, Professor.IGNUS, move=S, ready_in=8.0)
    away = frozenset({Professor.IONE, Professor.IGNUS})
    action = ask(snap(at=PROFESSOR_PLACES[Professor.TARRAK].ground, sinek=(S, H, S, S, C), away=away), memory)
    assert isinstance(action, Request)
    assert action.professor is Professor.TARRAK
    assert action.not_before == NOW + 8.0


def test_with_no_token_waiting_or_on_its_way_tarrak_is_not_asked_first():
    action = ask(snap(at=PROFESSOR_PLACES[Professor.TARRAK].ground))
    assert isinstance(action, Request)
    assert action.professor is not Professor.TARRAK


def test_a_second_token_of_one_move_is_asked_for_only_to_come_back_after_the_first_is_collected():
    # The next two positions both need a Counter. Ione's, for the first, is late (12 s, as Ione
    # was twice in the recording): asked at once, Ignus's would come back before Ione's was
    # collected.
    memory = tarrak_away(busy(Professor.IONE, move=C, ready_in=12.0))
    s = snap(
        sinek=(S, H, C, C, H),
        at=PROFESSOR_PLACES[Professor.IGNUS].ground,
        away=TARRAK | {Professor.IONE},
    )
    action = ask(s, memory)
    assert action.professor is Professor.IGNUS
    assert action.move is C
    assert action.not_before > NOW
    assert action.not_before + REQUEST_SECONDS + MAKE_SECONDS >= NOW + 12.0 + SAME_MOVE_MARGIN


def test_a_second_token_of_one_move_is_not_asked_for_while_collecting_the_first_is_a_long_walk_away():
    # The next position waits on Tarrak's Ultimate, across the platform: however long the wait at
    # Ignus, the walk to collect Ione's Counter after it is longer than making another.
    memory = busy(Professor.IONE, move=C, ready_in=8.0, memory=busy(Professor.TARRAK, move=U, ready_in=9.0))
    s = snap(
        sinek=(S, H, H, C, C),
        at=PROFESSOR_PLACES[Professor.IONE].ground,
        away=TARRAK | {Professor.IONE},
    )
    action = ask(s, memory)
    assert not isinstance(action, Request)


def test_a_token_of_another_move_is_asked_for_at_once():
    memory = tarrak_away(busy(Professor.IONE, move=C))
    away = TARRAK | {Professor.IONE}
    action = ask(snap(sinek=(S, H, C, S, H), at=PROFESSOR_PLACES[Professor.IONE].ground, away=away), memory)
    assert action.move is S
    assert action.not_before == -math.inf


def test_it_waits_at_the_generator_for_a_token_on_its_way():
    memory = busy(Professor.IONE, Professor.IGNUS, move=C, ready_in=4.0)
    tarrak_away(memory)
    action = ask(snap(away=frozenset(Professor)), memory)
    assert isinstance(action, Wait)
    assert action.place == GENERATOR_PLACES[C]
    assert action.until == NOW + 4.0


def test_with_everyone_busy_and_nothing_coming_it_waits_for_the_first_back():
    memory = busy(Professor.IONE, Professor.IGNUS, move=H, ready_in=6.0)
    tarrak_away(memory)
    # Sinek's next three need Counters; the Headbutts come back for the one after.
    action = ask(snap(away=frozenset(Professor), sinek=(S, H, C, C, C)), memory)
    assert isinstance(action, Wait)
    assert action.until == NOW + 6.0


# --- the Ultimate ---------------------------------------------------------------------------


def test_a_ready_ultimate_fills_the_next_position_no_token_covers():
    memory = Memory(ultimate_ready=True)
    action = ask(snap(), memory)
    assert action == Collect(U, "Ultimate is ready for Sinek's next token")


def test_a_ready_token_of_the_right_move_goes_before_the_ultimate():
    memory = Memory(ultimate_ready=True)
    action = ask(snap(coins=frozenset({C})), memory)
    assert action.move is C


def test_an_ultimate_still_being_made_leaves_the_positions_due_before_it_to_the_others():
    memory = busy(Professor.TARRAK, move=U, ready_in=100.0)
    action = ask(snap(away=frozenset({Professor.TARRAK})), memory)
    assert isinstance(action, Request)
    assert action.move is C


# --- a position that cannot be filled in time -----------------------------------------------


def test_at_the_start_the_first_round_is_let_go_and_the_next_positions_asked_for():
    # Bloop's timeline is empty and the first round ends in 12 s: no token can be made by then.
    action = ask(snap(bloop=(), sinek=(C, S, H, S, H), away=TARRAK), tarrak_away())
    assert isinstance(action, Request)
    assert action.move is S


def test_with_tokens_queued_a_ready_token_fills_a_position_that_cannot_be_answered():
    # The next position needs a Counter, nobody is free to make one, and the round is soon.
    memory = busy(Professor.IONE, Professor.IGNUS, move=H, ready_in=9.0)
    tarrak_away(memory)
    s = snap(
        bloop=(S,),
        sinek=(S, C, H, H, S),
        coins=frozenset({S}),
        away=frozenset(Professor),
        round_ended=NOW - 8.0,
    )
    action = ask(s, memory)
    assert isinstance(action, Collect)
    assert action.move is S
    assert "filler" in action.why


def test_a_token_past_its_estimate_is_waited_for_while_its_maker_is_away():
    # Ione's Counter, estimated ready, was still being made: the player collected from an empty
    # generator until the node gave up (Monster Chasm, 2026-12-04).
    memory = busy(Professor.IGNUS, ready_in=100.0, memory=tarrak_away())
    memory = busy(Professor.IONE, move=C, ready_in=-1.0, memory=memory)
    s = snap(away=frozenset(Professor))
    action = ask(s, memory)
    assert action == Wait(GENERATOR_PLACES[C], NOW + POLL_SECONDS, "waiting for Ione's Counter")


def test_a_token_is_collected_once_it_shows_whatever_the_estimate_said():
    memory = busy(Professor.IONE, move=C, ready_in=-1.0, memory=tarrak_away())
    s = snap(now=NOW + 2, away=frozenset({Professor.TARRAK}), coins=frozenset({C}))
    assert ask(s, memory) == Collect(C, "Counter is ready for Sinek's next token")


# --- the memory -----------------------------------------------------------------------------


def test_a_professor_back_after_leaving_has_made_the_order():
    memory = Memory()
    memory.requested(Professor.IONE, S, NOW)
    memory.observe(snap(now=NOW + 1, away=frozenset({Professor.IONE})))
    assert Professor.IONE in memory.orders
    memory.observe(snap(now=NOW + 11))
    assert Professor.IONE not in memory.orders


def test_tarrak_back_from_the_ultimate_leaves_it_ready_until_collected():
    memory = Memory()
    memory.requested(Professor.TARRAK, U, NOW)
    memory.observe(snap(now=NOW + 1, away=frozenset({Professor.TARRAK})))
    memory.observe(snap(now=NOW + 151))
    assert memory.ultimate_ready
    memory.collected(U)
    assert not memory.ultimate_ready
    assert memory.holding is U


def test_an_order_never_seen_taken_is_dropped():
    memory = Memory()
    memory.requested(Professor.IONE, S, NOW)
    memory.observe(snap(now=NOW + LEAVE_GRACE / 2))
    assert Professor.IONE in memory.orders
    memory.observe(snap(now=NOW + LEAVE_GRACE + 0.1))
    assert Professor.IONE not in memory.orders


def test_a_professor_away_on_an_order_from_before_is_busy_and_tarrak_is_making_the_ultimate():
    memory = Memory()
    memory.observe(snap(away=frozenset({Professor.IONE, Professor.TARRAK})))
    assert memory.orders[Professor.IONE].move is None
    assert memory.orders[Professor.TARRAK].move is U
    memory.observe(snap(now=NOW + 5))
    assert memory.ultimate_ready


# --- whole games ----------------------------------------------------------------------------


#: Where the game puts the player once the Anti-Bloop Device's cutscene ends (the probe's OUTCOME).
START = (-196.0, 3620.0)


class SimulatedMinigame:
    """Sinek, Bloop, the professors and the generators, on the measured timings, with each of the
    player's actions taking what the planner estimates it to."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.now = 0.0
        self.at = START
        self.sinek = [self._sinek_token() for _ in range(bloop_game.TIMELINE_LENGTH)]
        self.bloop: list[Move] = []
        self.round_ended = 0.0
        self.away: dict[Professor, tuple[float, Move]] = {}
        self.coins: dict[Move, float] = {}  # move -> since
        self.ultimate_ready = False
        self.cutscene_until = -math.inf
        self.ultimates = 0
        self.tarrak_back: list[float] = []
        self.tarrak_asked: list[float] = []
        self.ultimate_collected: list[float] = []
        self.outcomes: list[bool] = []
        self.clashes = 0  # a token made for a generator already holding one
        self.memory = Memory()

    def _sinek_token(self) -> Move:
        return self.rng.choice(list(bloop_game.SINEK_TOKENS.values()))

    def advance(self, until: float) -> None:
        while True:
            next_round = self.round_ended + ROUND_SECONDS
            returns = [(t, p) for p, (t, _) in self.away.items()]
            nxt = min([(next_round, None), *returns], default=(math.inf, None), key=lambda e: e[0])
            if nxt[0] > until:
                break
            self.now = nxt[0]
            if nxt[1] is None:
                self._round()
            else:
                professor = nxt[1]
                _, move = self.away.pop(professor)
                if move is U:
                    self.ultimate_ready = True
                    self.tarrak_back.append(self.now)
                elif move in self.coins:
                    self.clashes += 1
                else:
                    self.coins[move] = self.now
        self.now = max(self.now, until)

    def _round(self) -> None:
        sinek = self.sinek.pop(0)
        self.sinek.append(self._sinek_token())
        bloop = self.bloop.pop(0) if self.bloop else None
        won = bloop is U or bloop is sinek
        self.outcomes.append(won)
        if bloop is U:
            self.ultimates += 1
            self.cutscene_until = self.now + bloop_game.CUTSCENE_SECONDS
        self.round_ended = self.now

    def snapshot(self) -> Snapshot:
        return Snapshot(
            now=self.now,
            at=self.at,
            sinek=tuple(self.sinek),
            bloop=tuple(self.bloop),
            round_ended=self.round_ended,
            away=frozenset(self.away),
            coins=frozenset(self.coins),
            cutscene=self.now < self.cutscene_until,
        )

    def act(self, seconds: float) -> None:
        """Walk or press for *seconds*: a cutscene starting meanwhile holds the player, and the
        action goes on after it."""
        while seconds > 0 or self.now < self.cutscene_until:
            if self.now < self.cutscene_until:
                self.advance(self.cutscene_until)
                continue
            next_round = self.round_ended + ROUND_SECONDS
            step = min(seconds, max(next_round - self.now, 0.0))
            self.advance(self.now + step)
            seconds -= step

    def walk(self, place) -> None:
        self.act(walk_seconds(self.at, place.ground))
        self.at = place.ground

    def step(self) -> None:
        s = self.snapshot()
        self.memory.observe(s)
        action = decide(s, self.memory)
        match action:
            case Wait(place=place, until=until):
                if place is not None:
                    self.walk(place)
                self.advance(max(until, self.now + 0.25))
            case Request(professor=professor, move=move, not_before=not_before):
                self.walk(PROFESSOR_PLACES[professor])
                self.advance(max(self.now, not_before))
                # The menu: no move whose generator is full, and the Ultimate only while one is.
                assert move not in self.coins, f"{move} asked for while its token waits"
                assert move is not U or self.coins, "the Ultimate asked for with no token waiting"
                self.act(REQUEST_SECONDS)
                assert professor not in self.away
                self.away[professor] = (self.now + bloop_game.make_seconds(move), move)
                if professor is Professor.TARRAK:
                    self.tarrak_asked.append(self.now)
                self.memory.requested(professor, move, self.now)
            case Collect(move=move):
                self.walk(GENERATOR_PLACES[move])
                if move is U:
                    assert self.ultimate_ready
                    self.ultimate_ready = False
                    self.ultimate_collected.append(self.now)
                else:
                    assert move in self.coins
                    del self.coins[move]
                self.act(bloop_game.PICKUP_SECONDS)
                self.memory.collected(move)
            case Deposit():
                self.walk(TRANSMITTER)
                self.act(bloop_game.DEPOSIT_SECONDS)
                if len(self.bloop) < bloop_game.TIMELINE_LENGTH:
                    self.bloop.append(self.memory.holding)
                self.memory.deposited()

    def play(self, rounds: int) -> None:
        while len(self.outcomes) < rounds:
            self.step()


@pytest.mark.parametrize("seed", range(20))
def test_a_whole_game_keeps_up_with_sinek(seed):
    game = SimulatedMinigame(seed)
    game.play(45)
    after_opening = game.outcomes[3:]
    # A run of one move costs rounds: its menu entry is gone while one waits on its generator, and a
    # second can be asked for only before the first is back.
    assert sum(after_opening) >= 0.85 * len(after_opening), game.outcomes
    assert game.clashes == 0


@pytest.mark.parametrize("seed", range(20))
def test_tarrak_is_asked_at_once_and_again_soon_after_his_ultimate_is_collected(seed):
    # His generator holds one Ultimate, so he is asked again only once it is collected.
    game = SimulatedMinigame(seed)
    game.play(45)
    # His menu shows the Ultimate only while a token waits on a generator, so the first trip that
    # can wait at his post for one without a clash.
    assert game.tarrak_asked[0] < 5 * ROUND_SECONDS
    idle = [asked - collected for collected, asked in zip(game.ultimate_collected, game.tarrak_asked[1:])]
    assert idle
    # It is deposited and the work beside the transmitter done before the walk up to him, and a
    # trip goes to him only when it leaves every deposit on time: a long run of one move, made one
    # at a time, can keep him waiting for a while. Never for the rest of the game.
    assert max(idle) < 10 * ROUND_SECONDS, idle
    # The last may come back too late in the game to be used.
    assert game.ultimates >= len(game.tarrak_back) - 1
