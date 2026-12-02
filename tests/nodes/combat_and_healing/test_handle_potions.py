"""Unit tests for the handle_potions node."""

import asyncio
import logging
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bartleby.runtime.movement.walk import WalkEnd
from wizwalker import XYZ, Keycode

import bartlebot.nodes.combat_and_healing.handle_potions as hp
import bartlebot.nodes.node_helpers as nh
import bartlebot.nodes.wizard_city as wc
from bartlebot.clients import port_map
from bartlebot.nodes.teleportation import mark_location, teleport_to_marked_location
from bartlebot.nodes.zone_entry import enter_zone
from bartlebot.options import player_realms
from tests.conftest import FakeClient, FakeMachine, moves, see_each_other, zone_unreadable_at_first
from tests.node_helper_patches import patch_helper, set_helper
from tests.press_guard import guarded

# ── Zone aliases ─────────────────────────────────────────────────────────────
DORM = hp.DORM_ZONE
RAVEN = hp.RAVENWOOD_ZONE
COMMONS = hp.COMMONS_ZONE

# ── Default params ────────────────────────────────────────────────────────────
_PARAMS = {
    "if_health_below": 0.5,
    "if_mana_below": 0.15,
    "mark_zone": "",
}


def _machine(refill: bool = True) -> FakeMachine:
    """A machine whose Refill Potions resolves to ``refill``, on as the app setting is by default."""
    return FakeMachine(options={hp.OPTION_REFILL: refill})


# ── Re-usable sub-node patches ────────────────────────────────────────────────
_MARK_OK = patch.object(mark_location, "run", new=AsyncMock(return_value="SUCCESS"))
_RECALL_OK = patch.object(teleport_to_marked_location, "run", new=AsyncMock(return_value="SUCCESS"))
_ZONES_OK = patch.object(enter_zone, "run", new=AsyncMock(return_value="SUCCESS"))

# Patch the travel helpers so run() tests don't need to drive their internals. These are
# reached through navigate_to_potion_vendor(), which run() calls; patching the module
# attributes still intercepts them because it looks them up by global name.
#
# HOME lives in wizard_city now, one level further down (go_to_ravenwood calls it), which
# is why this one is patched there rather than on handle_potions. Its own tests are in
# test_wizard_city.py.
_HOME_OK = patch(
    "bartlebot.nodes.wizard_city.teleport_home_and_verify_dorm",
    new=AsyncMock(return_value=True),
)
_SHOP_FN_OK = patch(
    "bartlebot.nodes.combat_and_healing.handle_potions._open_potion_shop",
    new=AsyncMock(return_value=True),
)
_BUY_OK = patch(
    "bartlebot.nodes.combat_and_healing.handle_potions._buy_potions_for_client",
    new=AsyncMock(),
)


# ── Client factories ──────────────────────────────────────────────────────────

_MAX_MANA = 1000


def _potions(client: FakeClient, charge: int, maximum: int = 10) -> dict:
    """Give `client` a potion charge that a use lowers, as the game's does. Returns its state."""
    state = {"charge": charge}
    client.potions = state
    client.stats.potion_max = AsyncMock(return_value=maximum)
    client.stats.potion_charge = AsyncMock(side_effect=lambda: state["charge"])
    client.has_potion = AsyncMock(side_effect=lambda: state["charge"] > 0)

    def use() -> bool:
        if state["charge"] <= 0:
            return False
        state["charge"] -= 1
        return True

    client.use_potion = guarded(client, "use_potion")  # still under the press guard
    client.use_potion.side_effect = use
    return state


def _mana(client: FakeClient, current: int, maximum: int = _MAX_MANA) -> None:
    client.stats.current_mana = AsyncMock(return_value=current)
    client.stats.max_mana = AsyncMock(return_value=maximum)
    client.calc_mana_ratio.return_value = current / maximum


def _well_stocked_client() -> FakeClient:
    """Client above thresholds with potions available — no action needed."""
    c = FakeClient()
    c.calc_health_ratio.return_value = 1.0
    _mana(c, _MAX_MANA)
    _potions(c, 10)
    c.zone_name.return_value = COMMONS
    return c


def _depleted_client(zone: str = "WizardCity/WC_Olde_Town") -> FakeClient:
    """Client below thresholds with no potions, and mana enough to mark — enters the buy flow."""
    c = FakeClient()
    c.calc_health_ratio.return_value = 0.1
    _mana(c, 50)
    _potions(c, 0)
    c.zone_name.return_value = zone
    c.body.position.return_value = XYZ(0.0, 0.0, 0.0)
    return c


def _short_client(zone: str = "WizardCity/WC_Olde_Town", charge: int = 3) -> FakeClient:
    """Client above thresholds with some potions but not a full set — a top-up."""
    c = _well_stocked_client()
    _potions(c, charge)
    c.zone_name.return_value = zone
    c.body.position.return_value = XYZ(0.0, 0.0, 0.0)
    return c


def _no_mana_client(zone: str = "WizardCity/WC_Olde_Town") -> FakeClient:
    """A depleted client with empty mana, as a flee leaves it: it can't mark."""
    c = _depleted_client(zone)
    _mana(c, 0)
    return c


async def _fill(_machine, client, _number) -> None:
    """A purchase that fills the client's potions, standing in for _buy_potions_for_client."""
    client.potions["charge"] = await client.stats.potion_max()


def _buy_fills():
    return patch.object(hp, "_buy_potions_for_client", new=AsyncMock(side_effect=_fill))


def _mark_button(*grayed: FakeClient):
    """MarkButton is lit on every client but `grayed`; other buttons answer as enabled."""

    async def enabled(client, path):
        return not (path == hp.MARK_BUTTON_PATH and any(client is g for g in grayed))

    return patch_helper("is_enabled_by_path", new=AsyncMock(side_effect=enabled))


def _ported(machine: FakeMachine, left: tuple = ()):
    """Give `machine` port routes, and patch port_waves to land every mover but `left`."""
    machine.port_map = port_map.PortMap()
    calls: list[tuple[list, list]] = []

    async def port_waves(_machine, _clients, waiting, arrived, _port_map):
        calls.append((list(waiting), list(arrived)))
        return [c for c in waiting if any(c is x for x in left)]

    return calls, patch.object(port_map, "port_waves", new=AsyncMock(side_effect=port_waves))


# ══════════════════════════════════════════════════════════════════════════════
# run() — potion use logic
# ══════════════════════════════════════════════════════════════════════════════


async def test_all_above_threshold_no_potions_used():
    """Clients above both thresholds → use_potion never called."""
    client = _well_stocked_client()

    result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"
    client.use_potion.assert_not_called()


async def test_health_below_threshold_uses_potion():
    """Client below health threshold → use_potion called."""
    client = _well_stocked_client()
    client.calc_health_ratio.return_value = 0.3  # below 0.5

    result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"
    client.use_potion.assert_called_once()


async def test_mana_below_threshold_uses_potion():
    """Client below mana threshold → use_potion called."""
    client = _well_stocked_client()
    client.calc_mana_ratio.return_value = 0.05  # below 0.15

    result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"
    client.use_potion.assert_called_once()


async def test_zero_thresholds_skip_potion_use():
    """if_health_below=0 and if_mana_below=0 → no potion use regardless of ratios."""
    client = _well_stocked_client()
    client.calc_health_ratio.return_value = 0.0
    client.calc_mana_ratio.return_value = 0.0
    params = {**_PARAMS, "if_health_below": 0.0, "if_mana_below": 0.0}

    result = await hp.run(_machine(), [client], params)

    assert result == "SUCCESS"
    client.use_potion.assert_not_called()


async def test_only_low_clients_use_potions():
    """Only clients below threshold receive a potion use call."""
    c_ok = _well_stocked_client()
    c_low = _well_stocked_client()
    c_low.calc_health_ratio.return_value = 0.1

    result = await hp.run(_machine(), [c_ok, c_low], _PARAMS)

    assert result == "SUCCESS"
    c_ok.use_potion.assert_not_called()
    c_low.use_potion.assert_called_once()


_CHALLENGE_ZONE = "Aquila/AQ_Z03_Tartarus_Hard"


async def test_a_low_player_in_a_challenge_mode_dungeon_uses_no_potion():
    """#39: advanced combat forbids potions, so one is never tried there."""
    inside = _well_stocked_client()
    inside.calc_health_ratio.return_value = 0.1
    inside.zone_name.return_value = _CHALLENGE_ZONE
    outside = _well_stocked_client()
    outside.calc_health_ratio.return_value = 0.1
    machine = _machine()

    result = await hp.run(machine, [inside, outside], _PARAMS)

    assert result == "SUCCESS"
    inside.use_potion.assert_not_called()
    outside.use_potion.assert_called_once()
    assert any("Player(s) [1] are in a Challenge Mode dungeon" in msg for msg, _ in machine.logs)


async def test_the_ordinary_copy_of_a_challenge_mode_dungeon_still_drinks():
    client = _well_stocked_client()
    client.calc_health_ratio.return_value = 0.1
    client.zone_name.return_value = "Aquila/AQ_Z03_Tartarus"

    assert await hp.run(_machine(), [client], _PARAMS) == "SUCCESS"
    client.use_potion.assert_called_once()


# ══════════════════════════════════════════════════════════════════════════════
# run() — refill early exits
# ══════════════════════════════════════════════════════════════════════════════


async def test_refill_disabled_no_potions_still_success():
    """Refill Potions off and client has no potions → SUCCESS, no navigation."""
    client = _depleted_client()

    result = await hp.run(_machine(refill=False), [client], _PARAMS)

    assert result == "SUCCESS"
    client.teleport.assert_not_called()


async def test_everyone_has_potions_no_refill():
    """All clients have potions → SUCCESS without entering refill flow."""
    clients = [_well_stocked_client(), _well_stocked_client()]

    result = await hp.run(_machine(), clients, _PARAMS)

    assert result == "SUCCESS"
    for c in clients:
        c.teleport.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# run() — mark_zone precondition
# ══════════════════════════════════════════════════════════════════════════════


async def test_mark_zone_correct_proceeds():
    """Buying client in the specified mark_zone → precondition passes → SUCCESS."""
    client = _depleted_client(zone="MyDungeon")
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    with _MARK_OK, _HOME_OK, _ZONES_OK, _SHOP_FN_OK, _BUY_OK, _RECALL_OK:
        result = await hp.run(_machine(), [client], params)

    assert result == "SUCCESS"


async def test_a_zone_unreadable_at_first_is_waited_for_not_failed():
    """Just off a loading screen the zone reads None for a moment (#282)."""
    client = _depleted_client()
    zone_unreadable_at_first(client, "MyDungeon")
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    with _MARK_OK, _HOME_OK, _ZONES_OK, _SHOP_FN_OK, _BUY_OK, _RECALL_OK:
        result = await hp.run(_machine(), [client], params)

    assert result == "SUCCESS"


async def test_mark_zone_wrong_returns_failure():
    """Buying client not in mark_zone → FAILURE before any navigation."""
    client = _depleted_client(zone="OtherZone")
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    result = await hp.run(_machine(), [client], params)

    assert result == "FAILURE"
    client.teleport.assert_not_called()


async def test_mark_zone_empty_skips_zone_check():
    """mark_zone='' → no zone precondition checked → proceeds to refill."""
    client = _depleted_client(zone="AnyZone")

    with _MARK_OK, _HOME_OK, _ZONES_OK, _SHOP_FN_OK, _BUY_OK, _RECALL_OK:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"


async def test_mixed_clients_only_some_in_wrong_zone_fails():
    """Two buying clients, one in wrong zone → FAILURE."""
    c_ok = _depleted_client(zone="MyDungeon")
    c_wrong = _depleted_client(zone="OtherZone")
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    result = await hp.run(_machine(), [c_ok, c_wrong], params)

    assert result == "FAILURE"


# ══════════════════════════════════════════════════════════════════════════════
# run() — sub-node failure propagation
# ══════════════════════════════════════════════════════════════════════════════


async def test_buying_client_in_transit_zone_returns_failure():
    """Buying client stuck in Dorm or Ravenwood (mid-navigation) → FAILURE."""
    for transit_zone in [hp.DORM_ZONE, hp.RAVENWOOD_ZONE]:
        client = _depleted_client(zone=transit_zone)
        result = await hp.run(_machine(), [client], _PARAMS)
        assert result == "FAILURE", f"Expected FAILURE for transit zone {transit_zone!r}"
        client.teleport.assert_not_called()


async def test_buying_client_in_commons_opens_shop_no_navigate():
    """Buying clients already in Commons → skip mark/recall, open shop, buy → SUCCESS."""
    client = _depleted_client(zone=COMMONS)
    mark_mock = AsyncMock(return_value="SUCCESS")

    with patch.object(mark_location, "run", new=mark_mock), _SHOP_FN_OK, _BUY_OK:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"
    mark_mock.assert_not_called()


async def test_buying_client_in_commons_shop_failure_returns_failure():
    """Buying clients in Commons but potion shop fails to open → FAILURE."""
    client = _depleted_client(zone=COMMONS)
    shop_fail = patch(
        "bartlebot.nodes.combat_and_healing.handle_potions._open_potion_shop",
        new=AsyncMock(return_value=False),
    )

    with shop_fail:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_mark_location_failure_returns_failure():
    client = _depleted_client()
    mark_fail = patch.object(mark_location, "run", new=AsyncMock(return_value="FAILURE"))

    with mark_fail:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_home_teleport_failure_returns_failure():
    client = _depleted_client()
    home_fail = patch(
        "bartlebot.nodes.wizard_city.teleport_home_and_verify_dorm",
        new=AsyncMock(return_value=False),
    )

    with _MARK_OK, home_fail:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_dorm_to_ravenwood_failure_returns_failure():
    client = _depleted_client()
    zone_fail = patch.object(enter_zone, "run", new=AsyncMock(return_value="FAILURE"))

    with _MARK_OK, _HOME_OK, zone_fail:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_ravenwood_to_commons_failure_returns_failure():
    """First enter_zone (dorm→ravenwood) succeeds; second (ravenwood→commons) fails."""
    client = _depleted_client()
    zone_mixed = patch.object(enter_zone, "run", new=AsyncMock(side_effect=["SUCCESS", "FAILURE"]))

    with _MARK_OK, _HOME_OK, zone_mixed:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_open_potion_shop_failure_returns_failure():
    client = _depleted_client()
    shop_fail = patch(
        "bartlebot.nodes.combat_and_healing.handle_potions._open_potion_shop",
        new=AsyncMock(return_value=False),
    )

    with _MARK_OK, _HOME_OK, _ZONES_OK, shop_fail:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"


async def test_a_failed_recall_with_nobody_to_port_to_returns_failure():
    """A solo player whose recall fails has nobody back at the start to port to."""
    client = _depleted_client()
    recall_fail = patch.object(teleport_to_marked_location, "run", new=AsyncMock(return_value="FAILURE"))
    calls, ports = _ported(machine := _machine())

    with _MARK_OK, _HOME_OK, _ZONES_OK, _SHOP_FN_OK, _BUY_OK, recall_fail, ports:
        result = await hp.run(machine, [client], _PARAMS)

    assert result == "FAILURE"
    assert calls == []


# ══════════════════════════════════════════════════════════════════════════════
# run() — buyers with no mana to mark (#307)
# ══════════════════════════════════════════════════════════════════════════════


@contextmanager
def _trip_ok():
    """The trip to Hilda and her shop, every step succeeding."""
    with _HOME_OK, _ZONES_OK, _SHOP_FN_OK:
        yield


async def test_a_buyer_with_no_mana_skips_the_mark_buys_drinks_and_ports_back():
    stayer, broke = _well_stocked_client(), _no_mana_client()
    mark = AsyncMock(return_value="SUCCESS")
    recall = AsyncMock(return_value="SUCCESS")
    calls, ports = _ported(machine := _machine())

    with (
        patch.object(mark_location, "run", new=mark),
        patch.object(teleport_to_marked_location, "run", new=recall),
        _mark_button(broke),
        _buy_fills(),
        ports,
        _trip_ok(),
    ):
        result = await hp.run(machine, [stayer, broke], _PARAMS)

    assert result == "SUCCESS"
    mark.assert_not_awaited()
    recall.assert_not_awaited()
    assert broke.potions["charge"] == 9, "it drank one of the potions it just bought"
    assert calls == [([broke], [stayer])]


async def test_buyers_who_can_mark_still_mark_and_the_one_who_cant_ports_to_a_recalled_one():
    marker, broke = _depleted_client(), _no_mana_client()
    marked, recalled = [], []

    async def mark(_machine, clients, _params):
        marked.extend(clients)
        return "SUCCESS"

    async def recall(_machine, clients, _params):
        recalled.extend(clients)
        return "SUCCESS"

    calls, ports = _ported(machine := _machine())

    with (
        patch.object(mark_location, "run", new=mark),
        patch.object(teleport_to_marked_location, "run", new=recall),
        _mark_button(broke),
        _buy_fills(),
        ports,
        _trip_ok(),
    ):
        result = await hp.run(machine, [marker, broke], _PARAMS)

    assert result == "SUCCESS"
    assert marked == [marker]
    assert recalled == [marker]
    assert calls == [([broke], [marker])]


async def test_a_mark_click_with_no_answer_below_the_cost_counts_as_no_mana():
    """The game may leave MarkButton lit below the cost; the click then changes nothing."""
    stayer, broke = _well_stocked_client(), _depleted_client()
    _mana(broke, 5)
    calls, ports = _ported(machine := _machine())

    with (
        patch.object(mark_location, "run", new=AsyncMock(return_value="FAILURE")),
        _mark_button(),
        _buy_fills(),
        ports,
        _trip_ok(),
    ):
        result = await hp.run(machine, [stayer, broke], _PARAMS)

    assert result == "SUCCESS"
    assert calls == [([broke], [stayer])]


async def test_markbutton_grayed_with_mana_to_spare_fails_before_anyone_leaves():
    """A house or a fight grays the button too, and porting can't fix either."""
    client = _depleted_client()
    home = AsyncMock(return_value=True)

    with _mark_button(client), patch.object(wc, "teleport_home_and_verify_dorm", new=home):
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "FAILURE"
    home.assert_not_awaited()


async def test_no_player_back_at_the_start_fails():
    """Solo, or every player a no-mana buyer: nobody to port to."""
    for clients in ([_no_mana_client()], [_no_mana_client(), _no_mana_client()]):
        calls, ports = _ported(machine := _machine())

        with _mark_button(*clients), _buy_fills(), ports, _trip_ok():
            result = await hp.run(machine, clients, _PARAMS)

        assert result == "FAILURE"
        assert calls == []


async def test_no_surveyed_port_routes_fails():
    stayer, broke = _well_stocked_client(), _no_mana_client()
    machine = _machine()
    assert machine.port_map is None

    with _mark_button(broke), _buy_fills(), _trip_ok():
        result = await hp.run(machine, [stayer, broke], _PARAMS)

    assert result == "FAILURE"
    assert any("can't port back" in msg for msg, _ in machine.logs)


async def test_a_port_that_leaves_a_mover_waiting_fails_naming_it_by_number():
    stayer, broke = _well_stocked_client(), _no_mana_client()
    _calls, ports = _ported(machine := _machine(), left=(broke,))

    with _mark_button(broke), _buy_fills(), ports, _trip_ok():
        result = await hp.run(machine, [stayer, broke], _PARAMS)

    assert result == "FAILURE"
    assert any("player(s) [2] could not get back" in msg for msg, _ in machine.logs)


async def test_separate_realms_port_only_to_a_pre_trip_realm_peer():
    """P2 shared P1's realm and ports to P1 alone. P3 shared nobody's, so it stays put."""
    p1, p2, p3, p4 = _well_stocked_client(), _no_mana_client(), _no_mana_client(), _well_stocked_client()
    see_each_other(p1, p2)
    see_each_other(p3)
    see_each_other(p4)
    machine = FakeMachine(options={hp.OPTION_REFILL: True, player_realms.OPTION: player_realms.SEPARATE})
    calls, ports = _ported(machine)

    with _mark_button(p2, p3), _buy_fills(), ports, _trip_ok():
        result = await hp.run(machine, [p1, p2, p3, p4], _PARAMS)

    assert result == "FAILURE"
    assert calls == [([p2], [p1])]


async def test_a_failed_recall_ports_back_instead():
    stayer, marker = _well_stocked_client(), _depleted_client()
    calls, ports = _ported(machine := _machine())

    with (
        _MARK_OK,
        patch.object(teleport_to_marked_location, "run", new=AsyncMock(return_value="FAILURE")),
        _buy_fills(),
        ports,
        _trip_ok(),
    ):
        result = await hp.run(machine, [stayer, marker], _PARAMS)

    assert result == "SUCCESS"
    assert calls == [([marker], [stayer])]


async def test_a_marker_short_of_a_recalls_cost_drinks_whatever_the_thresholds_say():
    """With the mana threshold at 0 it would skip the potion and fail the recall."""
    client = _depleted_client()
    _mana(client, 10)  # exactly a mark's cost, so the mark spends it all

    async def mark(_machine, clients, _params):
        _mana(clients[0], 0)
        return "SUCCESS"

    params = {**_PARAMS, "if_health_below": 0.0, "if_mana_below": 0.0}
    with patch.object(mark_location, "run", new=mark), _RECALL_OK, _mark_button(), _buy_fills(), _trip_ok():
        result = await hp.run(_machine(), [client], params)

    assert result == "SUCCESS"
    assert client.potions["charge"] == 9


async def test_the_commons_shortcut_drinks_after_buying():
    client = _depleted_client(zone=COMMONS)

    with _SHOP_FN_OK, _buy_fills():
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert client.potions["charge"] == 9


# ══════════════════════════════════════════════════════════════════════════════
# _drink — the charge drops a moment after use_potion() returns
# ══════════════════════════════════════════════════════════════════════════════


def _stale_charge(client: FakeClient, reads_before_drop: int) -> None:
    """One potion left, whose use shows in the charge only after `reads_before_drop` reads."""
    reads = {"n": 0}

    def charge() -> int:
        reads["n"] += 1
        return 1 if reads["n"] <= reads_before_drop else 0

    client.stats.potion_charge = AsyncMock(side_effect=charge)
    client.has_potion = AsyncMock(side_effect=lambda: reads["n"] <= reads_before_drop)
    client.use_potion = AsyncMock(return_value=True)


async def test_a_player_who_drank_its_last_potion_is_counted_as_a_buyer_once_the_charge_drops():
    client = _well_stocked_client()
    client.calc_health_ratio.return_value = 0.1
    _stale_charge(client, reads_before_drop=2)  # the read before the use, and the first after
    buy = AsyncMock()
    machine = FakeMachine(options={hp.OPTION_REFILL: True, "Safety Delay": 1.0})

    with patch.object(hp, "POLL_INTERVAL", 0.001), _SHOP_FN_OK, patch.object(hp, "_buy_potions_for_client", new=buy):
        result = await hp.run(machine, [client], _PARAMS)

    assert result == "SUCCESS"
    assert buy.await_args.args[1] is client


async def test_a_use_the_charge_never_shows_is_logged():
    client = FakeClient()
    _stale_charge(client, reads_before_drop=10**6)
    machine = FakeMachine(options={"Safety Delay": 0.02})

    with patch.object(hp, "POLL_INTERVAL", 0.001):
        assert await hp._drink(machine, client) is False

    assert any("still read 1" in msg and level == logging.WARNING for msg, level in machine.logs)


# ══════════════════════════════════════════════════════════════════════════════
# run() — happy paths
# ══════════════════════════════════════════════════════════════════════════════


async def test_full_refill_happy_path():
    """Single depleted client: complete navigation flow → SUCCESS."""
    client = _depleted_client()

    with _MARK_OK, _HOME_OK, _ZONES_OK, _SHOP_FN_OK, _BUY_OK, _RECALL_OK:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"


async def test_a_player_with_a_full_set_stays_behind():
    """A full client has nothing to buy, so it stays where it is."""
    c_ok = _well_stocked_client()
    c_depleted = _depleted_client()
    buy_mock = AsyncMock()
    buy_patch = patch(
        "bartlebot.nodes.combat_and_healing.handle_potions._buy_potions_for_client",
        new=buy_mock,
    )

    with _MARK_OK, _HOME_OK, _ZONES_OK, _SHOP_FN_OK, buy_patch, _RECALL_OK:
        result = await hp.run(_machine(), [c_ok, c_depleted], _PARAMS)

    assert result == "SUCCESS"
    assert buy_mock.call_count == 1
    assert buy_mock.call_args.args[1] is c_depleted


# ══════════════════════════════════════════════════════════════════════════════
# run() — players short of a full set top up on a buyer's trip
# ══════════════════════════════════════════════════════════════════════════════


def _recording(result: str = "SUCCESS", fails: tuple = ()):
    """A mark or recall stand-in that records who it ran for, failing for `fails`."""
    seen: list = []

    async def step(_machine, clients, _params):
        seen.extend(clients)
        return "FAILURE" if any(clients[0] is f for f in fails) else result

    return seen, step


def _bought(buy: AsyncMock) -> list:
    return [call.args[1] for call in buy.await_args_list]


async def test_a_player_short_of_a_full_set_tops_up_on_a_buyers_trip():
    buyer, short, full = _depleted_client(), _short_client(), _well_stocked_client()
    marked, mark = _recording()
    recalled, recall = _recording()
    buy = AsyncMock(side_effect=_fill)
    machine = _machine()

    with (
        patch.object(mark_location, "run", new=mark),
        patch.object(teleport_to_marked_location, "run", new=recall),
        patch.object(hp, "_buy_potions_for_client", new=buy),
        _trip_ok(),
    ):
        result = await hp.run(machine, [buyer, short, full], _PARAMS)

    assert result == "SUCCESS"
    assert _bought(buy) == [buyer, short]
    assert marked == recalled == [buyer, short]
    assert short.potions["charge"] == 10
    assert "Player(s) [1] are out of potions; player(s) [2] top up on the same trip" in [m for m, _ in machine.logs]


async def test_players_short_of_a_full_set_start_no_trip():
    clients = [_short_client(), _short_client(charge=1)]
    mark = AsyncMock(return_value="SUCCESS")

    with patch.object(mark_location, "run", new=mark):
        result = await hp.run(_machine(), clients, _PARAMS)

    assert result == "SUCCESS"
    mark.assert_not_awaited()


async def test_a_top_up_outside_mark_zone_stays_and_the_trip_goes_on():
    buyer, elsewhere = _depleted_client(zone="MyDungeon"), _short_client(zone="OtherZone")
    marked, mark = _recording()
    buy = AsyncMock(side_effect=_fill)
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    with (
        patch.object(mark_location, "run", new=mark),
        _RECALL_OK,
        patch.object(hp, "_buy_potions_for_client", new=buy),
        _trip_ok(),
    ):
        result = await hp.run(_machine(), [buyer, elsewhere], params)

    assert result == "SUCCESS"
    assert marked == [buyer]
    assert _bought(buy) == [buyer]


async def test_a_top_up_in_a_transit_zone_stays_and_the_trip_goes_on():
    for transit_zone in [hp.DORM_ZONE, hp.RAVENWOOD_ZONE]:
        buyer, stuck = _depleted_client(), _short_client(zone=transit_zone)
        buy = AsyncMock(side_effect=_fill)

        with _MARK_OK, _RECALL_OK, patch.object(hp, "_buy_potions_for_client", new=buy), _trip_ok():
            result = await hp.run(_machine(), [buyer, stuck], _PARAMS)

        assert result == "SUCCESS", transit_zone
        assert _bought(buy) == [buyer]


async def test_a_top_up_with_no_mana_to_mark_stays_instead_of_porting():
    buyer, broke = _depleted_client(), _short_client()
    _mana(broke, 0)
    buy = AsyncMock(side_effect=_fill)
    calls, ports = _ported(machine := _machine())

    with (
        _MARK_OK,
        _RECALL_OK,
        _mark_button(broke),
        patch.object(hp, "_buy_potions_for_client", new=buy),
        ports,
        _trip_ok(),
    ):
        result = await hp.run(machine, [buyer, broke], _PARAMS)

    assert result == "SUCCESS"
    assert _bought(buy) == [buyer]
    assert calls == []
    assert any("Player(s) [2] couldn't mark" in msg for msg, _ in machine.logs)


async def test_a_top_up_whose_mark_fails_stays_and_the_trip_goes_on():
    """A buyer's failed mark fails the node; a top-up's leaves it behind."""
    buyer, short = _depleted_client(), _short_client()
    _marked, mark = _recording(fails=(short,))
    buy = AsyncMock(side_effect=_fill)

    with (
        patch.object(mark_location, "run", new=mark),
        _RECALL_OK,
        patch.object(hp, "_buy_potions_for_client", new=buy),
        _trip_ok(),
    ):
        result = await hp.run(_machine(), [buyer, short], _PARAMS)

    assert result == "SUCCESS"
    assert _bought(buy) == [buyer]


# ── Outside Mark Zone, with a mark there from earlier in the run ───────────────

_HUB = "Ahmarra/AH_Z00_BaleFlotilla"
_ENTRANCE = mark_location.Mark("MyDungeon", XYZ(10.0, 20.0, 30.0))
_AT_ENTRANCE = {"zone": "MyDungeon", "xyz": {"x": 10.0, "y": 20.0, "z": 30.0}}


def _fled(machine: FakeMachine, client: FakeClient, mark: mark_location.Mark = _ENTRANCE) -> FakeClient:
    """`client` in the world's hub, as a flee leaves it, holding a mark set earlier in the run."""
    client.zone_name.return_value = _HUB
    mark_location._remember(machine, client, mark)
    return client


async def test_a_fled_buyer_buys_without_marking_and_recalls_to_its_mark_in_mark_zone():
    """Out of potions and mana in the hub: no mark there, and back to the dungeon entrance."""
    machine = _machine()
    stayer, broke = _fled(machine, _well_stocked_client()), _fled(machine, _no_mana_client())
    mark = AsyncMock(return_value="SUCCESS")
    recalls: list = []

    async def recall(_machine, clients, params):
        recalls.append((clients, params))
        return "SUCCESS"

    calls, ports = _ported(machine)
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    with (
        patch.object(mark_location, "run", new=mark),
        patch.object(teleport_to_marked_location, "run", new=recall),
        _mark_button(broke),
        _buy_fills(),
        ports,
        _trip_ok(),
    ):
        result = await hp.run(machine, [stayer, broke], params)

    assert result == "SUCCESS"
    mark.assert_not_awaited()
    assert recalls == [([broke], _AT_ENTRANCE)]
    assert broke.potions["charge"] == 9, "short of a recall's cost, it drank one it bought"
    assert calls == []


async def test_a_buyer_outside_mark_zone_whose_mark_is_somewhere_else_still_fails():
    machine = _machine()
    client = _fled(machine, _no_mana_client(), mark_location.Mark("OtherDungeon", XYZ(0.0, 0.0, 0.0)))
    home = AsyncMock(return_value=True)

    with patch.object(wc, "teleport_home_and_verify_dorm", new=home):
        result = await hp.run(machine, [client], {**_PARAMS, "mark_zone": "MyDungeon"})

    assert result == "FAILURE"
    home.assert_not_awaited()
    assert any("no mark there from this run" in msg for msg, _ in machine.logs)


async def test_a_top_up_outside_mark_zone_with_a_mark_there_goes_along():
    machine = _machine()
    buyer, short = _fled(machine, _depleted_client()), _fled(machine, _short_client())
    mark = AsyncMock(return_value="SUCCESS")
    recalled, recall = _recording()
    buy = AsyncMock(side_effect=_fill)

    with (
        patch.object(mark_location, "run", new=mark),
        patch.object(teleport_to_marked_location, "run", new=recall),
        patch.object(hp, "_buy_potions_for_client", new=buy),
        _trip_ok(),
    ):
        result = await hp.run(machine, [buyer, short], {**_PARAMS, "mark_zone": "MyDungeon"})

    assert result == "SUCCESS"
    mark.assert_not_awaited()
    assert _bought(buy) == recalled == [buyer, short]


async def test_a_buyer_in_mark_zone_marks_where_it_stands_whatever_the_record_says():
    """Kept marks are for players outside Mark Zone; inside it, marking is as it always was."""
    machine = _machine()
    client = _depleted_client(zone="MyDungeon")
    mark_location._remember(machine, client, _ENTRANCE)
    marked, mark = _recording()

    with patch.object(mark_location, "run", new=mark), _RECALL_OK, _BUY_OK, _trip_ok():
        result = await hp.run(machine, [client], {**_PARAMS, "mark_zone": "MyDungeon"})

    assert result == "SUCCESS"
    assert marked == [client]


async def test_a_buyer_with_no_mana_ports_to_a_top_up_that_recalled():
    broke, short = _no_mana_client(), _short_client()
    calls, ports = _ported(machine := _machine())

    with _MARK_OK, _RECALL_OK, _mark_button(broke), _buy_fills(), ports, _trip_ok():
        result = await hp.run(machine, [broke, short], _PARAMS)

    assert result == "SUCCESS"
    assert calls == [([broke], [short])]


async def test_the_commons_shortcut_takes_only_the_top_ups_standing_in_the_commons():
    buyer, here, away = _depleted_client(zone=COMMONS), _short_client(zone=COMMONS), _short_client()
    buy = AsyncMock(side_effect=_fill)
    shop = AsyncMock(return_value=True)

    with patch.object(hp, "_open_potion_shop", new=shop), patch.object(hp, "_buy_potions_for_client", new=buy):
        result = await hp.run(_machine(), [buyer, here, away], _PARAMS)

    assert result == "SUCCESS"
    assert shop.await_args.args[1] == [buyer, here]
    assert _bought(buy) == [buyer, here]


async def test_multi_client_refill_uses_per_client_positions():
    """Two buying clients at different positions: mark and recall use each client's own XYZ."""
    c0 = _depleted_client(zone="MyDungeon")
    c0.body.position.return_value = XYZ(100.0, 200.0, 0.0)
    c1 = _depleted_client(zone="MyDungeon")
    c1.body.position.return_value = XYZ(500.0, 600.0, 0.0)
    params = {**_PARAMS, "mark_zone": "MyDungeon"}

    mark_calls: list[tuple] = []

    async def capture_mark(_machine, clients, rp):
        mark_calls.append((clients[0], dict(rp)))
        return "SUCCESS"

    recall_calls: list[tuple] = []

    async def capture_recall(_machine, clients, rp):
        recall_calls.append((clients[0], dict(rp)))
        return "SUCCESS"

    with (
        patch.object(mark_location, "run", new=capture_mark),
        patch.object(teleport_to_marked_location, "run", new=capture_recall),
        _HOME_OK,
        _ZONES_OK,
        _SHOP_FN_OK,
        _BUY_OK,
    ):
        result = await hp.run(_machine(), [c0, c1], params)

    assert result == "SUCCESS"
    assert len(mark_calls) == 2
    assert mark_calls[0][0] is c0
    assert mark_calls[0][1]["xyz"] == {"x": 100.0, "y": 200.0, "z": 0.0}
    assert mark_calls[1][0] is c1
    assert mark_calls[1][1]["xyz"] == {"x": 500.0, "y": 600.0, "z": 0.0}
    assert len(recall_calls) == 2
    assert recall_calls[0][1]["xyz"] == {"x": 100.0, "y": 200.0, "z": 0.0}
    assert recall_calls[1][1]["xyz"] == {"x": 500.0, "y": 600.0, "z": 0.0}


async def test_enter_zone_called_twice_for_route():
    """enter_zone must be called exactly twice (dorm→raven, raven→commons)."""
    client = _depleted_client()
    zone_mock = AsyncMock(return_value="SUCCESS")
    zone_patch = patch.object(enter_zone, "run", new=zone_mock)

    with _MARK_OK, _HOME_OK, zone_patch, _SHOP_FN_OK, _BUY_OK, _RECALL_OK:
        result = await hp.run(_machine(), [client], _PARAMS)

    assert result == "SUCCESS"
    assert zone_mock.call_count == 2
    # First call navigates FROM dorm, second FROM ravenwood.
    first_call_params = zone_mock.call_args_list[0].args[2]
    second_call_params = zone_mock.call_args_list[1].args[2]
    assert first_call_params["from_zone"] == DORM
    assert second_call_params["from_zone"] == RAVEN


# ══════════════════════════════════════════════════════════════════════════════
# navigate_to_potion_vendor / close_potion_shop — the public route API, which
# tools/dry_run_potion_route.py drives so the route can be tested without buying
# ══════════════════════════════════════════════════════════════════════════════


async def test_navigate_runs_the_whole_route_in_order():
    client = FakeClient()
    order: list[str] = []

    async def record_home(machine, clients):
        order.append("home")
        return True

    async def record_zone(machine, clients, params):
        order.append(params["to_zone"])
        return "SUCCESS"

    async def record_shop(machine, clients):
        order.append("shop")
        return True

    home = patch.object(wc, "teleport_home_and_verify_dorm", new=AsyncMock(side_effect=record_home))
    zones = patch.object(enter_zone, "run", new=AsyncMock(side_effect=record_zone))
    shop = patch.object(hp, "_open_potion_shop", new=AsyncMock(side_effect=record_shop))

    with home, zones, shop:
        assert await hp.navigate_to_potion_vendor(_machine(), [client]) is True

    assert order == ["home", RAVEN, COMMONS, "shop"]


async def test_navigate_stops_at_the_first_failed_step():
    """A failed dorm hop must not go on to walk the Ravenwood route from the wrong zone."""
    client = FakeClient()
    home = patch.object(wc, "teleport_home_and_verify_dorm", new=AsyncMock(return_value=False))
    zones = patch.object(enter_zone, "run", new=AsyncMock(return_value="SUCCESS"))

    with home, zones as z:
        assert await hp.navigate_to_potion_vendor(_machine(), [client]) is False

    z.assert_not_awaited()


async def test_navigate_reports_failure_when_the_shop_will_not_open():
    client = FakeClient()
    home = patch.object(wc, "teleport_home_and_verify_dorm", new=AsyncMock(return_value=True))
    zones = patch.object(enter_zone, "run", new=AsyncMock(return_value="SUCCESS"))
    shop = patch.object(hp, "_open_potion_shop", new=AsyncMock(return_value=False))

    with home, zones, shop:
        assert await hp.navigate_to_potion_vendor(_machine(), [client]) is False


def _shop(clicks_to_close: float):
    """The potion shop, open until `clicks_to_close` clicks on Exit have landed."""
    shop = {"left": clicks_to_close, "clicks": 0}

    async def visible(_client, path):
        return path == hp.POTION_SHOP_BASE_PATH and shop["left"] > 0

    async def click(_client, path):
        shop["clicks"] += 1
        shop["left"] -= 1
        return True

    patches = (
        patch_helper("is_visible_by_path", new=AsyncMock(side_effect=visible)),
        patch_helper("click_by_path", new=AsyncMock(side_effect=click)),
        patch.object(hp, "SHOP_EXIT_CLICK_INTERVAL", 0.001),
    )
    return shop, patches


async def test_close_potion_shop_clicks_until_the_window_is_gone():
    """One click can be swallowed mid-animation, so it repeats until the shop reports closed."""
    shop, (visible, click, interval) = _shop(clicks_to_close=2)

    with visible, click, interval:
        assert await hp.close_potion_shop(FakeClient()) is True

    assert shop["clicks"] == 2


async def test_close_potion_shop_does_nothing_when_already_closed():
    shop, (visible, click, interval) = _shop(clicks_to_close=0)

    with visible, click, interval:
        assert await hp.close_potion_shop(FakeClient()) is True

    assert shop["clicks"] == 0


async def test_close_potion_shop_gives_up_on_a_shop_that_never_closes(monkeypatch):
    """It used to click for as long as the shop read open: forever, for one that always does."""
    set_helper(monkeypatch, "WINDOW_CLOSE_TIMEOUT", 0.05)
    shop, (visible, click, interval) = _shop(clicks_to_close=float("inf"))

    with visible, click, interval:
        assert await hp.close_potion_shop(FakeClient()) is False

    assert shop["clicks"] > 1


# ══════════════════════════════════════════════════════════════════════════════
# _open_potion_shop
# ══════════════════════════════════════════════════════════════════════════════


async def test_shop_opens_first_attempt():
    """Walk to Hilda → NPC in range → X pressed → shop visible → True."""
    client = FakeClient()
    npc_patch = patch.object(nh, "all_in_npc_range", new=AsyncMock(return_value=True))
    shop_patch = patch_helper("is_visible_by_path", new=AsyncMock(return_value=True))

    with npc_patch, shop_patch, patch.object(hp, "POLL_INTERVAL", 0):
        result = await hp._open_potion_shop(_machine(), [client])

    assert result is True
    assert moves(client) == [tuple(hp._HILDA_XYZ)]
    client.teleport.assert_not_called()
    x_presses = [c for c in client.send_key.call_args_list if c.args[0] == Keycode.X]
    assert len(x_presses) >= 1


async def test_shop_npc_timeout_resets_and_retries():
    """NPC prompt times out once → walk to the reset point → next attempt succeeds → True."""
    client = FakeClient()
    # Patch poll_until directly so we control exactly which calls succeed:
    #   call 1: npc range on attempt 1 → False (timeout)
    #   call 2: npc range on attempt 2 → True
    #   call 3: shop visible on attempt 2 → True
    wait_mock = AsyncMock(side_effect=[False, True, True])

    with patch_helper("poll_until", new=wait_mock):
        result = await hp._open_potion_shop(_machine(), [client])

    assert result is True
    # Hilda (attempt 1), her reset point, Hilda (attempt 2): every one walked.
    assert moves(client) == [tuple(hp._HILDA_XYZ), tuple(hp._HILDA_RESET_XYZ), tuple(hp._HILDA_XYZ)]
    client.teleport.assert_not_called()


async def test_a_walk_to_hilda_that_fails_ends_the_approach_without_pressing_x():
    """A wall the walk met is still there: no retry, no X, False."""
    client = FakeClient()
    client.walk_to.return_value = WalkEnd.NO_ROUTE
    npc_patch = patch.object(nh, "all_in_npc_range", new=AsyncMock(return_value=True))

    with npc_patch, patch.object(hp, "POLL_INTERVAL", 0):
        result = await hp._open_potion_shop(_machine(), [client])

    assert result is False
    assert moves(client) == [tuple(hp._HILDA_XYZ)]
    assert not [c for c in client.send_key.call_args_list if c.args[0] == Keycode.X]


async def test_shop_window_never_opens_returns_false():
    """Shop window never becomes visible after all retries → False."""
    client = FakeClient()
    npc_patch = patch.object(nh, "all_in_npc_range", new=AsyncMock(return_value=True))
    shop_patch = patch_helper("is_visible_by_path", new=AsyncMock(return_value=False))

    with (
        npc_patch,
        shop_patch,
        patch.object(hp, "SHOP_OPEN_TIMEOUT", 0.01),
        patch.object(hp, "POLL_INTERVAL", 0),
    ):
        result = await hp._open_potion_shop(_machine(), [client])

    assert result is False


async def test_shop_opens_on_second_attempt():
    """Shop fails to open first try → resets → opens second try → True."""
    client = FakeClient()
    npc_patch = patch.object(nh, "all_in_npc_range", new=AsyncMock(return_value=True))
    # First wait_until(shop_open): False; second: True.
    shop_patch = patch_helper("is_visible_by_path", new=AsyncMock(side_effect=[False, True]))

    with (
        npc_patch,
        shop_patch,
        patch.object(hp, "SHOP_OPEN_TIMEOUT", 0.01),
        patch.object(hp, "POLL_INTERVAL", 0),
    ):
        result = await hp._open_potion_shop(_machine(), [client])

    assert result is True


# ══════════════════════════════════════════════════════════════════════════════
# _buy_potions_for_client
# ══════════════════════════════════════════════════════════════════════════════

_SAFETY_DELAY = 0.05


class _PotionShop:
    """Hilda Brewer's shop as _buy_potions_for_client sees it, on one client.

    The first `dropped_x`, `dropped_fill` and `dropped_buy` sends of X, Fill All and Buy are
    lost, as one sent while the shop is still animating open can be. A Buy that lands with
    Fill All selected raises the charge `slow` seconds later, to full or by what `gold` still
    buys, whichever is less. Exit closes the shop and clears the selection.
    """

    def __init__(
        self,
        client: FakeClient,
        *,
        charge: int,
        maximum: int = 10,
        gold: float = float("inf"),
        open_: bool = True,
        dropped_x: float = 0,
        dropped_fill: float = 0,
        dropped_buy: float = 0,
        slow: float = 0.0,
    ):
        self.charge, self.gold, self.open, self.selected = charge, gold, open_, False
        self.dropped = {"x": dropped_x, "fill": dropped_fill, "buy": dropped_buy}
        self.slow = slow
        self.lands: tuple[float, int] | None = None
        self.xs = self.fills = self.buys = self.exits = 0
        client.stats.potion_max = AsyncMock(return_value=maximum)
        client.stats.potion_charge = AsyncMock(side_effect=self._charge)
        client.send_key.side_effect = self._key  # still guarded (tests/press_guard.py)
        self.maximum = maximum

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def _lost(self, send: str) -> bool:
        if self.dropped[send] > 0:
            self.dropped[send] -= 1
            return True
        return False

    async def _charge(self) -> int:
        if self.lands is not None and self._now() >= self.lands[0]:
            self.charge, self.lands = self.lands[1], None
        return self.charge

    async def _key(self, code, _seconds=0):
        if code == Keycode.X:
            self.xs += 1
            if not self._lost("x"):
                self.open = True

    async def _visible(self, _client, path):
        return path == hp.POTION_SHOP_BASE_PATH and self.open

    async def _click(self, _client, path):
        if path == hp.POTION_EXIT_PATH:
            self.exits += 1
            self.open = self.selected = False
        elif path == hp.POTION_FILL_ALL_PATH:
            self.fills += 1
            if not self._lost("fill"):
                self.selected = True
        elif path == hp.POTION_BUY_PATH:
            self.buys += 1
            if not self._lost("buy") and self.selected and self.lands is None:
                bought = int(min(self.maximum - self.charge, self.gold))
                self.gold -= bought
                self.lands = (self._now() + self.slow, self.charge + bought)
        return True

    @contextmanager
    def patched(self, monkeypatch, timeout: float = 0.5):
        """The shop's reads and clicks, with every wait compressed but the Safety Delay."""
        set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
        monkeypatch.setattr(hp, "POLL_INTERVAL", 0.001)
        monkeypatch.setattr(hp, "SHOP_CLICK_DELAY", 0.001)
        monkeypatch.setattr(hp, "TRIGGER_TIMEOUT", timeout)
        monkeypatch.setattr(hp, "SHOP_OPEN_TIMEOUT", timeout)
        monkeypatch.setattr(hp, "SHOP_EXIT_CLICK_INTERVAL", 0.001)
        with (
            patch_helper("is_visible_by_path", new=AsyncMock(side_effect=self._visible)),
            patch_helper("click_by_path", new=AsyncMock(side_effect=self._click)),
        ):
            yield


def _shopper() -> FakeMachine:
    return FakeMachine(options={"Safety Delay": _SAFETY_DELAY})


def _warnings(machine: FakeMachine) -> list[str]:
    return [msg for msg, level in machine.logs if level == logging.WARNING]


async def test_buy_already_full_no_clicks(monkeypatch):
    """Potion charge already at max: nothing is clicked or pressed."""
    client = FakeClient()
    shop = _PotionShop(client, charge=10)

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(_shopper(), client, 1)

    assert (shop.xs, shop.fills, shop.buys, shop.exits) == (0, 0, 0, 0)


async def test_buy_once_to_full(monkeypatch):
    """One purchase brings the charge to max: Fill All and Buy once each, then Exit."""
    client = FakeClient()
    shop = _PotionShop(client, charge=1)
    machine = _shopper()

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(machine, client, 1)

    assert shop.charge == 10
    assert (shop.xs, shop.fills, shop.buys, shop.exits) == (0, 1, 1, 1)
    assert _warnings(machine) == []


async def test_buy_stops_on_unchanged_charge(monkeypatch):
    """Clicks that landed and bought nothing (out of gold) stop the purchase, saying so."""
    client = FakeClient()
    shop = _PotionShop(client, charge=5, gold=0)
    machine = _shopper()

    with shop.patched(monkeypatch, timeout=0.2):
        await hp._buy_potions_for_client(machine, client, 3)

    assert shop.charge == 5
    assert shop.buys > 1  # Buy was sent again while the charge stayed put, and spent nothing
    assert shop.fills == shop.buys  # each one after Fill All
    assert shop.exits == 1
    assert _warnings(machine) == ["Player 3's potion purchase bought nothing (5/10); gold may have run out"]


async def test_buy_reopens_shop_if_closed_at_start_of_iteration(monkeypatch):
    """A shop closed before the first purchase is opened again with X, then bought from."""
    client = FakeClient()
    shop = _PotionShop(client, charge=5, open_=False)

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(_shopper(), client, 1)

    assert shop.xs == 1
    assert shop.charge == 10


async def test_a_dropped_x_is_pressed_again_until_the_shop_shows(monkeypatch):
    """One X press used to be all: a dropped one left the shop shut, and Fill All and Buy clicked nothing."""
    client = FakeClient()
    shop = _PotionShop(client, charge=5, open_=False, dropped_x=1)

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(_shopper(), client, 1)

    assert shop.xs == 2
    assert shop.charge == 10


async def test_a_shop_that_never_opens_again_buys_nothing_and_says_why(monkeypatch):
    client = FakeClient()
    shop = _PotionShop(client, charge=5, open_=False, dropped_x=float("inf"))
    machine = _shopper()

    with shop.patched(monkeypatch, timeout=0.2):
        await hp._buy_potions_for_client(machine, client, 2)

    assert shop.xs > 1
    assert (shop.fills, shop.buys) == (0, 0)
    assert _warnings(machine) == ["Player 2's potion shop did not open again (5/10); it buys no more this trip"]


async def test_a_partial_purchase_opens_the_shop_again_for_the_next(monkeypatch):
    """Gold for 4 of the 9 missing: buy them, open the shop again, and stop when nothing more is bought."""
    client = FakeClient()
    shop = _PotionShop(client, charge=1, gold=4)
    machine = _shopper()

    with shop.patched(monkeypatch, timeout=0.2):
        await hp._buy_potions_for_client(machine, client, 1)

    assert shop.charge == 5
    assert shop.xs == 1
    assert shop.fills == shop.buys > 2
    assert shop.exits == 2
    assert _warnings(machine) == ["Player 1's potion purchase bought nothing (5/10); gold may have run out"]


async def test_a_dropped_fill_all_is_clicked_again_before_the_next_buy(monkeypatch):
    """A Buy with Fill All unselected buys nothing; the next attempt selects it and buys."""
    client = FakeClient()
    shop = _PotionShop(client, charge=2, dropped_fill=1)
    machine = _shopper()

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(machine, client, 1)

    assert (shop.fills, shop.buys) == (2, 2)
    assert shop.charge == 10
    assert shop.exits == 1
    assert _warnings(machine) == []


async def test_a_dropped_buy_is_clicked_again(monkeypatch):
    """A lost Buy used to send the player back short of potions, logged as out of gold."""
    client = FakeClient()
    shop = _PotionShop(client, charge=2, dropped_buy=1)
    machine = _shopper()

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(machine, client, 1)

    assert shop.buys == 2
    assert shop.charge == 10
    assert shop.exits == 1
    assert _warnings(machine) == []


async def test_a_slow_charge_is_waited_for_without_a_second_buy(monkeypatch):
    """Buy spends gold: one that landed is seen in the charge before another could go out."""
    client = FakeClient()
    shop = _PotionShop(client, charge=2, slow=_SAFETY_DELAY / 2)

    with shop.patched(monkeypatch):
        await hp._buy_potions_for_client(_shopper(), client, 1)

    assert shop.buys == 1
    assert shop.charge == 10


# ══════════════════════════════════════════════════════════════════════════════
# _all_dorm_button_enabled / _all_shop_open
# ══════════════════════════════════════════════════════════════════════════════


async def test_all_shop_open_all_true():
    clients = [FakeClient(), FakeClient()]
    with patch_helper("is_visible_by_path", new=AsyncMock(return_value=True)):
        assert await hp._all_shop_open(clients) is True


async def test_all_shop_open_one_false():
    clients = [FakeClient(), FakeClient()]
    with patch_helper("is_visible_by_path", new=AsyncMock(side_effect=[True, False])):
        assert await hp._all_shop_open(clients) is False


# ══════════════════════════════════════════════════════════════════════════════
# Refill Potions — the user's call, resolved as a bot option
# ══════════════════════════════════════════════════════════════════════════════


def test_refill_potions_is_an_option_the_app_setting_answers():
    """Declared null, so the author has no opinion and the user's app setting decides."""
    from bartlebot.options import bot_options
    from bartlebot.settings_manager import _DEFAULTS

    spec = next(o for o in hp.NODE_SPEC.required_bot_options if o.name == hp.OPTION_REFILL)

    assert spec.default is None
    assert spec.type == "bool"
    assert bot_options.APP_SETTING_KEYS[hp.OPTION_REFILL] == "default_refill_potions"
    assert _DEFAULTS["general"]["default_refill_potions"] is True
    assert "refill_potions" not in {f.key for f in hp.NODE_SPEC.params}


def test_refill_potions_resolves_to_the_app_setting_when_nothing_outranks_it():
    from bartlebot.options import bot_options

    assert bot_options.resolve_option(hp.OPTION_REFILL, declaration=None, app_value=False).value is False
    assert bot_options.resolve_option(hp.OPTION_REFILL, override=True, app_value=False).value is True


# ── Challenge Mode ────────────────────────────────────────────────────────────

_THRONE_ROOM_BOT = SimpleNamespace(
    states=[
        SimpleNamespace(
            node_type="enter_dungeon",
            params={"dungeon_zone": "Marleybone/G14_Gauntlet/MB_G14_ThroneRoomB", "offers_challenge_mode": True},
        )
    ]
)


async def test_challenge_mode_reads_health_against_the_scaled_max():
    """Back from a level 40 Challenge Mode dungeon at 60% of the scaled max: no potion, though it reads 12%."""
    client = _well_stocked_client()
    client.calc_health_ratio.return_value = 0.6 * 2690 / 13413

    machine = FakeMachine(bot_config=_THRONE_ROOM_BOT, options={hp.OPTION_REFILL: True, "Challenge Mode": True})
    result = await hp.run(machine, [client], _PARAMS)

    assert result == "SUCCESS"
    client.use_potion.assert_not_called()


async def test_the_same_health_without_challenge_mode_uses_a_potion():
    client = _well_stocked_client()
    client.calc_health_ratio.return_value = 0.6 * 2690 / 13413

    machine = FakeMachine(bot_config=_THRONE_ROOM_BOT, options={hp.OPTION_REFILL: True, "Challenge Mode": False})
    await hp.run(machine, [client], _PARAMS)

    client.use_potion.assert_called_once()
