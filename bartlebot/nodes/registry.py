from bartlebot.nodes.combat_and_healing.collect_wisps import NODE_SPEC as _collect_wisps_spec
from bartlebot.nodes.combat_and_healing.collect_wisps import run as collect_wisps_run
from bartlebot.nodes.combat_and_healing.handle_combat import NODE_SPEC as _handle_combat_spec
from bartlebot.nodes.combat_and_healing.handle_combat import run as handle_combat_run
from bartlebot.nodes.combat_and_healing.handle_potions import NODE_SPEC as _handle_potions_spec
from bartlebot.nodes.combat_and_healing.handle_potions import run as handle_potions_run
from bartlebot.nodes.control_flow.branch import NODE_SPEC as _branch_spec
from bartlebot.nodes.control_flow.branch import run as branch_run
from bartlebot.nodes.control_flow.check_health_and_mana import NODE_SPEC as _check_health_and_mana_spec
from bartlebot.nodes.control_flow.check_health_and_mana import run as check_health_and_mana_run
from bartlebot.nodes.control_flow.check_level_scaling import NODE_SPEC as _check_level_scaling_spec
from bartlebot.nodes.control_flow.check_level_scaling import run as check_level_scaling_run
from bartlebot.nodes.control_flow.check_zone import NODE_SPEC as _check_zone_spec
from bartlebot.nodes.control_flow.check_zone import run as check_zone_run
from bartlebot.nodes.control_flow.set_variables import NODE_SPEC as _set_variables_spec
from bartlebot.nodes.control_flow.set_variables import run as set_variables_run
from bartlebot.nodes.interaction.click_path import NODE_SPEC as _click_path_spec
from bartlebot.nodes.interaction.click_path import run as click_path_run
from bartlebot.nodes.interaction.collect_item import NODE_SPEC as _collect_item_spec
from bartlebot.nodes.interaction.collect_item import run as collect_item_run
from bartlebot.nodes.interaction.collect_reagent import NODE_SPEC as _collect_reagent_spec
from bartlebot.nodes.interaction.collect_reagent import run as collect_reagent_run
from bartlebot.nodes.interaction.interact import NODE_SPEC as _interact_spec
from bartlebot.nodes.interaction.interact import run as interact_run
from bartlebot.nodes.interaction.interact_menu import NODE_SPEC as _interact_menu_spec
from bartlebot.nodes.interaction.interact_menu import run as interact_menu_run
from bartlebot.nodes.interaction.wait_for_dialogue import NODE_SPEC as _wait_for_dialogue_spec
from bartlebot.nodes.interaction.wait_for_dialogue import run as wait_for_dialogue_run
from bartlebot.nodes.minigames.play_bloop_minigame import NODE_SPEC as _play_bloop_minigame_spec
from bartlebot.nodes.minigames.play_bloop_minigame import run as play_bloop_minigame_run
from bartlebot.nodes.param_schema import NodeSpec, ParamField
from bartlebot.nodes.teleportation.mark_location import NODE_SPEC as _mark_location_spec
from bartlebot.nodes.teleportation.mark_location import run as mark_location_run
from bartlebot.nodes.teleportation.sync_in_zone import NODE_SPEC as _sync_in_zone_spec
from bartlebot.nodes.teleportation.sync_in_zone import run as sync_in_zone_run
from bartlebot.nodes.teleportation.teleport_to_friend import NODE_SPEC as _teleport_to_friend_spec
from bartlebot.nodes.teleportation.teleport_to_friend import run as teleport_to_friend_run
from bartlebot.nodes.teleportation.teleport_to_marked_location import NODE_SPEC as _teleport_to_marked_location_spec
from bartlebot.nodes.teleportation.teleport_to_marked_location import run as teleport_to_marked_location_run
from bartlebot.nodes.teleportation.teleport_to_world_hub import NODE_SPEC as _teleport_to_world_hub_spec
from bartlebot.nodes.teleportation.teleport_to_world_hub import run as teleport_to_world_hub_run
from bartlebot.nodes.teleportation.teleport_to_xyz import NODE_SPEC as _teleport_to_xyz_spec
from bartlebot.nodes.teleportation.teleport_to_xyz import run as teleport_to_xyz_run
from bartlebot.nodes.teleportation.walk_to_xyz import NODE_SPEC as _walk_to_xyz_spec
from bartlebot.nodes.teleportation.walk_to_xyz import run as walk_to_xyz_run
from bartlebot.nodes.utility.change_realm import NODE_SPEC as _change_realm_spec
from bartlebot.nodes.utility.change_realm import run as change_realm_run
from bartlebot.nodes.utility.handle_level_scaling import NODE_SPEC as _handle_level_scaling_spec
from bartlebot.nodes.utility.handle_level_scaling import run as handle_level_scaling_run
from bartlebot.nodes.utility.quicksell import NODE_SPEC as _quicksell_spec
from bartlebot.nodes.utility.quicksell import run as quicksell_run
from bartlebot.nodes.utility.relog import NODE_SPEC as _relog_spec
from bartlebot.nodes.utility.relog import run as relog_run
from bartlebot.nodes.utility.sleep import NODE_SPEC as _sleep_spec
from bartlebot.nodes.utility.sleep import run as sleep_run
from bartlebot.nodes.zone_entry.enter_dungeon import NODE_SPEC as _enter_dungeon_spec
from bartlebot.nodes.zone_entry.enter_dungeon import run as enter_dungeon_run
from bartlebot.nodes.zone_entry.enter_gauntlet import NODE_SPEC as _enter_gauntlet_spec
from bartlebot.nodes.zone_entry.enter_gauntlet import run as enter_gauntlet_run
from bartlebot.nodes.zone_entry.enter_zone import NODE_SPEC as _enter_zone_spec
from bartlebot.nodes.zone_entry.enter_zone import run as enter_zone_run
from bartlebot.nodes.zone_entry.enter_zone_via_object import NODE_SPEC as _enter_zone_via_object_spec
from bartlebot.nodes.zone_entry.enter_zone_via_object import run as enter_zone_via_object_run
from bartlebot.nodes.zone_entry.open_skeleton_key_door import NODE_SPEC as _open_skeleton_key_door_spec
from bartlebot.nodes.zone_entry.open_skeleton_key_door import run as open_skeleton_key_door_run

NODE_REGISTRY: dict = {
    "change_realm": change_realm_run,
    "click_path": click_path_run,
    "enter_zone": enter_zone_run,
    "handle_potions": handle_potions_run,
    "teleport_to_world_hub": teleport_to_world_hub_run,
    "sync_in_zone": sync_in_zone_run,
    "walk_to_xyz": walk_to_xyz_run,
    "teleport_to_xyz": teleport_to_xyz_run,
    "enter_dungeon": enter_dungeon_run,
    "enter_gauntlet": enter_gauntlet_run,
    "interact": interact_run,
    "interact_menu": interact_menu_run,
    "open_skeleton_key_door": open_skeleton_key_door_run,
    "quicksell": quicksell_run,
    "enter_zone_via_object": enter_zone_via_object_run,
    "handle_combat": handle_combat_run,
    "collect_item": collect_item_run,
    "collect_reagent": collect_reagent_run,
    "check_health_and_mana": check_health_and_mana_run,
    "collect_wisps": collect_wisps_run,
    "mark_location": mark_location_run,
    "teleport_to_marked_location": teleport_to_marked_location_run,
    "teleport_to_friend": teleport_to_friend_run,
    "sleep": sleep_run,
    "wait_for_dialogue": wait_for_dialogue_run,
    "check_level_scaling": check_level_scaling_run,
    "check_zone": check_zone_run,
    "handle_level_scaling": handle_level_scaling_run,
    "relog": relog_run,
    "set_variables": set_variables_run,
    "branch": branch_run,
    "play_bloop_minigame": play_bloop_minigame_run,
}

NODE_SPECS: dict[str, NodeSpec] = {
    "change_realm": _change_realm_spec,
    "click_path": _click_path_spec,
    "enter_zone": _enter_zone_spec,
    "handle_potions": _handle_potions_spec,
    "teleport_to_world_hub": _teleport_to_world_hub_spec,
    "sync_in_zone": _sync_in_zone_spec,
    "walk_to_xyz": _walk_to_xyz_spec,
    "teleport_to_xyz": _teleport_to_xyz_spec,
    "enter_dungeon": _enter_dungeon_spec,
    "enter_gauntlet": _enter_gauntlet_spec,
    "interact": _interact_spec,
    "interact_menu": _interact_menu_spec,
    "open_skeleton_key_door": _open_skeleton_key_door_spec,
    "quicksell": _quicksell_spec,
    "enter_zone_via_object": _enter_zone_via_object_spec,
    "handle_combat": _handle_combat_spec,
    "collect_item": _collect_item_spec,
    "collect_reagent": _collect_reagent_spec,
    "check_health_and_mana": _check_health_and_mana_spec,
    "collect_wisps": _collect_wisps_spec,
    "mark_location": _mark_location_spec,
    "teleport_to_marked_location": _teleport_to_marked_location_spec,
    "teleport_to_friend": _teleport_to_friend_spec,
    "sleep": _sleep_spec,
    "wait_for_dialogue": _wait_for_dialogue_spec,
    "check_level_scaling": _check_level_scaling_spec,
    "check_zone": _check_zone_spec,
    "handle_level_scaling": _handle_level_scaling_spec,
    "relog": _relog_spec,
    "set_variables": _set_variables_spec,
    "branch": _branch_spec,
    "play_bloop_minigame": _play_bloop_minigame_spec,
}

# Convenience alias — param schemas derived from NODE_SPECS so there is one source of truth
NODE_PARAM_SCHEMAS: dict[str, list[ParamField]] = {k: v.params for k, v in NODE_SPECS.items()}


#: Words a node name keeps lowercase after its first word, as Unreal's node names do
#: (bartleby-core/docs/UI_TEXT.md, N3).
_SMALL_WORDS = frozenset({"a", "an", "and", "at", "by", "for", "in", "of", "on", "or", "the", "to", "via"})

#: Words a node name writes in capitals, as a param's label does: Walk to XYZ.
_ACRONYMS = {"xyz": "XYZ"}


def node_display_name(node_type: str) -> str:
    """What the node browser calls a node type, and the label a new node of it starts with.

    Examples:
        enter_zone_via_list → "Enter Zone via List"
        handle_combat       → "Handle Combat"
    """
    words = node_type.split("_")
    return " ".join(_ACRONYMS.get(w) or (w if i and w in _SMALL_WORDS else w.capitalize()) for i, w in enumerate(words))


# Ordered category groupings used by the GUI dropdown.
# Node types within each category are sorted alphabetically.
NODE_CATEGORIES: list[tuple[str, list[str]]] = [
    (
        "Zone Entry",
        [
            "enter_dungeon",
            "enter_gauntlet",
            "enter_zone",
            "enter_zone_via_object",
            "open_skeleton_key_door",
        ],
    ),
    (
        "Teleportation",
        [
            "mark_location",
            "sync_in_zone",
            "teleport_to_friend",
            "teleport_to_marked_location",
            "teleport_to_world_hub",
            "teleport_to_xyz",
            "walk_to_xyz",
        ],
    ),
    (
        "Combat and Healing",
        [
            "collect_wisps",
            "handle_combat",
            "handle_potions",
        ],
    ),
    (
        "Interaction",
        [
            "click_path",
            "collect_item",
            "collect_reagent",
            "interact",
            "interact_menu",
            "wait_for_dialogue",
        ],
    ),
    (
        "Control Flow",
        [
            "branch",
            "check_health_and_mana",
            "check_level_scaling",
            "check_zone",
            "set_variables",
        ],
    ),
    (
        "Utility",
        [
            "change_realm",
            "handle_level_scaling",
            "quicksell",
            "relog",
            "sleep",
        ],
    ),
]

#: Nodes a bot can run that no category lists, so neither the node browser nor the site's
#: Reference shows them: Play Bloop Minigame, while the Monster Chasm bot it was made for is
#: not released.
UNLISTED_NODES: frozenset[str] = frozenset({"play_bloop_minigame"})

NODE_TYPE_TO_CATEGORY: dict[str, str] = {
    node_type: category for category, node_types in NODE_CATEGORIES for node_type in node_types
}
