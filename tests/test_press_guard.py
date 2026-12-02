"""The press guard itself: it notes an input sent under no lease, and only that (Stage 5 of #301)."""

from bartleby.runtime.arbiter import Arbiter, Owner
from bartleby.runtime.clients import game_keys
from bartleby.runtime.game.key_bindings import GameAction
from bartleby.runtime.press_leases import leasing_presses
from wizwalker import Keycode

from tests.conftest import FakeClient
from tests.press_guard import guarding


async def test_an_input_sent_under_no_lease_is_noted_with_who_sent_it():
    client = FakeClient()
    with guarding() as unleased:
        await client.send_key(Keycode.ESC, 0.1)
        await client.mouse_handler.click(1, 2)

    assert len(unleased) == 2
    assert unleased[0].startswith("send_key")
    assert unleased[1].startswith("mouse_handler.click")


async def test_an_input_sent_under_a_lease_is_not_noted():
    client, arbiter = FakeClient(), Arbiter()
    with guarding() as unleased:
        async with arbiter.acquire(client, Owner.HOTKEY):
            await client.send_key(Keycode.ESC, 0.1)
            await client.mouse_handler.click_window(object())
            assert await client.use_potion()

    assert unleased == []


async def test_a_press_through_cores_helpers_is_leased_once_the_runs_hold_is_installed():
    client, arbiter = FakeClient(), Arbiter()
    with guarding() as unleased:
        await game_keys.press(client, GameAction.INTERACT)
        with leasing_presses(lambda c: arbiter.acquire(c, Owner.HOTKEY)):
            await game_keys.press(client, GameAction.INTERACT)

    assert len(unleased) == 1, "only the press made with no hold installed is unleased"


async def test_with_the_guard_off_nothing_is_noted():
    client = FakeClient()
    await client.send_key(Keycode.ESC, 0.1)
    with guarding() as unleased:
        pass
    assert unleased == []
    assert client.send_key.await_count == 1
