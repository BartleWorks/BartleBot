"""Node: enter and complete a combat encounter using WizSprinter."""

import asyncio
import logging
import time

from bartleby.runtime.combat.fight import FightEnd, run_fight
from bartleby.runtime.combat.strategy_summary import format_entry, format_players

from bartlebot.nodes import node_helpers, walking
from bartlebot.nodes.combat_runner import (
    FightCenter,
    duel_center,
    join_fight,
    resolve_combat,
    seed_chat_baselines,
    start_combat_drop_poll,
    wait_turn_near,
)
from bartlebot.nodes.param_schema import NodeSpec, ParamField, ReturnSpec
from bartlebot.options import player_realms

PARAM_SCHEMA: list[ParamField] = [
    ParamField(
        key="enemy",
        type="str",
        label="Enemy ID",
        help=(
            "The enemy's ID, as Record and the Entity Browser show it, not its in-game name. An exact "
            "match wins, then any ID containing this, so an advanced-mode copy is still found. Use * "
            "and ? to match a pattern, such as *Bandit*."
        ),
        default="",
        default_hint="the closest enemy",
    ),
    ParamField(
        key="wiki_page",
        type="wiki_page",
        label="Wiki Page",
        help=(
            "The Wizard101 Central Wiki page for this enemy, such as Creature:Lost Soul. Paste the "
            "URL or the title. It records where the drop table came from, and isn't used while the "
            "bot runs."
        ),
        default="",
        required=False,
        default_hint="none",
    ),
    ParamField(
        key="use_default_strategy",
        type="bool",
        label="Use Default Strategy",
        help=(
            "When on, this fight uses the bot's default Duel Strategy. When off, the fight is listed "
            "on the bot's Combat tab, where you can give it its own."
        ),
        default=True,
    ),
    ParamField(
        key="max_duration",
        type="float",
        label="Max Duration (s)",
        help=(
            "How long the whole node may take, finding the enemy included. A fight still going then "
            "is fled, and the node fails. 0 means no limit."
        ),
        default=600.0,
    ),
]

NODE_SPEC = NodeSpec(
    description=(
        "Walks every player to an enemy and fights until the battle ends. Drops are recorded as chat announces them."
    ),
    usage_notes=(
        "Players walk up to the enemy, and once a fight has started, to its duel circle. With "
        "Avoid Mobs on, the walk keeps clear of every other enemy, so it starts no other fight. "
        "When the fight's Duel Strategy sets a combat order, the players join in that order: while "
        "the first starts the fight, the others wait their turn a short way off, then step in one "
        "at a time. The time spent walking does not count toward entering combat, but it does "
        "count toward Max Duration."
    ),
    params=PARAM_SCHEMA,
    returns=[
        ReturnSpec("SUCCESS", "Every player finished the battle."),
        ReturnSpec(
            "FAILURE",
            (
                "No enemy was found, a player had no mana, the battle didn't start or end in time, or the "
                "fight was fled."
            ),
        ),
    ],
    required_bot_options=[player_realms.SPEC, walking.AVOID_MOBS_OPTION],
    max_consecutive_retries=5,
)

from bartleby.runtime.timing import ENTER_COMBAT_TIMEOUT, TARGET_ACQUIRE_DELAY, TARGET_ACQUIRE_RETRIES, jitter


async def run(machine, clients: list, params: dict) -> str:
    """
    APIs: node_helpers.find_closest_fight_target(), SprintyClient.find_closest_mob(),
          walking.walk_clients(fight=True), SprintyClient.in_battle(), SprintyCombat

    Flow:
      1. Resolve combat DSL through the four levels of combat_resolution: the user's Bot
         Combat Strategy (this state's assignment, else its default), the bot's Official
         one, the user's Solo or Team default, the shipped default.
         Return FAILURE if any player has no mana: it could only pass (#111).
      2. Resolve target entity for each client (by enemy name or closest mob), retrying
         TARGET_ACQUIRE_RETRIES times. Return FAILURE if target not found.
      3. If max_duration is set and has elapsed, return FAILURE.
      4. Snapshot chat to enable drop detection after combat.
      5. Walk clients to their targets, each walk into the fight (combat_runner.join_fight):
         The resolved Duel Combat Strategy's entry is a list of steps, walked in in
         sequence (DuelConfig.entry_steps): a step's players walk at once, aiming again
         every COMBAT_TP_RETRY_INTERVAL until all report in_battle(), and the next step
         starts once they have. Meanwhile everyone in a later step walks to wait its turn
         FIGHT_HOLD short of the fight (combat_runner.wait_turn_near), so its turn is a
         short step in. A duel with no entry is one step of everyone; one with a combat
         order, one player per step. A step's round is not walked yet (#351): it is
         logged at DEBUG and the step goes in its turn. Return FAILURE if
         ENTER_COMBAT_TIMEOUT expires, counting the waits and not the walks.
         Either way, once any client is in battle its fight center is published, and every
         later walk goes there instead of to the mob (see combat_runner.FightCenter).
         Player Realms: Together -- before anyone walks, ensure_together() ports anyone not
         confirmed with the others to the leader; FAILURE if that port fails. Once all are in
         battle, one realm and one duel circle are checked; a split is fought out, then
         repaired after step 7 (FAILURE if that port fails).
      6. Run SprintyCombat for all clients in parallel until combat ends (run_fight). A fight
         that cannot be won is fled (#111), and so is one still going when max_duration
         elapses; either returns FAILURE.
      7. Start a background poll of chat for drop announcements, which reports each via
         machine.on_drop(); the node returns without waiting for it.

    FAILURE: a player has no mana; target not found after retries; max_duration exceeded;
    clients did not enter combat within ENTER_COMBAT_TIMEOUT; the fight was fled.  DSL
    resolution itself cannot fail — resolve_combat falls back to LAST_RESORT_DSL when no
    strategy file can be read.
    """
    max_duration: float = float(params.get("max_duration", 0.0))
    _node_start = time.monotonic()

    def _check_max_duration() -> bool:
        """Return True if max_duration is set and has been exceeded."""
        return max_duration > 0 and time.monotonic() - _node_start > max_duration

    enemy_name: str = params.get("enemy", "")
    use_default_strategy: bool = params.get("use_default_strategy", True)

    # Resolve per-client DSL list, entry steps, order, source label, and the level that answered.
    per_client_dsl, steps, order, dsl_source, level = resolve_combat(machine, use_default_strategy, len(clients))

    enemy_display = repr(enemy_name) if enemy_name else "(closest)"
    machine.log(f"handle_combat: enemy={enemy_display}, DSL source={dsl_source!r}")
    if per_client_dsl:
        machine.log(
            f"Combat DSL (P1): {per_client_dsl[0][:80]}{'…' if len(per_client_dsl[0]) > 80 else ''}",
            logging.DEBUG,
        )

    # A player with no mana can only pass, and a group of them can only lose or run out the
    # clock (#111). A fight that goes that way anyway is fled; this one need not start.
    if empty := await _players_without_mana(clients):
        machine.log(
            f"FAILURE: {', '.join(f'P{n}' for n in empty)} {'has' if len(empty) == 1 else 'have'} no mana;"
            " not starting a fight",
            logging.WARNING,
        )
        return "FAILURE"

    # 1. Resolve target entity for each client, retrying to allow enemies time to load.
    targets = None
    results: list = []
    for attempt in range(TARGET_ACQUIRE_RETRIES):
        results = list(await asyncio.gather(*[_find_target(c, enemy_name) for c in clients]))
        if all(results):
            targets = results
            break
        if attempt < TARGET_ACQUIRE_RETRIES - 1:
            machine.log(
                f"Target not found on attempt {attempt + 1}/{TARGET_ACQUIRE_RETRIES},"
                f" waiting {TARGET_ACQUIRE_DELAY}s for enemy to load\u2026",
                logging.DEBUG,
            )
            await asyncio.sleep(jitter(TARGET_ACQUIRE_DELAY))

    if not targets:
        none_idx = [i for i, t in enumerate(results) if t is None]
        machine.log(
            f"FAILURE: target not found for client(s) {none_idx} after"
            f" {TARGET_ACQUIRE_RETRIES} attempt(s) (enemy={enemy_display})",
            logging.WARNING,
        )
        return "FAILURE"

    if _check_max_duration():
        machine.log(
            f"FAILURE: max_duration {max_duration:.0f}s exceeded during target acquisition",
            logging.WARNING,
        )
        return "FAILURE"

    machine.log(f"Targets resolved for {len(clients)} client(s)", logging.DEBUG)

    # 2. Make sure every client has a chat baseline to diff against. Clients that
    # already carry one from an earlier fight keep it, so an announcement that missed
    # that fight's poll window is still ahead of the baseline and gets caught below.
    await seed_chat_baselines(machine, clients)

    # 3. Walk clients to their target (sequential or simultaneous). A Together bot
    # does everything it can not to fight split: anyone not confirmed with the others ports
    # to the leader before anyone engages, and the node fails if that port fails. A Separate
    # bot shares a fight center only between players seen on one realm, so look before
    # anyone moves.
    if await node_helpers.ensure_together(machine, clients, where="before the fight") is (
        node_helpers.TogetherOutcome.FAILED
    ):
        return "FAILURE"
    share = None
    if player_realms.machine_is_separate(machine):
        await node_helpers.read_sightings(clients, machine)
        share = lambda a, b: machine.are_together([a, b])  # noqa: E731
    fight = FightCenter(share)

    async def find_target(client):
        return await _find_target(client, enemy_name)

    if not await _walk_in(machine, clients, targets, steps, fight, find_target):
        return "FAILURE"

    # A Together bot's players should be in one fight now. If they are not -- one on
    # another realm after all, or pulled into a second duel -- the fights are finished
    # rather than abandoned mid-duel, and the players brought together afterwards.
    split = not await _in_one_fight(machine, clients)

    machine.log("All clients in combat — running SprintyCombat")

    # 5. Run SprintyCombat in parallel using the per-client DSL resolved earlier. A fight that
    # cannot be won is fled rather than passed out to the end (#111). max_duration is enforced
    # here too, since a fight running long is exactly what it is meant to catch; the players
    # are already in battle, so a fight still going then is fled rather than walked away from.
    time_limit = max_duration - (time.monotonic() - _node_start) if max_duration > 0 else None
    fought = await run_fight(
        clients,
        per_client_dsl,
        list(range(1, len(clients) + 1)),
        time_limit=time_limit,
        log=machine.log,
        order=order,
    )
    for number, exc in fought.errors:
        machine.log(f"P{number}: combat raised {exc!r}", logging.WARNING)
    if fought.end is FightEnd.STUCK:
        machine.log(
            f"FAILURE: max_duration {max_duration:.0f}s exceeded during SprintyCombat, and the fight"
            " did not end after a flee was called for",
            logging.WARNING,
        )
        return "FAILURE"
    if fought.end is FightEnd.FLED:
        machine.log("FAILURE: fled the fight", logging.WARNING)
        _report_flee(machine, level, dsl_source)
        machine.note_flee()  # the third in AMBIENT_FLEE_WINDOW stops the bot
        return "FAILURE"
    if fought.errors:
        machine.log("FAILURE: combat raised on some players", logging.WARNING)
        return "FAILURE"

    machine.log("SprintyCombat finished for all clients", logging.DEBUG)

    # 6. Watch the chat log for this fight's drop announcements. They are a server
    # round-trip that lands after the duel has locally ended, so this polls rather
    # than reading once -- in the background, so the next node need not wait for it.
    start_combat_drop_poll(machine, clients, list(range(len(clients))))

    # 7. After a split fight, bring everyone back to the leader before the bot moves on.
    if split:
        outcome = await node_helpers.ensure_together(machine, clients, where="after the fight")
        if outcome is node_helpers.TogetherOutcome.FAILED:
            machine.log("FAILURE: the players fought apart and could not be brought together", logging.WARNING)
            return "FAILURE"

    machine.log("SUCCESS: combat complete")
    return "SUCCESS"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _report_flee(machine, level, source: str) -> None:
    """Tell the machine this fight was fled, and on a default say where it can be tailored (Stage 7 of epic #201).

    Before ``note_flee``, which may stop the bot: the Combat tab's mark is most use after
    the flee that ended the run. A fight fled on anything the user or an author chose is
    reported too, and marks nothing; only a default gets the hint, since tailoring is
    what a default lacks.
    """
    from bartlebot.combat.combat_resolution import fight_label  # noqa: PLC0415

    state_id = getattr(machine, "state", None)
    if level.is_default:
        machine.log(
            f"Fled {fight_label(machine.bot_config, state_id)} on a default: {source}."
            " The Combat tab marks it, with a way to give it a strategy of its own.",
            logging.WARNING,
        )
    machine.note_fight_fled(state_id, level)


async def _walk_in(machine, clients: list, targets: list, steps: list, fight: FightCenter, find_target) -> bool:
    """Walk the players into the fight by the duel's entry *steps*, a step's players at once. False on a failure, logged.

    Everyone in a step after the first walks at once to wait its turn short of the fight,
    while the steps before it go in, so each one's turn is a short step in rather than the
    whole walk. A step's round is not walked yet (#351): the step goes in its turn.
    """
    if len(steps) > 1:
        machine.log(f"Entering combat in steps: {format_entry(steps)}", logging.DEBUG)
    else:
        machine.log("Walking all clients to the target (aiming again until in combat)…", logging.DEBUG)
    for step in steps:
        if step.round:
            machine.log(
                f"{format_players(step.players)} would join in round {step.round}; joining in its turn until"
                " join rounds are walked",
                logging.DEBUG,
            )
    waits = {
        n: asyncio.create_task(wait_turn_near(machine, clients[n - 1], n - 1, targets[n - 1]))
        for step in steps[1:]
        for n in step.players
    }
    try:
        for step in steps:
            for n in step.players:
                if (wait := waits.pop(n, None)) is not None:
                    await wait
            results = await asyncio.gather(
                *[
                    join_fight(machine, clients[n - 1], n - 1, fight, ENTER_COMBAT_TIMEOUT, find_target=find_target)
                    for n in step.players
                ]
            )
            if all(results):
                continue
            if len(step.players) == 1:
                machine.log(
                    f"FAILURE: client {step.players[0]} did not enter combat within {ENTER_COMBAT_TIMEOUT}s",
                    logging.WARNING,
                )
            else:
                not_in_battle = [n - 1 for n, ok in zip(step.players, results) if not ok]
                machine.log(f"Clients not in battle at timeout: {not_in_battle}", logging.DEBUG)
                machine.log(
                    f"FAILURE: timed out after {ENTER_COMBAT_TIMEOUT}s waiting for clients to enter combat",
                    logging.WARNING,
                )
            return False
    finally:
        for wait in waits.values():
            wait.cancel()
        await asyncio.gather(*waits.values(), return_exceptions=True)
    return True


async def _players_without_mana(clients: list) -> list[int]:
    """The 1-based numbers of players at zero mana. One whose mana is unreadable is not counted."""
    ratios = await asyncio.gather(*(c.calc_mana_ratio() for c in clients), return_exceptions=True)
    return [i + 1 for i, ratio in enumerate(ratios) if not isinstance(ratio, BaseException) and ratio <= 0]


async def _find_target(client, enemy_name: str):
    """Return the closest matching entity, or None if not found."""
    if enemy_name:
        return await node_helpers.find_closest_fight_target(client, enemy_name)
    return await client.find_closest_mob()


async def _in_one_fight(machine, clients: list) -> bool:
    """Whether a Together bot's players, all in battle, are in one fight. True when Separate.

    Seeing each other proves one realm, not one duel: two duels can sit side by side. One
    realm and one duel circle does. A center that cannot be read is no evidence of a split.
    """
    if len(clients) < 2 or player_realms.machine_is_separate(machine):
        return True
    check = await node_helpers.read_sightings(clients, machine)
    centers = [c for c in await asyncio.gather(*(duel_center(c) for c in clients)) if c is not None]
    one_circle = all(node_helpers.distance(c, centers[0]) <= node_helpers.POSITION_MARGIN for c in centers)
    if check.all_together() and one_circle:
        return True
    groups = [[i + 1 for i in group] for group in check.groups()]
    machine.log(
        f"The players are in separate fights (seen together: {groups}); finishing them, then bringing "
        "everyone together",
        logging.WARNING,
    )
    return False
