"""The friend name field's read of a player's friends list holds the player for its clicks (Stage 3 of #301)."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

from bartlebot.clients import authoring_tools
from bartlebot.gui.widgets.inputs.friend_name_edit import FriendNameEdit
from bartlebot.nodes import node_helpers


class _Client:
    mouse_handler = contextlib.nullcontext()


def _tools(holding: set, holds: list):
    @contextlib.asynccontextmanager
    async def hold(client, detail):
        holds.append(detail)
        holding.add(client)
        try:
            yield
        finally:
            holding.discard(client)

    return SimpleNamespace(hold=hold)


async def test_the_list_is_read_and_closed_while_the_player_is_held(qapp, monkeypatch):
    client = _Client()
    holding: set = set()
    holds: list[str] = []
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(authoring_tools, "current", lambda: _tools(holding, holds))

    async def listed(c):
        seen.append(("read", c in holding))
        return []

    async def closed(c):
        seen.append(("close", c in holding))

    monkeypatch.setattr(node_helpers, "list_online_friends", listed)
    monkeypatch.setattr(node_helpers, "close_friends_list", closed)
    widget = FriendNameEdit(get_clients=lambda: [client])
    monkeypatch.setattr(widget, "_tell_later", lambda _text: None)

    await widget._pick_from(0)

    assert holds == ["friends list"]
    assert seen == [("read", True), ("close", True)]


async def test_with_no_tools_made_the_list_is_read_all_the_same(qapp, monkeypatch):
    client = _Client()
    read = []
    monkeypatch.setattr(authoring_tools, "current", lambda: None)

    async def listed(c):
        read.append(c)
        return []

    async def closed(c):
        pass

    monkeypatch.setattr(node_helpers, "list_online_friends", listed)
    monkeypatch.setattr(node_helpers, "close_friends_list", closed)
    widget = FriendNameEdit(get_clients=lambda: [client])
    monkeypatch.setattr(widget, "_tell_later", lambda _text: None)

    await widget._pick_from(0)

    assert read == [client]
