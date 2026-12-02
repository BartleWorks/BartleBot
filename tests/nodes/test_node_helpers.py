"""Tests for node_helpers zone matching utilities."""

import asyncio
import itertools
import logging
from unittest.mock import AsyncMock, patch

import pytest
from bartleby.runtime.game import dialog_captions
from bartleby.runtime.paths import (
    MESSAGE_BOX_CAPTION_PATH,
    MESSAGE_BOX_CENTER,
    MESSAGE_BOX_RIGHT,
)
from wizwalker import XYZ, MemoryReadError

import bartlebot.nodes.node_helpers as nh
from bartlebot.nodes import walking
from bartlebot.nodes.node_helpers import (
    all_in_zone,
    all_left_zone,
    entity_name_matches,
    entity_name_predicate,
    find_closest_entity_by_name,
    find_entities_by_name,
    zone_matches,
)
from tests.conftest import (
    FakeClient,
    FakeEntity,
    FakeMachine,
    ModalScreen,
    message_box_patches,
    prompt_at,
    zone_unreadable_at_first,
)
from tests.node_helper_patches import patch_helper, set_helper


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("25", 25.0), ("0:25", 25.0), ("1:05", 65.0), ("<center>12</center>", 12.0), ("", None), ("Ready", None)],
)
def test_parse_countdown_reads_seconds_or_minutes_and_seconds(text, seconds):
    assert nh.parse_countdown(text) == seconds


async def test_teleport_cooldown_is_zero_while_the_hub_button_is_enabled():
    with (
        patch_helper("is_enabled_by_path", AsyncMock(return_value=True)),
        patch_helper("get_text_by_path", AsyncMock(return_value="25")) as read_timer,
    ):
        assert await nh.teleport_cooldown(FakeClient()) == 0.0
    read_timer.assert_not_called()


@pytest.mark.parametrize(("timer", "left"), [("25", 25.0), ("", None)])
async def test_teleport_cooldown_reads_the_timer_while_the_buttons_are_disabled(timer, left):
    with (
        patch_helper("is_enabled_by_path", AsyncMock(return_value=False)),
        patch_helper("get_text_by_path", AsyncMock(return_value=timer)),
    ):
        assert await nh.teleport_cooldown(FakeClient()) == left


#: Somewhere and somewhere else — reach_sigil_prompt only ever passes these through.
_SIGIL = XYZ(0.0, 0.0, 0.0)
_RESET = XYZ(1.0, 0.0, 0.0)

# ---------------------------------------------------------------------------
# zone_matches — pure function, no async
# ---------------------------------------------------------------------------


def test_zone_matches_exact_hit():
    assert zone_matches("WizardCity/WC_Hub", "WizardCity/WC_Hub") is True


def test_zone_matches_exact_miss():
    assert zone_matches("WizardCity/WC_Ravenwood", "WizardCity/WC_Hub") is False


def test_zone_matches_star_wildcard():
    assert zone_matches("WizardCity/WC_Hub", "WizardCity/*") is True


def test_zone_matches_star_wildcard_different_world():
    assert zone_matches("Krokotopia/KT_Hub", "WizardCity/*") is False


def test_zone_matches_star_any_world():
    assert zone_matches("Krokotopia/KT_Hub", "*/KT_Hub") is True


def test_zone_matches_question_mark():
    assert zone_matches("WizardCity/WC_Hub", "WizardCity/WC_Hu?") is True
    assert zone_matches("WizardCity/WC_Hub", "WizardCity/WC_Hu??") is False


def test_zone_matches_star_all_zones():
    assert zone_matches("WizardCity/WC_Hub", "*") is True
    assert zone_matches("Krokotopia/KT_Market", "*") is True


def test_zone_matches_case_sensitive():
    assert zone_matches("wizardcity/wc_hub", "WizardCity/*") is False


def test_zone_matches_none_actual_returns_false():
    # zone_name() returns None during loading screens; must not raise
    assert zone_matches(None, "WizardCity/WC_Hub") is False
    assert zone_matches(None, "WizardCity/*") is False


def test_zone_matches_malformed_pattern_is_literal_not_an_error():
    # fnmatch treats an unbalanced bracket as a literal, so this must not raise
    # and matches only the zone of that exact name.
    assert zone_matches("WizardCity/WC_Hub", "[unclosed") is False
    assert zone_matches("[unclosed", "[unclosed") is True


# A dungeon and its Challenge Mode copy are one zone to a bot (#143). One case per suffix the
# game uses, since no dungeon shares another's.
_COPIES = [
    ("Aquila/AQ_Z02_Atlantea", "Aquila/AQ_Z02_Atlantea_Hard"),
    ("Marleybone/G14_Gauntlet/MB_Z06_Rooftop", "Marleybone/G14_Gauntlet/MB_Z06_Rooftop_Challenge"),
    ("Karamelle/Interiors/KM_Z10_ThroneRoom_B", "Karamelle/Interiors/KM_Z10_ThroneRoom_B_Adv"),
    ("Darkmoor/Interiors/DM_Z04I08_BogOfVengeance", "Darkmoor/Interiors/DM_Z04I08_BogOfVengeanceAdv"),
]


@pytest.mark.parametrize(("ordinary", "copy"), _COPIES)
def test_zone_matches_a_challenge_mode_copy_of_a_named_zone(ordinary, copy):
    assert zone_matches(copy, ordinary) is True


@pytest.mark.parametrize(("ordinary", "copy"), _COPIES)
def test_zone_matches_a_named_copy_against_its_ordinary_zone(ordinary, copy):
    """Both ways: a bot recorded in Challenge Mode still runs in normal mode."""
    assert zone_matches(ordinary, copy) is True


def test_zone_matches_only_the_copy_of_that_zone():
    """Atlantea02_Hard is the copy of Atlantea02, not of Atlantea, though it starts with it."""
    assert zone_matches("Aquila/AQ_Z02_Atlantea02_Hard", "Aquila/AQ_Z02_Atlantea") is False
    assert zone_matches("Aquila/AQ_Z02_Atlantea_Hard", "Aquila/AQ_Z02_Atlantea02") is False


def test_zone_matches_does_not_take_an_easy_copy_for_a_challenge_copy():
    easy = "Wallaru/Interiors/WL_Z02_I10_OutbackDungeon_Easy"
    assert zone_matches(easy, "Wallaru/Interiors/WL_Z02_I10_OutbackDungeon") is False


def test_zone_matches_a_glob_against_a_copy_through_its_ordinary_zone():
    assert zone_matches("Aquila/AQ_Z02_Atlantea_Hard", "Aquila/AQ_Z02_Atlant?a") is True


_PA_01_03 = "Housing_PA_Gauntlet/PA_Gauntlet_01/PA_Gauntlet_01_03"
_PA_40_03 = "Housing_PA_Gauntlet/PA_Gauntlet_40/PA_Gauntlet_40_03"


def test_zone_matches_a_gauntlet_room_in_any_level_band():
    """The players' levels pick the band; a bot recorded in one runs in every other."""
    assert zone_matches(_PA_40_03, _PA_01_03) is True
    assert zone_matches(_PA_01_03, _PA_40_03) is True
    assert zone_matches("Housing_PA_Gauntlet/PA_Gauntlet_80/PA_Gauntlet_80_03", _PA_40_03) is True


def test_zone_matches_only_the_same_room_across_bands():
    assert zone_matches("Housing_PA_Gauntlet/PA_Gauntlet_40/PA_Gauntlet_40_04", _PA_01_03) is False


def test_zone_matches_a_glob_over_the_lowest_band_takes_in_every_band():
    assert zone_matches(_PA_40_03, "Housing_PA_Gauntlet/PA_Gauntlet_01/*") is True


def test_zone_matches_does_not_merge_numbered_rooms():
    """_T1 to _T3 are three rooms of one dungeon, not three bands."""
    sunken = "WizardCity/WC_Streets/Interiors/WC_Sunken_City_T"
    assert zone_matches(sunken + "2", sunken + "1") is False


def test_zone_matches_a_glob_naming_only_the_copy_still_refuses_the_ordinary_zone():
    """A glob is the one way left to tell the two apart."""
    assert zone_matches("Aquila/AQ_Z02_Atlantea_Hard", "*_Hard") is True
    assert zone_matches("Aquila/AQ_Z02_Atlantea", "*_Hard") is False


# ---------------------------------------------------------------------------
# entity_name_matches — pure function, no async
# ---------------------------------------------------------------------------


def test_entity_name_plain_is_the_whole_id():
    assert entity_name_matches("Stone", "Stone") is True


def test_entity_name_plain_is_case_insensitive():
    assert entity_name_matches("Stone", "stone") is True
    assert entity_name_matches("Black Lotus", "BLACK LOTUS") is True


def test_entity_name_plain_never_matches_part_of_an_id():
    # #144: "Stone" sent collect_reagent to an NPC and to two other reagents.
    assert entity_name_matches("ZF-STONE-NPC10", "Stone") is False
    assert entity_name_matches("Sandstone", "Stone") is False
    assert entity_name_matches("AetherOre", "Ore") is False


def test_entity_name_plain_miss():
    assert entity_name_matches("Stone", "Kraken") is False


def test_entity_name_wildcard_is_how_to_ask_for_part_of_an_id():
    assert entity_name_matches("Sandstone", "*Stone*") is True
    assert entity_name_matches("ZF-STONE-NPC10", "*Stone*") is True


def test_entity_name_wildcard_anchors_the_whole_name():
    # The bug behind the enemy-wildcard fix: a wildcard used to be a literal character that matched
    # nothing. It now globs, and anchored, so a leading "*" is load-bearing.
    assert entity_name_matches("Bandit/BanditThug", "*Bandit*") is True
    assert entity_name_matches("Bandit/BanditThug", "Bandit*") is True
    assert entity_name_matches("Krokotopia/BanditThug", "Bandit*") is False


def test_entity_name_wildcard_is_case_insensitive():
    assert entity_name_matches("Bandit/BanditThug", "*bandit*") is True


def test_entity_name_question_mark():
    assert entity_name_matches("Rank3", "Rank?") is True
    assert entity_name_matches("Rank30", "Rank?") is False


def test_entity_name_none_actual_returns_false():
    assert entity_name_matches(None, "Cyclops") is False
    assert entity_name_matches(None, "*Cyclops*") is False


def test_entity_name_malformed_pattern_is_literal_not_an_error():
    # fnmatch treats an unbalanced bracket as a literal, so this must not raise
    # and must behave like any other anchored pattern.
    assert entity_name_matches("[unclosed", "[unclosed") is True
    assert entity_name_matches("a [unclosed name", "[unclosed") is False
    assert entity_name_matches("a [unclosed name", "*[unclosed*") is True


# ---------------------------------------------------------------------------
# find_closest_entity_by_name — async
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_find_closest_plain_name_never_uses_vague_name():
    """WizSprinter's vague-name search is a substring match, which a plain name no longer is."""
    client = FakeClient()
    client.find_closest_by_predicate.return_value = FakeEntity("Stone")

    found = await find_closest_entity_by_name(client, "Stone")

    assert found is not None
    client.find_closest_by_vague_name.assert_not_awaited()
    client.find_closest_by_predicate.assert_awaited_once()


@pytest.mark.asyncio
async def test_find_closest_wildcard_uses_predicate():
    client = FakeClient()
    client.find_closest_by_predicate.return_value = FakeEntity("Bandit/BanditThug")

    found = await find_closest_entity_by_name(client, "*Bandit*")

    assert found is not None
    client.find_closest_by_vague_name.assert_not_awaited()
    client.find_closest_by_predicate.assert_awaited_once()


@pytest.mark.asyncio
async def test_find_entities_plain_name_keeps_only_the_exact_id():
    client = FakeClient()
    entities = [FakeEntity("Stone"), FakeEntity("ZF-STONE-NPC10"), FakeEntity("Sandstone"), FakeEntity("stone")]

    async def _filter(predicate):
        return [e for e in entities if await predicate(e)]

    client.get_base_entities_with_predicate.side_effect = _filter

    found = await find_entities_by_name(client, "Stone")

    assert [await e.object_name() for e in found] == ["Stone", "stone"]
    client.get_base_entities_with_vague_name.assert_not_awaited()


@pytest.mark.asyncio
async def test_find_entities_wildcard_uses_predicate():
    client = FakeClient()
    client.get_base_entities_with_predicate.return_value = [FakeEntity("FungusWort")]

    found = await find_entities_by_name(client, "*Fungi*")

    assert len(found) == 1
    client.get_base_entities_with_vague_name.assert_not_awaited()
    client.get_base_entities_with_predicate.assert_awaited_once()


# ---------------------------------------------------------------------------
# entity_name_predicate — the matcher both search helpers hand to WizSprinter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_predicate_accepts_and_rejects_by_name():
    predicate = entity_name_predicate("Bandit*")

    assert await predicate(FakeEntity("BanditThug")) is True
    assert await predicate(FakeEntity("Krokotopia/BanditThug")) is False


@pytest.mark.asyncio
async def test_predicate_skips_entity_that_despawned():
    """A dead entity mid-scan is skipped, not allowed to abort the whole search."""
    predicate = entity_name_predicate("Bandit*")

    gone = FakeEntity("BanditThug")
    gone.object_template = AsyncMock(side_effect=MemoryReadError("read failed"))
    assert await predicate(gone) is False


@pytest.mark.asyncio
async def test_predicate_skips_entity_without_a_template():
    predicate = entity_name_predicate("Bandit*")

    templateless = FakeEntity("BanditThug")
    templateless.object_template = AsyncMock(return_value=None)
    assert await predicate(templateless) is False


# ---------------------------------------------------------------------------
# all_in_zone — async, uses FakeClient-style mocks
# ---------------------------------------------------------------------------


def _make_client(zone: str):
    c = AsyncMock()
    c.zone_name = AsyncMock(return_value=zone)
    return c


@pytest.mark.asyncio
async def test_all_in_zone_exact_all_match():
    clients = [_make_client("WizardCity/WC_Hub"), _make_client("WizardCity/WC_Hub")]
    assert await all_in_zone(clients, "WizardCity/WC_Hub") is True


@pytest.mark.asyncio
async def test_all_in_zone_exact_partial_match():
    clients = [_make_client("WizardCity/WC_Hub"), _make_client("WizardCity/WC_Ravenwood")]
    assert await all_in_zone(clients, "WizardCity/WC_Hub") is False


@pytest.mark.asyncio
async def test_all_in_zone_wildcard_all_match():
    clients = [_make_client("WizardCity/WC_Hub"), _make_client("WizardCity/WC_Ravenwood")]
    assert await all_in_zone(clients, "WizardCity/*") is True


@pytest.mark.asyncio
async def test_all_in_zone_wildcard_partial_match():
    clients = [_make_client("WizardCity/WC_Hub"), _make_client("Krokotopia/KT_Hub")]
    assert await all_in_zone(clients, "WizardCity/*") is False


# ---------------------------------------------------------------------------
# all_left_zone — async, uses FakeClient-style mocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_left_zone_exact_all_left():
    clients = [_make_client("WizardCity/WC_Ravenwood"), _make_client("Krokotopia/KT_Hub")]
    assert await all_left_zone(clients, "WizardCity/WC_Hub") is True


@pytest.mark.asyncio
async def test_all_left_zone_exact_still_present():
    clients = [_make_client("WizardCity/WC_Hub"), _make_client("WizardCity/WC_Ravenwood")]
    assert await all_left_zone(clients, "WizardCity/WC_Hub") is False


@pytest.mark.asyncio
async def test_all_left_zone_wildcard_all_left():
    clients = [_make_client("Krokotopia/KT_Hub"), _make_client("Krokotopia/KT_Market")]
    assert await all_left_zone(clients, "WizardCity/*") is True


@pytest.mark.asyncio
async def test_all_left_zone_wildcard_one_still_matches():
    # One client is still in a WizardCity zone — should NOT be considered "left"
    clients = [_make_client("WizardCity/WC_Ravenwood"), _make_client("Krokotopia/KT_Hub")]
    assert await all_left_zone(clients, "WizardCity/*") is False


@pytest.mark.asyncio
async def test_all_left_zone_wildcard_same_prefix_as_destination():
    # Documents the known hazard: if from_zone wildcard matches the destination
    # zone too, all_left_zone stays False even after the zone transition.
    clients = [_make_client("WizardCity/WC_GreatSpyre_DF3"), _make_client("WizardCity/WC_GreatSpyre_DF3")]
    assert await all_left_zone(clients, "WizardCity/*") is False


# ---------------------------------------------------------------------------
# _get_window_from_path — traversal across ambiguously named siblings
#
# Wizard101 reuses window names between siblings: wndCharacter has two children both
# named "ButtonLayout", only one of which holds the group invite button. These tests
# pin the backtracking that makes INVITE_TO_GROUP_BUTTON_PATH resolve correctly.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# find_windows_by_path / resolve_path_match — paths that match several elements
#
# A list menu whose rows are structurally identical is ambiguous by path: every row
# completes it. The first match wins silently unless the caller narrows it by the text
# the row displays or by its position.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# click_until_gone — close buttons need retrying
#
# A single close click is unreliable: an overlapping window can swallow it, and clicks
# sent mid-animation get dropped. Retrying until the button itself disappears turns
# "we clicked it" into "it actually closed".
# ---------------------------------------------------------------------------


class _DialogStack:
    """Message boxes, top first, read by caption; the first `dropped` clicks are lost."""

    def __init__(self, captions: list[str], *, dropped: int = 0):
        self.captions = list(captions)
        self.dropped = dropped
        self.clicks: list = []

    async def text(self, _client, path):
        return self.captions[0] if self.captions and path == MESSAGE_BOX_CAPTION_PATH else ""

    async def click(self, _client, path):
        self.clicks.append(path)
        if self.dropped:
            self.dropped -= 1
        elif self.captions:
            self.captions.pop(0)
        return True

    def patches(self):
        return (
            patch_helper("get_text_by_path", new=AsyncMock(side_effect=self.text)),
            patch_helper("click_by_path", new=AsyncMock(side_effect=self.click)),
        )


async def test_click_until_dialog_gone_clicks_again_when_the_click_is_dropped(monkeypatch):
    set_helper(monkeypatch, "WINDOW_CLOSE_RETRY_INTERVAL", 0.01)
    stack = _DialogStack(["Are you sure?"], dropped=2)
    text, click = stack.patches()
    with text, click:
        assert await nh.click_until_dialog_gone(None, MESSAGE_BOX_CENTER) is True

    assert stack.clicks == [MESSAGE_BOX_CENTER] * 3


async def test_click_until_dialog_gone_stops_at_the_next_dialog_behind_it():
    """A different caption is the next box, which is the caller's to read and answer."""
    stack = _DialogStack(["Are you sure?", "Something else entirely."])
    text, click = stack.patches()
    with text, click:
        assert await nh.click_until_dialog_gone(None, MESSAGE_BOX_CENTER) is True

    assert stack.clicks == [MESSAGE_BOX_CENTER]
    assert stack.captions == ["Something else entirely."]


async def test_click_until_dialog_gone_clicks_nothing_with_no_dialog_up():
    stack = _DialogStack([])
    text, click = stack.patches()
    with text, click:
        assert await nh.click_until_dialog_gone(None, MESSAGE_BOX_CENTER) is True

    assert stack.clicks == []


async def test_click_until_dialog_gone_is_false_when_the_dialog_stays(monkeypatch):
    set_helper(monkeypatch, "WINDOW_CLOSE_TIMEOUT", 0.05)
    set_helper(monkeypatch, "WINDOW_CLOSE_RETRY_INTERVAL", 0.01)
    stack = _DialogStack(["Are you sure?"], dropped=10**6)
    text, click = stack.patches()
    with text, click:
        assert await nh.click_until_dialog_gone(None, MESSAGE_BOX_CENTER) is False


# ---------------------------------------------------------------------------
# open_friends_list and the two friends-list windows
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The friend profile popup's buttons: the #280 diagnostic
# ---------------------------------------------------------------------------


class _Rect:
    def __init__(self, x1, y1, x2, y2):
        self.x1, self.y1, self.x2, self.y2 = x1, y1, x2, y2


class _Win:
    def __init__(self, name, rect=(0, 0, 1, 1), visible=True, children=()):
        self._name, self._rect, self._visible, self._children = name, rect, visible, list(children)

    async def name(self):
        return self._name

    async def children(self):
        return self._children

    async def is_visible(self):
        return self._visible

    async def scale_to_client(self):
        return _Rect(*self._rect)


class _RootHolder:
    def __init__(self, root_window):
        self.root_window = root_window


def _profile_tree():
    invite = _Win("btnInvite", (439, 133, 464, 158))
    wishlist = _Win("btnCharacterWishlistInspection", (439, 199, 464, 224), visible=False)
    layout = _Win("ButtonLayout", children=[invite, wishlist])
    other_layout = _Win("ButtonLayout")
    popup = _Win("wndCharacter", (400, 90, 500, 300), children=[other_layout, layout, _Win("lblCharacterName")])
    root = _Win("root", children=[_Win("WorldView", children=[_Win("windowHUD", children=[popup])])])
    return _RootHolder(root)


async def test_profile_buttons_reports_each_button_with_its_rectangle_and_visibility():
    text = await nh.friend_profile_buttons(_profile_tree())
    assert text == (
        "popup@(400,90,500,300), btnInvite@(439,133,464,158), btnCharacterWishlistInspection hidden@(439,199,464,224)"
    )


async def test_profile_buttons_says_so_when_the_popup_is_not_open():
    assert await nh.friend_profile_buttons(_RootHolder(_Win("root"))) == "popup missing"


async def test_profile_buttons_never_raises():
    class Broken:
        @property
        def root_window(self):
            raise RuntimeError("memory read failed")

    assert (await nh.friend_profile_buttons(Broken())).startswith("<unreadable:")


# ---------------------------------------------------------------------------
# Waiting for the profile buttons to settle (#280)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# identify_modal / modal_showing — caption first, buttons as fallback
# ---------------------------------------------------------------------------


def _caption_patch(text: str):
    """Patch the caption read so the client appears to be showing `text`."""

    return patch_helper("get_text_by_path", new=AsyncMock(return_value=text))


_EXIT_CAPTION = (
    "If you leave a Dungeon you will lose all your progress in the Dungeon and will "
    "have to start over at the beginning.<br>Are you sure you want to leave now?"
)


# ---------------------------------------------------------------------------
# resolve_modal — confirm questions, dismiss refusals, report the refusals
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ModalAwareRetry and await_instance_prompt
# ---------------------------------------------------------------------------


async def test_retry_answers_the_dialog_instead_of_pressing_the_button():
    """A client behind a modal is not lagging — the button it would press is unreachable."""
    import bartlebot.nodes.node_helpers as nh_mod

    patches, clicked = message_box_patches((MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))
    action = AsyncMock()
    with patches[0], patches[1], _caption_patch(_EXIT_CAPTION):
        await nh_mod.ModalAwareRetry(action)(FakeClient())

    assert clicked == [MESSAGE_BOX_CENTER]
    action.assert_not_called()


async def test_retry_falls_through_when_nothing_is_on_screen():
    """Outside a dungeon the wrapper must be invisible — stragglers still get retried."""
    import bartlebot.nodes.node_helpers as nh_mod

    patches, _ = message_box_patches(())
    action = AsyncMock()
    client = FakeClient()
    with patches[0], patches[1], _caption_patch(""):
        await nh_mod.ModalAwareRetry(action)(client)

    action.assert_awaited_once_with(client)


async def test_retry_records_a_refusal_and_stops_pressing():
    """poll_each_until_seen only reports who was seen, so the refusal has to be carried out."""

    import bartlebot.nodes.node_helpers as nh_mod

    patches, _ = message_box_patches((MESSAGE_BOX_CENTER,))
    action = AsyncMock()
    retry = nh_mod.ModalAwareRetry(action)
    with patches[0], patches[1], _caption_patch("You cannot change Areas while in a Gauntlet."):
        await retry(FakeClient())

    assert retry.refusal == dialog_captions.GAUNTLET_NO_ZONE_CHANGE
    action.assert_not_called()


async def test_await_instance_prompt_returns_as_soon_as_it_answers():
    """No reason to sit out the rest of the Safety Delay once the dialog is gone."""
    import bartlebot.nodes.node_helpers as nh_mod

    patches, clicked = message_box_patches((MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT))
    with patches[0], patches[1], _caption_patch(_EXIT_CAPTION):
        outcome = await nh_mod.await_instance_prompt(FakeClient(), delay=30, poll_interval=0)

    assert outcome.answered is True
    assert clicked == [MESSAGE_BOX_CENTER]


async def test_await_instance_prompt_gives_up_quietly_when_no_prompt_appears():
    """The common case: no dungeon involved, so the wait expires and the node carries on."""
    import bartlebot.nodes.node_helpers as nh_mod

    patches, clicked = message_box_patches(())
    with patches[0], patches[1], _caption_patch(""):
        outcome = await nh_mod.await_instance_prompt(FakeClient(), delay=0.01, poll_interval=0)

    assert outcome == (False, None)
    assert clicked == []


async def test_answer_instance_prompts_reports_one_clients_refusal_for_the_group():
    """Clients cross together, so a refusal for one condemns the move for all."""

    import bartlebot.nodes.node_helpers as nh_mod

    ok, blocked = FakeClient(), FakeClient()

    async def caption(client, _path):
        return "You cannot change Areas while in a Gauntlet." if client is blocked else ""

    patches, _ = message_box_patches((MESSAGE_BOX_CENTER,))
    with patches[0], patches[1], patch_helper("get_text_by_path", new=AsyncMock(side_effect=caption)):
        refusal = await nh_mod.answer_instance_prompts([ok, blocked], delay=0.01, poll_interval=0)

    assert refusal == dialog_captions.GAUNTLET_NO_ZONE_CHANGE


# ---------------------------------------------------------------------------
# teleport_via_friends_list: Go To Friend, once the profile has settled
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# list_online_friends / resolve_friend_name
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# reach_prompt / clear_stale_prompt
#
# The reset-and-retry routine every prompt-raising node shares. Driven here with
# INTERACT_PROMPT, whose checks read FakeClient.is_in_npc_range directly.
# ---------------------------------------------------------------------------


async def test_reach_prompt_stands_at_reset_first_even_with_no_prompt_showing():
    """A prompt reading absent may only be on its way: a client just off a loading screen
    beside another object raises that object's prompt a moment later, and approaching
    straight from there presses X on it (#152). So the reset is unconditional."""
    client = FakeClient()
    prompt_at(client, _SIGIL)

    reached = await nh.reach_prompt(FakeMachine(), [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0)

    assert reached is True
    assert [call.args[0] for call in client.walk_to.call_args_list] == [_RESET, _SIGIL]


async def test_only_the_walk_to_the_prompt_approaches_an_object_never_the_reset(monkeypatch, walk_double):
    """An interact point inside its object is walked to the object's edge (walking._in_front);
    the reset is open floor, and walked to as it is."""
    from bartlebot.nodes import walking  # noqa: PLC0415

    asked = []

    async def _walk(machine, client, number, goal, avoid, approach=False, *rest):
        asked.append((tuple(goal), approach))
        return await walk_double(machine, client, number, goal, avoid, approach, *rest)

    monkeypatch.setattr(walking, "walk_one", _walk)
    client = FakeClient()
    prompt_at(client, _SIGIL)

    assert await nh.reach_prompt(FakeMachine(), [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0)
    assert asked == [(tuple(_RESET), False), (tuple(_SIGIL), True)]


async def test_reach_prompt_clears_a_stale_prompt_first():
    """A prompt already on screen is not the one this run raised, and pressing X on it
    would use whatever the client happens to be standing next to."""
    client = FakeClient()
    prompt_at(client, _SIGIL, initially=True)
    machine = FakeMachine()

    reached = await nh.reach_prompt(machine, [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0)

    assert reached is True
    assert [call.args[0] for call in client.walk_to.call_args_list] == [_RESET, _SIGIL]
    assert any("Pre-existing interact prompt on client(s) [1]" in msg for msg, _ in machine.logs)


async def test_reach_prompt_waits_out_a_prompt_that_arrives_late_at_reset():
    """The #152 race itself: the stale prompt is not up when the node starts, appears once
    the client is at reset, and then clears. The approach waits for all of that."""
    client = FakeClient()
    reads = iter([False, True, True, False])  # node start, then at reset: late, late, gone

    async def _showing():
        last = client.walk_to.call_args_list[-1].args[0] if client.walk_to.call_args_list else None
        if last == _SIGIL:
            return True
        return next(reads, False)

    client.is_in_npc_range.side_effect = _showing

    reached = await nh.reach_prompt(FakeMachine(), [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.5, 0)

    assert reached is True
    assert [call.args[0] for call in client.walk_to.call_args_list] == [_RESET, _SIGIL]
    assert next(reads, "spent") == "spent"


async def test_settle_prompt_clear_restarts_when_the_prompt_flickers_back():
    """One absent read is not a settled one: a prompt that reappears restarts the count."""
    client = FakeClient()
    client.is_in_npc_range.side_effect = itertools.chain([False, True, False], itertools.repeat(False))

    with patch.object(nh, "PROMPT_CLEAR_SETTLE", 0):
        still = await nh.settle_prompt_clear([client], nh.INTERACT_PROMPT, 0.5, 0)

    assert still == [False]
    # Absent, back, then two absent reads in a row.
    assert client.is_in_npc_range.call_count == 4


async def test_reach_prompt_fails_without_approaching_when_reset_never_clears(monkeypatch):
    monkeypatch.setattr(nh, "PROMPT_CLEAR_SETTLE", 0)
    """A prompt still up at reset_xyz means reset is in range of something; approaching
    from there would carry that prompt to the object, so the node fails instead."""
    client = FakeClient()
    client.is_in_npc_range.return_value = True
    machine = FakeMachine()

    reached = await nh.reach_prompt(machine, [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0, fail_on_miss=False)

    assert reached is False
    client.walk_to.assert_called_once_with(_RESET)
    assert any(
        msg.startswith("FAILURE: interact prompt would not clear at reset_xyz on client(s) [1]")
        and level == logging.WARNING
        for msg, level in machine.logs
    )


async def test_reach_prompt_resets_and_retries_after_a_miss():
    client = FakeClient()
    # The prompt shows only once the client is back at the point for the second time:
    # reset, point, reset, point.
    client.is_in_npc_range.side_effect = lambda: client.walk_to.call_count >= 4

    reached = await nh.reach_prompt(FakeMachine(), [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.05, 0)

    assert reached is True
    assert [call.args[0] for call in client.walk_to.call_args_list] == [_RESET, _SIGIL, _RESET, _SIGIL]


async def test_reach_prompt_gives_up_after_max_retries_and_logs_the_failure():
    client = FakeClient()
    machine = FakeMachine()

    reached = await nh.reach_prompt(machine, [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0)

    assert reached is False
    # The first reset, then one teleport to the point and one reset per attempt.
    assert client.walk_to.call_count == 1 + nh.MAX_RETRIES * 2
    assert any(
        msg == f"FAILURE: interact prompt never appeared after {nh.MAX_RETRIES} attempts" and level == logging.WARNING
        for msg, level in machine.logs
    )


async def test_reach_prompt_leaves_a_miss_to_the_caller_when_asked():
    """enter_zone_via_object carries on with whichever clients did get the prompt, so a
    miss there is not the node's failure and must not be logged as one. Those clients have
    to still be at the point for that: back at reset, X would reach no object, or another."""
    machine = FakeMachine()
    client = FakeClient()

    reached = await nh.reach_prompt(machine, [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0, fail_on_miss=False)

    assert reached is False
    assert not any(level >= logging.WARNING for _, level in machine.logs)
    assert client.walk_to.call_args_list[-1].args[0] is _SIGIL


async def test_reach_prompt_skips_the_clear_when_the_caller_has_done_it():
    client = FakeClient()
    prompt_at(client, _SIGIL)

    reached = await nh.reach_prompt(
        FakeMachine(), [client], _SIGIL, _RESET, nh.INTERACT_PROMPT, 0.01, 0, clear_first=False
    )

    assert reached is True
    client.walk_to.assert_called_once_with(_SIGIL)


async def test_clear_stale_prompt_labels_clients_by_the_numbers_given():
    """A node working on a subset of the party names its clients by party position."""
    idle, stale = FakeClient(), FakeClient()
    prompt_at(stale, initially=True)
    machine = FakeMachine()

    cleared = await nh.clear_stale_prompt(machine, [idle, stale], _RESET, nh.INTERACT_PROMPT, 0.01, 0, numbers=[2, 4])

    assert cleared is True
    assert any("client(s) [4]" in msg for msg, _ in machine.logs)
    idle.walk_to.assert_called_once_with(_RESET)
    stale.walk_to.assert_called_once_with(_RESET)


async def test_clear_stale_prompt_resets_quietly_without_one():
    """Nothing was showing, so nothing is worth a log line, but the reset still happens."""
    client = FakeClient()
    machine = FakeMachine()

    cleared = await nh.clear_stale_prompt(machine, [client], _RESET, nh.INTERACT_PROMPT, 0.01, 0)

    assert cleared is True
    client.walk_to.assert_called_once_with(_RESET)
    assert machine.logs == []


async def test_clear_stale_prompt_names_only_the_clients_still_showing(monkeypatch):
    monkeypatch.setattr(nh, "PROMPT_CLEAR_SETTLE", 0)
    clear, stuck = FakeClient(), FakeClient()
    stuck.is_in_npc_range.return_value = True
    machine = FakeMachine()

    cleared = await nh.clear_stale_prompt(machine, [clear, stuck], _RESET, nh.INTERACT_PROMPT, 0.01, 0)

    assert cleared is False
    assert any("on client(s) [2]" in msg and level == logging.WARNING for msg, level in machine.logs)


# ---------------------------------------------------------------------------
# reach_sigil_prompt
#
# The half enter_dungeon shares between its normal and Team-Up tails. It lived
# twice, once per node, until the two were merged — the node tests cover
# it through each tail; these cover it directly.
# ---------------------------------------------------------------------------


async def test_reach_sigil_prompt_resets_then_walks_once_when_the_prompt_appears():
    client = FakeClient()
    client.zone_name.return_value = "Hub"

    with patch.object(nh, "all_at_dungeon_entrance", new=AsyncMock(return_value=True)):
        reached = await nh.reach_sigil_prompt(FakeMachine(), [client], "Hub", _SIGIL, _RESET, 0.01, 0)

    assert reached is True
    assert [call.args[0] for call in client.walk_to.call_args_list] == [_RESET, _SIGIL]


async def test_reach_sigil_prompt_refuses_from_the_wrong_zone():
    """The pre-condition, and the one failure that must not teleport: a client somewhere
    else is not a client whose sigil is at these coordinates."""
    client = FakeClient()
    client.zone_name.return_value = "Elsewhere"

    reached = await nh.reach_sigil_prompt(FakeMachine(), [client], "Hub", _SIGIL, _RESET, 0.01, 0)

    assert reached is False
    client.walk_to.assert_not_called()


async def test_reach_sigil_prompt_gives_up_after_max_retries():
    client = FakeClient()
    client.zone_name.return_value = "Hub"

    reached = await nh.reach_sigil_prompt(FakeMachine(), [client], "Hub", _SIGIL, _RESET, 0.01, 0)

    assert reached is False
    # The first reset, then one sigil teleport and one reset teleport per attempt.
    assert client.walk_to.call_count == 1 + nh.MAX_RETRIES * 2


async def test_reach_sigil_prompt_clears_a_stale_prompt_first():
    """A prompt already on screen is not the one this run raised, and entering on it
    would enter whatever the client happens to be standing on."""
    client = FakeClient()
    client.zone_name.return_value = "Hub"

    with (
        patch_helper("is_visible_by_path", new=AsyncMock(return_value=True)),
        patch.object(nh, "all_at_dungeon_entrance", new=AsyncMock(return_value=True)),
        patch.object(nh, "none_at_dungeon_entrance", new=AsyncMock(return_value=True)),
    ):
        reached = await nh.reach_sigil_prompt(FakeMachine(), [client], "Hub", _SIGIL, _RESET, 0.01, 0)

    assert reached is True
    assert [call.args[0] for call in client.walk_to.call_args_list] == [_RESET, _SIGIL]


# ---------------------------------------------------------------------------
# poll_each_until_seen — stop_fn early exit
# ---------------------------------------------------------------------------


async def test_poll_each_until_seen_stops_early_when_stop_fn_fires():
    """stop_fn ends the poll as soon as it fires, without waiting out the full timeout —
    even though a straggler has not been seen and the timeout has not elapsed."""
    calls = itertools.count()

    async def check_fn(client):
        return client is _SEEN

    async def action_fn(_client):
        return None

    _SEEN = object()
    seen_at_stop = []

    async def stop_fn(seen_clients):
        seen_at_stop.append(list(seen_clients))
        next(calls)
        return True

    result = await nh.poll_each_until_seen(
        [_SEEN, object()], check_fn, action_fn, timeout=100.0, poll_interval=0, stop_fn=stop_fn
    )

    assert result == {0}
    assert seen_at_stop == [[_SEEN]]


async def test_poll_each_until_seen_ignores_stop_fn_until_someone_is_seen():
    """stop_fn is never even called while nobody has triggered — nothing to recover to."""
    stop_fn = AsyncMock(return_value=True)

    async def check_fn(_client):
        return False

    async def action_fn(_client):
        return None

    result = await nh.poll_each_until_seen(
        [object()], check_fn, action_fn, timeout=0.02, poll_interval=0, stop_fn=stop_fn
    )

    assert result == set()
    stop_fn.assert_not_called()


async def test_poll_each_until_seen_default_behavior_unaffected_by_stop_fn():
    """Without stop_fn, behavior is unchanged: polls until everyone is seen."""
    client = FakeClient()
    client.zone_name = AsyncMock(side_effect=["Src", "Dst"])

    async def check_fn(c):
        return await c.zone_name() == "Dst"

    result = await nh.poll_each_until_seen(
        [client], check_fn, action_fn=lambda c: c.teleport(None), timeout=1.0, poll_interval=0
    )

    assert result == {0}


# ---------------------------------------------------------------------------
# wait_for_zone_with_recovery
# ---------------------------------------------------------------------------


async def test_wait_for_zone_with_recovery_returns_none_on_plain_success():
    """No recovery needed: everyone is already in zone on the first check."""
    client = FakeClient()
    client.zone_name.return_value = "Dst"

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(FakeMachine(), [client], "Dst", 0.01, 0)

    assert result is None
    recovery.assert_not_called()


async def test_wait_for_zone_with_recovery_skips_when_nobody_arrived():
    """No client reached the target zone at all — nothing to port stragglers to, so
    recovery is never attempted and the deadline is just waited out."""
    clients = [FakeClient(), FakeClient()]
    for c in clients:
        c.zone_name.return_value = "Elsewhere"

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(FakeMachine(), clients, "Dst", 0.01, 0)

    assert result == ["Elsewhere", "Elsewhere"]
    recovery.assert_not_called()


async def test_wait_for_zone_with_recovery_tries_recovery_as_soon_as_its_viable():
    """One client is already in zone and one is not: recovery is attempted as soon as the
    straggler has settled, without waiting out the rest of the timeout first."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    # Still elsewhere on the first read (triggers recovery); in zone on every read after —
    # standing in for the recovery attempt itself having ported it.
    straggler.zone_name = AsyncMock(side_effect=itertools.chain(["Elsewhere"], itertools.repeat("Dst")))
    machine = FakeMachine()

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(machine, [arrived, straggler], "Dst", 0.01, 0, settle_grace=0)

    assert result is None
    recovery.assert_awaited_once()
    assert recovery.await_args[0][0] is machine
    assert recovery.await_args[0][1] == [arrived, straggler]
    assert recovery.await_args[0][2] == "Dst"


async def test_wait_for_zone_with_recovery_reports_failure_when_recovery_does_not_help():
    """Recovery is attempted exactly once; if the straggler still never arrives, the
    deadline is honored and the final zones are reported."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    straggler.zone_name.return_value = "Elsewhere"  # never changes, even after "recovery"

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(FakeMachine(), [arrived, straggler], "Dst", 0.01, 0)

    assert result == ["Dst", "Elsewhere"]
    recovery.assert_awaited_once()  # not retried on every subsequent poll


async def test_wait_for_zone_with_recovery_never_ports_when_recovery_is_off():
    """Zone navigation sorts out its own stragglers after the step, so it only wants the wait."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    straggler.zone_name.return_value = "Elsewhere"

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(
            FakeMachine(), [arrived, straggler], "Dst", 0.01, 0, settle_grace=0, recover=False
        )

    assert result == ["Dst", "Elsewhere"]
    recovery.assert_not_awaited()


# ---------------------------------------------------------------------------
# wait_for_zone_with_recovery — a straggler that is still arriving (#70)
# ---------------------------------------------------------------------------


async def test_a_loading_straggler_is_never_ported():
    """A client on a loading screen reads the zone it left, not the one it is entering.
    Porting it there lands the teleport after it arrives and undoes the transition."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    # Elsewhere and loading for several polls, then arrives under its own power.
    straggler.zone_name = AsyncMock(side_effect=itertools.chain(["Elsewhere"] * 3, itertools.repeat("Dst")))
    straggler.is_loading = AsyncMock(side_effect=itertools.chain([True] * 3, itertools.repeat(False)))

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(
            FakeMachine(), [arrived, straggler], "Dst", 0.01, 0, settle_grace=0
        )

    assert result is None
    recovery.assert_not_awaited()


async def test_a_loading_straggler_is_not_reported_as_a_timeout():
    """The deadline does not run out under a client that is mid-transition — reporting one
    as never-arrived is the same wrong call as porting it."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    straggler.zone_name = AsyncMock(side_effect=itertools.chain(["Elsewhere"] * 4, itertools.repeat("Dst")))
    straggler.is_loading = AsyncMock(side_effect=itertools.chain([True] * 4, itertools.repeat(False)))

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()):
        # Deadline already spent: without the loading check this returns the stale zones.
        result = await nh.wait_for_zone_with_recovery(FakeMachine(), [arrived, straggler], "Dst", 0, 0, settle_grace=0)

    assert result is None


async def test_a_straggler_whose_loading_screen_has_not_started_gets_the_settle_grace():
    """The window between a trigger firing and its loading screen appearing reads exactly
    like a client that never triggered. The grace covers it; recovery waits."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    # Never seen loading at all — arrival is the only evidence the trigger ever fired.
    straggler.zone_name = AsyncMock(side_effect=itertools.chain(["Elsewhere"] * 2, itertools.repeat("Dst")))

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(
            FakeMachine(), [arrived, straggler], "Dst", 0.01, 0, settle_grace=5.0
        )

    assert result is None
    recovery.assert_not_awaited()


async def test_a_straggler_that_stays_put_through_the_grace_is_still_recovered():
    """The grace delays recovery; it does not cancel it. A client that never triggered is
    not loading and never arrives, so it is ported once the window closes."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    straggler.zone_name.return_value = "Elsewhere"

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(
            FakeMachine(), [arrived, straggler], "Dst", 0.01, 0, settle_grace=0.02
        )

    assert result == ["Dst", "Elsewhere"]
    recovery.assert_awaited_once()


async def test_a_straggler_whose_zone_is_unreadable_is_not_ported():
    """Just off its loading screen a client reads None before the zone it reached (#282).
    Past the grace that read is no reason to port it: the port would undo the arrival."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    straggler = FakeClient()
    straggler.zone_name = AsyncMock(side_effect=itertools.chain([None] * 3, itertools.repeat("Dst")))

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(
            FakeMachine(), [arrived, straggler], "Dst", 1.0, 0, settle_grace=0
        )

    assert result is None
    recovery.assert_not_awaited()


async def test_a_zone_that_never_turns_readable_still_ends_the_wait():
    """A client logged out reads None for good: nobody is ported, and the deadline still ends the wait."""
    arrived = FakeClient()
    arrived.zone_name.return_value = "Dst"
    gone = FakeClient()
    gone.zone_name.return_value = None

    with patch.object(nh, "_attempt_zone_recovery", new=AsyncMock()) as recovery:
        result = await nh.wait_for_zone_with_recovery(FakeMachine(), [arrived, gone], "Dst", 0.02, 0, settle_grace=0)

    assert result == ["Dst", None]
    recovery.assert_not_awaited()


# ---------------------------------------------------------------------------
# skip_while_loading
# ---------------------------------------------------------------------------


async def test_skip_while_loading_suppresses_the_retry_mid_load():
    client = FakeClient()
    client.is_loading.return_value = True
    action = AsyncMock()

    await nh.skip_while_loading(action)(client)

    action.assert_not_awaited()


async def test_skip_while_loading_passes_the_retry_through_otherwise():
    client = FakeClient()
    client.is_loading.return_value = False
    action = AsyncMock()

    await nh.skip_while_loading(action)(client)

    action.assert_awaited_once_with(client)


# ---------------------------------------------------------------------------
# _attempt_zone_recovery
# ---------------------------------------------------------------------------


async def test_attempt_zone_recovery_ports_only_the_actual_stragglers():
    """A client not in zone but not the target either is the only one ported — the target
    itself and any client already in zone are left alone."""
    target = FakeClient()
    already_there = FakeClient()
    straggler = FakeClient()
    clients = [target, already_there, straggler]
    zones = ["Dst", "Dst", "Elsewhere"]
    machine = FakeMachine()

    find_target = AsyncMock(return_value=nh.ZoneTarget(index=0, name="Luke SkullHunter"))
    port = AsyncMock(return_value=nh.PortToFriendResult(seen_loading={0}))

    with (
        patch.object(nh, "find_target_in_zone", find_target),
        patch_helper("port_to_friend", port),
        patch_helper("none_loading", new=AsyncMock(return_value=True)),
    ):
        await nh._attempt_zone_recovery(machine, clients, "Dst", zones, 0)

    find_target.assert_awaited_once_with(clients, "Dst", zones=zones)
    port.assert_awaited_once()
    assert port.await_args[0][0] == [straggler]
    assert port.await_args[0][1] == "luke skullhunter"


async def test_find_target_in_zone_picks_the_first_client_there_by_player_order():
    from bartleby.runtime.game import wizard_names  # noqa: PLC0415

    clients = [FakeClient(), FakeClient(), FakeClient()]
    try:
        wizard_names.remember(clients[1], "Luke SkullHunter")
        wizard_names.remember(clients[2], "Other Name")
        target = await nh.find_target_in_zone(clients, "Dst", zones=["Elsewhere", "Dst", "Dst"])
    finally:
        wizard_names.clear_cache()

    assert (target.index, target.name, target.error) == (1, "Luke SkullHunter", "")


async def test_find_target_in_zone_reports_nobody_there():
    clients = [FakeClient(), FakeClient()]
    target = await nh.find_target_in_zone(clients, "Dst", zones=["Elsewhere", "Elsewhere"])

    assert target.index is None
    assert "no hooked client" in target.error


async def test_find_target_in_zone_reports_a_target_whose_name_is_not_known_yet():
    clients = [FakeClient(), FakeClient()]
    for c, z in zip(clients, ("Dst", "Elsewhere")):
        c.zone_name.return_value = z
    target = await nh.find_target_in_zone(clients, "Dst")

    assert target.index is None
    assert "P1" in target.error and "not been detected" in target.error


async def test_attempt_zone_recovery_gives_up_quietly_when_no_target_found():
    """Nobody is in the target zone at all — there is nothing to port anyone to, and this
    must not attempt a teleport or raise."""
    machine = FakeMachine()
    clients = [FakeClient(), FakeClient()]
    zones = ["Elsewhere", "Elsewhere"]

    find_target = AsyncMock(return_value=nh.ZoneTarget(error="no hooked client is currently in 'Dst'"))
    port = AsyncMock()

    with patch.object(nh, "find_target_in_zone", find_target), patch_helper("port_to_friend", port):
        await nh._attempt_zone_recovery(machine, clients, "Dst", zones, 0)

    port.assert_not_called()


async def test_attempt_zone_recovery_swallows_a_value_error():
    """A friend that cannot be resolved (offline, not found) must not blow up the caller's
    poll loop — wait_for_zone_with_recovery's own timeout is what reports the failure."""
    target = FakeClient()
    straggler = FakeClient()
    clients = [target, straggler]
    zones = ["Dst", "Elsewhere"]
    machine = FakeMachine()

    find_target = AsyncMock(return_value=nh.ZoneTarget(index=0, name="Luke SkullHunter"))
    port = AsyncMock(side_effect=ValueError("Could not find friend"))

    with patch.object(nh, "find_target_in_zone", find_target), patch_helper("port_to_friend", port):
        await nh._attempt_zone_recovery(machine, clients, "Dst", zones, 0)  # must not raise


# ---------------------------------------------------------------------------
# fight_target_rank / find_closest_fight_target — which entity a fight's enemy name means
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("actual", "pattern", "rank"),
    [
        ("AQ-Piranha-Guard", "AQ-Piranha-Guard", 0),
        ("aq-piranha-guard", "AQ-Piranha-Guard", 0),
        ("Adv_AQ-Piranha-Guard", "AQ-Piranha-Guard", 1),  # advanced mode's copy
        ("LM_Dog_Hero_A_01_Hard", "LM_Dog_Hero_A_01", 1),
        ("AQ-Piranha-Guard_StandIn", "AQ-Piranha-Guard", None),  # the pre-battle speaker
        ("AR-DeathSpell170-Standin-Ilga_01", "Ilga", None),
        ("Oni-War-MSBoss-L50-mini", "Oni-War-MSBoss-L50", None),  # the pet copy
        ("AQ-Piranha-Guard_StandIn", "AQ-Piranha-Guard_StandIn", 0),  # named on purpose
        ("AQ-Piranha-Guard_StandIn", "Guard_StandIn", 1),
        ("AQ-Shark-Lamia", "AQ-Piranha-Guard", None),
        (None, "AQ-Piranha-Guard", None),
    ],
)
def test_fight_target_rank(actual, pattern, rank):
    assert nh.fight_target_rank(actual, pattern) == rank


def _world(client: FakeClient, *entities: tuple[str, float]) -> dict:
    """Give *client* a world of named entities at distances, searched as WizSprinter would."""
    placed = {}
    for name, distance in entities:
        entity = FakeEntity(name)
        placed[name] = (entity, distance)

    async def closest(pred):
        matching = [(d, e) for e, d in placed.values() if await pred(e)]
        return min(matching, key=lambda m: m[0])[1] if matching else None

    client.find_closest_by_predicate.side_effect = closest
    return {name: entity for name, (entity, _d) in placed.items()}


async def test_an_exact_name_wins_over_a_closer_different_boss():
    """Golem-Steel-MBBoss-L50-1 is Mr. Incinerator; the Bellows fight must not port to it."""
    client = FakeClient()
    world = _world(client, ("Golem-Steel-MBBoss-L50-1", 10.0), ("Golem-Steel-MBBoss-L50", 500.0))
    assert await nh.find_closest_fight_target(client, "Golem-Steel-MBBoss-L50") is world["Golem-Steel-MBBoss-L50"]


async def test_a_closer_stand_in_is_never_the_fight():
    client = FakeClient()
    world = _world(client, ("AQ-Piranha-Guard_StandIn", 5.0), ("AQ-Piranha-Guard", 300.0))
    assert await nh.find_closest_fight_target(client, "AQ-Piranha-Guard") is world["AQ-Piranha-Guard"]


async def test_advanced_mode_falls_back_to_the_copy_but_not_its_stand_in_or_pet():
    client = FakeClient()
    world = _world(
        client,
        ("AQ-Piranha-Guard_StandIn", 5.0),
        ("AQ-Piranha-Guard-mini", 6.0),
        ("Adv_AQ-Piranha-Guard", 300.0),
    )
    assert await nh.find_closest_fight_target(client, "AQ-Piranha-Guard") is world["Adv_AQ-Piranha-Guard"]


async def test_only_a_stand_in_means_no_target():
    client = FakeClient()
    _world(client, ("AQ-Piranha-Guard_StandIn", 5.0))
    assert await nh.find_closest_fight_target(client, "AQ-Piranha-Guard") is None


async def test_a_wildcard_fight_name_matches_as_written():
    """A glob names its own anchoring, stand-in or not; exact-first does not apply to it."""
    client = FakeClient()
    world = _world(client, ("AQ-Piranha-Guard_StandIn", 5.0), ("AQ-Piranha-Guard", 300.0))
    assert await nh.find_closest_fight_target(client, "AQ-Piranha-Guard*") is world["AQ-Piranha-Guard_StandIn"]


# ---------------------------------------------------------------------------
# clear_modals — back out of whatever is up, never confirm it
# ---------------------------------------------------------------------------


async def _clear(screen: ModalScreen, timeout: float = 0.2):
    import bartlebot.nodes.node_helpers as nh_mod

    a, b, c = screen.patches()
    with a, b, c:
        return await nh_mod.clear_modals(FakeClient(), timeout, 0.001)


async def test_clear_modals_with_nothing_up_clicks_nothing():
    screen = ModalScreen()
    result = await _clear(screen)

    assert result.cleared is True
    assert result.dismissed == ()
    assert screen.clicked == []


async def test_clear_modals_cancels_a_question_instead_of_confirming_it():
    """Confirming the exit prompt would leave the dungeon; the caller wanted a menu, not that."""

    screen = ModalScreen((_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]))
    result = await _clear(screen)

    assert result.cleared is True
    assert result.dismissed == (dialog_captions.INSTANCE_EXIT,)
    assert screen.clicked == [MESSAGE_BOX_RIGHT]


async def test_clear_modals_closes_a_one_button_dialog_with_its_center():
    screen = ModalScreen(("Your friend is busy right now.", [MESSAGE_BOX_CENTER]))
    result = await _clear(screen)

    assert result.cleared is True
    assert screen.clicked == [MESSAGE_BOX_CENTER]


async def test_clear_modals_closes_a_dialog_the_snapshot_does_not_know():
    screen = ModalScreen(("A dialog nobody has cataloged", [MESSAGE_BOX_RIGHT]))
    result = await _clear(screen)

    assert result.cleared is True
    assert result.dismissed == (None,)


async def test_clear_modals_closes_every_dialog_in_a_stack():
    screen = ModalScreen(
        (_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]),
        ("Your friend is busy right now.", [MESSAGE_BOX_RIGHT]),
    )
    result = await _clear(screen)

    assert result.cleared is True
    assert len(result.dismissed) == 2
    assert screen.modals == []


async def test_clear_modals_gives_up_on_a_dialog_that_stays_and_names_it():

    screen = ModalScreen((_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]), stubborn=True)
    result = await _clear(screen, timeout=0.05)

    assert result.cleared is False
    assert result.disconnected is False
    assert result.key == dialog_captions.INSTANCE_EXIT


async def test_clear_modals_leaves_a_disconnect_alone():
    """Nothing on a disconnect modal helps, and the health monitor recovers the client."""
    screen = ModalScreen(("Connection Lost!", [MESSAGE_BOX_CENTER]))
    result = await _clear(screen)

    assert result.cleared is False
    assert result.disconnected is True
    assert screen.clicked == []


# ---------------------------------------------------------------------------
# wait_for_zone_with_recovery — a straggler at an instance prompt gets it answered (#281)
# ---------------------------------------------------------------------------

_BUSY_CAPTION = "Your friend is busy right now."


def _client_in_zone_once_answered(screen: ModalScreen, zone: str = "Dst"):
    """A client that stays in Src until every modal over it has been answered, then reads as in `zone`."""
    client = FakeClient()
    client.zone_name = AsyncMock(side_effect=lambda: "Src" if screen.modals else zone)
    return client


async def _wait_for_dst(screen: ModalScreen, client, timeout: float = 0.5, machine=None):
    with screen.apply():
        return await nh.wait_for_zone_with_recovery(
            machine or FakeMachine(), [client], "Dst", timeout, 0.001, settle_grace=0
        )


async def test_a_wait_for_the_zone_confirms_an_exit_prompt_that_is_still_up():
    """The prompt was left unanswered, and nothing leaves a dungeon until it is."""
    screen = ModalScreen((_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]))

    assert await _wait_for_dst(screen, _client_in_zone_once_answered(screen)) is None
    assert screen.clicked == [MESSAGE_BOX_CENTER]


async def test_a_wait_for_the_zone_answers_each_prompt_in_a_stack():
    screen = ModalScreen(
        (_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]),
        (_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]),
    )

    assert await _wait_for_dst(screen, _client_in_zone_once_answered(screen)) is None
    assert screen.clicked == [MESSAGE_BOX_CENTER, MESSAGE_BOX_CENTER]


async def test_a_wait_for_the_zone_leaves_a_dialog_it_does_not_know_alone():
    """Answering whatever shows would decline an invitation or confirm a request nobody asked about."""
    screen = ModalScreen(("A dialog nobody has cataloged", [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]))

    assert await _wait_for_dst(screen, _client_in_zone_once_answered(screen), timeout=0.02) == ["Src"]
    assert screen.clicked == []


async def test_a_wait_for_the_zone_ends_at_once_on_a_refusal_and_says_why():
    screen = ModalScreen((_BUSY_CAPTION, [MESSAGE_BOX_RIGHT]))
    machine = FakeMachine()
    started = asyncio.get_running_loop().time()

    result = await _wait_for_dst(screen, _client_in_zone_once_answered(screen), timeout=5.0, machine=machine)

    assert result == ["Src"]
    assert asyncio.get_running_loop().time() - started < 1.0
    assert any("refused the zone change" in msg for msg, _ in machine.logs)
    assert screen.clicked == [MESSAGE_BOX_RIGHT]


async def test_a_wait_for_the_zone_leaves_a_loading_clients_prompt_alone():
    """A client on a loading screen has its answer in flight already; a click now lands on nothing."""
    screen = ModalScreen((_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]))
    client = _client_in_zone_once_answered(screen)
    client.is_loading = AsyncMock(return_value=True)

    with screen.apply():
        task = asyncio.ensure_future(nh.wait_for_zone_with_recovery(FakeMachine(), [client], "Dst", 0.5, 0.001, 0))
        await asyncio.sleep(0.05)
        task.cancel()

    assert screen.clicked == []


async def test_a_wait_with_no_time_left_answers_nothing():
    """The checks that wait zero seconds, as teleport_to_marked_location's does, only read."""
    screen = ModalScreen((_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]))

    assert await _wait_for_dst(screen, _client_in_zone_once_answered(screen), timeout=0) == ["Src"]
    assert screen.clicked == []


async def test_a_prompt_answered_late_restarts_the_settle_grace():
    """The loading screen the answer opens has not started yet, so the clock for it restarts."""
    screen = ModalScreen((_EXIT_CAPTION, [MESSAGE_BOX_CENTER, MESSAGE_BOX_RIGHT]))
    client = FakeClient()
    answered_at: list[float] = []

    async def _zone():
        loop = asyncio.get_running_loop()
        if screen.modals:
            return "Src"
        answered_at.append(answered_at[0] if answered_at else loop.time())
        # Reads Src for a while after the answer, as a client does before its screen starts.
        return "Dst" if loop.time() - answered_at[0] > 0.05 else "Src"

    client.zone_name = _zone
    with screen.apply():
        # The deadline is shorter than the grace, so only the restart keeps the wait alive past it.
        result = await nh.wait_for_zone_with_recovery(FakeMachine(), [client], "Dst", 0.01, 0.001, 0.1)

    assert result is None


async def test_a_recovery_port_that_times_out_is_logged_not_raised():
    """#281: a modal blocks the Friends button, the wait for the list times out, and the run took it for a dead client."""
    from wizwalker import ExceptionalTimeout

    machine = FakeMachine()
    with patch_helper("port_to_friend", new=AsyncMock(side_effect=ExceptionalTimeout("friends list"))):
        await nh._port_stragglers(machine, 0, "someone", [FakeClient()], "Dst", 0)

    assert any("timed out" in msg and "friends list" in msg for msg, _ in machine.logs)


# ── read_zones ───────────────────────────────────────────────────────────────


async def test_read_zones_waits_until_every_zone_is_readable():
    ready, slow = FakeClient(), FakeClient()
    ready.zone_name = AsyncMock(return_value="Alpha/Hub")
    slow.zone_name = AsyncMock(side_effect=[None, None, "Beta/Hub"])

    assert await nh.read_zones([ready, slow], 1.0, 0.01) == ["Alpha/Hub", "Beta/Hub"]


async def test_read_zones_gives_back_none_for_a_zone_that_never_turns_readable():
    ready, gone = FakeClient(), FakeClient()
    ready.zone_name = AsyncMock(return_value="Alpha/Hub")
    gone.zone_name = AsyncMock(return_value=None)

    assert await nh.read_zones([ready, gone], 0.05, 0.01) == ["Alpha/Hub", None]


# ── in_expected_zone ─────────────────────────────────────────────────────────


async def test_in_expected_zone_waits_out_a_zone_just_off_its_loading_screen():
    """A None read at once would fail a node whose players were where it expected (#282)."""
    client = FakeClient()
    zone_unreadable_at_first(client, "Alpha/Hub", reads=2)
    machine = FakeMachine()

    assert await nh.in_expected_zone(machine, [client], "Alpha/Hub", 0) is True
    assert not any(level >= logging.WARNING for _, level in machine.logs)


async def test_in_expected_zone_fails_a_zone_that_never_turns_readable():
    client = FakeClient()
    client.zone_name.return_value = None
    machine = FakeMachine()

    assert await nh.in_expected_zone(machine, [client], "Alpha/Hub", 0) is False
    assert ("FAILURE: clients not in expected zone (expected='Alpha/Hub', unexpected=[None])", logging.WARNING) in (
        machine.logs
    )


async def test_in_expected_zone_fails_a_player_somewhere_else():
    client = FakeClient()
    client.zone_name.return_value = "Beta/Hub"
    machine = FakeMachine()

    assert await nh.in_expected_zone(machine, [client], "Alpha/Hub", 0) is False
    assert any("unexpected=['Beta/Hub']" in msg for msg, _ in machine.logs)


# ── _not_with ────────────────────────────────────────────────────────────────


async def test_two_unreadable_zones_are_not_with_each_other():
    """None == None names no zone: a mover and target that both read None are not together (#282)."""
    target, mover = FakeClient(), FakeClient()
    target.zone_name.return_value = None
    mover.zone_name.return_value = None

    assert await nh._not_with(FakeMachine(), target, [mover]) == [
        (0, "is in an unreadable zone, not an unreadable zone")
    ]


async def test_a_mover_seen_in_the_targets_zone_is_with_it_however_far():
    """The target can be walked off after a port (TP to player): only the zone and the sighting count."""
    target, mover = FakeClient(), FakeClient()
    mover.body.position.return_value = XYZ(400.0, 300.0, 0.0)

    assert await nh._not_with(FakeMachine(), target, [mover]) == []


async def test_each_mover_in_another_zone_is_given_its_reason():
    target, elsewhere, unreadable, here = FakeClient(), FakeClient(), FakeClient(), FakeClient()
    target.zone_name.return_value = here.zone_name.return_value = "WizardCity/WC_Hub"
    elsewhere.zone_name.return_value = "WizardCity/WC_Ravenwood"
    unreadable.zone_name.return_value = None

    assert await nh._not_with(FakeMachine(), target, [elsewhere, unreadable, here]) == [
        (0, "is in WC_Ravenwood, not WC_Hub"),
        (1, "is in an unreadable zone, not WC_Hub"),
    ]


# ── pick_up ──────────────────────────────────────────────────────────────────


class _Pickup:
    """An item whose prompt shows until an X press lands; the first *dropped* presses are lost.

    A press that lands clears the prompt *slow* seconds later, as the item is taken.
    """

    def __init__(self, client, *, dropped: int = 0, slow: float = 0.0):
        self.dropped = dropped
        self.slow = slow
        self.gone_at: float | None = None
        self.presses = 0
        client.send_key.side_effect = self._press
        client.is_in_npc_range.side_effect = self._showing

    async def _press(self, key, _seconds):
        self.presses += 1
        if self.dropped > 0:
            self.dropped -= 1
        elif self.gone_at is None:
            self.gone_at = asyncio.get_running_loop().time() + self.slow

    async def _showing(self) -> bool:
        return self.gone_at is None or asyncio.get_running_loop().time() < self.gone_at


async def test_pick_up_walks_there_presses_x_at_the_prompt_and_waits_for_it_to_clear():
    client = FakeClient()
    item = _Pickup(client)
    spot = XYZ(1.0, 2.0, 3.0)

    assert await nh.pick_up(FakeMachine(), client, 1, spot, 1.0, 0) is nh.Pickup.COLLECTED
    (where,) = client.walk_to.await_args.args
    assert tuple(where) == (1.0, 2.0, 3.0)
    client.teleport.assert_not_called()
    assert item.presses == 1


async def test_pick_up_without_a_prompt_presses_nothing():
    client = FakeClient()

    assert await nh.pick_up(FakeMachine(), client, 1, XYZ(1.0, 2.0, 3.0), 0.05, 0) is nh.Pickup.NO_PROMPT
    client.send_key.assert_not_called()


async def test_pick_up_presses_again_after_the_safety_delay_when_a_press_is_dropped(monkeypatch):
    """One press used to leave the item behind, and the node moved on or skipped it."""
    set_helper(monkeypatch, "POLL_INTERVAL", 0)
    client = FakeClient()
    item = _Pickup(client, dropped=2)

    assert await nh.pick_up(FakeMachine(), client, 1, XYZ(1.0, 2.0, 3.0), 0.05, 0) is nh.Pickup.COLLECTED
    assert item.presses == 3


async def test_pick_up_waits_for_a_slow_pickup_without_pressing_again(monkeypatch):
    set_helper(monkeypatch, "POLL_INTERVAL", 0)
    client = FakeClient()
    item = _Pickup(client, slow=0.05)

    assert await nh.pick_up(FakeMachine(), client, 1, XYZ(1.0, 2.0, 3.0), 0.2, 0) is nh.Pickup.COLLECTED
    assert item.presses == 1


async def test_pick_up_whose_prompt_stays_is_not_collected(monkeypatch):
    """It gives up after MAX_RETRIES presses, each given the Safety Delay."""
    set_helper(monkeypatch, "POLL_INTERVAL", 0)
    client = FakeClient()
    client.is_in_npc_range.return_value = True

    assert await nh.pick_up(FakeMachine(), client, 1, XYZ(1.0, 2.0, 3.0), 0.05, 0) is nh.Pickup.NOT_DISMISSED
    assert 1 < client.send_key.await_count <= nh.MAX_RETRIES


async def test_pick_up_whose_walk_fails_presses_nothing():
    from bartleby.runtime.movement.walk import WalkEnd  # noqa: PLC0415

    client = FakeClient()
    client.walk_to.return_value = WalkEnd.NO_ROUTE
    client.is_in_npc_range.return_value = True

    assert await nh.pick_up(FakeMachine(), client, 1, XYZ(1.0, 2.0, 3.0), 0.05, 0) is nh.Pickup.NOT_REACHED
    client.send_key.assert_not_called()


async def test_a_pickup_beside_an_entity_to_keep_away_from_stands_on_its_far_side():
    """#35's Streamportal: its prompt would show instead, so stand where only the reagent's does."""
    client = FakeClient()
    portal = FakeEntity("Streamportal")
    portal.location.return_value = XYZ(1000.0, 0.0, 0.0)
    client.get_base_entities_with_predicate.return_value = [portal]

    spot = await nh.pickup_spot(client, XYZ(1100.0, 0.0, 0.0), ["Streamportal"])

    off = nh.PICKUP_REACH - walking.ARRIVED_WITHIN
    assert (spot.x, spot.y, spot.z) == pytest.approx((1100.0 + off, 0.0, 0.0))


async def test_a_pickup_with_nothing_to_keep_away_from_stands_on_the_entity():
    client = FakeClient()
    client.get_base_entities_with_predicate.return_value = []

    spot = await nh.pickup_spot(client, XYZ(1100.0, 50.0, 0.0), ["Streamportal"])

    assert (spot.x, spot.y, spot.z) == (1100.0, 50.0, 0.0)


def _hall_with_a_cave_mouth():
    """A hall 4000 by 2000 with an exit of radius 300 at its middle, as #35's cave mouth."""
    from bartleby.runtime.movement.collision import MESH, WALKABLE, Solid  # noqa: PLC0415
    from bartleby.runtime.movement.route import ZoneFiles, build_planner  # noqa: PLC0415
    from bartleby.runtime.movement.zone_links import Volume  # noqa: PLC0415

    a, b, c, d = (0.0, 0.0, 0.0), (4000.0, 0.0, 0.0), (4000.0, 2000.0, 0.0), (0.0, 2000.0, 0.0)
    identity = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    floor = Solid(MESH, WALKABLE, identity, (0.0, 0.0, 0.0), 1.0, (), [a, b, c, a, c, d], [(0, 1, 2), (3, 4, 5)])
    cave = Volume("Activator Volume Teleport to the cave", (2000, 1000, 0), radius=300)
    return build_planner(ZoneFiles("Test/T_Jungle", [floor], [], {}, volumes=[cave], teleports=frozenset({cave.name})))


@pytest.fixture
def cave_mouth(monkeypatch):
    planner = _hall_with_a_cave_mouth()

    async def load(_zone):
        return planner

    monkeypatch.setattr(walking, "has_map", lambda zone: zone == "Test/T_Jungle")
    monkeypatch.setattr(walking, "load_planner", load)
    return planner


async def test_a_pickup_inside_an_exit_walks_to_the_floor_just_outside_it(cave_mouth, monkeypatch):
    """#35's cave: walking onto the spawn would leave the zone."""
    monkeypatch.setattr(nh, "PICKUP_REACH", 400.0)
    client = FakeClient()
    client.zone_name.return_value = "Test/T_Jungle"

    spot = await nh.pickup_spot(client, XYZ(2250.0, 1000.0, 0.0))

    assert cave_mouth.exits_at(spot.x, spot.y, spot.z) == []
    assert spot.x > 2250.0  # out of the mouth on the spawn's own side


async def test_a_pickup_inside_an_exit_with_no_floor_outside_within_reach_is_skipped(cave_mouth, monkeypatch):
    monkeypatch.setattr(nh, "PICKUP_REACH", 100.0)
    client = FakeClient()
    client.zone_name.return_value = "Test/T_Jungle"

    assert await nh.pickup_spot(client, XYZ(2000.0, 1000.0, 0.0)) is None
    assert await nh.pick_up(FakeMachine(), client, 1, XYZ(2000.0, 1000.0, 0.0), 0.05, 0) is nh.Pickup.IN_AN_EXIT
    client.walk_to.assert_not_called()


async def test_a_pickup_outside_every_exit_stands_on_the_entity(cave_mouth):
    client = FakeClient()
    client.zone_name.return_value = "Test/T_Jungle"

    spot = await nh.pickup_spot(client, XYZ(3500.0, 1000.0, 0.0))

    assert (spot.x, spot.y, spot.z) == (3500.0, 1000.0, 0.0)


# ---------------------------------------------------------------------------
# press_interact_until_through — a dropped press sent again
# ---------------------------------------------------------------------------


async def _always(_client):
    return True


async def _never(_client):
    return False


async def _pressed_once_more(client):
    """Through once the helper has pressed it: the first press, before the call, was dropped."""
    return client.send_key.await_count >= 1


async def test_a_press_the_game_dropped_is_sent_again():
    """The 2026-11-07 gauntlet loop: one client left on the sigil while the rest loaded in."""
    machine = FakeMachine()
    client = FakeClient()

    pressed = await nh.press_interact_until_through(
        machine, [client], showing=_always, through=_pressed_once_more, spacing=0.01, poll_interval=0
    )

    assert pressed == nh.PressedThrough(through={0}, refusal=None)
    assert client.send_key.await_count == 1
    assert any("P1 is still at the prompt; pressing X again (1/3)" in line[0] for line in machine.logs)


async def test_a_client_already_through_is_never_pressed_again():
    clients = [FakeClient(), FakeClient()]

    pressed = await nh.press_interact_until_through(
        FakeMachine(), clients, showing=_always, through=_always, spacing=0, poll_interval=0
    )

    assert pressed.through == {0, 1}
    for client in clients:
        client.send_key.assert_not_called()


async def test_only_the_client_left_behind_is_pressed_again():
    behind, through = FakeClient(), FakeClient()

    async def is_through(client):
        return client is through or client.send_key.await_count >= 1

    pressed = await nh.press_interact_until_through(
        FakeMachine(), [through, behind], showing=_always, through=is_through, spacing=0.01, poll_interval=0
    )

    assert pressed.through == {0, 1}
    through.send_key.assert_not_called()
    assert behind.send_key.await_count == 1


async def test_a_client_whose_prompt_has_gone_is_not_pressed():
    """X with no prompt up lands on whatever stands nearby."""
    client = FakeClient()

    pressed = await nh.press_interact_until_through(
        FakeMachine(), [client], showing=_never, through=_never, spacing=0.01, poll_interval=0
    )

    assert pressed.through == set()
    client.send_key.assert_not_called()


async def test_a_loading_client_is_not_pressed():
    """Its press was taken; one more would land wherever it arrives."""
    client = FakeClient()
    client.is_loading.return_value = True

    await nh.press_interact_until_through(
        FakeMachine(), [client], showing=_always, through=_never, spacing=0.01, poll_interval=0
    )

    client.send_key.assert_not_called()


# A known flake (#329): now and then presses twice, not MAX_RETRIES times, and passes alone.
# See core's tests/CLAUDE.md, "Known flakes are marked".
@pytest.mark.flaky(reruns=2)
async def test_a_client_never_through_is_pressed_max_retries_times_then_left_to_the_caller():
    client = FakeClient()

    pressed = await nh.press_interact_until_through(
        FakeMachine(), [client], showing=_always, through=_never, spacing=0.01, poll_interval=0
    )

    assert pressed.through == set()
    assert client.send_key.await_count == nh.MAX_RETRIES


async def test_presses_are_a_safety_delay_apart_counted_from_the_call(monkeypatch):
    """A press the server has taken but not answered yet must not be sent twice.

    On a clock that moves a tenth of the spacing per poll and at no other time, so the gaps
    are the helper's own: a wall clock read after the press can land a tick past the read the
    helper decided on, and under -n auto load it did.
    """
    loop = asyncio.get_event_loop()
    now = [loop.time()]
    monkeypatch.setattr(loop, "time", lambda: now[0])
    client = FakeClient()
    pressed_at: list[float] = []
    client.send_key.side_effect = lambda *_args: pressed_at.append(now[0])

    async def tick(_client):
        now[0] += 0.01
        return False

    start = now[0]
    await nh.press_interact_until_through(
        FakeMachine(), [client], showing=_always, through=tick, spacing=0.1, poll_interval=0
    )

    assert len(pressed_at) == nh.MAX_RETRIES
    gaps = [b - a for a, b in zip([start, *pressed_at], pressed_at)]
    assert all(gap >= 0.1 - 1e-9 for gap in gaps)
    assert all(gap < 0.1 + 0.02 for gap in gaps)


async def test_a_refusal_is_returned_and_nothing_is_pressed():
    patches, _ = message_box_patches((MESSAGE_BOX_CENTER,))
    client = FakeClient()
    with patches[0], patches[1], _caption_patch("You cannot change Areas while in a Gauntlet."):
        pressed = await nh.press_interact_until_through(
            FakeMachine(), [client], showing=_always, through=_never, spacing=0.01, poll_interval=0
        )

    assert pressed.refusal == dialog_captions.GAUNTLET_NO_ZONE_CHANGE
    client.send_key.assert_not_called()
