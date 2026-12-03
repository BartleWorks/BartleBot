"""The restricted-zone stop with games resizing during a run (Stage 6 of #301): ``Run._detach_from_restricted_zone``."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import bartlebot.controller.run as run_module
from bartlebot.controller.run import Run


def _harness(events: list[str], stop_resizes) -> SimpleNamespace:
    async def unhook_all():
        events.append("unhook")

    return SimpleNamespace(
        _stop_resizes=stop_resizes,
        _client_manager=SimpleNamespace(unhook_all=unhook_all),
        _window=None,
    )


def _dialogs(monkeypatch, events: list[str]) -> None:
    monkeypatch.setattr(run_module.QTimer, "singleShot", lambda _ms, _fn: events.append("dialog"))


async def test_the_waiting_resizes_end_as_the_unhook_starts_and_nothing_is_given_back(monkeypatch):
    events: list[str] = []
    _dialogs(monkeypatch, events)

    await Run._detach_from_restricted_zone(_harness(events, lambda: events.append("stop resizes")), "a PvP zone")

    assert events == ["stop resizes", "unhook", "dialog"]


async def test_a_resize_still_applying_delays_neither_the_unhook_nor_the_dialog(monkeypatch):
    """As fast as before: the stop is started, never waited for."""
    events: list[str] = []
    _dialogs(monkeypatch, events)
    never = asyncio.get_running_loop().create_future()

    await asyncio.wait_for(Run._detach_from_restricted_zone(_harness(events, lambda: never), "a PvP zone"), 0.5)

    assert events == ["unhook", "dialog"]
    never.cancel()
