"""Forgetting, on the app's one arbiter, every client that is no longer hooked (Stage 2 of #301)."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from bartleby.runtime.arbiter import Arbiter, Owner, Revoked

from bartlebot.clients.gone_clients import GoneClients
from tests.conftest import FakeClient


class _Keys:
    def __init__(self, client) -> None:
        self.client = client
        self.down: set[str] = set()

    async def release_all(self) -> None:
        self.down.clear()

    async def close(self) -> None:
        await self.release_all()


def _slots(arbiter: Arbiter) -> set[int]:
    """The clients the arbiter keeps a slot for: what ``forget`` drops, which nothing public lists."""
    return set(arbiter._slots)


async def _drop(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _held(arbiter: Arbiter, client) -> asyncio.Task:
    """A task holding *client* with a key down until something takes the lease away."""
    taken = asyncio.Event()

    async def hold():
        async with arbiter.acquire(client, Owner.HOTKEY, detail="test") as lease:
            lease.input.down.add("W")
            taken.set()
            await asyncio.Event().wait()

    task = asyncio.ensure_future(hold())
    await taken.wait()
    return task


async def test_an_unhooked_client_is_revoked_and_gone_from_the_arbiter():
    a, b = FakeClient(), FakeClient()
    arbiter = Arbiter(make_input=_Keys)
    gone = GoneClients(arbiter, run_active=lambda: False)
    await gone.clients_changed([a, b])
    holder = await _held(arbiter, b)
    keys = arbiter.holder(b).input

    await gone.clients_changed([a])

    assert keys.down == set()
    assert b.window_handle not in _slots(arbiter)
    with pytest.raises(Revoked):
        await asyncio.wait_for(holder, 1.0)
    assert arbiter.holder(b) is None


async def test_a_client_still_hooked_is_left_alone():
    a, b = FakeClient(), FakeClient()
    arbiter = Arbiter(make_input=_Keys)
    gone = GoneClients(arbiter, run_active=lambda: False)
    await gone.clients_changed([a, b])
    holder = await _held(arbiter, a)

    await gone.clients_changed([a])

    assert arbiter.holder(a) is not None
    await _drop(holder)


async def test_a_client_gone_during_a_run_is_forgotten_once_the_run_has_ended():
    """A revoke would cancel a node's step mid-run; the health monitor handles a lost client, as before."""
    a, b = FakeClient(), FakeClient()
    arbiter = Arbiter(make_input=_Keys)
    running = True
    gone = GoneClients(arbiter, run_active=lambda: running)
    await gone.clients_changed([a, b])
    holder = await _held(arbiter, b)

    await gone.clients_changed([a])
    assert arbiter.holder(b) is not None, "not revoked while the run goes on"

    running = False
    await gone.run_ended()
    assert b.window_handle not in _slots(arbiter)
    with pytest.raises(Revoked):
        await asyncio.wait_for(holder, 1.0)


async def test_a_client_rehooked_before_the_run_ends_is_not_forgotten():
    a, b = FakeClient(), FakeClient()
    arbiter = Arbiter(make_input=_Keys)
    running = True
    gone = GoneClients(arbiter, run_active=lambda: running)
    await gone.clients_changed([a, b])
    await gone.clients_changed([a])
    await gone.clients_changed([a, b])
    holder = await _held(arbiter, b)

    running = False
    await gone.run_ended()

    assert arbiter.holder(b) is not None
    await _drop(holder)


async def test_the_resizer_forgets_a_gone_client_before_the_arbiter_does():
    """Its worker may wait on the client's slot, and one forgotten first would never wake it."""
    a, b = FakeClient(), FakeClient()
    arbiter = Arbiter(make_input=_Keys)
    order = []

    async def resizer_forget(client):
        order.append(("resizer", client.window_handle, client.window_handle in _slots(arbiter)))

    gone = GoneClients(arbiter, run_active=lambda: False, forget_first=resizer_forget)
    await gone.clients_changed([a, b])
    holder = await _held(arbiter, b)

    await gone.clients_changed([a])

    assert order == [("resizer", b.window_handle, True)]
    assert b.window_handle not in _slots(arbiter)
    await _drop(holder)
