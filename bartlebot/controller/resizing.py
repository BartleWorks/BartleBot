"""Running games that follow their tiles' size, during a run down to the run floor (Stages 3 and 6 of #301).

Core's :class:`~bartleby.runtime.clients.client_resizer.ClientResizer` changes a running
client's size under an ``Owner.DISPLAY`` lease on the app's one arbiter, and core's
``GameView`` says what size each game should be. This is the crossing between them, as
BartleBuddy's ``Session`` is for its own, and the rules that are BartleBot's:

**Only with Resize running games on** (``SettingsManager.resize_clients``, off by default).
Off, the tiles are placed as they always were, every game is given back its launch size, and
nothing is asked again.

**Never above the launch size.** The tiles are an equal grid by rung without growing
(``GameView.set_layout(..., grow=False)``): a game shrinks to the largest rung below its launch
size that its tile holds, and grows back as room comes, never past it. A lone client keeps its
launch size whatever its tile, by core's rule.

**During a run, never below the run floor** (``RUN_FLOOR``, 800x600 and 854x480): the tiles
are placed by rung with that floor (``GameView.set_layout(..., floor=)``), so no target is
below it, the view's own floor is the grid at it and every game shows whole, and a game
launched below it keeps its launch size. A run starts with every game brought straight to its
run target (:meth:`Resizing.fit_for_run`, before the pre-run setup), since the bot library has
only been tried from the floor up. A resize during a run takes its ``Owner.DISPLAY`` lease like
any other, so a press, a fight's round or a relog goes first, and it applies between them.

**Never while a launch batch runs**, a user's or crash recovery's relaunch
(:meth:`Resizing.holding_for_launch`). A launch *holds* resizing: the tiles are placed as they
are with resizing off, so the view's floor is the launch-size grid again and every game shows
whole, and nothing is asked. A launch first lets any apply under way end
(:meth:`Resizing.settle_for_launch`), since an apply writes its size into the game's shared
``preferences.xml``, which a launch reads. Once the last hold ends, the tiles are placed by rung
again and the latest targets are asked for. Login and character select are a launch's, or a
relog's under its ``Owner.RECOVERY`` lease, which a resize waits out.

**A restricted zone's stop unhooks first** (:meth:`Resizing.stop_now`): the resizes waiting
end without delaying the unhook, an apply under way ends on its own, and nothing is given back.

**Every game leaves at its own size.** One that is unhooked, detached or left as the app quits
is given back its launch size first, within the resizer's short timeout. A client that is gone
is forgotten by the resizer before the arbiter forgets it (``clients/gone_clients.py``), since
a worker waiting on a lease is never woken once the client's slot is gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable

from bartleby.runtime.arbiter import Arbiter
from bartleby.runtime.clients.client_resizer import ClientResizer
from bartleby.runtime.game.tile_layouts import ALL_EQUAL

logger = logging.getLogger(__name__)

#: The smallest size a game may shrink to during a run, one rung per aspect: 800x600 for 4:3,
#: 854x480 for 16:9. The user's choice (Stage 6 of #301), lowered only to a rung shipped bots
#: have been run at in game. A game launched below it keeps its launch size.
RUN_FLOOR = ((800, 600), (854, 480))


class Resizing:
    """The resizer the app owns, and when the game view may ask it for a size.

    *game_view* is the window's ``GameView``; *clients* the hooked clients, in player order;
    *enabled* reads the setting, which is followed when :meth:`follow_setting` is called.
    """

    def __init__(self, game_view, arbiter: Arbiter, clients: Callable[[], list], enabled: Callable[[], bool]) -> None:
        self._view = game_view
        self._clients = clients
        self._enabled = enabled
        self._on = bool(enabled())
        self._running = False
        self._launches = 0
        self.resizer = ClientResizer(arbiter, self._resized)
        game_view.game_size_wanted.connect(self._wanted)
        game_view.window_detached.connect(self._detached)
        self._place()

    # -- when it may ask ------------------------------------------------------------------------

    @property
    def held(self) -> bool:
        """Whether a launch batch holds resizing now."""
        return self._launches > 0

    @property
    def by_rung(self) -> bool:
        """Whether the tiles are placed by rung now: resizing on, and nothing holding it."""
        return self._on and not self.held

    def _place(self) -> None:
        if self.by_rung:
            floor = RUN_FLOOR if self._running else ()
            self._view.set_layout(ALL_EQUAL, by_rung=True, grow=False, floor=floor)
        else:
            self._view.set_layout(None)

    def clients_changed(self, clients: list) -> None:
        """The hooked clients are now *clients*: only they may be asked for a size."""
        self._view.set_resizable(client.window_handle for client in clients)

    def follow_setting(self) -> None:
        """Settings closed with OK: off, every game goes back to its launch size; on, the tiles ask again."""
        on = bool(self._enabled())
        if on == self._on:
            return
        self._on = on
        self._place()
        if not on:
            asyncio.ensure_future(self.give_back_all())

    def run_starting(self) -> None:
        """A run is starting: no game goes below the run floor until it ends. :meth:`fit_for_run` sizes them."""
        self._running = True
        self._place()

    def run_ended(self) -> None:
        """The run is over: the floor is the smallest rung again, unless a launch holds resizing."""
        self._running = False
        self._place()

    def launch_started(self) -> None:
        """A launch batch has begun: nothing is asked until the last one ends."""
        self._launches += 1
        self._place()

    def launch_ended(self) -> None:
        """A launch batch is over, however it ended."""
        self._launches = max(0, self._launches - 1)
        self._place()

    async def settle_for_launch(self) -> None:
        """Before a launch writes the game's settings: any waiting resize ends, and one applying finishes."""
        await self.resizer.stop_all()

    @contextlib.asynccontextmanager
    async def holding_for_launch(self) -> AsyncIterator[None]:
        """A launch batch of the app's own, as crash recovery's relaunch is: held from the settle to its end."""
        self.launch_started()
        try:
            await self.settle_for_launch()
            yield
        finally:
            self.launch_ended()

    def stop_now(self) -> asyncio.Future:
        """End every waiting resize, at the caller's next wait; an apply under way ends on its own.

        For the restricted-zone stop, which unhooks first: started here, it never delays the
        unhook, and the caller need not wait on it.
        """
        return asyncio.ensure_future(self.resizer.stop_all())

    # -- the crossings --------------------------------------------------------------------------

    def _client_for(self, hwnd: int):
        return next((client for client in self._clients() if client.window_handle == hwnd), None)

    def _wanted(self, hwnd: int, size: tuple[int, int]) -> None:
        """The view's settled target for *hwnd*: asked of the resizer, if it may be."""
        client = self._client_for(hwnd)
        if client is None or not self.by_rung:
            return
        # Every client's scan starts on the first ask, so a later one doesn't wait on its own.
        self.resizer.prepare(self._clients())
        self.resizer.resize(client, tuple(size))

    def _resized(self, client, size: tuple[int, int]) -> None:
        """The resizer's answer, however the apply ended: the tile embeds the game at that size."""
        self._view.game_resized(client.window_handle, tuple(size))

    def _detached(self, hwnd: int) -> None:
        """A game has left its tile for the desktop: its launch size is due back."""
        client = self._client_for(hwnd)
        if client is not None:
            asyncio.ensure_future(self.resizer.give_back(client))

    # -- leaving --------------------------------------------------------------------------------

    async def give_back(self, client) -> None:
        """*client*'s launch size back, before it is unhooked. Nothing for one never resized."""
        await self.resizer.give_back(client)

    async def give_back_all(self) -> None:
        """Every hooked game back at its launch size, all at once, within the resizer's short timeout."""
        await asyncio.gather(*(self.resizer.give_back(client) for client in self._clients()))

    async def fit_for_run(self) -> None:
        """At run start, every hooked game at its run target, all at once, within the resizer's short timeout.

        The view's target for each game as the tiles stand, never below the run floor, so a
        game shrunk while editing goes straight to it rather than to its launch size and back.
        With resizing off or held, every game is given back its launch size, as Stage 3's run did.
        """
        if not self.by_rung:
            await self.give_back_all()
            return
        targets = self._view.game_targets()
        await asyncio.gather(*(self._fit(client, targets.get(client.window_handle)) for client in self._clients()))

    async def _fit(self, client, target: tuple[int, int] | None) -> None:
        if target is None:
            await self.resizer.give_back(client)
        else:
            await self.resizer.resize_now(client, target)

    async def forget(self, client) -> None:
        """*client* is gone: a client hooked again under its handle starts afresh."""
        await self.resizer.forget(client)
