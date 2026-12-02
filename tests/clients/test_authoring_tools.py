"""The authoring utilities (#81): speed, auto-combat, auto-dialogue, TP to player and a walk by hand.

Every press they make is leased on the app's one arbiter (Stage 2 of #301).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from bartleby.runtime.actions import helpers
from bartleby.runtime.arbiter import Arbiter, Owner
from bartleby.runtime.combat import fight as core_fight

from bartlebot.clients import authoring_tools
from bartlebot.clients.authoring_tools import (
    AuthoringAction,
    AuthoringTools,
    shown_actions,
    shown_hotkeys,
    source_index,
)
from bartlebot.game.restricted_zones import Restriction
from bartlebot.settings_manager import DEFAULT_AUTHORING_HOTKEYS
from tests.conftest import FakeClient


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(helpers, "SPEED_REAPPLY_INTERVAL", 0.001)
    monkeypatch.setattr(helpers, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(helpers, "DIALOG_FAST_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(authoring_tools, "POLL_INTERVAL", 0.001)


def _speed_field(client: FakeClient, value: int) -> None:
    """Give *client* a speed field that remembers what was written to it."""
    state = {"value": value}
    client.speed_state = state
    client.client_object.speed_multiplier = AsyncMock(side_effect=lambda: state["value"])
    client.client_object.write_speed_multiplier = AsyncMock(side_effect=lambda v: state.update(value=v))
    client.client_object.maybe_read_type_name = AsyncMock(return_value="WizClientObject")


def _tools(clients: list, *, multiplier: float = 5.0, config=None, on_change=None, arbiter=None) -> AuthoringTools:
    return AuthoringTools(
        clients=lambda: clients,
        bot_config=lambda: config,
        speed_multiplier=lambda: multiplier,
        arbiter=arbiter if arbiter is not None else Arbiter(),
        on_change=on_change,
    )


def _dialogue(monkeypatch, advance) -> None:
    """Every player's dialogue open, and *advance* pressing it on, through core's helper."""
    monkeypatch.setattr(helpers, "_dialogue_open", AsyncMock(return_value=True))
    monkeypatch.setattr(helpers.node_helpers, "advance_dialog_once", advance)


async def _until(predicate, ticks: int = 500) -> None:
    for _ in range(ticks):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("condition never became true")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_every_action_has_a_default_hotkey_and_the_ids_agree():
    assert set(DEFAULT_AUTHORING_HOTKEYS) == {a.value for a in AuthoringAction}


def test_the_default_hotkeys_are_the_f_keys_in_order():
    """F1 went with XYZ sync (Stage 7 of #322); the rest kept their keys."""
    assert DEFAULT_AUTHORING_HOTKEYS == {
        "tp_to_focused": "F2",
        "toggle_speed": "F3",
        "toggle_combat": "F4",
        "toggle_dialogue": "F5",
        "toggle_speed_authoring": "F6",
    }


def test_the_source_is_the_focused_window_and_falls_back_to_player_one():
    clients = [FakeClient(), FakeClient(), FakeClient()]
    assert source_index(clients, clients[2].window_handle) == 2
    assert source_index(clients, None) == 0
    assert source_index(clients, -1) == 0


# ---------------------------------------------------------------------------
# Speed
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("speed_enabled")
async def test_speed_boosts_every_player_and_gives_back_their_own_speed():
    clients = [FakeClient(), FakeClient()]
    _speed_field(clients[0], 0)
    _speed_field(clients[1], 40)  # a mount's bonus is the player's own, and comes back
    tools = _tools(clients)

    await tools.set_speed(True)
    await _until(lambda: all(c.speed_state["value"] == 100 for c in clients))
    assert tools.speed_on

    await tools.set_speed(False)
    assert [c.speed_state["value"] for c in clients] == [0, 40]
    assert not tools.speed_on


@pytest.mark.usefixtures("speed_enabled")
async def test_a_released_client_gets_its_speed_back_before_it_is_unhooked():
    client = FakeClient()
    _speed_field(client, 10)
    tools = _tools([client])
    await tools.set_speed(True)
    await _until(lambda: client.speed_state["value"] == 100)

    await tools.release(client)
    assert client.speed_state["value"] == 10
    await tools.set_speed(False)


# ---------------------------------------------------------------------------
# Speed switched off (Stage 0 of #322)
# ---------------------------------------------------------------------------


def test_speed_is_switched_off_until_the_users_go_ahead():
    assert authoring_tools.SPEED_TOGGLE_ENABLED is False


async def test_switched_off_speed_turns_nothing_on_and_says_so(caplog):
    client = FakeClient()
    _speed_field(client, 0)
    tools = _tools([client])
    with caplog.at_level("INFO", logger=authoring_tools.__name__):
        await tools.set_speed(True)
    await asyncio.sleep(0.01)
    assert not tools.speed_on
    client.client_object.write_speed_multiplier.assert_not_awaited()
    assert "Speed is switched off for now" in caplog.text


async def test_switched_off_speed_is_not_written_by_the_action_or_any_lifecycle_step():
    """The button and the hotkey both arrive as ``perform``; a run, an unhook and a quit follow."""
    client = FakeClient()
    _speed_field(client, 0)
    tools = _tools([client])
    await tools.perform(AuthoringAction.TOGGLE_SPEED, None)
    await tools.perform(AuthoringAction.TOGGLE_SPEED, None)
    await tools.suspend_for_run()
    tools.resume_after_run()
    await tools.perform(AuthoringAction.TOGGLE_SPEED, None)
    await tools.release(client)
    await tools.shutdown()
    await asyncio.sleep(0.01)
    assert not tools.speed_on
    client.client_object.write_speed_multiplier.assert_not_awaited()


def test_switched_off_speed_is_left_out_of_the_actions_and_their_hotkeys():
    assert AuthoringAction.TOGGLE_SPEED not in shown_actions()
    assert [a for a in AuthoringAction if a is not AuthoringAction.TOGGLE_SPEED] == list(shown_actions())
    assert shown_hotkeys(DEFAULT_AUTHORING_HOTKEYS) == {
        k: v for k, v in DEFAULT_AUTHORING_HOTKEYS.items() if k != "toggle_speed"
    }


@pytest.mark.usefixtures("speed_enabled")
def test_switched_on_speed_is_one_of_the_actions_and_keeps_its_hotkey():
    assert shown_actions() == tuple(AuthoringAction)
    assert shown_hotkeys(DEFAULT_AUTHORING_HOTKEYS) == DEFAULT_AUTHORING_HOTKEYS


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("speed_enabled")
async def test_a_run_switches_the_toggles_off_and_refuses_them_until_it_ends(monkeypatch):
    monkeypatch.setattr(authoring_tools, "restriction_for", AsyncMock(return_value=None))
    _dialogue(monkeypatch, AsyncMock(return_value=False))
    client = FakeClient()
    _speed_field(client, 0)
    tools = _tools([client])
    await tools.set_speed(True)
    await tools.set_auto_combat(True)
    await tools.set_auto_dialogue(True)

    await tools.suspend_for_run()
    assert not tools.speed_on and not tools.combat_on and not tools.dialogue_on
    await tools.perform(AuthoringAction.TOGGLE_DIALOGUE, None)
    assert not tools.dialogue_on
    await tools.perform(AuthoringAction.TOGGLE_SPEED, None)
    assert await tools.walk_to([client], (1.0, 2.0, 3.0)) is False
    assert not tools.speed_on
    client.walk_to.assert_not_awaited()

    tools.resume_after_run()
    await tools.perform(AuthoringAction.TOGGLE_SPEED, None)
    assert tools.speed_on
    await tools.shutdown()


# ---------------------------------------------------------------------------
# Auto-dialogue
# ---------------------------------------------------------------------------


async def test_auto_dialogue_advances_every_players_dialogue_until_switched_off(monkeypatch):
    """Each player goes through the shared helper, which is what declines a side quest."""
    advanced: list[int] = []

    async def advance(client, *, decline):
        assert decline is True
        advanced.append(client.window_handle)
        return False

    _dialogue(monkeypatch, advance)
    clients = [FakeClient(), FakeClient()]
    changes: list[bool] = []
    tools = _tools(clients, on_change=lambda: changes.append(tools.dialogue_on))

    await tools.perform(AuthoringAction.TOGGLE_DIALOGUE, None)
    await _until(lambda: {c.window_handle for c in clients} <= set(advanced))
    await tools.perform(AuthoringAction.TOGGLE_DIALOGUE, None)
    seen = len(advanced)
    await asyncio.sleep(0.01)

    assert len(advanced) == seen
    assert changes == [True, False]


async def test_auto_dialogue_survives_a_client_that_cannot_be_read(monkeypatch):
    good = FakeClient()
    broken = FakeClient()
    advanced: list[int] = []

    async def advance(client, *, decline):
        if client is broken:
            raise RuntimeError("mid zone change")
        advanced.append(client.window_handle)
        return False

    _dialogue(monkeypatch, advance)
    tools = _tools([broken, good])
    await tools.set_auto_dialogue(True)
    await _until(lambda: len(advanced) >= 3)
    assert tools.dialogue_on
    await tools.shutdown()
    assert not tools.dialogue_on


async def test_auto_dialogue_presses_under_a_hotkey_lease_on_the_apps_arbiter(monkeypatch):
    client = FakeClient()
    arbiter = Arbiter()
    holders = []

    async def advance(client, *, decline):
        holders.append(arbiter.holder(client))
        return False

    _dialogue(monkeypatch, advance)
    tools = _tools([client], arbiter=arbiter)
    await tools.set_auto_dialogue(True)
    await _until(lambda: holders)
    await tools.set_auto_dialogue(False)

    assert holders[0].owner is Owner.HOTKEY and holders[0].detail == "dialogue"


async def test_auto_dialogue_skips_a_client_another_owner_holds_and_presses_it_on_a_later_tick(monkeypatch):
    held, free = FakeClient(), FakeClient()
    arbiter = Arbiter()
    advanced: list = []

    async def advance(client, *, decline):
        advanced.append(client)
        return False

    _dialogue(monkeypatch, advance)
    taken, let_go = asyncio.Event(), asyncio.Event()

    async def fighting():
        async with arbiter.acquire(held, Owner.COMBAT, detail="casting"):
            taken.set()
            await let_go.wait()

    holder = asyncio.ensure_future(fighting())
    await taken.wait()
    tools = _tools([held, free], arbiter=arbiter)
    await tools.set_auto_dialogue(True)
    await _until(lambda: advanced.count(free) >= 3)
    assert held not in advanced

    let_go.set()
    await holder
    await _until(lambda: held in advanced)
    await tools.set_auto_dialogue(False)


# ---------------------------------------------------------------------------
# Auto-combat
# ---------------------------------------------------------------------------


def _combat(monkeypatch, fight, dsls=("dsl",)):
    """Auto-combat's fights made by *fight*, standing in for core's per-player combat, with no PvP."""
    monkeypatch.setattr(core_fight, "_run_combat", fight)
    monkeypatch.setattr(authoring_tools, "restriction_for", AsyncMock(return_value=None))
    resolve = MagicMock(return_value=(list(dsls), [], [], "test", None))
    monkeypatch.setattr(authoring_tools, "resolve_combat", resolve)
    return resolve


async def test_auto_combat_fights_with_each_players_resolved_strategy_once_per_battle(monkeypatch):
    clients = [FakeClient(), FakeClient()]
    clients[1].in_battle = AsyncMock(return_value=True)
    fight_started = asyncio.Event()
    finish = asyncio.Event()
    started = []

    async def fight(client, dsl, watch=None, *, number=None):
        started.append((client, dsl, number))
        fight_started.set()
        await finish.wait()

    resolve = _combat(monkeypatch, fight, ["p1 dsl", "p2 dsl"])
    config = object()
    tools = _tools(clients, config=config)

    await tools.set_auto_combat(True)
    await asyncio.wait_for(fight_started.wait(), 1)
    await asyncio.sleep(0.01)  # several polls while the fight is still going

    assert started == [(clients[1], "p2 dsl", 2)]
    stand_in, use_default, count = resolve.call_args.args
    assert stand_in.bot_config is config and use_default is True and count == 2
    finish.set()
    await tools.set_auto_combat(False)


async def test_auto_combat_casts_each_round_inside_a_combat_lease_on_the_apps_arbiter(monkeypatch):
    """The watch's hold is what a round's casts and a flee are made under (core's ``FightWatch.hold_for``)."""
    client = FakeClient()
    client.in_battle = AsyncMock(return_value=True)
    arbiter = Arbiter()
    holders = []

    async def fight(client, dsl, watch=None, *, number=None):
        async with watch.hold_for(client):
            holders.append(arbiter.holder(client))
        await asyncio.sleep(10)

    _combat(monkeypatch, fight)
    tools = _tools([client], arbiter=arbiter)

    await tools.set_auto_combat(True)
    await _until(lambda: holders)
    await tools.set_auto_combat(False)

    assert holders[0].owner is Owner.COMBAT and holders[0].detail == "casting"
    assert arbiter.holder(client) is None


async def test_the_players_of_one_fight_session_share_one_watch_so_they_flee_together(monkeypatch):
    """Never one player fleeing alone: the session's one watch decides for every player in a fight."""
    clients = [FakeClient(), FakeClient()]
    for c in clients:
        c.in_battle = AsyncMock(return_value=True)
    watches = []

    async def fight(client, dsl, watch=None, *, number=None):
        watches.append(watch)
        await asyncio.sleep(10)

    _combat(monkeypatch, fight, ["p1", "p2"])
    tools = _tools(clients)

    await tools.set_auto_combat(True)
    await _until(lambda: len(watches) == 2)
    await tools.set_auto_combat(False)

    assert watches[0] is watches[1]


async def test_a_fight_session_ends_once_nobody_is_fighting_and_the_next_fight_gets_a_new_one(monkeypatch):
    client = FakeClient()
    battles = iter([True, False, True])
    client.in_battle = AsyncMock(side_effect=lambda: next(battles, False))
    watches = []

    async def fight(client, dsl, watch=None, *, number=None):
        watches.append(watch)

    _combat(monkeypatch, fight)
    tools = _tools([client])

    await tools.set_auto_combat(True)
    await _until(lambda: len(watches) == 2)
    await tools.set_auto_combat(False)

    assert watches[0] is not watches[1]


async def test_a_fled_fight_session_is_logged(monkeypatch, caplog):
    client = FakeClient()
    battles = iter([True])
    client.in_battle = AsyncMock(side_effect=lambda: next(battles, False))

    async def fight(client, dsl, watch=None, *, number=None):
        watch.note_fled(client)

    _combat(monkeypatch, fight)
    tools = _tools([client])

    with caplog.at_level("INFO", logger=authoring_tools.__name__):
        await tools.set_auto_combat(True)
        await _until(lambda: "all of them fled" in caplog.text)
        await tools.set_auto_combat(False)


async def test_auto_combat_refuses_pvp_and_switches_itself_off(monkeypatch):
    client = FakeClient()
    client.in_battle = AsyncMock(return_value=True)
    fight = AsyncMock()
    _combat(monkeypatch, fight)
    hit = MagicMock(spec=Restriction)
    hit.describe.return_value = "a PvP duel"
    monkeypatch.setattr(authoring_tools, "restriction_for", AsyncMock(return_value=hit))
    changes = []
    tools = _tools([client], on_change=lambda: changes.append(tools.combat_on))

    await tools.set_auto_combat(True)
    await _until(lambda: not tools.combat_on)

    fight.assert_not_awaited()
    assert changes[-1] is False


async def test_switching_auto_combat_off_stops_a_fight_in_progress(monkeypatch):
    client = FakeClient()
    client.in_battle = AsyncMock(return_value=True)
    cancelled = asyncio.Event()

    async def fight(client, dsl, watch=None, *, number=None):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    _combat(monkeypatch, fight)
    tools = _tools([client])

    await tools.set_auto_combat(True)
    await _until(lambda: client.window_handle in tools._fights)
    await tools.set_auto_combat(False)
    assert cancelled.is_set()


async def test_a_released_client_has_its_fight_stopped(monkeypatch):
    client = FakeClient()
    client.in_battle = AsyncMock(return_value=True)
    cancelled = asyncio.Event()

    async def fight(client, dsl, watch=None, *, number=None):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    _combat(monkeypatch, fight)
    tools = _tools([client])

    await tools.set_auto_combat(True)
    await _until(lambda: client.window_handle in tools._fights)
    await tools.release(client)
    assert cancelled.is_set()
    await tools.set_auto_combat(False)


# ---------------------------------------------------------------------------
# A walk by hand: the go-to buttons (Stage 7 of #322)
# ---------------------------------------------------------------------------


def test_xyz_sync_is_gone():
    """It wrote a position, and nothing but walking.hop does."""
    assert "xyz_sync" not in {a.value for a in AuthoringAction}
    assert not hasattr(AuthoringTools, "xyz_sync")


def test_the_go_to_buttons_find_the_tools_the_app_made():
    tools = _tools([])
    assert authoring_tools.current() is tools


async def test_a_walk_by_hand_walks_every_player_and_writes_no_position():
    clients = [FakeClient(), FakeClient()]

    assert await _tools(clients).walk_to(clients, (10.0, 20.0, 30.0)) is True

    for c in clients:
        assert tuple(c.walk_to.await_args.args[0]) == (10.0, 20.0, 30.0)
        c.teleport.assert_not_awaited()


async def test_a_walk_by_hand_that_does_not_arrive_says_so():
    from bartleby.runtime.movement.walk import WalkEnd  # noqa: PLC0415

    client = FakeClient()
    client.walk_to.return_value = WalkEnd.NO_ROUTE

    assert await _tools([client]).walk_to([client], (1.0, 2.0, 3.0)) is False


async def test_a_walk_by_hand_takes_the_open_bots_avoid_mobs(monkeypatch):
    from bartlebot.nodes import walking  # noqa: PLC0415

    seen = []

    async def walk(machine, client, number, goal, avoid, *args, **kwargs):
        seen.append(avoid)
        return walking.Walked(walking._not_walked(walking.WalkEnd.ARRIVED, "Z", (0, 0, 0), goal, ""))

    monkeypatch.setattr(walking, "walk_one", walk)
    monkeypatch.setattr(authoring_tools.walking, "walk_one", walk)
    config = MagicMock()
    monkeypatch.setattr("bartlebot.options.option_values.option_value", lambda cfg, name, default=None: False)
    client = FakeClient()

    await _tools([client], config=config).walk_to([client], (1.0, 2.0, 3.0))

    assert seen == [False]


async def test_a_walk_by_hand_with_no_bot_option_takes_the_app_setting(monkeypatch):
    """A bot without the option, or none open, falls to the user's own Avoid Mobs."""
    from bartlebot.nodes import walking  # noqa: PLC0415
    from bartlebot.options import option_values  # noqa: PLC0415

    seen = []

    async def walk(machine, client, number, goal, avoid, *args, **kwargs):
        seen.append(avoid)
        return walking.Walked(walking._not_walked(walking.WalkEnd.ARRIVED, "Z", (0, 0, 0), goal, ""))

    monkeypatch.setattr(walking, "walk_one", walk)
    monkeypatch.setattr(option_values, "option_value", lambda cfg, name, default=None: default)
    monkeypatch.setattr(option_values, "app_value", lambda name: False)
    client = FakeClient()

    await _tools([client], config=MagicMock()).walk_to([client], (1.0, 2.0, 3.0))
    await _tools([client]).walk_to([client], (1.0, 2.0, 3.0))

    assert seen == [False, False]


async def test_a_second_action_while_one_is_in_flight_is_ignored(monkeypatch):
    clients = [FakeClient(), FakeClient()]
    monkeypatch.setattr(authoring_tools.wizard_names, "cached_name", lambda c: "Someone")
    release = asyncio.Event()

    async def slow_gather(*_args, **_kwargs):
        await release.wait()
        return True

    gather = AsyncMock(side_effect=slow_gather)
    monkeypatch.setattr(authoring_tools.node_helpers, "gather_at_player", gather)
    tools = _tools(clients)

    first = asyncio.ensure_future(tools.tp_to_player(clients[0].window_handle))
    await _until(lambda: gather.await_count == 1)
    assert tools.busy
    await tools.tp_to_player(clients[0].window_handle)
    release.set()
    await first

    assert gather.await_count == 1
    assert not tools.busy


# ---------------------------------------------------------------------------
# TP to player
# ---------------------------------------------------------------------------


async def test_tp_ports_everyone_to_the_focused_player_by_its_detected_name(monkeypatch):
    clients = [FakeClient(), FakeClient()]
    monkeypatch.setattr(authoring_tools.wizard_names, "cached_name", lambda c: "Luke SkullHunter")
    gather = AsyncMock(return_value=True)
    monkeypatch.setattr(authoring_tools.node_helpers, "gather_at_player", gather)

    await _tools(clients).perform(AuthoringAction.TP_TO_FOCUSED, clients[1].window_handle)

    _log, passed_clients, index, name = gather.await_args.args
    assert passed_clients == clients and index == 1 and name == "Luke SkullHunter"


async def test_tp_does_nothing_until_the_players_name_is_known(monkeypatch):
    clients = [FakeClient(), FakeClient()]
    monkeypatch.setattr(authoring_tools.wizard_names, "cached_name", lambda c: None)
    gather = AsyncMock(return_value=True)
    monkeypatch.setattr(authoring_tools.node_helpers, "gather_at_player", gather)

    await _tools(clients).tp_to_player(None)
    gather.assert_not_awaited()


@pytest.mark.usefixtures("speed_enabled")
async def test_a_failing_on_change_does_not_stop_a_toggle():
    client = FakeClient()
    _speed_field(client, 0)

    def boom():
        raise RuntimeError("gui")

    tools = _tools([client], on_change=boom)
    await tools.set_speed(True)
    await _until(lambda: client.speed_state["value"] == 100)
    await tools.set_speed(False)
    assert client.speed_state["value"] == 0


async def test_tp_clicks_with_every_mover_held_under_a_hotkey_lease_on_the_apps_arbiter(monkeypatch):
    clients = [FakeClient(), FakeClient(), FakeClient()]
    monkeypatch.setattr(authoring_tools.wizard_names, "cached_name", lambda c: "Someone")
    arbiter = Arbiter()
    holders = []

    async def gather(_log, clients, index, _name, *, hold):
        movers = [c for i, c in enumerate(clients) if i != index]
        async with hold(movers):
            holders.extend(arbiter.holder(c) for c in clients)
        return True

    monkeypatch.setattr(authoring_tools.node_helpers, "gather_at_player", gather)

    await _tools(clients, arbiter=arbiter).tp_to_player(clients[1].window_handle)

    source, movers = holders[1], [holders[0], holders[2]]
    assert source is None
    assert all(h.owner is Owner.HOTKEY and h.detail == "TP to player" for h in movers)
    assert all(arbiter.holder(c) is None for c in clients)


async def test_tp_taken_by_a_fight_mid_click_stops_and_says_so(monkeypatch, caplog):
    from bartleby.runtime.arbiter import Preempted  # noqa: PLC0415

    clients = [FakeClient(), FakeClient()]
    monkeypatch.setattr(authoring_tools.wizard_names, "cached_name", lambda c: "Someone")
    monkeypatch.setattr(
        authoring_tools.node_helpers, "gather_at_player", AsyncMock(side_effect=Preempted(Owner.COMBAT))
    )
    tools = _tools(clients)

    with caplog.at_level("INFO", logger=authoring_tools.__name__):
        await tools.tp_to_player(None)

    assert "TP to player: stopped, a player was taken (preempted by COMBAT)" in caplog.text
    assert "failed" not in caplog.text
    assert not tools.busy


async def test_a_walk_by_hand_leases_on_the_apps_arbiter(monkeypatch):
    from bartlebot.nodes import walking  # noqa: PLC0415

    arbiters = []

    async def walk(machine, client, number, goal, avoid, *args, **kwargs):
        arbiters.append(machine.arbiter)
        return walking.Walked(walking._not_walked(walking.WalkEnd.ARRIVED, "Z", (0, 0, 0), goal, ""))

    monkeypatch.setattr(walking, "walk_one", walk)
    arbiter = Arbiter()
    client = FakeClient()

    await _tools([client], arbiter=arbiter).walk_to([client], (1.0, 2.0, 3.0))

    assert arbiters == [arbiter]


async def test_hold_is_a_hotkey_lease_on_the_app_s_arbiter():
    """The friend name field's read takes it, so a resize waits and Auto-combat may preempt (Stage 3 of #301)."""
    client = FakeClient()
    arbiter = Arbiter()
    tools = _tools([client], arbiter=arbiter)

    async with tools.hold(client, "friends list"):
        lease = arbiter.holder(client)
        assert (lease.owner, lease.detail) == (Owner.HOTKEY, "friends list")

    assert arbiter.holder(client) is None
