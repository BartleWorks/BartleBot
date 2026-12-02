"""The app shell's one arbiter (Stage 2 of #301)."""

from __future__ import annotations

import ast
from pathlib import Path

import bartlebot

_PACKAGE = Path(bartlebot.__file__).parent


def test_the_app_makes_one_arbiter_and_nothing_else_in_bartlebot_makes_its_own():
    """The run and the authoring tools take the controller's; an Arbiter made anywhere else splits ownership."""
    made = []
    for path in _PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "Arbiter":
                made.append(path.relative_to(_PACKAGE).as_posix())
    assert made == ["app_controller.py"]
