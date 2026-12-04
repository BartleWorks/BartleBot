"""A node that plays for one player only (NodeSpec.solo): Run refuses its bot with more than one client."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from bartlebot.bot.schema import BotConfig, StateModel
from bartlebot.controller.run import solo_nodes
from bartlebot.nodes.param_schema import NodeSpec


def _bot() -> BotConfig:
    game = StateModel(id="g", node_type="play_bloop_minigame", label="Bloop vs. Sinek", params={"zone": "Z/One"})
    rest = StateModel(id="s", node_type="sleep", params={})
    return BotConfig(id="b", name="B", initial="g", recovery_state="g", states=[game, rest], transitions=[])


def _check(config, players: int):
    from bartlebot.controller.run import Run  # noqa: PLC0415

    host = SimpleNamespace(
        _documents=SimpleNamespace(loaded_config=config),
        _client_manager=SimpleNamespace(clients=[object()] * players),
        _window=None,
    )
    return Run._check_solo.__get__(host)


def test_solo_nodes_names_each_state_whose_node_is_solo():
    specs = {"play_bloop_minigame": NodeSpec(description="", solo=True), "sleep": NodeSpec(description="")}
    assert solo_nodes(_bot().states, specs) == ["Bloop vs. Sinek"]


def test_the_bloop_minigame_is_solo():
    assert solo_nodes(_bot().states) == ["Bloop vs. Sinek"]


def test_run_refuses_a_solo_node_with_two_players(monkeypatch):
    import bartlebot.controller.run as run_module  # noqa: PLC0415

    shown = []
    monkeypatch.setattr(run_module.QMessageBox, "critical", lambda parent, title, text: shown.append((title, text)))

    assert _check(_bot(), 2)() is False
    assert shown and "2 players" in shown[0][1] and "'Bloop vs. Sinek'" in shown[0][1]


def test_run_lets_one_player_through(monkeypatch):
    import bartlebot.controller.run as run_module  # noqa: PLC0415

    monkeypatch.setattr(run_module.QMessageBox, "critical", MagicMock(side_effect=AssertionError("refused")))

    assert _check(_bot(), 1)() is True
