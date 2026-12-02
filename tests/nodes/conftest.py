"""Every node test runs under the press guard, with the run's press hold installed (Stage 5 of #301)."""

import pytest
from bartleby.runtime.arbiter import Arbiter, Owner
from bartleby.runtime.press_leases import leasing_presses

from bartlebot.bot.machine import PRESS
from tests.conftest import FakeMachine
from tests.press_guard import guarding


@pytest.fixture(autouse=True)
def press_guard(monkeypatch):
    """Fail a test whose node sends a key or click under no lease.

    The test's FakeMachines share one arbiter, and every press is leased on it as
    ``BotMachine.run`` leases it (``press_hold``): a press through core's helpers takes its
    own, so what the guard finds is a send of the node's own outside any lease.
    """
    arbiter = Arbiter()
    monkeypatch.setattr(FakeMachine, "make_arbiter", staticmethod(lambda: arbiter))
    with leasing_presses(lambda client: arbiter.acquire(client, Owner.HOTKEY, detail=PRESS)), guarding() as unleased:
        yield arbiter
    assert not unleased, "sent under no lease:\n" + "\n".join(unleased)
