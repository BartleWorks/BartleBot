"""Unit tests for the quicksell node."""

import asyncio
import logging
import math
from contextlib import contextmanager
from typing import NamedTuple
from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.clients import game_keys
from bartleby.runtime.game.key_bindings import GameAction
from bartleby.runtime.paths import (
    BACKPACK_PAGE_PATH,
    JEWEL_INVENTORY_SPACE_PATH,
    QUICKSELL_ALL_BUTTON_PATH,
    QUICKSELL_ALL_TAB_PATH,
    QUICKSELL_CLOSE_BUTTON_PATH,
    QUICKSELL_CONFIRM_SELL_PATH,
    QUICKSELL_JEWEL_OPEN_PATH,
    QUICKSELL_NEXT_PAGE_PATH,
    QUICKSELL_PET_TAB_PATH,
    QUICKSELL_SELL_BUTTON_PATH,
    QUICKSELL_SHOP_PATH,
    quicksell_item_checkbox_path,
    quicksell_item_title_path,
)

import bartlebot.nodes.utility.quicksell as qs
from bartlebot.bot.schema import BotConfig, BotOptionModel
from bartlebot.nodes import node_helpers
from bartlebot.settings_manager import SettingsManager
from tests.conftest import FakeClient, FakeMachine
from tests.node_helper_patches import patch_helper, set_helper


def _machine(safety_delay: float | None = None, **options) -> FakeMachine:
    """A FakeMachine answering quicksell's options by their user-facing names.

    Quicksell reads bot options rather than params now, so a test says what the
    *bot* is set to do rather than what one node's params hold. The keyword
    arguments are the internal keys the pure helpers speak; this maps them across.
    Quicksell is on unless a test says otherwise, since it is off by default (#262)
    and a node that sells nothing has nothing to test.
    """
    answers: dict = {}
    for key, value in ({"enabled": True} | options).items():
        if key == "keep_list":
            answers[qs.OPTION_KEEP_LIST] = value
        elif key == "enabled":
            answers[qs.OPTION_ENABLED] = value
        else:
            answers[qs.SELL_FLAG_OPTIONS[key]] = value
    if safety_delay is not None:
        answers["Safety Delay"] = safety_delay
    return FakeMachine(options=answers)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """Every ceiling and poll short, so a test that gives up does so in about a second.

    Not shorter: at 0.3 s, two clients' sales under a parallel run's load overran a ceiling.
    """
    set_helper(monkeypatch, "POLL_INTERVAL", 0.001)
    set_helper(monkeypatch, "WINDOW_CLOSE_RETRY_INTERVAL", 0.01)
    set_helper(monkeypatch, "WINDOW_CLOSE_CONFIRM_INTERVAL", 0.001)
    set_helper(monkeypatch, "WINDOW_CLOSE_TIMEOUT", 0.3)
    monkeypatch.setattr(qs, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(qs, "BACKPACK_OPEN_TIMEOUT", 1.0)
    monkeypatch.setattr(qs, "SHOP_OPEN_TIMEOUT", 1.0)
    monkeypatch.setattr(qs, "TRIGGER_TIMEOUT", 1.0)
    monkeypatch.setattr(qs, "QUICKSELL_COMPLETE_TIMEOUT", 1.5)


# The captions a real sale showed, as the client read them.
_CROWNS = "<center>You are selling 3 Crowns Items. Are you sure you want to sell these Crowns Items?</center>"
_PET = "<center>You are selling a Pet. Are you sure you want to sell a Pet?</center>"
_GOLD = (
    "<center>You are close to the gold limit! <br>13534 gold from this sale will be lost! <br><br>"
    "Are you sure that you want to SELL for 19221 gold?</center>"
)
_INCLUDE_CROWNS = "Would you like to include Crowns Items in the selected items?"
# Something no sale raises, standing in for an invitation that arrives mid-sale.
_STRANGER = "<center>Someone has invited you to be their friend.</center>"


class _Item(NamedTuple):
    name: str
    kind: str = "other"  # "pet" and "jewel" have tabs of their own


def _items(*names: str, kind: str = "other") -> list[_Item]:
    return [_Item(name, kind) for name in names]


class _Game:
    """One client's spellbook and quicksell window, as the node can see and drive them.

    The keys and clicks change what shows, as in the game: B and Y are toggles, Select All
    clears a tab whose items are all checked and checks them all otherwise, a checkbox
    toggles its row, the arrow turns a page. Sell is enabled while anything is checked. The
    shop opens on the jewel tab unless ``opens_on`` says otherwise.

    The list's page number reads "2/5" unless ``page_label`` is False, as it would if its
    path were wrong. ``dropped`` maps a path (or a GameAction) to how many of its sends the game loses before
    one lands; ``slow`` to how many seconds a landed one takes to show. ``sold`` is what the
    sale sold, None until one has finished.
    """

    def __init__(
        self,
        items: list[_Item] = (),
        *,
        inventory: tuple[int, int] = (100, 100),
        jewels: tuple[int, int] | None = (0, 100),
        opens_on: str = "jewel",
        dialogs: tuple[str, ...] = (),
        include_crowns_question: bool = False,
        confirm_appears: bool = True,
        page_label: bool = True,
        dropped: dict | None = None,
        slow: dict | None = None,
    ):
        self.client = FakeClient()
        self.client.backpack_space.return_value = inventory
        self.items = list(items) or _items("Common Boots")
        self.jewels = jewels
        self.opens_on = opens_on
        self.pending_dialogs = list(dialogs)
        self.include_crowns_question = include_crowns_question
        self.confirm_appears = confirm_appears
        self.page_label = page_label
        self.dropped = {self._key(k): v for k, v in (dropped or {}).items()}
        self.slow = {self._key(k): v for k, v in (slow or {}).items()}

        self.spellbook_open = False
        self.page: str | None = None
        self.shop_open = False
        self.tab = opens_on
        self.page_no = 0
        self.checked: set[int] = set()
        self.confirm_open = False
        self.selling = False
        self.dialogs: list[str] = []
        self.sold: list[str] | None = None
        self.sends: list = []  # every click's path and every key's action, in order

    @staticmethod
    def _key(what):
        return what if isinstance(what, GameAction) else tuple(what)

    # -- what the node reads ------------------------------------------------------------

    def _listed(self, tab: str | None = None) -> list[int]:
        tab = tab or self.tab
        # A locked item is not listed at all.
        return [i for i, item in enumerate(self.items) if item.kind != "locked" and (tab == "all" or item.kind == tab)]

    def _pages(self) -> int:
        return max(1, math.ceil(len(self._listed()) / qs._ROWS_PER_PAGE))

    def _rows(self) -> list[int]:
        start = self.page_no * qs._ROWS_PER_PAGE
        return self._listed()[start : start + qs._ROWS_PER_PAGE]

    def visible(self, path) -> bool:
        if path == node_helpers.DECK_CONFIGURATION_PATH:
            return self.spellbook_open
        if path == BACKPACK_PAGE_PATH:
            return self.page == "inventory"
        if path == qs._JEWEL_PAGE_PATH:
            return self.page == "jewel"
        if path == QUICKSELL_SHOP_PATH:
            return self.shop_open
        if path == qs._CONFIRM_WINDOW_PATH:
            return self.confirm_open
        if path in (qs.MESSAGE_BOX_CENTER, qs.MESSAGE_BOX_RIGHT):
            return bool(self.dialogs)
        if path == qs.MESSAGE_BOX_LEFT:
            return False
        if path == qs.BACKPACK_CLOSE_BUTTON_PATH:
            return self.spellbook_open and not self.shop_open
        return True

    def enabled(self, path) -> bool:
        if path == QUICKSELL_SELL_BUTTON_PATH:
            return self.shop_open and bool(self.checked)
        if path == QUICKSELL_NEXT_PAGE_PATH:
            return self.page_no < self._pages() - 1
        return True

    def text(self, path) -> str:
        if path == node_helpers.MESSAGE_BOX_CAPTION_PATH:
            return self.dialogs[0] if self.dialogs else ""
        if path == JEWEL_INVENTORY_SPACE_PATH:
            return "" if self.jewels is None else f"<center>{self.jewels[0]}/{self.jewels[1]}"
        if path == qs._PAGE_NUMBER_PATH:
            return f"<center>{self.page_no + 1}/{self._pages()}</center>" if self.shop_open and self.page_label else ""
        for row in range(qs._ROWS_PER_PAGE):
            if path == quicksell_item_title_path(row):
                rows = self._rows()
                return self.items[rows[row]].name if self.shop_open and row < len(rows) else ""
        return ""

    # -- what the node sends --------------------------------------------------------------

    def _send(self, what, effect) -> None:
        self.sends.append(list(what) if isinstance(what, list) else what)
        key = self._key(what)
        if self.dropped.get(key, 0) > 0:
            self.dropped[key] -= 1
            return
        if self.slow.get(key):
            asyncio.get_running_loop().call_later(self.slow[key], effect)
        else:
            effect()

    def press(self, action) -> None:
        page = {GameAction.BACKPACK: "inventory", GameAction.JEWELS: "jewel"}[action]

        def toggle():
            if self.spellbook_open and self.page == page:
                self.spellbook_open = False
            else:
                self.spellbook_open, self.page = True, page

        self._send(action, toggle)

    def click(self, path) -> bool:
        self._send(path, lambda: self._clicked(path))
        return True

    def _clicked(self, path) -> None:
        if path == QUICKSELL_JEWEL_OPEN_PATH:
            if self.spellbook_open and self.page == "jewel" and not self.shop_open:
                self.shop_open, self.tab, self.page_no = True, self.opens_on, 0
        elif path in (QUICKSELL_ALL_TAB_PATH, QUICKSELL_PET_TAB_PATH):
            if self.shop_open:
                self.tab, self.page_no = ("all" if path == QUICKSELL_ALL_TAB_PATH else "pet"), 0
        elif path == QUICKSELL_ALL_BUTTON_PATH:
            listed = set(self._listed())
            self.checked = self.checked - listed if listed and listed <= self.checked else self.checked | listed
            if self.include_crowns_question:
                self.include_crowns_question = False
                self.dialogs.append(_INCLUDE_CROWNS)
        elif path == QUICKSELL_NEXT_PAGE_PATH:
            self.page_no = min(self.page_no + 1, self._pages() - 1)
        elif path == QUICKSELL_SELL_BUTTON_PATH:
            self.confirm_open = self.confirm_appears and bool(self.checked)
        elif path == QUICKSELL_CONFIRM_SELL_PATH:
            if self.confirm_open:
                self.confirm_open, self.selling = False, True
                pets = any(self.items[i].kind == "pet" for i in self.checked)
                self.dialogs.extend(self.pending_dialogs + ([_PET] if pets else []))
                self._finish_if_answered()
        elif path == qs.MESSAGE_BOX_CENTER and self.dialogs:
            self.dialogs.pop(0)
            self._finish_if_answered()
        elif path == qs.MESSAGE_BOX_RIGHT and self.dialogs:
            if self.selling and self.dialogs[0] != _STRANGER:
                # No on any of the sale's questions cancels the whole sale.
                self.dialogs.clear()
                self.selling = False
            else:
                self.dialogs.pop(0)
                self._finish_if_answered()
        elif path == QUICKSELL_CLOSE_BUTTON_PATH:
            self.shop_open = self.confirm_open = False
        elif path == qs.BACKPACK_CLOSE_BUTTON_PATH:
            if not self.shop_open:
                self.spellbook_open = False
        else:
            for row in range(qs._ROWS_PER_PAGE):
                if path == quicksell_item_checkbox_path(row) and row < len(self._rows()):
                    self.checked ^= {self._rows()[row]}

    def _finish_if_answered(self) -> None:
        if self.selling and not self.dialogs:
            self.sold = [self.items[i].name for i in sorted(self.checked)]
            self.selling, self.shop_open, self.checked = False, False, set()

    # -- reading the record ---------------------------------------------------------------

    def count(self, what) -> int:
        what = list(what) if isinstance(what, (list, tuple)) else what
        return sum(1 for s in self.sends if s == what)

    def sends_after(self, what) -> list:
        what = list(what) if isinstance(what, (list, tuple)) else what
        return self.sends[self.sends.index(what) + 1 :]

    async def run(self, machine=None) -> str:
        with _playing(self):
            return await qs.run(machine or _machine(), [self.client], {})


@contextmanager
def _playing(*games: _Game):
    """Route every read, click and key press to the game whose client it is aimed at."""
    by_client = {id(g.client): g for g in games}

    def game(client) -> _Game:
        return by_client[id(client)]

    async def visible(client, path):
        return game(client).visible(path)

    async def enabled(client, path):
        return game(client).enabled(path)

    async def text(client, path):
        return game(client).text(path)

    async def click(client, path):
        return game(client).click(path)

    async def press(client, action, _seconds=0):
        game(client).press(action)

    with (
        patch_helper("is_visible_by_path", new=AsyncMock(side_effect=visible)),
        patch_helper("is_enabled_by_path", new=AsyncMock(side_effect=enabled)),
        patch_helper("get_text_by_path", new=AsyncMock(side_effect=text)),
        patch_helper("click_by_path", new=AsyncMock(side_effect=click)),
        patch.object(game_keys, "press", new=AsyncMock(side_effect=press)),
    ):
        yield


def _warned(machine, text: str) -> bool:
    return any(level == logging.WARNING and text in msg for msg, level in machine.logs)


def _many(stem: str, count: int, kind: str = "other") -> list[_Item]:
    return [_Item(f"{stem} {n}", kind) for n in range(1, count + 1)]


# ---------------------------------------------------------------------------
# Whether to sell at all
# ---------------------------------------------------------------------------


async def test_returns_success_when_neither_backpack_full():
    """Both backpacks have space → no quicksell UI opened, returns SUCCESS."""
    game = _Game(inventory=(50, 100), jewels=(0, 100))

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_JEWEL_OPEN_PATH) == 0
    assert not game.spellbook_open


async def test_quicksells_when_main_backpack_full():
    game = _Game(_items("Common Boots", "Old Hat"), inventory=(100, 100), jewels=(0, 100))

    assert await game.run() == "SUCCESS"

    assert game.sold == ["Common Boots", "Old Hat"]
    assert not game.spellbook_open


async def test_quicksells_when_jewel_full():
    game = _Game(_items("Amber", kind="jewel"), inventory=(50, 100), jewels=(100, 100))

    assert await game.run() == "SUCCESS"

    assert game.sold == ["Amber"]


async def test_quicksells_once_when_both_full():
    game = _Game(inventory=(100, 100), jewels=(100, 100))

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_JEWEL_OPEN_PATH) == 1


async def test_an_unreadable_jewel_pouch_is_not_full():
    game = _Game(inventory=(50, 100), jewels=None)

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_JEWEL_OPEN_PATH) == 0


async def test_jewel_space_parses_the_pouch_text():
    """The pouch's "X/Y" text, HTML and all, reads as (X, Y); anything else as None."""
    with patch_helper("get_text_by_path", new_callable=AsyncMock) as mock_text:
        mock_text.return_value = "<center>100/120"
        assert await qs._jewel_space(FakeClient()) == (100, 120)

        mock_text.return_value = "50/100"
        assert await qs._jewel_space(FakeClient()) == (50, 100)

        mock_text.return_value = "bad text"
        assert await qs._jewel_space(FakeClient()) is None

        mock_text.return_value = "a/b"
        assert await qs._jewel_space(FakeClient()) is None

        mock_text.return_value = ""
        assert await qs._jewel_space(FakeClient()) is None


async def test_handles_multiple_clients():
    """Two clients both have full main backpacks → both are quicksold, SUCCESS."""
    one, two = _Game(), _Game()

    with _playing(one, two):
        result = await qs.run(_machine(), [one.client, two.client], {})

    assert result == "SUCCESS"
    assert one.sold == two.sold == ["Common Boots"]


# ---------------------------------------------------------------------------
# B, then Y: each page confirmed before it is read
#
# Both keys are toggles. A press lost while the spellbook opens used to leave the jewel
# pouch unread, which counts as not full, so a full pouch went unsold.
# ---------------------------------------------------------------------------


async def test_a_dropped_jewel_key_is_pressed_again_and_the_full_pouch_is_sold():
    game = _Game(_items("Amber", kind="jewel"), inventory=(50, 100), jewels=(100, 100), dropped={GameAction.JEWELS: 1})

    assert await game.run() == "SUCCESS"

    assert game.count(GameAction.JEWELS) == 2
    assert game.sold == ["Amber"]


async def test_a_dropped_backpack_key_is_pressed_again():
    game = _Game(inventory=(50, 100), dropped={GameAction.BACKPACK: 2})

    assert await game.run() == "SUCCESS"

    assert game.count(GameAction.BACKPACK) == 3


async def test_a_slow_jewel_page_is_waited_for_without_a_second_press():
    """A second press on a page that did open late would shut it."""
    game = _Game(inventory=(50, 100), jewels=(100, 100), slow={GameAction.JEWELS: 0.05})

    assert await game.run(_machine(safety_delay=0.2)) == "SUCCESS"

    assert game.count(GameAction.JEWELS) == 1
    assert game.sold == ["Common Boots"]


async def test_a_page_already_showing_is_not_pressed_again():
    game = _Game(inventory=(50, 100))
    game.spellbook_open, game.page = True, "inventory"

    assert await game.run() == "SUCCESS"

    assert game.count(GameAction.BACKPACK) == 0
    assert game.count(GameAction.JEWELS) == 1


async def test_a_jewel_page_that_never_opens_fails_and_closes_the_backpack():
    machine = _machine()
    game = _Game(inventory=(100, 100), dropped={GameAction.JEWELS: float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert game.count(GameAction.JEWELS) > 1
    assert game.sold is None
    assert not game.spellbook_open
    assert _warned(machine, "player 1's jewel page did not open")


async def test_a_backpack_that_never_opens_fails():
    machine = _machine()
    game = _Game(dropped={GameAction.BACKPACK: float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert game.count(GameAction.JEWELS) == 0
    assert _warned(machine, "player 1's backpack did not open")


# ---------------------------------------------------------------------------
# Opening the shop, and its tabs
# ---------------------------------------------------------------------------


async def test_a_dropped_click_on_the_quicksell_button_is_sent_again():
    game = _Game(dropped={tuple(QUICKSELL_JEWEL_OPEN_PATH): 1})

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_JEWEL_OPEN_PATH) == 2
    assert game.sold == ["Common Boots"]


async def test_a_shop_that_never_opens_fails_and_closes_the_backpack():
    machine = _machine()
    game = _Game(dropped={tuple(QUICKSELL_JEWEL_OPEN_PATH): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert game.count(QUICKSELL_JEWEL_OPEN_PATH) > 1
    assert not game.spellbook_open
    assert _warned(machine, "the quicksell window did not open")


async def test_a_dropped_all_tab_click_is_sent_again_so_the_whole_backpack_sells():
    """The shop opens on the jewel tab: selling from there would leave the inventory full."""
    game = _Game([*_items("Amber", kind="jewel"), *_items("Old Hat")], dropped={tuple(QUICKSELL_ALL_TAB_PATH): 1})

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_ALL_TAB_PATH) == 2
    assert game.sold == ["Amber", "Old Hat"]


async def test_a_shop_already_on_all_is_clicked_twice_and_sold_from():
    """Nothing says which tab shows, so a list that never changes is All showing already."""
    game = _Game(_items("Old Hat"), opens_on="all")

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_ALL_TAB_PATH) == qs._ALL_TAB_CLICKS
    assert game.sold == ["Old Hat"]


async def test_an_empty_quicksell_list_sells_nothing_and_succeeds():
    """Everything filling the bags is locked: there is nothing to sell, and nothing broke."""
    machine = _machine()
    game = _Game([_Item("Locked Hat", "locked")])

    assert await game.run(machine) == "SUCCESS"

    assert game.count(QUICKSELL_ALL_BUTTON_PATH) == 0
    assert not game.shop_open and not game.spellbook_open
    assert any("lists nothing" in msg for msg, _ in machine.logs)


# ---------------------------------------------------------------------------
# Select All: a toggle, read by the Sell button
# ---------------------------------------------------------------------------


async def test_a_dropped_select_all_is_sent_again():
    game = _Game(_items("Old Hat", "Rare Hat"), dropped={tuple(QUICKSELL_ALL_BUTTON_PATH): 1})

    assert await game.run(_machine(keep_list=["rare"])) == "SUCCESS"

    assert game.count(QUICKSELL_ALL_BUTTON_PATH) == 2
    assert game.sold == ["Old Hat"]


async def test_a_slow_select_all_is_waited_for_without_a_second_click():
    """A second click on one that did land would clear everything, and every uncheck after
    it would check a kept item to sell."""
    game = _Game(_items("Old Hat", "Rare Hat"), slow={tuple(QUICKSELL_ALL_BUTTON_PATH): 0.05})

    assert await game.run(_machine(safety_delay=0.2, keep_list=["rare"])) == "SUCCESS"

    assert game.count(QUICKSELL_ALL_BUTTON_PATH) == 1
    assert game.sold == ["Old Hat"]


async def test_a_select_all_that_never_lands_sells_nothing_and_fails():
    machine = _machine(keep_list=["rare"])
    game = _Game(_items("Old Hat", "Rare Hat"), dropped={tuple(QUICKSELL_ALL_BUTTON_PATH): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert game.sold is None
    assert game.count(quicksell_item_checkbox_path(1)) == 0
    assert not game.shop_open and not game.spellbook_open
    assert _warned(machine, "Select All selected nothing")


async def test_with_something_already_selected_select_all_is_not_clicked_and_nothing_sells():
    """Select All would send no click, and each uncheck would check a kept item instead."""
    machine = _machine(keep_list=["rare"])
    game = _Game(_items("Old Hat", "Rare Hat"))
    game.checked = {0}

    assert await game.run(machine) == "FAILURE"

    assert game.count(QUICKSELL_ALL_BUTTON_PATH) == 0
    assert game.sold is None
    assert _warned(machine, "Sell read as enabled before anything was selected")


async def test_the_crowns_question_after_select_all_is_answered_yes():
    game = _Game(include_crowns_question=True)

    assert await game.run() == "SUCCESS"

    assert game.sends_after(QUICKSELL_ALL_BUTTON_PATH)[0] == qs.MESSAGE_BOX_CENTER
    assert game.sold == ["Common Boots"]


# ---------------------------------------------------------------------------
# The keep list
# ---------------------------------------------------------------------------


async def test_keeps_items_matching_keyword():
    game = _Game(_items("Rare Hat", "Common Boots"))

    assert await game.run(_machine(keep_list=["hat"])) == "SUCCESS"

    assert game.sold == ["Common Boots"]
    assert game.count(quicksell_item_checkbox_path(0)) == 1


async def test_a_ticked_item_spares_only_itself():
    """keep_list=['=Couch Potatoes'] unchecks that row and leaves Red Couch Potatoes to be sold."""
    game = _Game(_items("Red Couch Potatoes", "<center>Couch Potatoes"))

    assert await game.run(_machine(keep_list=["=Couch Potatoes"])) == "SUCCESS"

    assert game.sold == ["Red Couch Potatoes"]


async def test_case_insensitive_keep_match():
    game = _Game(_items("Common Boots", "Firebrand Staff"))

    assert await game.run(_machine(keep_list=["STAFF"])) == "SUCCESS"

    assert game.sold == ["Common Boots"]


async def test_non_matching_items_are_sold():
    game = _Game(_items("Common Boots"))

    assert await game.run(_machine(keep_list=["hat"])) == "SUCCESS"

    assert game.count(quicksell_item_checkbox_path(0)) == 0
    assert game.sold == ["Common Boots"]


async def test_with_everything_kept_the_shop_is_closed_until_gone_before_the_backpack():
    """The backpack's close button is behind the shop until the shop is gone."""
    game = _Game(_items("Rare Hat"), dropped={tuple(QUICKSELL_CLOSE_BUTTON_PATH): 1})

    assert await game.run(_machine(keep_list=["hat"])) == "SUCCESS"

    assert game.count(QUICKSELL_SELL_BUTTON_PATH) == 0
    assert game.sold is None
    assert game.sends[-3:] == [QUICKSELL_CLOSE_BUTTON_PATH, QUICKSELL_CLOSE_BUTTON_PATH, qs.BACKPACK_CLOSE_BUTTON_PATH]


async def test_with_everything_kept_a_shop_that_will_not_close_fails():
    machine = _machine(keep_list=["hat"])
    game = _Game(_items("Rare Hat"), dropped={tuple(QUICKSELL_CLOSE_BUTTON_PATH): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert _warned(machine, "quicksell window did not close")
    assert game.count(qs.BACKPACK_CLOSE_BUTTON_PATH) == 0


async def test_a_selection_lost_with_nothing_unchecked_is_not_reported_as_all_kept():
    """Sell grays only once the keep list unchecks something; grayed with nothing unchecked
    means a click went astray, which must not read as "everything was kept"."""
    machine = _machine()
    game = _Game(_items("Old Hat"))

    async def lose_the_selection(*_args):
        game.checked.clear()
        return 0

    with patch.object(qs, "_process_quicksell_pages", new=lose_the_selection):
        assert await game.run(machine) == "FAILURE"

    assert game.sold is None
    assert _warned(machine, "nothing was left selected")


# ---------------------------------------------------------------------------
# Pages: never one processed twice (#247)
# ---------------------------------------------------------------------------


async def test_kept_items_on_every_page_are_kept():
    game = _Game([*_many("Old Hat", 10), *_items("Rare Ring"), *_many("Old Boots", 12), *_items("Rare Amulet")])

    assert await game.run(_machine(keep_list=["rare"])) == "SUCCESS"

    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 2
    assert "Rare Ring" not in game.sold and "Rare Amulet" not in game.sold
    assert len(game.sold) == 22


async def test_without_a_page_number_a_lost_turn_after_kept_rows_sells_nothing():
    """Read from the rows, a turn can't be told from a lost click, and a second click on a
    kept row checks it again, and it is sold."""
    machine = _machine(keep_list=["rare"])
    game = _Game(
        [*_items("Rare Ring"), *_many("Old Hat", 14)], page_label=False, dropped={tuple(QUICKSELL_NEXT_PAGE_PATH): 1}
    )

    assert await game.run(machine) == "FAILURE"

    assert game.count(quicksell_item_checkbox_path(0)) == 1
    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 1
    assert game.sold is None
    assert not game.shop_open and not game.spellbook_open
    assert _warned(machine, "page 1 did not turn")


async def test_a_lost_page_turn_with_nothing_kept_on_the_page_is_clicked_again():
    game = _Game([*_many("Old Hat", 10), *_items("Rare Ring")], dropped={tuple(QUICKSELL_NEXT_PAGE_PATH): 2})

    assert await game.run(_machine(keep_list=["rare"])) == "SUCCESS"

    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 3
    assert "Rare Ring" not in game.sold
    assert len(game.sold) == 10


async def test_a_slow_page_turn_is_waited_for_without_a_second_click():
    """A second click would turn past a page whose kept items would then be sold."""
    game = _Game([*_many("Old Hat", 10), *_items("Rare Ring")], slow={tuple(QUICKSELL_NEXT_PAGE_PATH): 0.05})

    assert await game.run(_machine(safety_delay=0.2, keep_list=["rare"])) == "SUCCESS"

    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 1
    assert "Rare Ring" not in game.sold


_KEYS = [_Item("Stone Skeleton Key")] * 50  # a night's Jabberwock farm: five full pages of one kept item


async def test_pages_of_one_kept_item_are_all_kept_and_the_rest_sold():
    """Identical pages look alike, so each turn is read from the page number."""
    game = _Game([*_KEYS, *_many("Old Hat", 5)])

    # Skeleton keys are kept unless Sell Skeleton Keys is on.
    assert await game.run(_machine()) == "SUCCESS"

    assert game.sold == [f"Old Hat {n}" for n in range(1, 6)]
    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 5
    assert all(game.count(quicksell_item_checkbox_path(row)) == 5 for row in range(qs._ROWS_PER_PAGE))


async def test_a_lost_turn_between_identical_pages_is_clicked_again_not_processed_twice():
    game = _Game([*_KEYS, *_many("Old Hat", 5)], dropped={tuple(QUICKSELL_NEXT_PAGE_PATH): 1})

    assert await game.run(_machine()) == "SUCCESS"

    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 6
    assert all(game.count(quicksell_item_checkbox_path(row)) == 5 for row in range(qs._ROWS_PER_PAGE))
    assert game.sold == [f"Old Hat {n}" for n in range(1, 6)]


async def test_a_turn_that_skips_a_page_sells_nothing():
    """A slow click and its resend both landing turn two pages, and the one between would sell."""
    machine = _machine()
    game = _Game([*_KEYS, *_many("Old Hat", 5)])
    real_clicked = game._clicked

    def clicked(path):
        real_clicked(path)
        if path == QUICKSELL_NEXT_PAGE_PATH and game.page_no == 1:
            real_clicked(path)

    game._clicked = clicked

    assert await game.run(machine) == "FAILURE"

    assert game.sold is None
    assert all(game.count(quicksell_item_checkbox_path(row)) == 1 for row in range(qs._ROWS_PER_PAGE))
    assert _warned(machine, "page 1 turned to page 3 rather than 2")


async def test_a_page_that_never_turns_sells_nothing():
    machine = _machine()
    game = _Game([*_KEYS, *_many("Old Hat", 5)], dropped={tuple(QUICKSELL_NEXT_PAGE_PATH): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert game.count(QUICKSELL_NEXT_PAGE_PATH) > 1
    assert all(game.count(quicksell_item_checkbox_path(row)) == 1 for row in range(qs._ROWS_PER_PAGE))
    assert game.sold is None
    assert _warned(machine, "page 1 did not turn")


async def test_without_a_page_number_two_pages_of_the_same_kept_item_sell_nothing():
    """Read from the rows, a turn to a page listing the same items can't be seen, and a
    second click could skip it."""
    machine = _machine(keep_list=["amber"])
    game = _Game([*[_Item("Amber", "jewel")] * 20, *_items("Old Hat")], page_label=False)

    assert await game.run(machine) == "FAILURE"

    assert game.sold is None
    assert all(game.count(quicksell_item_checkbox_path(row)) == 1 for row in range(qs._ROWS_PER_PAGE))


async def test_without_a_page_number_pages_with_different_items_still_sell():
    game = _Game([*_many("Old Hat", 10), *_items("Rare Ring")], page_label=False)

    assert await game.run(_machine(keep_list=["rare"])) == "SUCCESS"

    assert game.sold == [f"Old Hat {n}" for n in range(1, 11)]


async def test_two_pages_of_the_same_unkept_item_all_sell():
    game = _Game([*[_Item("Amber", "jewel")] * 20, *_items("Old Hat")])

    assert await game.run() == "SUCCESS"

    assert len(game.sold) == 21


async def test_a_checkbox_that_cannot_be_clicked_sells_nothing():
    machine = _machine(keep_list=["rare"])
    game = _Game(_items("Rare Ring", "Old Hat"))
    real_click = game.click

    def click(path):
        return False if path == quicksell_item_checkbox_path(0) else real_click(path)

    game.click = click

    assert await game.run(machine) == "FAILURE"

    assert game.sold is None
    assert _warned(machine, "row 1's checkbox could not be clicked")


def test_the_page_cap_covers_both_bags_with_a_margin():
    assert qs._max_pages(100) == 10 + qs._PAGE_MARGIN
    assert qs._max_pages(101) == 11 + qs._PAGE_MARGIN
    assert qs._max_pages(0) == qs._PAGE_MARGIN


async def test_a_next_page_arrow_that_never_disables_stops_at_the_cap_and_sells_nothing():
    """Stopping short of the last page leaves its kept items checked, so nothing is sold."""
    page = {"no": 0}

    async def text(_client, path):
        # Each page lists one kept hat, and every turn is seen.
        return f"Old Hat {page['no']}" if path == quicksell_item_title_path(0) else ""

    async def click(_client, path):
        if path == QUICKSELL_NEXT_PAGE_PATH:
            page["no"] += 1
        return True

    with (
        patch_helper("is_enabled_by_path", new=AsyncMock(return_value=True)),
        patch_helper("click_by_path", new=AsyncMock(side_effect=click)) as mock_click,
        patch_helper("get_text_by_path", new=AsyncMock(side_effect=text)),
        pytest.raises(qs._StopSale, match="stopped after 3 pages"),
    ):
        first = ["Old Hat 0"] + [""] * (qs._ROWS_PER_PAGE - 1)
        await qs._process_quicksell_pages(FakeMachine(), FakeClient(), ["hat"], 3, 0.01, first)

    next_page_clicks = [c for c in mock_click.call_args_list if c.args[1] == QUICKSELL_NEXT_PAGE_PATH]
    assert len(next_page_clicks) == 2


async def test_the_last_page_ends_the_walk_without_a_warning():
    machine = _machine()
    game = _Game(_many("Old Hat", 25))

    assert await game.run(machine) == "SUCCESS"

    assert game.count(QUICKSELL_NEXT_PAGE_PATH) == 2
    assert not [msg for msg, level in machine.logs if level == logging.WARNING]


async def test_the_cap_comes_from_the_backpack_and_jewel_pouch_capacities():
    game = _Game(inventory=(100, 100), jewels=(10, 60))

    with patch.object(qs, "_process_quicksell_pages", new=AsyncMock(return_value=0)) as pages:
        await game.run()

    assert pages.call_args.args[3] == qs._max_pages(160)


# ---------------------------------------------------------------------------
# Pets
# ---------------------------------------------------------------------------


_WITH_PETS = [*_items("Old Hat"), *_items("Princess Sparkles", "Mr Whiskers", kind="pet"), *_items("Old Boots")]


async def test_sell_pets_off_keeps_the_pets():
    game = _Game(_WITH_PETS)

    assert await game.run(_machine(sell_pets=False)) == "SUCCESS"

    assert game.count(QUICKSELL_PET_TAB_PATH) == 1
    assert game.sold == ["Old Hat", "Old Boots"]


async def test_sell_pets_off_with_no_pets_sends_no_select_all_on_the_empty_pet_tab():
    game = _Game(_items("Old Hat", "Old Boots"))

    assert await game.run(_machine(sell_pets=False)) == "SUCCESS"

    assert game.count(QUICKSELL_ALL_BUTTON_PATH) == 1
    assert game.sold == ["Old Hat", "Old Boots"]


async def test_sell_pets_on_leaves_the_pet_tab_alone():
    game = _Game(_WITH_PETS)

    assert await game.run(_machine(sell_pets=True)) == "SUCCESS"

    assert game.count(QUICKSELL_PET_TAB_PATH) == 0
    assert game.sold == ["Old Hat", "Princess Sparkles", "Mr Whiskers", "Old Boots"]


async def test_a_dropped_pet_tab_click_is_sent_again_rather_than_deselecting_on_all():
    """Select All sent to the All tab would clear everything, and the keep list's unchecks
    would then check exactly the kept items to sell."""
    game = _Game([*_WITH_PETS, *_items("Rare Ring")], dropped={tuple(QUICKSELL_PET_TAB_PATH): 1})

    assert await game.run(_machine(sell_pets=False, keep_list=["rare"])) == "SUCCESS"

    assert game.count(QUICKSELL_PET_TAB_PATH) == 2
    assert game.sold == ["Old Hat", "Old Boots"]


async def test_a_pet_tab_that_never_shows_sells_nothing():
    machine = _machine(sell_pets=False)
    game = _Game(_WITH_PETS, dropped={tuple(QUICKSELL_PET_TAB_PATH): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert game.sold is None
    assert game.count(QUICKSELL_ALL_BUTTON_PATH) == 1
    assert _warned(machine, "the Pet tab did not show")


async def test_a_dropped_click_back_to_the_all_tab_is_sent_again():
    # The first All tab click (finding All) lands; the one back from the Pet tab is lost once.
    game = _Game(_WITH_PETS)
    sent = {"all": 0}
    real_click = game.click

    def click(path):
        if path == QUICKSELL_ALL_TAB_PATH and game.tab == "pet":
            sent["all"] += 1
            if sent["all"] == 1:
                game.sends.append(list(path))
                return True
        return real_click(path)

    game.click = click

    assert await game.run(_machine(sell_pets=False)) == "SUCCESS"

    assert sent["all"] == 2
    assert game.sold == ["Old Hat", "Old Boots"]


async def test_pets_left_selected_are_declined_at_the_sale_and_nothing_sells():
    """Select All on the Pet tab is sent once; if it is lost, the game's own question about
    pets is what shows it, and No cancels the sale."""
    machine = _machine(sell_pets=False)
    game = _Game(_WITH_PETS)
    real_click = game.click
    clicks = {"select_all": 0}

    def click(path):
        if path == QUICKSELL_ALL_BUTTON_PATH:
            clicks["select_all"] += 1
            if clicks["select_all"] == 2:  # the one on the Pet tab
                game.sends.append(list(path))
                return True
        return real_click(path)

    game.click = click

    assert await game.run(machine) == "FAILURE"

    assert clicks["select_all"] == 2
    assert game.sold is None
    assert qs.MESSAGE_BOX_RIGHT in game.sends
    assert not game.shop_open and not game.spellbook_open
    assert _warned(machine, "a pet was still in the sale with Sell Pets off")


async def test_with_sell_pets_on_the_question_about_pets_is_confirmed():
    game = _Game(_WITH_PETS)

    assert await game.run(_machine(sell_pets=True)) == "SUCCESS"

    assert qs.MESSAGE_BOX_RIGHT not in game.sends
    assert "Princess Sparkles" in game.sold


async def test_warns_that_a_keep_list_cannot_spare_a_pet():
    """Sell Pets on plus a keep list is the case where a pet is silently sold."""
    machine = _machine(keep_list=["hat"], sell_pets=True)

    await _Game(inventory=(50, 100)).run(machine)

    # INFO, not WARNING: the notice is advisory — Sell Pets with a keep list is a legitimate
    # configuration, just one whose keywords cannot match a pet. Keyed on the message rather
    # than on "any INFO log" because quicksell narrates its progress at INFO too.
    assert any("nickname" in msg for msg, level in machine.logs if level == logging.INFO)


async def test_no_pet_warning_without_a_keep_list():
    """Nothing was asked to be kept, so there is nothing to be surprised by."""
    machine = _machine()

    await _Game(inventory=(50, 100)).run(machine)

    assert not [msg for msg, level in machine.logs if level == logging.INFO and "nickname" in msg]


async def test_no_pet_warning_when_pets_are_not_being_sold():
    machine = _machine(keep_list=["hat"], sell_pets=False)

    await _Game(inventory=(50, 100)).run(machine)

    assert not [msg for msg, level in machine.logs if level == logging.INFO and "nickname" in msg]


# ---------------------------------------------------------------------------
# The sale itself
# ---------------------------------------------------------------------------


async def test_a_full_backpack_is_sold_and_the_backpack_closed():
    game = _Game()

    assert await game.run() == "SUCCESS"

    assert game.sends_after(QUICKSELL_SELL_BUTTON_PATH)[0] == QUICKSELL_CONFIRM_SELL_PATH
    assert game.sends_after(QUICKSELL_CONFIRM_SELL_PATH) == [qs.BACKPACK_CLOSE_BUTTON_PATH]


async def test_a_dropped_sell_click_is_sent_again():
    game = _Game(dropped={tuple(QUICKSELL_SELL_BUTTON_PATH): 1})

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_SELL_BUTTON_PATH) == 2
    assert game.sold == ["Common Boots"]


async def test_a_dropped_confirmation_click_is_sent_again():
    game = _Game(dropped={tuple(QUICKSELL_CONFIRM_SELL_PATH): 1})

    assert await game.run() == "SUCCESS"

    assert game.count(QUICKSELL_CONFIRM_SELL_PATH) == 2
    assert game.sold == ["Common Boots"]


async def test_a_sale_the_game_never_asks_to_confirm_fails_and_closes_the_shop():
    machine = _machine()
    game = _Game(confirm_appears=False)

    assert await game.run(machine) == "FAILURE"

    assert game.count(QUICKSELL_SELL_BUTTON_PATH) > 1
    assert game.count(QUICKSELL_CONFIRM_SELL_PATH) == 0
    assert not game.shop_open and not game.spellbook_open
    assert _warned(machine, "the sale's confirmation did not come up")


async def test_a_confirmation_reading_open_before_sell_is_clicked_sells_nothing():
    machine = _machine()
    game = _Game()
    real_clicked = game._clicked

    def clicked(path):
        real_clicked(path)
        if path == QUICKSELL_ALL_BUTTON_PATH:
            game.confirm_open = True

    game._clicked = clicked

    assert await game.run(machine) == "FAILURE"

    assert game.count(QUICKSELL_SELL_BUTTON_PATH) == 0
    assert game.sold is None


async def test_a_dropped_close_click_is_sent_again_until_the_backpack_is_gone():
    """The game drops clicks sent while it is busy after a sale; one click left the backpack open."""
    game = _Game(dropped={tuple(qs.BACKPACK_CLOSE_BUTTON_PATH): 2})

    assert await game.run() == "SUCCESS"

    assert game.sends_after(QUICKSELL_CONFIRM_SELL_PATH) == [qs.BACKPACK_CLOSE_BUTTON_PATH] * 3
    assert not game.spellbook_open


async def test_a_backpack_that_stays_open_fails_the_node_and_says_so():
    machine = _machine()
    game = _Game(dropped={tuple(qs.BACKPACK_CLOSE_BUTTON_PATH): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert _warned(machine, "did not close")


async def test_every_question_the_sale_raises_is_confirmed_before_the_backpack_closes():
    """Answering No to any of them cancels the whole sale, so each one gets the center button.
    These three are the ones a real sale raised, which was every one the old loop allowed for."""
    game = _Game([*_items("Old Hat"), *_items("Princess Sparkles", kind="pet")], dialogs=(_CROWNS, _GOLD))

    assert await game.run(_machine(sell_pets=True)) == "SUCCESS"

    assert game.sends_after(QUICKSELL_CONFIRM_SELL_PATH) == [
        qs.MESSAGE_BOX_CENTER,
        qs.MESSAGE_BOX_CENTER,
        qs.MESSAGE_BOX_CENTER,
        qs.BACKPACK_CLOSE_BUTTON_PATH,
    ]


async def test_a_dropped_answer_is_clicked_again_until_that_dialog_goes():
    game = _Game(dialogs=(_CROWNS, _GOLD), dropped={tuple(qs.MESSAGE_BOX_CENTER): 1})

    assert await game.run() == "SUCCESS"

    assert game.sold == ["Common Boots"]
    assert game.sends_after(QUICKSELL_CONFIRM_SELL_PATH).count(qs.MESSAGE_BOX_CENTER) == 3


async def test_a_dialog_the_sale_did_not_raise_is_cancelled_and_the_sale_goes_on():
    machine = _machine()
    game = _Game(dialogs=(_CROWNS, _STRANGER, _GOLD))

    assert await game.run(machine) == "SUCCESS"

    assert game.sold == ["Common Boots"]
    assert game.sends_after(QUICKSELL_CONFIRM_SELL_PATH)[:3] == [
        qs.MESSAGE_BOX_CENTER,
        qs.MESSAGE_BOX_RIGHT,
        qs.MESSAGE_BOX_CENTER,
    ]
    # Named by what it is, never by its caption, which can carry a wizard's name.
    assert not any("invited" in msg for msg, _level in machine.logs)


async def test_a_dialog_that_will_not_close_fails_the_sale():
    machine = _machine()
    game = _Game(dialogs=(_GOLD,), dropped={tuple(qs.MESSAGE_BOX_CENTER): float("inf")})

    assert await game.run(machine) == "FAILURE"

    assert _warned(machine, "would not close")
    assert game.count(qs.BACKPACK_CLOSE_BUTTON_PATH) == 0


async def test_endless_dialogs_fail_the_sale_rather_than_answer_forever():
    machine = _machine()
    # Alternating: the same caption twice running is one dialog answered twice, as it should be.
    game = _Game(dialogs=(_CROWNS, _GOLD) * qs._MAX_DIALOGS)

    assert await game.run(machine) == "FAILURE"

    assert _warned(machine, "dialogs came up")


async def test_a_backpack_that_never_comes_back_after_the_sale_fails(monkeypatch):
    monkeypatch.setattr(qs, "QUICKSELL_COMPLETE_TIMEOUT", 0.05)
    machine = _machine()
    game = _Game(dialogs=(_GOLD,))
    game._finish_if_answered = lambda: None  # the shop never goes

    assert await game.run(machine) == "FAILURE"

    assert _warned(machine, "did not come back")


# ---------------------------------------------------------------------------
# Bot options, and the levels behind them
#
# The node asks ``machine.get_option`` and does what it is told; which of the four
# levels answered is ``bot_options``' business, and is logged there. What is worth
# pinning down here is the round trip: that a value set at each level reaches the
# clicks this node makes, and that Quicksell off stops it doing anything.
#
# The settings used are the per-test isolated ones from conftest, not the
# developer's.
# ---------------------------------------------------------------------------


def _bot(*options: BotOptionModel) -> BotConfig:
    """A one-node bot whose only state is the quicksell this is all about."""
    return BotConfig.model_validate(
        {
            "id": "quicksell-bot",
            "name": "Quicksell Bot",
            "initial": "s0",
            "recovery_state": "s0",
            "states": [{"id": "s0", "node_type": "quicksell"}],
            "transitions": [],
            "options": [o.model_dump() for o in options],
        }
    )


async def test_enable_quicksell_off_is_a_no_op_that_succeeds():
    """A user who turned selling off has not broken the run, so this is not a failure —
    and nothing may be clicked, because the backpack is full and it would sell."""
    game = _Game()

    assert await game.run(_machine(enabled=False)) == "SUCCESS"

    assert game.sends == []


async def test_sell_wrenches_off_adds_the_keyword_to_the_keep_list():
    """Keep is expressed as a keep-list keyword, so the bool has to reach the list —
    the union of the two mechanisms happens in one place or they drift apart."""
    machine = _machine(sell_socket_wrenches=False)
    game = _Game(_items("Socket Wrench", "Old Hat"))

    await game.run(machine)

    assert any("socket wrench" in msg for msg, _ in machine.logs)
    assert game.sold == ["Old Hat"]


async def test_the_log_names_every_resolved_value():
    """The bot file does not show what will be sold, so the log has to."""
    machine = _machine(keep_list=["hat"], sell_pets=True, sell_socket_wrenches=False)

    await _Game(inventory=(50, 100)).run(machine)

    line = next(msg for msg, _ in machine.logs if msg.startswith("quicksell: enabled="))
    assert "sell_pets=True" in line and "sell_socket_wrenches=False" in line
    assert "'hat'" in line and "'socket wrench'" in line


async def test_the_users_own_keep_list_spares_an_item_the_bot_would_sell():
    SettingsManager.instance().set_general(qs.USER_KEEP_LIST_KEY, ["hat"])
    game = _Game(_items("Rare Hat", "Old Boots"))

    assert await game.run(_machine(keep_list=[])) == "SUCCESS"

    assert game.sold == ["Old Boots"]


# --- the four levels, through the editor's own resolver ---------------------------
#
# resolve_options_for is what the Option Values picker and the safety dialog read, and it
# goes through the same four levels the run does. Asserting on it rather than on a
# live BotMachine keeps these about precedence rather than about the FSM.


def test_an_unset_flag_follows_the_app_setting():
    SettingsManager.instance().set_general("default_quicksell_sell_pets", False)

    assert qs.resolve_options_for(_bot())["sell_pets"] is False


def test_a_declared_flag_outranks_the_app_setting():
    """An author who needs pets sold in this dungeon still gets them sold."""
    SettingsManager.instance().set_general("default_quicksell_sell_pets", False)

    config = _bot(BotOptionModel(name=qs.SELL_FLAG_OPTIONS["sell_pets"], type="bool", default=True))

    assert qs.resolve_options_for(config)["sell_pets"] is True


def test_the_users_own_value_outranks_the_declaration():
    config = _bot(BotOptionModel(name=qs.SELL_FLAG_OPTIONS["sell_pets"], type="bool", default=True))
    SettingsManager.instance().set_option_override(config.id, qs.SELL_FLAG_OPTIONS["sell_pets"], False)

    assert qs.resolve_options_for(config)["sell_pets"] is False


def test_a_users_keep_list_replaces_the_authors_rather_than_adding_to_it():
    """Replace, not merge: the widget shows the resolved list and writes its whole
    state, so a user who unticks something has actually unticked it."""
    config = _bot(BotOptionModel(name=qs.OPTION_KEEP_LIST, type="drop_keep_list", default=["Amber"]))
    SettingsManager.instance().set_option_override(config.id, qs.OPTION_KEEP_LIST, ["Onyx"])

    assert qs.resolve_options_for(config)["keep_list"] == ["Onyx"]


def test_enable_quicksell_defaults_to_off():
    """A player who never locks their items would lose them on a first run (#262)."""
    assert qs.resolve_options_for(_bot())["enabled"] is False


# --- the user's own keep list (#34) -------------------------------------------------


def test_the_users_own_keep_list_survives_a_bot_value_replacing_the_authors():
    """Not a level of the keep list option: a bot's value replaces the author's list,
    and the user's own list is kept whatever that resolves to."""
    config = _bot(BotOptionModel(name=qs.OPTION_KEEP_LIST, type="drop_keep_list", default=["Amber"]))
    sm = SettingsManager.instance()
    sm.set_option_override(config.id, qs.OPTION_KEEP_LIST, ["Onyx"])
    sm.set_general(qs.USER_KEEP_LIST_KEY, ["Pearl"])

    options = qs.resolve_options_for(config)

    assert options["keep_list"] == ["Onyx"]
    assert {"onyx", "pearl"} <= set(qs.effective_keep_list(options))
    assert "amber" not in qs.effective_keep_list(options)


def test_a_keep_list_setting_of_the_wrong_shape_keeps_nothing_extra():
    SettingsManager.instance().set_general(qs.USER_KEEP_LIST_KEY, "Amber")
    assert qs.user_keep_list() == []


# --- what a bot's own file sells beyond the user's settings (#145) -----------------


def _declaring(name: str, value: bool) -> BotConfig:
    return _bot(BotOptionModel(name=name, type="bool", default=value))


def test_a_bot_that_sells_what_the_users_settings_keep_declares_a_sale():
    """Tree of Life's case: Sell Skeleton Keys on, against an app setting that keeps them."""
    config = _declaring("Sell Skeleton Keys", True)
    assert qs.declared_sales(config) == ["Sell Skeleton Keys"]


def test_a_declaration_the_user_already_agrees_with_is_not_a_declared_sale():
    SettingsManager.instance().set_general("default_quicksell_sell_skeleton_keys", True)
    assert qs.declared_sales(_declaring("Sell Skeleton Keys", True)) == []


def test_a_declaration_that_keeps_more_is_not_a_declared_sale():
    assert qs.declared_sales(_declaring("Sell Pets", False)) == []


def test_the_users_own_value_for_the_bot_is_not_a_declared_sale():
    config = _declaring("Sell Skeleton Keys", True)
    SettingsManager.instance().set_option_override(config.id, "Sell Skeleton Keys", True)
    assert qs.declared_sales(config) == []


def test_a_bot_that_declares_nothing_declares_no_sale():
    assert qs.declared_sales(_bot()) == []


# ---------------------------------------------------------------------------
# The category vocabulary
#
# DROP_CATEGORIES is what the Possible Drops editor offers when a category is set
# by hand, and it is derived from the two classification sets rather than written
# out again. These pin down that it stays derived: a third hand-maintained copy
# would be the one that drifts, and a category missing from it is one a user
# cannot choose.
# ---------------------------------------------------------------------------


def test_the_vocabulary_is_both_classification_sets():
    assert set(qs.DROP_CATEGORIES) == qs.QUICKSELLABLE_CATEGORIES | set(qs.NEVER_QUICKSOLD_CATEGORIES)


def test_no_category_is_classified_both_ways():
    assert not qs.QUICKSELLABLE_CATEGORIES & set(qs.NEVER_QUICKSOLD_CATEGORIES)


def test_the_vocabulary_is_ordered_for_a_dropdown():
    assert list(qs.DROP_CATEGORIES) == sorted(qs.DROP_CATEGORIES)
