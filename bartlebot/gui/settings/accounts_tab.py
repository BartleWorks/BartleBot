"""Settings tab: Game, as BartleBot draws it: core's tab, with what only BartleBot has to say.

The tab, its two card columns, its launch rows and the card actions every surface that
manages an account or a launch profile calls (``add_``/``edit_``/``delete_account`` and the
rest) are core's ``bartleby/qt/settings/accounts_tab.py``, so BartleBuddy edits the same
accounts with the same editors. What stays is BartleBot's own: crash recovery relies on
pressing Play after login too, and the row that lets running games follow their tiles, during a
run down to the run floor (``controller/resizing.py``).
"""

from __future__ import annotations

from bartleby.qt.settings.accounts_tab import AccountsTab as CoreAccountsTab
from bartleby.qt.settings.rows import SettingRow, SettingsForm
from PyQt6.QtWidgets import QCheckBox

from bartlebot.settings_manager import SettingsManager, default_for

RESIZE_TITLE = "Resize running games"
RESIZE_SUMMARY = "Fit each game to its tile."
RESIZE_DETAILS = (
    "A game changes size in about a second without restarting: smaller when its tile is too small "
    "to hold it, and back up as room comes, never past the resolution it launched at. While a bot "
    "runs, no game goes below 800x600, or 854x480 for a widescreen game. A lone game always keeps "
    "its own, and each goes back to its own when you unhook it and when you quit."
)


class AccountsTab(CoreAccountsTab):
    """The Game tab, with crash recovery named on *Automatically select a character*, and resizing."""

    AUTO_SELECT_DETAILS = (
        "Crash recovery also uses this setting. When off, each game window waits at character select for you to pick."
    )

    def _add_product_rows(self, form: SettingsForm) -> None:
        form.add_heading("Running games")
        self._resize_clients = QCheckBox()
        self._resize_clients.setChecked(SettingsManager.instance().resize_clients)
        self.resize_row = SettingRow(
            RESIZE_TITLE,
            RESIZE_SUMMARY,
            self._resize_clients,
            default=default_for("general", "resize_clients"),
            details=RESIZE_DETAILS,
        )
        form.add_row(self.resize_row)

    def apply(self) -> None:
        super().apply()
        SettingsManager.instance().resize_clients = self._resize_clients.isChecked()
