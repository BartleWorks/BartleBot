"""Settings › Game as BartleBot draws it: the Resize running games row (Stages 3 and 6 of #301)."""

from __future__ import annotations

from bartlebot.controller.resizing import RUN_FLOOR
from bartlebot.gui.settings.accounts_tab import AccountsTab
from bartlebot.settings_manager import SettingsManager, default_for


def test_resizing_ships_off(qapp):
    assert default_for("general", "resize_clients") is False
    assert SettingsManager.instance().resize_clients is False


def test_the_row_shows_the_setting_and_says_when_it_acts(qapp, parentless_shows):
    SettingsManager.instance().resize_clients = True

    tab = AccountsTab()
    row = tab.resize_row

    assert row.title == "Resize running games"
    assert row.control.isChecked()
    assert row.summary.text() == "Fit each game to its tile."
    assert "never past the resolution it launched at" in row.details.text()
    assert parentless_shows == []


def test_the_resize_row_names_the_run_floor(qapp):
    """The floor a run keeps every game at or above, by the sizes RUN_FLOOR holds."""
    tab = AccountsTab()
    details = tab.resize_row.details.text()

    assert "While a bot runs, no game goes below" in details
    for width, height in RUN_FLOOR:
        assert f"{width}x{height}" in details


def test_ok_writes_it(qapp):
    tab = AccountsTab()
    tab.resize_row.control.setChecked(True)

    tab.apply()

    assert SettingsManager.instance().resize_clients is True


def test_cancel_writes_nothing(qapp):
    tab = AccountsTab()
    tab.resize_row.control.setChecked(True)

    assert SettingsManager.instance().resize_clients is False
