"""The node page on its own, out of the panel. Its cards are ``tests/options/test_node_page_cards.py``."""

from __future__ import annotations

from PyQt6.QtWidgets import QLabel

from bartlebot.bot.schema import FlagCondition, FlagGroup, StateModel, TransitionModel
from bartlebot.gui.canvas.node_page import NodePage

STATE = StateModel(id="a", node_type="sleep", label="Wait")


def test_building_and_showing_the_page_never_shows_a_parentless_widget(qapp, parentless_shows):
    page = NodePage()
    page.show_state(STATE, [STATE], [], "a", "a")

    assert parentless_shows == []


def test_clear_lets_go_of_the_state_so_an_edit_no_longer_reaches_it(qapp):
    page = NodePage()
    page.show_state(STATE.model_copy(), [STATE], [], "a", "a")
    shown = page.state
    page.clear()
    page.node_label_edit.setText("Changed")

    assert page.state is None
    assert shown.label == "Wait"


def _chips(page, name):
    return [w.text() for w in page.findChildren(QLabel, name)]


def test_an_incoming_edge_with_a_condition_is_not_shown_as_always(qapp):
    """#198: the condition chip names what the edge is taken on, and its tooltip holds it whole."""
    source = StateModel(id="s", node_type="branch", label="Which rack")
    guard = [FlagGroup(flags=[FlagCondition(variable="Next Search Point", compare="==", value=2)])]
    edges = [
        TransitionModel(trigger="advance", source="s", dest="a", flag_groups=guard),
        TransitionModel(trigger="advance", source="s", dest="a", when="SUCCESS"),
    ]
    page = NodePage()
    page.show_state(STATE, [STATE, source], edges, "s", "s")

    # The sleep node's own unrouted SUCCESS is the other one.
    assert _chips(page, "conn_return_chip") == ["SUCCESS", "SUCCESS"]
    (condition,) = page.findChildren(QLabel, "conn_condition_chip")
    assert (condition.full_text(), condition.toolTip()) == ("Next Search Point == 2", "Next Search Point == 2")


def test_an_unlisted_node_shows_a_blank_type_not_the_last_nodes(qapp):
    page = NodePage()
    page.show_state(STATE.model_copy(), [STATE], [], "a", "a")
    game = StateModel(id="g", node_type="play_bloop_minigame", params={"zone": "Z/One"})
    page.show_state(game, [STATE, game], [], "a", "a")

    assert page._node_type_combo.currentIndex() == -1
    assert page.state is game and game.node_type == "play_bloop_minigame"
