"""What Monster Chasm's Bloop vs. Sinek minigame is made of: Bloop's moves, the entities that show
the game's state, the places the player goes, and how long each thing takes.

Sinek queues five tokens, and Bloop's timeline has five slots. Each round, both next tokens are
used: Bloop wins the round if its token beats Sinek's, and loses it, losing health, to a wrong
token or an empty slot. Sinek falls when its health runs out. The player makes Bloop's tokens: a
professor asked for a move leaves to make it and comes back with it on the move's generator, where
the player collects it (one in hand at a time) and deposits it at the Bloop Action Transmitter.

Every fact here is from tools/probe_monster_chasm.py's recording of a win (its OUTCOME, 2026-12-04)
or the user's play. Sinek's tokens are named by their entity IDs only: what Sinek calls its moves
is not known, only which of Bloop's beats each.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass


class Move(enum.Enum):
    """One of Bloop's moves, as a professor's menu offers it."""

    SWIPE = "Swipe"
    HEADBUTT = "Headbutt"
    COUNTER = "Counter"
    #: Beats any of Sinek's tokens and does far more damage, but takes Tarrak 150 s to make.
    ULTIMATE = "Ultimate"


#: Which of Bloop's moves beats each of Sinek's tokens, by the token's entity ID (the user's
#: table; every round of the recorded win was scored by it).
SINEK_TOKENS: dict[str, Move] = {
    "AH-DARK_Monster_ActionOne": Move.COUNTER,
    "AH-DARK_Monster_ActionTwo": Move.SWIPE,
    "AH-DARK_Monster_ActionThree": Move.HEADBUTT,
    "AH-DARK_Monster_ActionFour": Move.COUNTER,
    "AH-DARK_Monster_ActionFive": Move.SWIPE,
    "AH-DARK_Monster_ActionSix": Move.HEADBUTT,
}

#: The move each token on Bloop's timeline is, by entity ID. The numbering is not Sinek's.
BLOOP_TOKENS: dict[str, Move] = {
    "AH-DARK_Player_ActionOne": Move.SWIPE,
    "AH-DARK_Player_ActionTwo": Move.HEADBUTT,
    "AH-DARK_Player_ActionThree": Move.COUNTER,
    "AH-DARK_Player_ActionSpecial": Move.ULTIMATE,
}

#: A generator's token, by entity ID. The Ultimate has none: it is ready when Tarrak is back.
#: Entities of the same names also come and go under the map (z about 130), and are not the
#: generators': a generator's floats above it, at z 2100-2150, so only one above COIN_MIN_Z is.
COINS: dict[str, Move] = {
    "AH-DARK-Bloop-Swipe-Coin": Move.SWIPE,
    "AH-DARK-Bloop-Headbutt-Coin": Move.HEADBUTT,
    "AH-DARK-Bloop-Block-Coin": Move.COUNTER,
}
COIN_MIN_Z = 1500.0

#: Five of these show while the minigame runs: they appear as it starts and leave as it ends.
RUNNING = "AH-DARK-DUNGEON-ActionGoo"
#: The boss chest, which appears as Sinek falls: the minigame is won.
WON = "AH_Kaiju_Evil_A_01"

#: A professor's menu, and the text of each move's entry on it (the bot's skeleton).
MENU_PATH = ["WorldView", "NPCServicesWin"]
MENU_OPTION_PATH = [*MENU_PATH, "ControlSprite", "optionsLayout", "NPCServicesOptionWindow", "OptionButton"]
MENU_TEXT: dict[Move, str] = {
    Move.SWIPE: "Swipe Action",
    Move.HEADBUTT: "Headbutt Action",
    Move.COUNTER: "Counter Action",
    Move.ULTIMATE: "Ultimate Attack!",
}


class Professor(enum.Enum):
    """A professor, by the entity ID that is gone while the professor is making a token."""

    TARRAK = "AH-DARK-DungeonHelper-Tarrak"
    IGNUS = "AH-DARK-DungeonHelper-Ignus"
    IONE = "AH-DARK-DungeonHelper-Ione"


#: Tarrak, farthest from the transmitter, makes only the Ultimate, and the other two the rest:
#: the user's way of playing it, and the bot's.
#:
#: A professor's menu lists the four moves, but none whose generator holds a token, and shows three
#: entries without scrolling: the Ultimate, last, shows only while one of the others is gone.
REGULAR_PROFESSORS = (Professor.IGNUS, Professor.IONE)

#: The number of tokens each timeline holds.
TIMELINE_LENGTH = 5

#: Sinek's slots, the next token first, and Bloop's, mirroring them. Bloop's last two are inferred
#: from the spacing: the recorded run never queued more than three.
SLOT_Y = 1480.0
SLOT_Z = 1744.0
SINEK_SLOT_X = (-100.0, 96.0, 292.0, 492.0, 696.0)
BLOOP_SLOT_X = (-656.0, -844.0, -1032.0, -1220.0, -1408.0)
#: A token within this of the slots' line sits in its timeline. A new token of Bloop's starts
#: under the map and rises into its slot, and is not counted until it is there.
SLOT_REACH = 60.0

# --- timings --------------------------------------------------------------------------------

#: A round, start to start: steady, and not paused by the Ultimate's cutscene.
ROUND_SECONDS = 12.2
#: How long a professor is away making a move's token, and Tarrak the Ultimate.
MAKE_SECONDS = 10.4
ULTIMATE_MAKE_SECONDS = 150.3
#: The Ultimate's cutscene, from the round that uses it. It reads as a dialogue, and holds the
#: player still.
CUTSCENE_SECONDS = 7.0
#: The wizard's walking speed (median of 93 walks), and what starting and stopping cost a walk.
WALK_SPEED = 407.0
WALK_START_SECONDS = 0.3
#: At a professor: the prompt, the menu and the click. At a generator or the transmitter: the
#: prompt and the press.
REQUEST_SECONDS = 2.0
PICKUP_SECONDS = 1.0
DEPOSIT_SECONDS = 1.0


@dataclass(frozen=True)
class Place:
    """Somewhere the player interacts: where it stands to, and where it steps back to."""

    name: str
    interact: tuple[float, float, float]
    reset: tuple[float, float, float]

    @property
    def ground(self) -> tuple[float, float]:
        return self.interact[0], self.interact[1]


# From the bot's skeleton (bots/25_ahmarra/monster-chasm.json), but for Tarrak's interact point:
# the skeleton's lay about 470 from him, and this is where the recording found his entity.
PROFESSOR_PLACES: dict[Professor, Place] = {
    Professor.TARRAK: Place("Tarrak", (998.75, 3836.88, 1872.54), (470.81, 3887.03, 1876.05)),
    Professor.IGNUS: Place("Ignus", (847.29, 3246.51, 1831.23), (462.46, 3279.88, 1833.57)),
    Professor.IONE: Place("Ione", (899.33, 2825.35, 1801.77), (490.28, 3006.65, 1814.45)),
}
GENERATOR_PLACES: dict[Move, Place] = {
    Move.SWIPE: Place("Swipe generator", (381.47, 2522.32, 1780.56), (51.91, 2565.68, 1783.6)),
    Move.HEADBUTT: Place("Headbutt generator", (-492.77, 2505.19, 1779.36), (-106.68, 2564.34, 1783.5)),
    Move.COUNTER: Place("Counter generator", (-62.2, 2758.82, 1797.11), (-64.66, 2543.57, 1782.05)),
    Move.ULTIMATE: Place("Ultimate generator", (-978.26, 3040.99, 1816.85), (-671.02, 3221.49, 1829.48)),
}
TRANSMITTER = Place("Bloop Action Transmitter", (-87.21, 2388.08, 1771.17), (-70.3, 2603.99, 1786.28))


def make_seconds(move: Move) -> float:
    return ULTIMATE_MAKE_SECONDS if move is Move.ULTIMATE else MAKE_SECONDS


def walk_seconds(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """About how long a walk from *a* to *b* takes, on the ground: the platform is open, so the
    straight line is close to the route."""
    distance = math.dist(a[:2], b[:2])
    return 0.0 if distance < 1.0 else WALK_START_SECONDS + distance / WALK_SPEED
