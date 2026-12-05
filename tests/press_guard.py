"""The press guard: a node test fails if its node sends a key or click under no lease (Stage 5 of #301).

``FakeClient``'s inputs (``send_key``, ``send_hotkey``, ``mouse_handler.click_window`` and ``click``,
``use_potion``) are :class:`GuardedInput` mocks. While :func:`guarding` is on, each call notes
whether the code making it held a lease on its client (core's ``held_here``), and the ones made
under none are what it yields. ``tests/nodes/conftest.py`` turns it on for every node test, with
the run's press hold installed as ``BotMachine.run`` installs it, so a press through core's
helpers takes its own lease as in a run, and a send of a node's own must take one.

A test that puts a mock of its own in place of one of these inputs is outside the guard for that
input. So is one that patches a helper of core's whole, such as ``click_by_path``: the real
helper's lease is core's to test.
"""

from __future__ import annotations

import contextlib
import traceback
from collections.abc import Iterator
from unittest.mock import AsyncMock

from bartleby.runtime.arbiter import held_here

#: The unleased inputs noted while the guard is on, as "what, from where"; None while it is off.
_unleased: list[str] | None = None


class GuardedInput(AsyncMock):
    """An input of a FakeClient's that tells the guard, at each call, whether it was leased."""

    def _get_child_mock(self, **kwargs):
        return AsyncMock(**kwargs)

    async def _execute_mock_call(self, *args, **kwargs):
        client = self.__dict__.get("_guarded_client")
        if _unleased is not None and client is not None and held_here(client) is None:
            _unleased.append(f"{self._extract_mock_name()}, from {_sender()}")
        return await super()._execute_mock_call(*args, **kwargs)


def guarded(client, name: str) -> GuardedInput:
    """A guarded input of *client*'s, named *name* in what the guard reports."""
    mock = GuardedInput(name=name)
    mock.__dict__["_guarded_client"] = client
    return mock


def _sender() -> str:
    """The innermost frame of the app's own code: the function that sent the input."""
    for frame in reversed(traceback.extract_stack()):
        path = frame.filename.replace("\\", "/")
        if ("/bartlebot/" in path or "/bartleby/" in path) and "/tests/" not in path:
            return f"{path.rsplit('/', 1)[-1]}:{frame.lineno} {frame.name}"
    return "a test"


@contextlib.contextmanager
def guarding() -> Iterator[list[str]]:
    """Note every guarded input sent under no lease while this is on; yields the list."""
    global _unleased  # noqa: PLW0603 - one test at a time per process
    noted: list[str] = []
    _unleased = noted
    try:
        yield noted
    finally:
        _unleased = None
