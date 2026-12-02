"""Forgetting, on the app's one arbiter, every client that is no longer hooked (Stage 2 of #301).

The arbiter keeps a slot per client it has seen, keyed by window handle, and a client that
unhooks, crashes or is closed for a relog never comes back under that handle. Its slot is
dropped once its lease, if any, has been revoked, in that order: a task waiting on the slot of
a client already forgotten is never woken. For the same reason the resizer forgets it first
(``controller/resizing.py``), since its worker may be waiting on that slot.

Never during a run. A revoke cancels whatever holds the client, and in a run that is a node's
step: a lost client is the health monitor's to handle, as it always was, and the run's own
end revokes every lease (``BotMachine.run``). So a client gone during a run is remembered, and
forgotten once the run has ended.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from bartleby.runtime.arbiter import Arbiter


class GoneClients:
    """Watches the hooked clients and forgets each one that leaves, on *arbiter*.

    *run_active* says whether a bot is running; while one is, nothing is revoked or forgotten
    until :meth:`run_ended`. *forget_first* is awaited with each client before the arbiter
    lets go of it: the resizer's ``forget``.
    """

    def __init__(
        self,
        arbiter: Arbiter,
        run_active: Callable[[], bool],
        forget_first: Callable[[object], Awaitable[None]] | None = None,
    ) -> None:
        self._arbiter = arbiter
        self._run_active = run_active
        self._forget_first = forget_first
        self._hooked: dict[int, object] = {}
        self._gone: dict[int, object] = {}

    async def clients_changed(self, clients: Iterable) -> None:
        """The hooked clients are now *clients*: any that left are forgotten, or will be after the run."""
        hooked = {client.window_handle: client for client in clients}
        for hwnd, client in self._hooked.items():
            if hwnd not in hooked:
                self._gone[hwnd] = client
        # A handle that comes back (a rehook) is a client again, not one to forget.
        for hwnd in hooked:
            self._gone.pop(hwnd, None)
        self._hooked = hooked
        if not self._run_active():
            await self._forget_gone()

    async def run_ended(self) -> None:
        """The run is over: forget every client that left during it."""
        await self._forget_gone()

    async def _forget_gone(self) -> None:
        gone, self._gone = list(self._gone.values()), {}
        for client in gone:
            if self._forget_first is not None:
                await self._forget_first(client)
            await self._arbiter.revoke(client)
            self._arbiter.forget(client)
