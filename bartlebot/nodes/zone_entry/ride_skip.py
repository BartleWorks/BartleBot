"""Press X on a ride's skip prompt until the ride lets go of the player. Nothing here moves anyone.

Players skip all at once (:func:`skip_together`), except on a ride into an instance, the
Ironworks flight (``bartlebot.game.airships``), where :func:`skip_one_first` has one player skip
and load in before the rest do: players who skip into one together can land in different
instances. :func:`skip` picks between them.
"""

import asyncio
import logging

from bartleby.runtime.clients import game_keys
from bartleby.runtime.game.key_bindings import GameAction
from bartleby.runtime.timing import LOADING_SCREEN_TIMEOUT, POLL_INTERVAL, RIDE_TIMEOUT

from bartlebot.game import airships
from bartlebot.nodes import node_helpers


async def press_x_if_prompted(client) -> None:
    if await client.is_in_npc_range():
        await game_keys.press(client, GameAction.INTERACT, 0.1)


async def _loaded_in(client, to_zone: str) -> bool:
    return not await client.is_loading() and node_helpers.zone_matches(await client.zone_name(), to_zone)


async def _skip(machine, client, number: int, to_zone: str, safety_delay: float) -> bool:
    """Press X on the skip prompt until the player is on its way to to_zone.

    Returns False, having logged it, if the player is still on the ride after RIDE_TIMEOUT.
    """
    # A ride with its own zone starts with a loading screen into it, and that one is not the
    # way out: let it clear before a loading screen can count as leaving.
    await node_helpers.poll_until(lambda: node_helpers.none_loading([client]), LOADING_SCREEN_TIMEOUT, POLL_INTERVAL)

    async def leaving() -> bool:
        return await client.is_loading() or node_helpers.zone_matches(await client.zone_name(), to_zone)

    async def prompted_or_leaving() -> bool:
        return await client.is_in_npc_range() or await leaving()

    if not await node_helpers.poll_until(prompted_or_leaving, safety_delay, POLL_INTERVAL):
        machine.log(
            f"Player {number}: no skip prompt within the Safety Delay; still watching for it until the ride ends",
            logging.DEBUG,
        )
    seen = await node_helpers.poll_each_until_seen(
        [client],
        check_fn=lambda _c: leaving(),
        action_fn=node_helpers.skip_while_loading(press_x_if_prompted),
        timeout=RIDE_TIMEOUT,
        poll_interval=POLL_INTERVAL,
    )
    if not seen:
        machine.log(
            f"Player {number}: still on the ride after {RIDE_TIMEOUT:.0f}s; continuing to the arrival check",
            logging.INFO,
        )
    return bool(seen)


async def skip(machine, riders: list[tuple[int, object]], ride_zone: str, to_zone: str, safety_delay: float) -> None:
    """Skip *ride_zone* for every rider: one player first into an instance, otherwise all at once."""
    if airships.lands_in_an_instance(ride_zone):
        await skip_one_first(machine, riders, to_zone, safety_delay)
    else:
        await skip_together(machine, riders, to_zone, safety_delay)


async def skip_together(machine, riders: list[tuple[int, object]], to_zone: str, safety_delay: float) -> None:
    """Skip the ride for every rider at once. *riders* pairs each client with its player number."""
    await asyncio.gather(*[_skip(machine, c, n, to_zone, safety_delay) for n, c in riders])


async def skip_one_first(machine, riders: list[tuple[int, object]], to_zone: str, safety_delay: float) -> None:
    """Skip the ride for the first rider, and for the rest together once it has loaded into to_zone.

    With a rider already loaded in there, the rest skip together at once. A first rider that
    does not load in is logged and not waited for any longer: the others still have to leave
    the ride.
    """
    arrived = await asyncio.gather(*[_loaded_in(c, to_zone) for _, c in riders])
    if len(riders) > 1 and not any(arrived):
        (number, first), *riders = riders
        machine.log(f"Player {number} skips first; the others skip once it has loaded into {to_zone!r}", logging.DEBUG)
        if not (
            await _skip(machine, first, number, to_zone, safety_delay)
            and await node_helpers.poll_until(lambda: _loaded_in(first, to_zone), LOADING_SCREEN_TIMEOUT, POLL_INTERVAL)
        ):
            machine.log(
                f"Player {number} did not load into {to_zone!r}; the other players skip without it",
                logging.INFO,
            )
    await skip_together(machine, riders, to_zone, safety_delay)
