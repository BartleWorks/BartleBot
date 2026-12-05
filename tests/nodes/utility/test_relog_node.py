"""Tests for the relog node.

The node drives a short UI sequence — spellbook, Preferences, Quit, character select, Play
— and then waits for the world to come back. A fake game stands in for all of it, so these
run with no Wizard101 process and no real timing.

The one behavior worth stating up front: health monitoring is suspended for the players
being relogged and put back afterwards, *including* when the relog fails. A client at
character select fails ``zone_name()`` and shows loading screens, which is exactly what the
crash watchers look for.

The other: past Quit there is no going back. A player that leaves the world and cannot get
back in is handed to crash recovery (``machine.abandon_client``) and the node raises, rather
than returning a FAILURE the run would count and possibly stop on.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.arbiter import Owner, Preempted, held_here
from bartleby.runtime.paths import (
    ADVANCE_DIALOG_PATH,
    BACKPACK_CLOSE_BUTTON_PATH,
    CROWNS_SHOP_WINDOW_PATH,
    DECK_CONFIGURATION_PATH,
    DECLINE_QUEST_PATH,
    MESSAGE_BOX_CAPTION_PATH,
    MESSAGE_BOX_CENTER,
    MESSAGE_BOX_RIGHT,
    REALM_CURRENT_NAME_PATH,
    SETTINGS_QUIT_BUTTON_PATH,
    SPELLBOOK_BUTTON_PATH,
    SPELLBOOK_PREFERENCES_TAB_PATH,
)
from wizwalker import Keycode
from wizwalker.errors import ClientClosedError

from bartlebot.nodes.utility import relog as relog_node
from tests.conftest import FakeClient, FakeMachine
from tests.node_helper_patches import patch_helper, set_helper


class FakeGame:
    """One client's UI, as a state machine over the paths the node actually touches.

    Screens: ``world`` -> ``spellbook`` -> ``settings`` -> ``char_select`` -> ``loading``
    -> ``world``. ``opens_on_realms`` reproduces the one tab that hides the Quit button.

    ``quit_dialog`` puts a modal between Quit and character select, as the game does when
    logging out of a dungeon: its caption, and which buttons it shows. The center button
    goes on to character select; the right one backs out to the settings page.

    The ways out of the world can go wrong: ``logout_hangs`` sticks on the loading screen
    out to character select, ``hangs_loading`` on the one back in, and ``crashes_loading``
    goes unreadable instead. ``ignores_play_for`` is a character select that takes that
    many seconds to accept Play.

    ``over_world`` is a dialog the game left up over the world before the node began, as it
    leaves the dungeon exit prompt of a player that never left: its caption and buttons. It
    swallows every click but its own buttons, which close it unless ``stubborn``. With
    ``dialog_on_open`` the dialog comes up on the first spellbook click instead, taking it.

    ``disconnects`` is a lost connection: ``"before"`` the node starts or ``"on_quit"``. The
    client then sits on "Connection Lost!", where nothing it is sent does anything, and goes
    on answering zone_name() with the zone it was in, as the game does.

    ``shop`` is the crowns shop left up over the world before the node began, as a wishlist
    misclick leaves it (#280), and ``shop_on_login`` one the login opens, which shows
    ``shop_login_lag`` reads after the world does, as the first login of the day's can. Like
    a dialog it swallows every click; ESC closes it unless ``shop_stubborn``.

    ``dialogue`` is that many pages of an NPC's dialogue up over the world before the node
    began, and ``dialogue_on_settings`` that many that open with the settings page, as a
    fight's end can open them a moment after the menu does. SPACEBAR advances a page (recorded
    in ``clicks`` as ``["SPACEBAR"]``), unless ``dialogue_stuck``, and Quit clicked under
    dialogue does nothing.

    ``dropped`` is a path and how many of its clicks are lost first, as one sent while the
    spellbook is still opening can be. ``quit_lag`` is how long a Quit that landed takes to
    leave the settings page, and ``quit_always_visible`` a Quit button that goes on reading
    visible after the page is gone, as a control in a hidden window can. ``screen`` is where
    the client starts. The spellbook button is a toggle, as in the game.
    """

    def __init__(
        self,
        *,
        opens_on_realms: bool = False,
        loads_in: bool = True,
        reaches_char_select: bool = True,
        quit_dialog: tuple[str, tuple] | None = None,
        logout_hangs: bool = False,
        hangs_loading: bool = False,
        crashes_loading: bool = False,
        ignores_play_for: float = 0.0,
        load_seconds: float | None = None,
        escape_opens: bool = True,
        disconnects: str | None = None,
        over_world: tuple[str, tuple] | None = None,
        dialog_on_open: tuple[str, tuple] | None = None,
        stubborn: bool = False,
        shop: bool = False,
        shop_on_login: bool = False,
        shop_stubborn: bool = False,
        shop_login_lag: int = 0,
        dropped: tuple[list[str], float] | None = None,
        quit_lag: float = 0.0,
        quit_always_visible: bool = False,
        dialogue: int = 0,
        dialogue_on_settings: int = 0,
        dialogue_stuck: bool = False,
        screen: str = "world",
    ):
        self.dialogue = dialogue
        self.dialogue_on_settings = dialogue_on_settings
        self.dialogue_stuck = dialogue_stuck
        self.dropped = {tuple(dropped[0]): dropped[1]} if dropped else {}
        self.quit_lag = quit_lag
        self.quit_always_visible = quit_always_visible
        self.shop_open = shop
        self.shop_on_login = shop_on_login
        self.shop_login_lag = shop_login_lag
        self._shop_due: int | None = None
        self.shop_stubborn = shop_stubborn
        self.shop_escapes = 0
        self.over_world = over_world
        self.dialog_on_open = dialog_on_open
        self.stubborn = stubborn
        self.disconnects = disconnects
        self.escape_opens = escape_opens
        self.escapes = 0
        self.load_seconds = load_seconds
        self._loading_from = 0.0
        self.screen = screen
        self.logout_hangs = logout_hangs
        self.hangs_loading = hangs_loading
        self.crashes_loading = crashes_loading
        self.ignores_play_for = ignores_play_for
        self._first_play_at: float | None = None
        self.opens_on_realms = opens_on_realms
        self.quit_dialog = quit_dialog
        self.loads_in = loads_in
        self.reaches_char_select = reaches_char_select
        self.clicks: list[list[str]] = []
        self.plays = 0
        self.opens = 0
        self._loading_ticks = 0
        if disconnects == "before":
            self.screen = "disconnected"

    # --- what the node reads -------------------------------------------------
    def is_visible(self, path: list[str]) -> bool:
        if path == ADVANCE_DIALOG_PATH:
            return self.dialogue > 0
        if path == DECLINE_QUEST_PATH:
            return False
        if path == CROWNS_SHOP_WINDOW_PATH:
            if self._shop_due is not None:
                if self._shop_due <= 0:
                    self.shop_open, self._shop_due = True, None
                else:
                    self._shop_due -= 1
            return self.shop_open
        if self.over_world and path in (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT):
            return path in self.over_world[1]
        if path in (SPELLBOOK_PREFERENCES_TAB_PATH, DECK_CONFIGURATION_PATH):
            return self.screen in ("spellbook", "settings")
        if path == SETTINGS_QUIT_BUTTON_PATH:
            return self.quit_always_visible or (self.screen == "settings" and not self.opens_on_realms)
        if path == REALM_CURRENT_NAME_PATH:
            return self.screen == "settings" and self.opens_on_realms
        if path in (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT):
            return self.screen == "dialog" and path in self.quit_dialog[1]
        return False

    def text(self, path: list[str]) -> str:
        if path == MESSAGE_BOX_CAPTION_PATH and self.over_world:
            return self.over_world[0]
        if path == MESSAGE_BOX_CAPTION_PATH and self.screen == "dialog":
            return self.quit_dialog[0]
        if path == MESSAGE_BOX_CAPTION_PATH and self.screen == "disconnected":
            return CONNECTION_LOST_CAPTION
        return ""

    def at_character_select(self) -> bool:
        return self.screen == "char_select"

    async def is_loading(self) -> bool:
        if self.screen == "dead":
            raise RuntimeError("unreadable")
        return self.screen in ("loading", "loading_out")

    async def zone_name(self) -> str:
        # The world is readable with a menu or a dialog open over it, as in the game.
        if self.screen not in ("world", "spellbook", "settings", "dialog", "disconnected"):
            raise RuntimeError("not in a zone")
        return "TestZone"

    # --- what the node does --------------------------------------------------
    def click(self, path: list[str]) -> None:
        self.clicks.append(list(path))
        if self.shop_open:
            return
        if self.over_world:
            if path in self.over_world[1] and not self.stubborn:
                self.over_world = None
            return
        if self.dropped.get(tuple(path), 0) > 0:
            self.dropped[tuple(path)] -= 1
            return
        if path == SPELLBOOK_BUTTON_PATH and self.screen == "world" and self.dialog_on_open:
            self.over_world, self.dialog_on_open = self.dialog_on_open, None
            return
        if path == SPELLBOOK_BUTTON_PATH and self.screen == "world":
            self.opens += 1
            self.screen = "spellbook"
        elif path == SPELLBOOK_BUTTON_PATH and self.screen in ("spellbook", "settings"):
            self.screen = "world"
        elif path == SPELLBOOK_PREFERENCES_TAB_PATH and self.screen == "spellbook":
            self.screen = "settings"
            self.dialogue, self.dialogue_on_settings = self.dialogue + self.dialogue_on_settings, 0
        elif path == BACKPACK_CLOSE_BUTTON_PATH:
            # Reopening is what clears the Realms tab, exactly as it does in the game.
            self.opens_on_realms = False
            self.screen = "world"
        elif path == SETTINGS_QUIT_BUTTON_PATH and self.screen == "settings" and not self.dialogue:
            if self.quit_lag:
                asyncio.get_running_loop().call_later(self.quit_lag, self._quit_lands)
            else:
                self._quit_lands()
        elif path == MESSAGE_BOX_CENTER and self.screen == "dialog":
            self.screen = "char_select"
        elif path == MESSAGE_BOX_RIGHT and self.screen == "dialog":
            self.screen = "settings"

    def _quit_lands(self) -> None:
        if self.screen == "settings":
            if self.disconnects == "on_quit":
                self.screen = "disconnected"
            elif self.quit_dialog:
                self.screen = "dialog"
            elif self.logout_hangs:
                self.screen = "loading_out"
            else:
                self.screen = "char_select" if self.reaches_char_select else "settings"

    def press_escape(self) -> None:
        """Esc opens the settings page from the world, in battle or not, and closes it again."""
        self.escapes += 1
        if self.screen == "world" and self.escape_opens:
            self.screen = "settings"
        elif self.screen == "settings":
            self.screen = "world"

    def send_key(self, key) -> None:
        """A key sent to the client itself: ESC closes the crowns shop, SPACEBAR advances dialogue."""
        if key is Keycode.SPACEBAR and self.dialogue:
            self.clicks.append(["SPACEBAR"])
            if not self.dialogue_stuck:
                self.dialogue -= 1
        if key is Keycode.ESC and self.shop_open:
            self.shop_escapes += 1
            self.shop_open = self.shop_stubborn

    def press_play(self) -> None:
        self.plays += 1
        if self.screen != "char_select":
            return
        now = asyncio.get_running_loop().time()
        if self._first_play_at is None:
            self._first_play_at = now
        if now - self._first_play_at < self.ignores_play_for or not self.loads_in:
            return
        self.screen = "dead" if self.crashes_loading else "loading"
        self._loading_from = now

    def tick(self) -> None:
        """Advance a loading screen, so loading in takes more than one poll.

        Two polls by default; ``load_seconds`` makes it a slow load measured in time instead.
        """
        if self.screen == "loading" and not self.hangs_loading:
            self._loading_ticks += 1
            if self.load_seconds is not None:
                done = asyncio.get_running_loop().time() - self._loading_from >= self.load_seconds
            else:
                done = self._loading_ticks >= 2
            if done:
                self.screen = "world"
                if self.shop_on_login:
                    self._shop_due = self.shop_login_lag


@pytest.fixture
def games(monkeypatch):
    """Wire N fake games to N fake clients and patch every UI call the node makes."""
    registry: dict[int, FakeGame] = {}

    async def _is_visible(client, path):
        return registry[client.window_handle].is_visible(list(path))

    async def _click(client, path):
        registry[client.window_handle].click(list(path))
        return True

    async def _at_char_select(client):
        game = registry[client.window_handle]
        game.tick()
        return game.at_character_select()

    async def _press_play(hwnd):
        registry[hwnd].press_play()

    async def _press_escape(hwnd):
        registry[hwnd].press_escape()

    async def _text(client, path):
        return registry[client.window_handle].text(list(path))

    from bartleby.runtime.launcher import auto_select

    import bartlebot.nodes.node_helpers as nh

    set_helper(monkeypatch, "is_visible_by_path", _is_visible)
    set_helper(monkeypatch, "click_by_path", _click)
    set_helper(monkeypatch, "get_text_by_path", _text)
    monkeypatch.setattr(auto_select, "at_character_select", _at_char_select)
    monkeypatch.setattr(auto_select, "press_character_select_play", _press_play)
    monkeypatch.setattr(auto_select, "press_escape", _press_escape)
    real_press_key_until_gone = nh.press_key_until_gone

    async def _press_key_until_gone(client, key, is_open, **_):
        return await real_press_key_until_gone(client, key, is_open=is_open, timeout=0.05, poll_interval=0.0)

    set_helper(monkeypatch, "press_key_until_gone", _press_key_until_gone)
    # Cadences, never ceilings — the fakes count polls, not seconds.
    monkeypatch.setattr(relog_node, "POLL_INTERVAL", 0.001)
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(relog_node, "TRIGGER_TIMEOUT", 0.2)
    monkeypatch.setattr(relog_node, "RELOG_CHAR_SELECT_TIMEOUT", 0.2)
    monkeypatch.setattr(relog_node, "RELOG_IN_GAME_TIMEOUT", 0.5)
    # A third of the overall deadline, as the real minute is of three, so a stuck loading
    # screen is caught by its own clock with room to spare.
    monkeypatch.setattr(relog_node, "LOADING_SCREEN_TIMEOUT", 0.15)
    monkeypatch.setattr(relog_node, "RELOG_SHOP_APPEAR_TIMEOUT", 0.05)
    monkeypatch.setattr(relog_node, "DIALOG_TIMEOUT", 0.1)
    set_helper(monkeypatch, "DIALOG_PAGE_SETTLE", 0.0)

    def _make(*game_kwargs) -> tuple[list, list[FakeGame]]:
        clients, made = [], []
        for kwargs in game_kwargs or ({},):
            client = FakeClient()
            game = FakeGame(**kwargs)
            registry[client.window_handle] = game
            client.is_loading = game.is_loading
            client.zone_name = game.zone_name

            async def _send_key(key, _seconds=0, game=game):
                game.send_key(key)

            client.send_key.side_effect = _send_key  # still guarded (tests/press_guard.py)
            clients.append(client)
            made.append(game)
        return clients, made

    return _make


@pytest.fixture
def machine() -> FakeMachine:
    return FakeMachine()


@pytest.fixture
def no_grouping(monkeypatch):
    """Grouping off, so the node's own sequence is what is under test."""
    settings = type("S", (), {"auto_group_players": False})()
    monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))


pytestmark = pytest.mark.usefixtures("no_grouping")


class TestSuccessPath:
    async def test_one_player_walks_the_whole_sequence(self, machine, games):
        clients, (game,) = games({})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks == [
            SPELLBOOK_BUTTON_PATH,
            SPELLBOOK_PREFERENCES_TAB_PATH,
            SETTINGS_QUIT_BUTTON_PATH,
        ]
        assert game.plays >= 1
        assert game.screen == "world"

    # A known flake (#364): fails under -n auto load, and passes alone.
    # See tests/CLAUDE.md, "Known flakes are marked".
    @pytest.mark.flaky(reruns=2)
    async def test_every_player_is_relogged_by_default(self, machine, games):
        clients, made = games({}, {}, {})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert all(g.screen == "world" for g in made)

    async def test_the_player_list_selects_a_subset(self, machine, games):
        clients, (first, second) = games({}, {})
        assert await relog_node.run(machine, clients, {"relog_clients": [2]}) == "SUCCESS"
        assert first.clicks == []
        assert second.screen == "world"

    async def test_an_out_of_range_selection_relogs_nobody(self, machine, games):
        clients, (game,) = games({})
        assert await relog_node.run(machine, clients, {"relog_clients": [7]}) == "SUCCESS"
        assert game.clicks == []


class TestRealmsTabGuard:
    async def test_the_spellbook_is_reopened_when_it_lands_on_the_realms_tab(self, machine, games):
        clients, (game,) = games({"opens_on_realms": True})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.opens == 2  # closed and reopened, rather than clicking around the tabs
        assert BACKPACK_CLOSE_BUTTON_PATH in game.clicks
        assert game.clicks[-1] == SETTINGS_QUIT_BUTTON_PATH

    async def test_a_spellbook_that_will_not_close_is_not_reopened(self, machine, games):
        """The reopen clicks a toggle, which on a spellbook still open would close it instead."""
        import bartlebot.nodes.node_helpers as nh

        clients, (game,) = games({"opens_on_realms": True})
        with patch.object(nh, "close_spellbook", new=AsyncMock(return_value=False)):
            assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert game.opens == 1
        assert SETTINGS_QUIT_BUTTON_PATH not in game.clicks


class TestDroppedClicks:
    """The game drops a click sent while the spellbook is still opening; one lost click used to fail the relog."""

    @pytest.mark.parametrize(
        "path",
        [SPELLBOOK_BUTTON_PATH, SPELLBOOK_PREFERENCES_TAB_PATH, SETTINGS_QUIT_BUTTON_PATH],
        ids=["spellbook", "preferences", "quit"],
    )
    async def test_a_dropped_click_is_sent_again_and_the_relog_carries_on(self, machine, games, path):
        clients, (game,) = games({"dropped": (path, 2)})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks.count(path) == 3
        assert game.screen == "world"

    async def test_an_open_spellbook_is_not_clicked_shut(self, machine, games):
        """The spellbook button is a toggle: clicked on an open spellbook, it closes it."""
        clients, (game,) = games({"screen": "spellbook"})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks == [SPELLBOOK_PREFERENCES_TAB_PATH, SETTINGS_QUIT_BUTTON_PATH]

    async def test_a_slow_quit_is_waited_for_without_a_second_click(self, games):
        machine = FakeMachine(options={"Safety Delay": 0.5})
        clients, (game,) = games({"quit_lag": 0.05})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks.count(SETTINGS_QUIT_BUTTON_PATH) == 1

    async def test_quit_is_not_clicked_again_once_the_client_has_left_the_world(self, machine, games):
        """Its spot is no longer Quit there, whatever the button's own flag still reads."""
        machine.recovers = True
        clients, (game,) = games({"logout_hangs": True, "quit_always_visible": True})
        with pytest.raises(ClientClosedError):
            await relog_node.run(machine, clients, {})
        assert game.clicks.count(SETTINGS_QUIT_BUTTON_PATH) == 1

    async def test_quit_is_not_clicked_again_while_the_game_asks_about_it(self, machine, games):
        """The dungeon question is the game's answer to Quit; the wait answers it instead."""
        clients, (game,) = games(
            {
                "quit_dialog": (DUNGEON_LOGOUT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT)),
                "quit_always_visible": True,
            }
        )
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks.count(SETTINGS_QUIT_BUTTON_PATH) == 1

    async def test_a_spellbook_click_that_never_takes_is_sent_until_the_timeout(self, machine, games):
        clients, (game,) = games({"dropped": (SPELLBOOK_BUTTON_PATH, float("inf"))})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert game.clicks.count(SPELLBOOK_BUTTON_PATH) > 2
        assert SPELLBOOK_PREFERENCES_TAB_PATH not in game.clicks
        assert any("spellbook did not open" in msg for msg, _ in machine.logs)
        assert machine.abandoned == []


# The game's own en-US text for the two logout warnings, as the snapshot holds it.
CONNECTION_LOST_CAPTION = "Connection Lost!"

DUNGEON_LOGOUT_CAPTION = (
    "If you log out in a Dungeon you will lose all your progress in the Dungeon and will have "
    "to start over at the beginning.<br>Are you sure you want to log out now?"
)
DUNGEON_RECALL_LOGOUT_CAPTION = "If you log out, Dungeon Recall will close.<br>Are you sure you want to log out now?"


class TestLogoutWarnings:
    """#108: Quit from inside a dungeon asks first, and the relog stalled on the question."""

    @pytest.mark.parametrize("caption", [DUNGEON_LOGOUT_CAPTION, DUNGEON_RECALL_LOGOUT_CAPTION])
    async def test_the_warning_is_confirmed_and_the_relog_carries_on(self, machine, games, caption):
        clients, (game,) = games({"quit_dialog": (caption, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks[-1] == MESSAGE_BOX_CENTER
        assert game.screen == "world"

    async def test_a_dismiss_only_dialog_fails_fast_as_a_refusal(self, machine, games):
        """A dialog offering no way on is the game saying no; waiting out the timeout says nothing more."""
        clients, (game,) = games({"quit_dialog": ("Wording nobody has cataloged", (MESSAGE_BOX_RIGHT,))})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert MESSAGE_BOX_CENTER not in game.clicks
        assert any("refused the logout" in msg for msg, _ in machine.logs)
        assert not any("never appeared" in msg for msg, _ in machine.logs)


DUNGEON_EXIT_CAPTION = (
    "If you leave a Dungeon you will lose all your progress in the Dungeon and will have to start over at the "
    "beginning.<br>Are you sure you want to leave now?"
)
FRIEND_BUSY_CAPTION = "Your friend is busy right now."


class TestDialogOverTheScreen:
    """#281: a modal swallows the spellbook click, so recovery's relog failed behind a dungeon exit prompt."""

    async def test_the_exit_prompt_is_cancelled_not_confirmed_and_the_relog_carries_on(self, machine, games):
        clients, (game,) = games({"over_world": (DUNGEON_EXIT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks[0] == MESSAGE_BOX_RIGHT
        assert MESSAGE_BOX_CENTER not in game.clicks[:2]
        assert game.clicks[1] == SPELLBOOK_BUTTON_PATH

    async def test_a_one_button_dialog_is_closed_with_its_center_button(self, machine, games):
        clients, (game,) = games({"over_world": (FRIEND_BUSY_CAPTION, (MESSAGE_BOX_CENTER,))})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks[0] == MESSAGE_BOX_CENTER

    async def test_a_dialog_nobody_cataloged_is_closed_too(self, machine, games):
        clients, (game,) = games({"over_world": ("Wording nobody has cataloged", (MESSAGE_BOX_RIGHT,))})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks[0] == MESSAGE_BOX_RIGHT

    async def test_a_dialog_that_opens_over_the_spellbook_is_closed_and_the_menu_reopened(self, machine, games):
        clients, (game,) = games({"dialog_on_open": (DUNGEON_EXIT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks[:3] == [SPELLBOOK_BUTTON_PATH, MESSAGE_BOX_RIGHT, SPELLBOOK_BUTTON_PATH]

    async def test_a_dialog_that_will_not_close_fails_naming_it_and_the_player_stays_in_the_world(self, machine, games):
        clients, (game,) = games(
            {"over_world": (DUNGEON_EXIT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT)), "stubborn": True}
        )
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert SPELLBOOK_BUTTON_PATH not in game.clicks
        assert any("would not close" in msg and "InstanceExit" in msg for msg, _ in machine.logs)
        assert machine.abandoned == []

    async def test_an_unknown_dialog_that_will_not_close_says_so_without_quoting_it(self, machine, games):
        clients, _ = games({"over_world": ("Wording nobody has cataloged", (MESSAGE_BOX_RIGHT,)), "stubborn": True})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert any("does not recognize" in msg for msg, _ in machine.logs)
        assert not any("nobody has cataloged" in msg for msg, _ in machine.logs)

    async def test_the_esc_route_closes_a_dialog_first_too(self, machine, games):
        clients, (game,) = games({"over_world": (DUNGEON_EXIT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))})
        assert await relog_node.log_out_and_in(machine, clients[0], in_battle=True) == relog_node.BACK
        assert game.clicks[0] == MESSAGE_BOX_RIGHT

    async def test_the_dialog_is_closed_for_each_player_that_has_one(self, machine, games):
        clients, (blocked, clear) = games(
            {"over_world": (DUNGEON_EXIT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))}, {}
        )
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert blocked.screen == clear.screen == "world"


class TestNpcDialogue:
    """The dialogue watcher skips a relogging player, and Quit clicked under dialogue did nothing
    until the player closed it by hand: dialogue a fight's end opened after the relog began."""

    async def test_dialogue_over_the_world_is_read_through_before_the_spellbook(self, machine, games):
        clients, (game,) = games({"dialogue": 3})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.clicks[:4] == [["SPACEBAR"]] * 3 + [SPELLBOOK_BUTTON_PATH]
        assert any("3 page(s) of dialogue" in msg for msg, _ in machine.logs)

    async def test_dialogue_that_comes_up_over_the_menu_is_read_through_and_quit_clicked_again(self, machine, games):
        clients, (game,) = games({"dialogue_on_settings": 2})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        quit_at = game.clicks.index(SETTINGS_QUIT_BUTTON_PATH)
        assert game.clicks[quit_at + 1 : quit_at + 3] == [["SPACEBAR"]] * 2
        assert game.clicks[quit_at + 3] == SETTINGS_QUIT_BUTTON_PATH
        assert any("dialogue came up over the menu" in msg for msg, _ in machine.logs)

    async def test_the_esc_route_reads_dialogue_through_first_too(self, machine, games):
        clients, (game,) = games({"dialogue": 1})
        assert await relog_node.log_out_and_in(machine, clients[0], in_battle=True) == relog_node.BACK
        assert game.clicks[0] == ["SPACEBAR"]

    async def test_dialogue_that_never_ends_fails_and_the_player_stays_in_the_world(self, machine, games):
        clients, (game,) = games({"dialogue": 1, "dialogue_stuck": True})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert SPELLBOOK_BUTTON_PATH not in game.clicks
        assert any("dialogue was still up" in msg for msg, _ in machine.logs)
        assert machine.abandoned == []


class TestCrownsShop:
    """#280: a shop a wishlist misclick left up kept the spellbook shut until the bot stopped."""

    async def test_a_shop_over_the_world_is_closed_with_esc_before_the_spellbook(self, machine, games):
        clients, (game,) = games({"shop": True})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.shop_escapes == 1
        assert game.clicks[0] == SPELLBOOK_BUTTON_PATH
        assert ("relog: closed the crowns shop over the menu", logging.INFO) in machine.logs

    async def test_a_shop_that_will_not_close_fails_and_the_player_stays_in_the_world(self, machine, games):
        clients, (game,) = games({"shop": True, "shop_stubborn": True})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert SPELLBOOK_BUTTON_PATH not in game.clicks
        assert ("relog: the crowns shop over the menu would not close", logging.WARNING) in machine.logs
        assert machine.abandoned == []

    async def test_a_shop_the_login_opened_is_closed(self, machine, games):
        clients, (game,) = games({"shop_on_login": True})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.shop_open is False
        assert ("relog: closed the crowns shop the login opened", logging.INFO) in machine.logs

    async def test_a_login_shop_that_shows_after_the_world_does_is_waited_for_and_closed(
        self, machine, games, monkeypatch
    ):
        """Read once, the moment the world was readable, this shop was missed."""
        # The fixture's 50 ms ceiling holds the shop's six reads only at a 1 ms timer tick;
        # on Windows' default 15.6 ms one, three fit and the shop was never seen. The wait
        # ends when the shop shows, so a wide ceiling costs this test nothing.
        monkeypatch.setattr(relog_node, "RELOG_SHOP_APPEAR_TIMEOUT", 2.0)
        clients, (game,) = games({"shop_on_login": True, "shop_login_lag": 5})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.shop_escapes == 1
        assert game.shop_open is False

    async def test_a_login_shop_that_stays_open_is_logged_but_the_relog_succeeds(self, machine, games):
        """The player is back either way; the shop costs the next node's clicks, not this relog."""
        clients, _ = games({"shop_on_login": True, "shop_stubborn": True})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert ("relog: the crowns shop the login opened would not close", logging.WARNING) in machine.logs

    async def test_no_esc_is_sent_without_a_shop(self, machine, games):
        """On a clear screen ESC opens the game menu."""
        clients, (game,) = games({})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.shop_escapes == 0


class TestFailurePaths:
    """Failures with the player still in the world: an ordinary FAILURE, no recovery."""

    async def test_quit_that_does_not_take_effect(self, machine, games, caplog):
        clients, (game,) = games({"reaches_char_select": False})
        with caplog.at_level(logging.WARNING):
            assert await relog_node.run(machine, clients, {}) == "FAILURE"
        quits = game.clicks.count(SETTINGS_QUIT_BUTTON_PATH)
        assert quits > 1  # clicked again every Safety Delay until the timeout
        assert any(
            f"character select never appeared after {quits} Quit click(s)" in msg and "still in the world" in msg
            for msg, _ in machine.logs
        )
        assert machine.abandoned == []

    async def test_one_failure_fails_the_node_for_the_group(self, machine, games):
        clients, (good, bad) = games({}, {"reaches_char_select": False})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert good.screen == "world"  # the healthy one still relogged

    async def test_a_spellbook_that_never_opens(self, machine, games, monkeypatch):
        clients, (game,) = games({})

        async def _never_visible(_client, _path):
            return False

        set_helper(monkeypatch, "is_visible_by_path", _never_visible)
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert any("spellbook did not open" in msg for msg, _ in machine.logs)


class TestInBattle:
    """Crash recovery logs a team out of a fight with Esc: the spellbook will not open in battle."""

    async def test_esc_opens_the_settings_page_and_the_player_comes_back(self, machine, games):
        (client,), (game,) = games({})
        assert await relog_node.log_out_and_in(machine, client, in_battle=True) == relog_node.BACK
        assert game.escapes == 1
        assert game.clicks == [SETTINGS_QUIT_BUTTON_PATH]  # never the spellbook
        assert game.screen == "world"

    async def test_the_dungeon_warning_is_confirmed_on_this_route_too(self, machine, games):
        (client,), (game,) = games({"quit_dialog": (DUNGEON_LOGOUT_CAPTION, (MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))})
        assert await relog_node.log_out_and_in(machine, client, in_battle=True) == relog_node.BACK
        assert MESSAGE_BOX_CENTER in game.clicks

    async def test_esc_that_opens_nothing_fails_with_the_player_still_in_the_world(self, machine, games):
        (client,), (game,) = games({"escape_opens": False})
        assert await relog_node.log_out_and_in(machine, client, in_battle=True) == relog_node.FAILED
        assert game.escapes == 2  # pressed again only once the first showed nothing
        assert game.clicks == []
        assert machine.abandoned == []

    async def test_past_quit_a_stuck_load_is_still_handed_to_recovery(self, machine, games):
        machine.recovers = True
        (client,), (_game,) = games({"hangs_loading": True})
        assert await relog_node.log_out_and_in(machine, client, in_battle=True) == relog_node.ABANDONED
        assert machine.abandoned


class TestRecoveryLease:
    """Every press of a relog, its clicks, Esc and Play, is made under RECOVERY (Stage 4 of #301)."""

    @staticmethod
    def _record(monkeypatch, presses: list) -> None:
        from bartleby.runtime.actions import node_helpers as core_helpers
        from bartleby.runtime.launcher import auto_select

        def held(target):
            lease = held_here(target)
            return (lease.owner, lease.detail) if lease else None

        click, escape, play = (
            core_helpers.click_by_path,
            auto_select.press_escape,
            auto_select.press_character_select_play,
        )

        async def _click(client, path):
            presses.append(("click", held(client)))
            return await click(client, path)

        async def _escape(hwnd):
            presses.append(("escape", held(hwnd)))
            await escape(hwnd)

        async def _play(hwnd):
            presses.append(("play", held(hwnd)))
            await play(hwnd)

        set_helper(monkeypatch, "click_by_path", _click)
        monkeypatch.setattr(auto_select, "press_escape", _escape)
        monkeypatch.setattr(auto_select, "press_character_select_play", _play)

    @pytest.mark.parametrize("in_battle", [False, True])
    async def test_every_press_is_made_under_the_relog_lease(self, machine, games, monkeypatch, in_battle):
        (client,), (_game,) = games({})
        presses: list = []
        self._record(monkeypatch, presses)

        assert await relog_node.log_out_and_in(machine, client, in_battle=in_battle) == relog_node.BACK

        kinds = {kind for kind, _ in presses}
        assert {"click", "play"} <= kinds
        assert in_battle == ("escape" in kinds)
        assert {holder for _, holder in presses} == {(Owner.RECOVERY, "relog")}
        assert machine.arbiter.holder(client) is None, "let go once the player is back"

    async def test_a_fight_casting_for_the_player_gives_it_up(self, machine, games):
        (client,), (_game,) = games({})
        casting = asyncio.Event()
        seen = []

        async def round_():
            try:
                async with machine.arbiter.acquire(client, Owner.COMBAT, detail="casting"):
                    casting.set()
                    await asyncio.sleep(10)
            except Preempted as lost:
                seen.append(lost.by)

        round_task = asyncio.create_task(round_())
        await casting.wait()
        assert await relog_node.log_out_and_in(machine, client, in_battle=True) == relog_node.BACK
        await round_task
        assert seen == [Owner.RECOVERY]


class TestPastQuit:
    """Past Quit, a player that cannot get back in is a crash: handed to recovery, and the node raises.

    The bug this came from: a player left character select and sat on its loading screen for
    good. The node waited out its whole deadline with health checks off, returned FAILURE,
    and the retry turned them off again, so nothing ever relaunched the client.
    """

    @pytest.mark.parametrize(
        ("game", "said"),
        [
            ({"hangs_loading": True}, "has been loading"),
            ({"crashes_loading": True}, "has been loading"),  # unreadable is the same hang
            ({"logout_hangs": True}, "character select never appeared"),
            ({"loads_in": False}, "did not load back in"),  # character select keeps coming back
        ],
        ids=["stuck-loading", "unreadable", "stuck-logging-out", "play-never-takes"],
    )
    async def test_the_player_is_handed_to_recovery(self, machine, games, game, said):
        machine.recovers = True
        clients, _ = games(game)
        with pytest.raises(ClientClosedError):
            await relog_node.run(machine, clients, {})
        ((client, reason),) = machine.abandoned
        assert client is clients[0]
        assert said in reason

    async def test_a_stuck_loading_screen_is_caught_well_before_the_overall_deadline(self, machine, games):
        machine.recovers = True
        clients, _ = games({"hangs_loading": True})
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(ClientClosedError):
            await relog_node.run(machine, clients, {})
        assert loop.time() - started < relog_node.RELOG_IN_GAME_TIMEOUT

    async def test_a_slow_load_under_the_limit_succeeds(self, machine, games):
        machine.recovers = True
        clients, (game,) = games({"load_seconds": relog_node.LOADING_SCREEN_TIMEOUT / 3})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert machine.abandoned == []

    async def test_time_at_character_select_is_not_loading(self, machine, games, monkeypatch):
        """A character select slow to take Play restarts nothing: only time off it counts."""
        monkeypatch.setattr(relog_node, "RELOG_IN_GAME_TIMEOUT", 2.0)
        machine.recovers = True
        clients, (game,) = games({"ignores_play_for": relog_node.LOADING_SCREEN_TIMEOUT * 2})
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert game.plays > 1
        assert machine.abandoned == []

    async def test_health_checks_stay_off_for_the_abandoned_player_only(self, machine, games):
        machine.recovers = True
        clients, (good, _bad) = games({}, {"hangs_loading": True})
        with pytest.raises(ClientClosedError):
            await relog_node.run(machine, clients, {})
        assert good.screen == "world"
        assert machine.health_checks_resumed == {clients[0].window_handle}
        assert machine.health_checks_suspended == {clients[1].window_handle}  # recovery's resume() clears it

    async def test_with_no_recovery_behind_the_run_it_is_a_failure(self, machine, games):
        """The node tester's case: nothing to hand to, so say why and fail as before."""
        clients, _ = games({"hangs_loading": True})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert any("relog: player has been loading" in msg for msg, _ in machine.logs)
        assert machine.health_checks_suspended == set()

    async def test_a_player_recovery_cannot_relaunch_leaves_the_stop_to_explain_itself(self, games):
        """abandon_client stopped the run with the reason; the node adds no second account of it."""

        class StoppingMachine(FakeMachine):
            def abandon_client(self, client, reason):
                super().abandon_client(client, reason)
                self.is_stopped = True
                return False

        machine = StoppingMachine()
        clients, _ = games({"hangs_loading": True})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert len(machine.abandoned) == 1
        assert not any("has been loading" in msg for msg, _ in machine.logs)


class TestHealthChecks:
    async def test_suspended_for_the_targets_and_restored_afterwards(self, machine, games):
        clients, _ = games({}, {})
        await relog_node.run(machine, clients, {})
        hwnds = {c.window_handle for c in clients}
        assert machine.health_checks_resumed == hwnds
        assert machine.health_checks_suspended == set()

    async def test_restored_even_when_the_relog_fails(self, machine, games):
        clients, _ = games({"loads_in": False})
        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert machine.health_checks_suspended == set()
        assert machine.health_checks_resumed == {clients[0].window_handle}

    async def test_only_the_selected_players_are_suspended(self, machine, games):
        clients, _ = games({}, {})
        await relog_node.run(machine, clients, {"relog_clients": [1]})
        assert machine.health_checks_resumed == {clients[0].window_handle}

    async def test_the_disconnect_dialog_watcher_stays_on(self, machine, games):
        """A disconnect modal is no part of a relog, and only a relaunch gets past it."""
        clients, _ = games({})
        await relog_node.run(machine, clients, {})
        assert machine.watching_disconnects is True


class TestHandedToRecoveryMidRelog:
    """The disconnect dialog watcher can close a client while the node is still working on it."""

    async def test_the_wait_for_character_select_ends_and_the_player_is_left_to_recovery(self, machine, games):
        (client,), _ = games({"reaches_char_select": False})  # Quit does nothing: the session is gone

        async def _watcher_recovers():
            await asyncio.sleep(0.02)
            machine.lost = {client.window_handle}

        asyncio.create_task(_watcher_recovers())
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(ClientClosedError):
            await relog_node.run(machine, [client], {})

        assert loop.time() - started < relog_node.RELOG_CHAR_SELECT_TIMEOUT
        assert machine.abandoned == []  # the watcher did it, so the node hands nothing over itself
        assert client.window_handle not in machine.health_checks_resumed

    async def test_a_read_that_raises_on_the_closed_client_is_an_abandon_not_an_error(self, machine, games):
        (client,), _ = games({})
        machine.lost = {client.window_handle}

        async def _closed(*_args):
            raise RuntimeError("process gone")

        with patch_helper("click_by_path", _closed):
            assert await relog_node.log_out_and_in(machine, client) == relog_node.ABANDONED


class TestRegrouping:
    async def test_the_group_is_re_formed_when_the_setting_is_on(self, machine, games, monkeypatch):
        clients, _ = games({}, {})
        settings = type("S", (), {"auto_group_players": True})()
        monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))

        called = {}

        async def _resolve(cs):
            return ["A", "B"]

        async def _form(cs, names, **kwargs):
            called["clients"] = cs
            return type("R", (), {"success": True, "summary": lambda self: "2 grouped"})()

        monkeypatch.setattr(relog_node.wizard_names, "resolve_names", _resolve)
        monkeypatch.setattr(relog_node.group_manager, "form_group", _form)

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert called["clients"] == clients

    async def test_a_failed_regroup_does_not_fail_the_node(self, machine, games, monkeypatch):
        clients, _ = games({}, {})
        settings = type("S", (), {"auto_group_players": True})()
        monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))

        async def _boom(*_args, **_kwargs):
            raise RuntimeError("friends list would not open")

        monkeypatch.setattr(relog_node.wizard_names, "resolve_names", _boom)

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert any("continues ungrouped" in msg for msg, _ in machine.logs)

    async def test_a_single_player_is_never_grouped(self, machine, games, monkeypatch):
        clients, _ = games({})
        settings = type("S", (), {"auto_group_players": True})()
        monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))

        async def _boom(*_args, **_kwargs):
            raise AssertionError("a group of one confers nothing")

        monkeypatch.setattr(relog_node.wizard_names, "resolve_names", _boom)
        assert await relog_node.run(machine, clients, {}) == "SUCCESS"


class TestFights:
    """Nobody is logged out mid-fight, and the group is not re-formed during one (#203).

    The node's route to Quit, the spellbook, will not open in battle, and the group survey opens
    the social window over the cards. The ambient combat watcher fights meanwhile; here a fight is just ``in_battle``.
    """

    async def test_a_fight_is_waited_out_before_anyone_logs_out(self, machine, games):
        clients, (game, other) = games({}, {})
        reads = []

        async def _in_battle():
            reads.append(list(game.clicks))
            return len(reads) <= 3

        clients[0].in_battle = _in_battle

        assert await relog_node.run(machine, clients, {"relog_clients": [2]}) == "SUCCESS"
        assert reads[:3] == [[], [], []]
        assert other.clicks[0] == SPELLBOOK_BUTTON_PATH
        assert any("before logging anyone out" in msg for msg, _ in machine.logs)

    async def test_a_fight_that_never_ends_fails_with_nobody_logged_out(self, machine, games, monkeypatch):
        monkeypatch.setattr(relog_node, "RELOG_FIGHT_TIMEOUT", 0.05)
        clients, (game,) = games({})
        clients[0].in_battle.return_value = True

        assert await relog_node.run(machine, clients, {}) == "FAILURE"
        assert game.clicks == []
        assert machine.health_checks_suspended == set()

    async def test_a_fight_found_on_logging_back_in_is_over_before_the_group_is_re_formed(
        self, machine, games, monkeypatch
    ):
        clients, (game, _other) = games({}, {})
        settings = type("S", (), {"auto_group_players": True})()
        monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))
        fight = {"reads": 0}

        async def _in_battle():
            # Pulled in beside a mob on arrival: in battle for a few reads once back in the world.
            if game.plays and game.screen == "world":
                fight["reads"] += 1
                return fight["reads"] <= 3
            return False

        clients[0].in_battle = _in_battle
        seen = {}

        async def _resolve(cs):
            return ["A", "B"]

        async def _form(cs, names, **kwargs):
            seen["reads"] = fight["reads"]
            return type("R", (), {"success": True, "summary": lambda self: "2 grouped"})()

        monkeypatch.setattr(relog_node.wizard_names, "resolve_names", _resolve)
        monkeypatch.setattr(relog_node.group_manager, "form_group", _form)

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert seen["reads"] > 3
        assert any("before re-forming the group" in msg for msg, _ in machine.logs)

    async def test_a_fight_after_logging_in_that_never_ends_leaves_the_group_unformed(
        self, machine, games, monkeypatch
    ):
        monkeypatch.setattr(relog_node, "RELOG_FIGHT_TIMEOUT", 0.05)
        clients, (game, _other) = games({}, {})
        settings = type("S", (), {"auto_group_players": True})()
        monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))

        async def _in_battle():
            return bool(game.plays) and game.screen == "world"

        async def _boom(*_args, **_kwargs):
            raise AssertionError("the group survey must not run mid-fight")

        clients[0].in_battle = _in_battle
        monkeypatch.setattr(relog_node.wizard_names, "resolve_names", _boom)

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert any("continues ungrouped" in msg for msg, _ in machine.logs)


class TestFreshLogins:
    """A player just logged in, by recovery or a relog, has nothing left for a relog to do."""

    async def test_a_freshly_logged_in_player_is_skipped_and_the_rest_relogged(self, machine, games):
        clients, (fresh, stale) = games({}, {})
        machine.note_logged_in([clients[0].window_handle])

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"

        assert fresh.clicks == []
        assert stale.clicks[-1] == SETTINGS_QUIT_BUTTON_PATH
        assert any("not relogging them" in msg for msg, _ in machine.logs)

    async def test_a_team_recovery_just_logged_in_is_not_logged_out_again(self, machine, games):
        clients, made = games({}, {}, {}, {})
        machine.note_logged_in([c.window_handle for c in clients])

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"

        assert all(game.clicks == [] and game.plays == 0 for game in made)
        assert machine.health_checks_suspended == set()

    async def test_a_player_back_from_a_relog_is_fresh(self, machine, games):
        (client,), _ = games({})
        assert await relog_node.log_out_and_in(machine, client) == relog_node.BACK
        assert machine.is_freshly_logged_in(client)

    async def test_a_player_still_in_the_world_after_a_failed_relog_is_not_fresh(self, machine, games):
        (client,), _ = games({"reaches_char_select": False})
        assert await relog_node.log_out_and_in(machine, client) == relog_node.FAILED
        assert not machine.is_freshly_logged_in(client)

    async def test_nobody_relogged_leaves_the_group_recovery_formed_alone(self, machine, games, monkeypatch):
        """Recovery regrouped the team it logged in; with nobody logged out, regrouping again only costs time."""
        clients, _ = games({}, {})
        settings = type("S", (), {"auto_group_players": True})()
        monkeypatch.setattr(relog_node.SettingsManager, "instance", staticmethod(lambda: settings))
        formed: list = []

        async def _form(cs, names, **kwargs):
            formed.append(cs)

        monkeypatch.setattr(relog_node.group_manager, "form_group", _form)
        machine.note_logged_in([c.window_handle for c in clients])

        assert await relog_node.run(machine, clients, {}) == "SUCCESS"
        assert formed == []


class TestDisconnected:
    """A client on "Connection Lost!" still reports its zone, so it once read as "still in the world"."""

    async def test_a_connection_lost_after_quit_is_handed_to_recovery_without_waiting(self, machine, games):
        machine.recovers = True
        (client,), _ = games({"disconnects": "on_quit"})
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(ClientClosedError):
            await relog_node.run(machine, [client], {})

        assert loop.time() - started < relog_node.RELOG_CHAR_SELECT_TIMEOUT
        ((abandoned, reason),) = machine.abandoned
        assert abandoned is client
        assert reason == "lost its connection to the game"

    async def test_one_already_disconnected_is_handed_over_before_opening_any_menu(self, machine, games):
        machine.recovers = True
        (client,), (game,) = games({"disconnects": "before"})

        assert await relog_node.log_out_and_in(machine, client) == relog_node.ABANDONED
        assert game.clicks == []

    async def test_with_no_recovery_behind_the_run_it_is_a_failure_that_says_why(self, machine, games):
        (client,), _ = games({"disconnects": "on_quit"})
        assert await relog_node.run(machine, [client], {}) == "FAILURE"
        assert any("lost its connection" in msg for msg, _ in machine.logs)
        assert not any("still in the world" in msg for msg, _ in machine.logs)


class TestRelogPacing:
    async def test_presses_of_one_kind_are_spaced_apart(self):
        pacing = relog_node.RelogPacing(delay=0.05)
        loop = asyncio.get_running_loop()
        times: list[float] = []

        async def press():
            await pacing.turn("quit")
            times.append(loop.time())

        await asyncio.gather(*[press() for _ in range(3)])

        gaps = [b - a for a, b in zip(times, times[1:])]
        assert all(gap >= 0.03 for gap in gaps)

    async def test_the_first_press_does_not_wait(self):
        pacing = relog_node.RelogPacing(delay=5.0)
        loop = asyncio.get_running_loop()
        started = loop.time()

        await pacing.turn("play")

        assert loop.time() - started < 1.0

    async def test_quit_and_play_keep_their_own_clocks(self):
        pacing = relog_node.RelogPacing(delay=5.0)
        loop = asyncio.get_running_loop()
        await pacing.turn("quit")
        started = loop.time()

        await pacing.turn("play")

        assert loop.time() - started < 1.0
