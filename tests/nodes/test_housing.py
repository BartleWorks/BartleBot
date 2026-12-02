"""Unit tests for bartlebot/nodes/housing.py.

The dangerous failure here is not a crash, it is a silent wrong answer: equipping a castle
for a wizard who deliberately has none, or restoring the wrong castle because the list
resorted. Both are changes to a real account that no error message would announce, so those
are the cases pinned hardest.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

from bartleby.runtime.actions import node_helpers as core_helpers

import bartlebot.nodes.housing as housing
import bartlebot.nodes.node_helpers as nh
from tests.conftest import FakeClient
from tests.node_helper_patches import patch_helper, set_helper

# A page of castles: row -> (name, equipped)
_TWO_CASTLES = {1: ("Arcanum Apartment", True), 2: ("Red Barn Farm", False)}
_NONE_EQUIPPED = {1: ("Arcanum Apartment", False), 2: ("Red Barn Farm", False)}


def _page(rows: dict[int, tuple[str, bool]], pages: list[dict] | None = None, lag: float = 0.0):
    """Patch the node_helpers reads that housing uses, backed by a fake castle list.

    `pages`, when given, is consumed one page per rightscroll click, so paging can be
    exercised without a game client. `lag` is how long a turned page takes to show.
    """
    remaining = list(pages or [])
    current = {"rows": rows, "spellbook": True}

    async def get_text(client, path):
        row = int(path[-1].removeprefix("Item_"))
        name, _ = current["rows"].get(row, ("", False))
        return name

    async def is_visible(client, path):
        if path == nh.DECK_CONFIGURATION_PATH:
            return current["spellbook"]
        if path[-1] == "fist":
            row = int(path[-2].removeprefix("Item_"))
            return current["rows"].get(row, ("", False))[1]
        if path[-1] == "rightscroll":
            return bool(remaining)
        return True  # tab / equip button present

    async def is_enabled(client, path):
        return True

    async def click(client, path):
        if path[-1] == "rightscroll" and remaining:
            turned = remaining.pop(0)
            if lag:
                asyncio.get_running_loop().call_later(lag, current.__setitem__, "rows", turned)
            else:
                current["rows"] = turned
        elif path == housing.BACKPACK_CLOSE_BUTTON_PATH:
            current["spellbook"] = False
        return True

    return (
        patch_helper("get_text_by_path", new=AsyncMock(side_effect=get_text)),
        patch_helper("is_visible_by_path", new=AsyncMock(side_effect=is_visible)),
        patch_helper("is_enabled_by_path", new=AsyncMock(side_effect=is_enabled)),
        patch_helper("click_by_path", new=AsyncMock(side_effect=click)),
    )


async def test_read_page_skips_empty_slots():
    """Rows 3-8 are empty slots reading '' — they are not castles."""
    text, visible, enabled, click = _page(_TWO_CASTLES)

    with text, visible, enabled, click:
        rows = await housing.read_page(FakeClient())

    assert rows == [(1, "Arcanum Apartment", True), (2, "Red Barn Farm", False)]


async def test_find_equipped_row_returns_the_row_with_the_fist():
    text, visible, enabled, click = _page(_TWO_CASTLES)

    with text, visible, enabled, click:
        assert await housing.find_equipped_row(FakeClient()) == (1, "Arcanum Apartment")


async def test_find_equipped_row_returns_none_when_nothing_is_equipped():
    """The case the whole fist indicator exists for — must NOT fall back to row 1."""
    text, visible, enabled, click = _page(_NONE_EQUIPPED)

    with text, visible, enabled, click:
        assert await housing.find_equipped_row(FakeClient()) is None


async def test_find_row_by_name_is_case_and_space_insensitive():
    text, visible, enabled, click = _page(_TWO_CASTLES)

    with text, visible, enabled, click:
        assert await housing.find_row_by_name(FakeClient(), "  red barn farm ") == 2


async def test_find_row_by_name_returns_none_when_absent():
    text, visible, enabled, click = _page(_TWO_CASTLES)

    with text, visible, enabled, click:
        assert await housing.find_row_by_name(FakeClient(), "Celestial Observatory") is None


async def test_find_row_by_name_pages_through_the_list():
    """A wizard with more than 8 castles has the one we want on a later page."""
    page2 = {1: ("Celestial Observatory", False)}
    text, visible, enabled, click = _page(_TWO_CASTLES, pages=[page2])

    with text, visible, enabled, click:
        assert await housing.find_row_by_name(FakeClient(), "Celestial Observatory") == 1


async def test_find_row_by_name_gives_up_rather_than_paging_forever(monkeypatch):
    """A rightscroll that stays clickable but never advances must not spin."""
    _fast_pages(monkeypatch)
    stuck = [dict(_TWO_CASTLES) for _ in range(housing.HOUSING_PAGE_MAX + 5)]
    text, visible, enabled, click = _page(_TWO_CASTLES, pages=stuck)

    with text, visible, enabled, click:
        assert await housing.find_row_by_name(FakeClient(), "Nowhere Manor", 0.01) is None


async def test_find_row_by_name_stops_at_the_page_cap_on_a_list_that_keeps_turning(caplog):
    endless = [{1: (f"Castle {n}", False)} for n in range(housing.HOUSING_PAGE_MAX + 5)]
    text, visible, enabled, click = _page(_TWO_CASTLES, pages=endless)

    with text, visible, enabled, click as c, caplog.at_level(logging.WARNING, logger=housing.logger.name):
        assert await housing.find_row_by_name(FakeClient(), "Nowhere Manor", 0.01) is None

    assert c.await_count == housing.HOUSING_PAGE_MAX
    assert "gave up looking for castle 'Nowhere Manor'" in caplog.text


async def test_unequip_returns_the_castle_name():
    text, visible, enabled, click = _page(_TWO_CASTLES)
    # The fist flips off once Equip_Item is clicked.
    flip = patch.object(housing, "_set_equipped", new=AsyncMock(return_value=True))
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=True))
    tab = patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=True))
    close = patch.object(housing, "close_page", new=AsyncMock())

    with text, visible, enabled, click, flip, opened, tab, close:
        assert await housing.unequip_castle(FakeClient(), 0.01) == "Arcanum Apartment"


async def test_unequip_returns_none_when_no_castle_is_equipped():
    """Nothing to do — and critically, Equip_Item must never be clicked here."""
    text, visible, enabled, click = _page(_NONE_EQUIPPED)
    flip = patch.object(housing, "_set_equipped", new=AsyncMock(return_value=True))
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=True))
    tab = patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=True))
    close = patch.object(housing, "close_page", new=AsyncMock())

    with text, visible, enabled, click, flip as f, opened, tab, close:
        assert await housing.unequip_castle(FakeClient(), 0.01) is None

    f.assert_not_awaited()


async def test_unequip_returns_none_when_the_page_will_not_open():
    """Falls back to the slow HOME path rather than pressing on blindly."""
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=False))

    with opened:
        assert await housing.unequip_castle(FakeClient(), 0.01) is None


async def test_unequip_closes_the_page_even_on_failure():
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=True))
    tab = patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=False))
    close = patch.object(housing, "close_page", new=AsyncMock())

    with opened, tab, close as c:
        await housing.unequip_castle(FakeClient(), 0.01)

    c.assert_awaited_once()


async def test_equip_castle_finds_it_after_the_list_resorted():
    """The castle moved rows while the page was shut; it is found by name, not position."""
    resorted = {1: ("Amber Estate", False), 2: ("Red Barn Farm", False)}
    text, visible, enabled, click = _page(resorted)
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=True))
    tab = patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=True))
    close = patch.object(housing, "close_page", new=AsyncMock())
    setter = patch.object(housing, "_set_equipped", new=AsyncMock(return_value=True))

    with text, visible, enabled, click, opened, tab, close, setter as s:
        assert await housing.equip_castle(FakeClient(), "Red Barn Farm", 0.01) is True

    assert s.await_args.args[1] == 2  # row 2, not the remembered row 1


async def test_equip_castle_fails_loudly_when_the_castle_is_gone():
    text, visible, enabled, click = _page(_NONE_EQUIPPED)
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=True))
    tab = patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=True))
    close = patch.object(housing, "close_page", new=AsyncMock())
    setter = patch.object(housing, "_set_equipped", new=AsyncMock(return_value=True))

    with text, visible, enabled, click, opened, tab, close, setter as s:
        assert await housing.equip_castle(FakeClient(), "Sold Last Week Manor", 0.01) is False

    s.assert_not_awaited()


async def test_set_equipped_is_a_noop_when_already_in_the_wanted_state():
    """Equip_Item is a toggle — clicking it when the state already matches would undo it."""
    text, visible, enabled, click = _page(_TWO_CASTLES)

    with text, visible, enabled, click as c:
        assert await housing._set_equipped(FakeClient(), 1, True) is True

    c.assert_not_awaited()


async def test_set_equipped_logs_when_it_skips_the_click(caplog):
    """The no-op is the one read nothing re-checks, so it has to leave a trace (#15)."""
    text, visible, enabled, click = _page(_TWO_CASTLES)
    client = FakeClient()

    with text, visible, enabled, click, caplog.at_level(logging.INFO, logger=housing.logger.name):
        await housing._set_equipped(client, 1, True)

    assert f"hwnd {client.window_handle}: castle row 1 already reads equipped" in caplog.text


async def test_set_equipped_reports_failure_when_the_icon_never_changes():
    """A click that did not land leaves the opposite state; saying it worked would be worse."""
    text, visible, enabled, click = _page(_TWO_CASTLES)

    with text, visible, enabled, click, patch.object(housing, "HOUSING_EQUIP_TIMEOUT", 0):
        # Row 1 is equipped and the fake never flips it, so asking to unequip must fail.
        assert await housing._set_equipped(FakeClient(), 1, False) is False


async def test_set_equipped_fails_without_clicking_equip_item_when_the_row_cannot_be_selected():
    """A row click that found the row missing or grayed selected nothing for the toggle to act on."""
    text, visible, enabled, _click = _page(_TWO_CASTLES)
    refused = patch_helper("click_by_path", new=AsyncMock(return_value=False))

    with text, visible, enabled, refused as c:
        assert await housing._set_equipped(FakeClient(), 2, True) is False

    assert [call.args[1] for call in c.await_args_list] == [housing.housing_castle_row_path(2)]


async def test_set_equipped_fails_when_equip_item_never_enables(monkeypatch):
    """Selecting the row is what ungrays Equip_Item; without it the toggle is never pressed."""
    _fast(monkeypatch)
    text, visible, _enabled, click = _page(_TWO_CASTLES)
    never = patch_helper("is_enabled_by_path", new=AsyncMock(return_value=False))

    with text, visible, never, click as c:
        assert await housing._set_equipped(FakeClient(), 2, True) is False

    assert all(call.args[1] != housing.HOUSING_EQUIP_BUTTON_PATH for call in c.await_args_list)


# ---------------------------------------------------------------------------
# Opening, closing and navigating the page
# ---------------------------------------------------------------------------


def _fast(monkeypatch):
    """Compress the waits housing reads, for the tests whose subject is giving up."""
    monkeypatch.setattr(housing, "TRIGGER_TIMEOUT", 0.01)
    monkeypatch.setattr(housing, "POLL_INTERVAL", 0.001)


def _spellbook(client, *, blocked_by_other_page: bool):
    """A fake spellbook: U opens the housing page unless another page already owns the window.

    ESC closes whatever page that was, after which U works. Every key press is recorded on
    ``client.send_key`` for the tests to read the order back.
    """
    state = {"open": False, "blocked": blocked_by_other_page}

    async def send_key(key, _seconds):
        if key == housing.Keycode.ESC:
            state["blocked"] = False
        elif key == housing.Keycode.U and not state["blocked"]:
            state["open"] = True

    async def is_visible(_client, path):
        return path == housing.HOUSING_CASTLES_TAB_PATH and state["open"]

    client.send_key.side_effect = send_key
    return patch_helper("is_visible_by_path", new=AsyncMock(side_effect=is_visible))


def _keys(client) -> list:
    return [call.args[0] for call in client.send_key.await_args_list]


async def test_open_page_presses_u():
    client = FakeClient()

    with _spellbook(client, blocked_by_other_page=False):
        assert await housing.open_page(client) is True

    assert _keys(client) == [housing.Keycode.U]


async def test_open_page_presses_nothing_when_already_open():
    client = FakeClient()

    with patch_helper("is_visible_by_path", new=AsyncMock(return_value=True)):
        assert await housing.open_page(client) is True

    client.send_key.assert_not_awaited()


async def test_open_page_backs_out_of_another_page_and_retries(monkeypatch):
    """U is swallowed while another spellbook page is up; ESC clears it, the next U works."""
    _fast(monkeypatch)
    client = FakeClient()

    with _spellbook(client, blocked_by_other_page=True):
        assert await housing.open_page(client) is True

    assert _keys(client) == [housing.Keycode.U, housing.Keycode.ESC, housing.Keycode.U]


async def test_open_page_gives_up_after_its_retries(monkeypatch):
    _fast(monkeypatch)
    client = FakeClient()

    with patch_helper("is_visible_by_path", new=AsyncMock(return_value=False)):
        assert await housing.open_page(client) is False

    assert _keys(client).count(housing.Keycode.U) == housing.HOUSING_OPEN_RETRIES


class _Spellbook:
    """The spellbook as close_page sees it: open until a close lands, after `dropped` are lost."""

    def __init__(self, *, close_enabled: bool = True, dropped: float = 0):
        self.close_enabled = close_enabled
        self.dropped = dropped
        self.open = True
        self.clicks: list = []

    async def _visible(self, _client, path):
        return path == nh.DECK_CONFIGURATION_PATH and self.open

    async def _enabled(self, _client, path):
        return self.close_enabled

    async def _click(self, _client, path):
        self.clicks.append(path)
        self._lands()
        return True

    async def _key(self, *_args):
        self._lands()

    def _lands(self):
        if self.dropped > 0:
            self.dropped -= 1
        else:
            self.open = False

    def patches(self, client):
        client.send_key.side_effect = self._key
        return (
            patch_helper("is_visible_by_path", new=AsyncMock(side_effect=self._visible)),
            patch_helper("is_enabled_by_path", new=AsyncMock(side_effect=self._enabled)),
            patch_helper("click_by_path", new=AsyncMock(side_effect=self._click)),
        )


def _fast_close(monkeypatch):
    set_helper(monkeypatch, "WINDOW_CLOSE_RETRY_INTERVAL", 0.01)
    set_helper(monkeypatch, "WINDOW_CLOSE_CONFIRM_INTERVAL", 0.001)
    set_helper(monkeypatch, "WINDOW_CLOSE_TIMEOUT", 0.5)


async def test_close_page_clicks_the_close_button_when_there_is_one(monkeypatch):
    _fast_close(monkeypatch)
    client = FakeClient()
    book = _Spellbook()
    visible, enabled, click = book.patches(client)

    with visible, enabled, click:
        await housing.close_page(client)

    assert book.clicks == [housing.BACKPACK_CLOSE_BUTTON_PATH]
    assert not book.open
    client.send_key.assert_not_awaited()


async def test_close_page_clicks_again_when_a_click_is_dropped(monkeypatch):
    _fast_close(monkeypatch)
    client = FakeClient()
    book = _Spellbook(dropped=2)
    visible, enabled, click = book.patches(client)

    with visible, enabled, click:
        await housing.close_page(client)

    assert book.clicks == [housing.BACKPACK_CLOSE_BUTTON_PATH] * 3
    assert not book.open


async def test_close_page_falls_back_to_esc(monkeypatch):
    _fast_close(monkeypatch)
    client = FakeClient()
    book = _Spellbook(close_enabled=False)
    visible, enabled, click = book.patches(client)

    with visible, enabled, click:
        await housing.close_page(client)

    assert book.clicks == []
    assert _keys(client) == [housing.Keycode.ESC]
    assert not book.open


async def test_close_page_warns_and_returns_when_the_page_stays_open(monkeypatch, caplog):
    """Callers check where they ended up themselves, so a stuck page is a warning, not a raise."""
    _fast_close(monkeypatch)
    client = FakeClient()
    book = _Spellbook(dropped=float("inf"))
    visible, enabled, click = book.patches(client)

    with visible, enabled, click, caplog.at_level(logging.WARNING):
        await housing.close_page(client)

    assert book.open
    assert any("still open" in r.getMessage() for r in caplog.records)


class _CastlesTab:
    """The Castles tab as select_castles_tab sees it.

    The first `dropped` clicks are lost, as one sent while the page is still opening can be.
    A click that lands shows Equip_Item `slow` seconds later, as the tab has taken 6 to 8 s to.
    """

    def __init__(self, *, dropped: float = 0, slow: float = 0.0):
        self.dropped = dropped
        self.slow = slow
        self.shows_at: float | None = None
        self.clicks = 0

    async def _visible(self, _client, path):
        now = asyncio.get_running_loop().time()
        return path == housing.HOUSING_EQUIP_BUTTON_PATH and self.shows_at is not None and now >= self.shows_at

    async def _click(self, _client, path):
        assert path == housing.HOUSING_CASTLES_TAB_PATH
        self.clicks += 1
        if self.dropped > 0:
            self.dropped -= 1
        elif self.shows_at is None:
            self.shows_at = asyncio.get_running_loop().time() + self.slow
        return True

    def patches(self):
        return (
            patch_helper("is_visible_by_path", new=AsyncMock(side_effect=self._visible)),
            patch_helper("click_by_path", new=AsyncMock(side_effect=self._click)),
        )


def _fast_tab(monkeypatch, timeout: float = 0.5):
    """A short tab ceiling, and a TRIGGER_TIMEOUT far below it, which the tab must not use."""
    _fast(monkeypatch)
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(housing, "HOUSING_TAB_TIMEOUT", timeout)


async def test_select_castles_tab_clicks_once_when_the_click_lands(monkeypatch):
    _fast_tab(monkeypatch)
    tab = _CastlesTab()
    visible, clicked = tab.patches()

    with visible, clicked:
        assert await housing.select_castles_tab(FakeClient(), 0.05) is True

    assert tab.clicks == 1


async def test_select_castles_tab_clicks_again_after_the_interval_when_a_click_is_dropped(monkeypatch):
    """A click sent while the page is still opening can be lost; one click used to fail the unequip."""
    _fast_tab(monkeypatch)
    tab = _CastlesTab(dropped=2)
    visible, clicked = tab.patches()

    with visible, clicked:
        assert await housing.select_castles_tab(FakeClient(), 0.02) is True

    assert tab.clicks == 3


async def test_select_castles_tab_waits_out_a_slow_tab_past_the_trigger_timeout(monkeypatch):
    """The tab has taken 8 s against the 10 s TRIGGER_TIMEOUT it used to be given."""
    _fast_tab(monkeypatch)
    tab = _CastlesTab(slow=0.1)
    visible, clicked = tab.patches()

    with visible, clicked:
        assert await housing.select_castles_tab(FakeClient(), 0.02) is True


async def test_select_castles_tab_logs_how_long_the_tab_took(monkeypatch, caplog):
    """The log tells a dropped click (several clicks) from a slow tab (one click, a long wait)."""
    _fast_tab(monkeypatch)
    tab = _CastlesTab(dropped=1)
    visible, clicked = tab.patches()
    client = FakeClient()

    with visible, clicked, caplog.at_level(logging.DEBUG, logger=core_helpers.logger.name):
        await housing.select_castles_tab(client, 0.02)

    tab = "/".join(housing.HOUSING_CASTLES_TAB_PATH)
    assert f"hwnd {client.window_handle}: click on {tab} took effect" in caplog.text
    assert "after 2 send(s)" in caplog.text


async def test_select_castles_tab_does_not_click_when_already_there():
    visible = patch_helper("is_visible_by_path", new=AsyncMock(return_value=True))
    clicked = patch_helper("click_by_path", new=AsyncMock(return_value=True))

    with visible, clicked as c:
        assert await housing.select_castles_tab(FakeClient(), 0.01) is True

    c.assert_not_awaited()


async def test_select_castles_tab_gives_up_at_its_ceiling_and_says_how_many_clicks_went(monkeypatch, caplog):
    _fast_tab(monkeypatch, timeout=0.1)
    visible = patch_helper("is_visible_by_path", new=AsyncMock(return_value=False))
    clicked = patch_helper("click_by_path", new=AsyncMock(side_effect=[False] + [True] * 100))

    with visible, clicked as c, caplog.at_level(logging.WARNING, logger=core_helpers.logger.name):
        assert await housing.select_castles_tab(FakeClient(), 0.02) is False

    assert c.await_count > 1
    assert f"{c.await_count - 1} of {c.await_count} clicks sent" in caplog.text


async def test_find_equipped_row_pages_to_a_later_castle():
    """The equipped castle of a wizard with more than 8 is on a later page."""
    page2 = {1: ("Celestial Observatory", True)}
    text, visible, enabled, click = _page(_NONE_EQUIPPED, pages=[page2])

    with text, visible, enabled, click:
        assert await housing.find_equipped_row(FakeClient()) == (1, "Celestial Observatory")


async def test_find_equipped_row_gives_up_rather_than_paging_forever(monkeypatch):
    _fast_pages(monkeypatch)
    stuck = [dict(_NONE_EQUIPPED) for _ in range(housing.HOUSING_PAGE_MAX + 5)]
    text, visible, enabled, click = _page(_NONE_EQUIPPED, pages=stuck)

    with text, visible, enabled, click:
        assert await housing.find_equipped_row(FakeClient(), 0.01) is None


async def test_find_equipped_row_waits_for_a_slow_page_instead_of_reading_the_old_one_again(monkeypatch):
    """Read back at once, the first page was read twice and the castle on the second missed."""
    _fast_pages(monkeypatch, timeout=1.0)
    page2 = {1: ("Celestial Observatory", True)}
    text, visible, enabled, click = _page(_NONE_EQUIPPED, pages=[page2], lag=0.05)

    with text, visible, enabled, click as c:
        assert await housing.find_equipped_row(FakeClient(), 1.0) == (1, "Celestial Observatory")

    assert c.await_count == 1  # waited for the page, never clicked on top of it


async def test_next_page_stops_at_a_grayed_scroll_button():
    """A visible but grayed rightscroll is the last page; clicking it would not advance."""
    visible = patch_helper("is_visible_by_path", new=AsyncMock(return_value=True))
    enabled = patch_helper("is_enabled_by_path", new=AsyncMock(return_value=False))
    clicked = patch_helper("click_by_path", new=AsyncMock(return_value=True))

    with visible, enabled, clicked as c:
        assert await housing._next_page(FakeClient(), 0.01) is False

    c.assert_not_awaited()


def _fast_pages(monkeypatch, timeout: float = 0.1):
    """A short ceiling on a page turn, and the helpers' polls compressed to match."""
    monkeypatch.setattr(housing, "TRIGGER_TIMEOUT", timeout)
    monkeypatch.setattr(housing, "POLL_INTERVAL", 0.001)
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)


class _Arrow:
    """The castle list's right arrow as _next_page sees it.

    The first `dropped` clicks are lost. One that lands shows the next page `slow` seconds
    later, its first row reading blank meanwhile when `blank_while_turning`.
    """

    def __init__(self, *, dropped: float = 0, slow: float = 0.0, blank_while_turning: bool = False):
        self.dropped = dropped
        self.slow = slow
        self.blank_while_turning = blank_while_turning
        self.turns_at: float | None = None
        self.clicks = 0

    async def _text(self, _client, path):
        assert path == housing.housing_castle_row_path(1)
        if self.turns_at is None:
            return "Arcanum Apartment"
        if asyncio.get_running_loop().time() >= self.turns_at:
            return "Celestial Observatory"
        return "" if self.blank_while_turning else "Arcanum Apartment"

    async def _click(self, _client, path):
        assert path == housing.HOUSING_SCROLL_RIGHT_PATH
        self.clicks += 1
        if self.dropped > 0:
            self.dropped -= 1
        elif self.turns_at is None:
            self.turns_at = asyncio.get_running_loop().time() + self.slow
        return True

    def patches(self):
        return (
            patch_helper("get_text_by_path", new=AsyncMock(side_effect=self._text)),
            patch_helper("is_visible_by_path", new=AsyncMock(return_value=True)),
            patch_helper("is_enabled_by_path", new=AsyncMock(return_value=True)),
            patch_helper("click_by_path", new=AsyncMock(side_effect=self._click)),
        )


async def test_next_page_clicks_once_when_the_click_lands(monkeypatch):
    _fast_pages(monkeypatch)
    arrow = _Arrow()
    text, visible, enabled, click = arrow.patches()

    with text, visible, enabled, click:
        assert await housing._next_page(FakeClient(), 0.02) is True

    assert arrow.clicks == 1


async def test_next_page_clicks_again_when_a_click_is_dropped(monkeypatch):
    _fast_pages(monkeypatch, timeout=0.5)
    arrow = _Arrow(dropped=2)
    text, visible, enabled, click = arrow.patches()

    with text, visible, enabled, click:
        assert await housing._next_page(FakeClient(), 0.02) is True

    assert arrow.clicks == 3


async def test_next_page_waits_out_a_slow_page_without_a_second_click(monkeypatch):
    """A second click on a turn that landed late would turn two pages and skip one."""
    _fast_pages(monkeypatch, timeout=1.0)
    arrow = _Arrow(slow=0.05)
    text, visible, enabled, click = arrow.patches()

    with text, visible, enabled, click:
        assert await housing._next_page(FakeClient(), 0.5) is True

    assert arrow.clicks == 1


async def test_next_page_never_clicks_again_while_the_page_is_drawing(monkeypatch):
    """A blank first row is a click that landed, however long the page takes past the interval."""
    _fast_pages(monkeypatch, timeout=0.5)
    arrow = _Arrow(slow=0.1, blank_while_turning=True)
    text, visible, enabled, click = arrow.patches()

    with text, visible, enabled, click:
        assert await housing._next_page(FakeClient(), 0.01) is True

    assert arrow.clicks == 1


async def test_next_page_gives_up_at_its_ceiling_and_says_where_it_stuck(monkeypatch, caplog):
    _fast_pages(monkeypatch)
    arrow = _Arrow(dropped=float("inf"))
    text, visible, enabled, click = arrow.patches()
    client = FakeClient()

    with text, visible, enabled, click, caplog.at_level(logging.WARNING, logger=housing.logger.name):
        assert await housing._next_page(client, 0.02) is False

    assert arrow.clicks > 1
    stuck = f"hwnd {client.window_handle}: the castle list never turned past the page starting 'Arcanum Apartment'"
    assert stuck in caplog.text


# ---------------------------------------------------------------------------
# Unequip / equip failure paths
# ---------------------------------------------------------------------------


def _opened_on_castles():
    return (
        patch.object(housing, "open_page", new=AsyncMock(return_value=True)),
        patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=True)),
        patch.object(housing, "close_page", new=AsyncMock()),
    )


async def test_unequip_returns_none_when_the_toggle_does_not_take():
    """None sends the caller down the slow HOME path; a name here would be "restored" later."""
    text, visible, enabled, click = _page(_TWO_CASTLES)
    opened, tab, close = _opened_on_castles()
    setter = patch.object(housing, "_set_equipped", new=AsyncMock(return_value=False))

    with text, visible, enabled, click, opened, tab, close as c, setter:
        assert await housing.unequip_castle(FakeClient(), 0.01) is None

    c.assert_awaited_once()


async def test_equip_castle_fails_when_the_page_will_not_open():
    opened = patch.object(housing, "open_page", new=AsyncMock(return_value=False))
    close = patch.object(housing, "close_page", new=AsyncMock())

    with opened, close as c:
        assert await housing.equip_castle(FakeClient(), "Red Barn Farm", 0.01) is False

    c.assert_not_awaited()  # nothing was opened, so there is nothing to close


async def test_equip_castle_fails_and_closes_when_the_tab_will_not_show():
    opened, _tab, close = _opened_on_castles()
    tab = patch.object(housing, "select_castles_tab", new=AsyncMock(return_value=False))

    with opened, tab, close as c:
        assert await housing.equip_castle(FakeClient(), "Red Barn Farm", 0.01) is False

    c.assert_awaited_once()


async def test_equip_castle_fails_and_closes_when_the_toggle_does_not_take(caplog):
    """The user's castle stays off here, so the failure has to be reported, not swallowed."""
    text, visible, enabled, click = _page(_NONE_EQUIPPED)
    opened, tab, close = _opened_on_castles()
    setter = patch.object(housing, "_set_equipped", new=AsyncMock(return_value=False))

    with text, visible, enabled, click, opened, tab, close as c, setter:
        with caplog.at_level(logging.WARNING, logger=housing.logger.name):
            assert await housing.equip_castle(FakeClient(), "Red Barn Farm", 0.01) is False

    c.assert_awaited_once()
    assert "could not re-equip castle 'Red Barn Farm'" in caplog.text
