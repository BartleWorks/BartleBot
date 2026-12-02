"""A launch from the window waits for the registrar's settle before it writes the game's settings (Stage 3 of #301)."""

from __future__ import annotations

import pytest
from bartleby.runtime.launcher import launch_profile as launcher

from bartlebot.gui import main_window as main_window_module
from bartlebot.settings_manager import SettingsManager

ONE = "one@example.com"


@pytest.fixture
def window(qapp, monkeypatch):
    from bartlebot.gui.main_window import MainWindow  # noqa: PLC0415

    SettingsManager.instance().accounts = [{"username": ONE, "alias": ""}]
    SettingsManager.instance().launch_profiles = [{"name": "Solo", "accounts": [ONE]}]
    monkeypatch.setattr(main_window_module.CredentialStore, "retrieve", staticmethod(lambda _u: "pw"))
    window = MainWindow()
    monkeypatch.setattr(window, "_single_account_fit_problem", lambda: None)
    monkeypatch.setattr(main_window_module.screen_fit, "profile_fit_problem", lambda *_a, **_k: None)
    yield window
    window.bot_canvas.prepare_for_shutdown()


def _registrar(window, order: list[str]) -> None:
    async def settle() -> None:
        order.append("settle")

    window.set_launch_registrar(
        lambda usernames, _resolution: (order.append("begin"), list(usernames))[1],
        lambda _usernames: order.append("end"),
        settle=settle,
    )


async def test_an_account_launch_waits_for_the_settle_before_it_launches(window, monkeypatch):
    order: list[str] = []
    _registrar(window, order)

    async def launch_account(*_args, **_kwargs):
        order.append("launch")

    monkeypatch.setattr(launcher, "launch_account", launch_account)

    await window.launch_account_named(ONE, "One")

    assert order == ["begin", "settle", "launch", "end"]


async def test_a_profile_launch_waits_for_the_settle_before_it_launches(window, monkeypatch):
    order: list[str] = []
    _registrar(window, order)

    async def launch_profile(*_args, **_kwargs):
        order.append("launch")

    monkeypatch.setattr(launcher, "launch_profile", launch_profile)

    await window.launch_profile_named("Solo")

    assert order == ["begin", "settle", "launch", "end"]


async def test_a_launch_with_no_settle_launches_as_before(window, monkeypatch):
    order: list[str] = []
    window.set_launch_registrar(lambda usernames, _r: list(usernames), lambda _u: order.append("end"))

    async def launch_account(*_args, **_kwargs):
        order.append("launch")

    monkeypatch.setattr(launcher, "launch_account", launch_account)

    await window.launch_account_named(ONE, "One")

    assert order == ["launch", "end"]
