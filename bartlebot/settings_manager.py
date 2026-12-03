from __future__ import annotations

import copy
import json
import logging
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bartleby.qt.settings import store as settings_store
from bartleby.runtime.game import game_sizing
from bartleby.runtime.game.game_sizing import RIGHT_SIDEBAR_MIN_WIDTH, VALID_RESOLUTIONS
from bartleby.runtime.input import SPEED_VALUE_MAX
from bartleby.shared.account_store import AccountStore
from bartleby.shared.strategy_models import atomic_write
from bartleby.shared.vendor import product_dir, vendor_dir
from pydantic import BaseModel, ValidationError

from bartlebot.content.store_roots import dev_mode, is_inside
from bartlebot.game import pane_sizing
from bartlebot.game.pane_sizing import BOTCANVAS_DEFAULT_HEIGHT, LEFT_SIDEBAR_MIN_WIDTH
from bartlebot.options import bot_options
from bartlebot.packaging.product import NAME as PRODUCT
from bartlebot.paths import project_root

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Settings schema (structured sections only — list fields managed separately)
# ---------------------------------------------------------------------------


class _GeneralSettings(BaseModel):
    theme: str = "system"  # "light", "dark", or "system"
    maximize_on_open: bool = True
    clear_log_on_run: bool = True
    log_max_lines: int = 5000
    window_width: int = 1400
    window_height: int = 800
    left_sidebar_width: int = LEFT_SIDEBAR_MIN_WIDTH
    right_sidebar_width: int = RIGHT_SIDEBAR_MIN_WIDTH
    bottom_section_height: int = BOTCANVAS_DEFAULT_HEIGHT
    # What setup last fitted each pane to (``set_fitted_layout``), so a later setup can
    # tell its own value from one the user chose in Settings › General.
    fitted_left_sidebar_width: int | None = None
    fitted_right_sidebar_width: int | None = None
    fitted_bottom_section_height: int | None = None
    auto_save_enabled: bool = True
    auto_save_interval_seconds: int = 300
    default_safety_delay: float = 3.0
    default_refill_potions: bool = True
    default_avoid_mobs: bool = True
    default_quicksell_sell_pets: bool = True
    default_quicksell_sell_socket_wrenches: bool = False
    default_quicksell_sell_skeleton_keys: bool = False
    default_quicksell_enabled: bool = False
    quicksell_keep_list: list[str] = []
    show_quicksell_explanation: bool = True
    default_apply_archmastery: bool = False
    default_level_scaling_players: list[int] = []
    auto_group_players: bool = True
    auto_select_character: bool = True
    relog_interval_hours: float = 4.0
    disable_quick_friend_teleport: bool = True
    resize_clients: bool = False
    default_friend_name: str = ""
    favorite_realm: str = ""
    show_option_descriptions: bool = False
    show_setting_descriptions: bool = False
    streamer_mode: bool = False
    record_combat_decisions: bool = False


class _GameEmbedSettings(BaseModel):
    resolution: list[int] = [800, 600]
    # The resolution setup last fitted to one client (``set_fitted_resolution``), so a later
    # setup can tell its own value from one the user chose in Settings › Game.
    fitted_resolution: list[int] | None = None
    # The game's own display settings as the user had them, so a tiled launch can give
    # them back: UI scale, windowed resolution, and whether it ran fullscreen.
    original_ui_size: int | None = None
    original_resolution: str | None = None
    original_fullscreen: int | None = None


class _CanvasSettings(BaseModel):
    minimap_visible: bool = True
    auto_layout_on_load: bool = True
    lod_compact_threshold: float = 0.6
    snap_to_grid: bool = True
    show_failure_edges: bool = True  # superseded by failure_edge_mode; kept so an older build still reads one
    failure_edge_mode: str = "all"  # "all" | "hide_recovery" | "none" -- see canvas.bot_canvas
    zoom_step: float = 1.15  # wheel zoom multiplier per step (1.05–1.30)
    pan_animation_ms: int = 300  # smooth-pan duration in ms; 0 = instant
    grid_style: str = "dots"  # "dots" | "lines" | "none"
    bot_library_path: str = "bots"


# The authoring utilities' hotkeys (#81), by action id -- the ids are
# ``authoring_tools.AuthoringAction``'s values, spelled out here rather than imported so
# loading settings does not pull in the combat runner. An empty string is an unbound action.
DEFAULT_AUTHORING_HOTKEYS: dict[str, str] = {
    "tp_to_focused": "F2",
    "toggle_speed": "F3",
    "toggle_combat": "F4",
    "toggle_dialogue": "F5",
    "toggle_speed_authoring": "F6",
}

# The walking-speed multiple the speed toggle applies. 1.0 is the game's own speed, and
# core never writes above 2.0x. A stored value above it reads as the top of the range.
SPEED_MULTIPLIER_RANGE = (1.0, 1.0 + SPEED_VALUE_MAX / 100)


class _AuthoringSettings(BaseModel):
    speed_multiplier: float = SPEED_MULTIPLIER_RANGE[1]
    hotkeys: dict[str, str] = dict(DEFAULT_AUTHORING_HOTKEYS)


class _UpdateSettings(BaseModel):
    # Settings › General's "Check for updates at startup". An installed build only.
    check_at_startup: bool = True
    # The newest version the update popup has opened for, so it opens once per version.
    last_offered: str | None = None


_SECTION_MODELS: dict[str, type[BaseModel]] = {
    "general": _GeneralSettings,
    "game_embed": _GameEmbedSettings,
    "canvas": _CanvasSettings,
    "authoring": _AuthoringSettings,
    "updates": _UpdateSettings,
}

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

# The node hotbar's slots, keys 1-9 then 0. The steps recorded inside a dungeon, in the
# order an author usually meets them (#85): walk in, talk, reposition, fight, tidy up.
# The shipped bots use enter_zone, interact, handle_combat and walk_to_xyz most; the
# four after are what else turns up between entering a dungeon and leaving it.
DEFAULT_HOTKEY_NODES: tuple[str, ...] = (
    "enter_zone",
    "interact",
    "walk_to_xyz",
    "handle_combat",
    "collect_wisps",
    "wait_for_dialogue",
    "sleep",
    "enter_zone_via_object",
    "",
    "",
)

#: Hotbar nodes this build no longer has, and what a saved slot holding one becomes.
RETIRED_HOTKEY_NODES = {"teleport_to_coordinates": "walk_to_xyz"}

#: Authoring actions this build no longer has, whose saved key bindings are dropped.
RETIRED_AUTHORING_ACTIONS = ("xyz_sync",)

_DEFAULTS: dict[str, Any] = {
    "general": {
        "theme": "system",
        "maximize_on_open": True,
        "clear_log_on_run": True,
        "log_max_lines": 5000,
        "window_width": 1400,
        "window_height": 800,
        "left_sidebar_width": LEFT_SIDEBAR_MIN_WIDTH,
        "right_sidebar_width": RIGHT_SIDEBAR_MIN_WIDTH,
        "bottom_section_height": BOTCANVAS_DEFAULT_HEIGHT,
        "fitted_left_sidebar_width": None,
        "fitted_right_sidebar_width": None,
        "fitted_bottom_section_height": None,
        "auto_save_enabled": True,
        "auto_save_interval_seconds": 300,
        "default_safety_delay": 3.0,
        "default_refill_potions": True,
        "default_avoid_mobs": True,
        "default_quicksell_sell_pets": True,
        "default_quicksell_sell_socket_wrenches": False,
        "default_quicksell_sell_skeleton_keys": False,
        "default_quicksell_enabled": False,
        # Not a level of any option's resolution, unlike the four above: every bot
        # applies it on top of its own keep list. See quicksell.user_keep_list.
        "quicksell_keep_list": [],
        # Whether the safety check explains quicksell before each run. See
        # safety_warning_dialog._quicksell_message.
        "show_quicksell_explanation": True,
        "default_apply_archmastery": False,
        "default_level_scaling_players": [],
        "auto_group_players": True,
        "auto_select_character": True,
        "relog_interval_hours": 4.0,
        "disable_quick_friend_teleport": True,
        # Live client resize, during a run down to the run floor (Stages 3 and 6 of #301): off until it has been tried
        # on more machines than ours.
        "resize_clients": False,
        "default_friend_name": "",
        "favorite_realm": "",
        "show_option_descriptions": False,
        # The Settings dialog's own Show/Hide descriptions, apart from the sidebar's.
        "show_setting_descriptions": False,
        "streamer_mode": False,
        # wizsprinter's turn trace in the session file. Developer mode turns it on regardless;
        # see logging_setup.set_turn_trace.
        "record_combat_decisions": False,
    },
    "game_embed": {
        "resolution": [800, 600],
        "fitted_resolution": None,
        # The user's own <UISize>, <Resolution> and <IsFullscreen>, each captured once
        # before the first launch overwrites it. See SettingsManager.original_ui_size.
        "original_ui_size": None,
        "original_resolution": None,
        "original_fullscreen": None,
    },
    "canvas": {
        "minimap_visible": True,
        "auto_layout_on_load": True,
        "lod_compact_threshold": 0.6,
        "snap_to_grid": True,
        "show_failure_edges": True,
        "failure_edge_mode": "all",
        "zoom_step": 1.15,
        "pan_animation_ms": 300,
        "grid_style": "dots",
        "bot_library_path": "bots",
    },
    "authoring": {
        "speed_multiplier": SPEED_MULTIPLIER_RANGE[1],
        "hotkeys": dict(DEFAULT_AUTHORING_HOTKEYS),
    },
    # The update check (docs/INSTALLER.md, "The update check"). See gui/update_prompt.py.
    "updates": {
        "check_at_startup": True,
        "last_offered": None,
    },
    # accounts and launch_profiles are deliberately absent: they live one level up, in
    # the vendor-level store (shared.account_store), because a second product by this
    # publisher needs them and none of the rest of this file. `_migrate_accounts` moves
    # a settings file that still carries them, once.
    "recent_launches": [],
    "recent_bot_files": [],
    "autosave_origins": {},
    "recently_used_nodes": [],
    "favorite_nodes": [],
    "favorite_strategies": {},  # {StrategyKind value: [strategy id, …]}
    "favorited_hotkey_nodes": list(DEFAULT_HOTKEY_NODES),  # indices 0–9 → keys 1–9, 0
    # Whether an install has had DEFAULT_HOTKEY_NODES offered once. See _seed_hotkey_nodes.
    "hotkey_nodes_seeded": False,
    "custom_theme": {},  # {token_name: "#rrggbb"} — only overridden tokens stored
    "recent_zones": [],
    "recent_friend_names": [],
    "active_bot_strategies": {},  # {bot_uuid: bcs_uuid}
    "bot_option_overrides": {},  # {bot_uuid: {option_name: value}}
    # {bot_uuid: [sell flag option name, …]} -- sales a bot's own declaration makes that the
    # user's settings would not, which the user has run past the warning for once.
    "accepted_quicksell_sales": {},
}

# The panel floors moved to game_sizing.py, beside the arithmetic they are terms in.

#: The pane sizes setup fits to the screen (``MainWindow.fit_layout_to_launches``).
#: Each setting core's ``SettingsStore`` names, and where its default is in ``_DEFAULTS``.
_STORE_DEFAULTS: dict[str, tuple[str, str]] = {
    "theme": ("general", "theme"),
    "game_resolution": ("game_embed", "resolution"),
    "auto_select_character": ("general", "auto_select_character"),
    "disable_quick_friend_teleport": ("general", "disable_quick_friend_teleport"),
}

FITTED_LAYOUT_KEYS = ("left_sidebar_width", "right_sidebar_width", "bottom_section_height")


def default_for(section: str, key: str) -> Any:
    """The shipped default for one setting, as ``settings.json`` would hold it.

    A copy, so a caller holding a default list cannot edit ``_DEFAULTS`` itself. The
    Settings dialog reads it to mark a row that has left its default and to put one back.
    """
    return copy.deepcopy(_DEFAULTS[section][key])


def _appdata_dir() -> Path:
    """This product's own data directory, ``%APPDATA%/Bartleby/BartleBot``.

    Under the vendor rather than beside it, because three products are planned by this
    publisher and the shared data between them — the accounts and launch profiles, in
    ``shared.account_store`` — sits one level up, at the vendor root. A product directory
    named for the product, inside a directory named for the publisher, is what makes that
    layout readable rather than two peer directories with one reaching into the other.
    """
    directory = product_dir(PRODUCT)
    _adopt_legacy_appdata(directory)
    return directory


def _adopt_legacy_appdata(directory: Path) -> None:
    """Move a pre-vendor ``%APPDATA%/BartleBot`` to *directory*, once, if it is still there.

    A rename of the whole directory rather than a per-file migration: settings.json and
    the auto-saves move together, and a user who has both keeps their unsaved recovery
    files. Free to do now and only now — after 1.0.0 this is migration code with no end
    date, the same asymmetry as the keyring rename in ``shared.vendor``.

    Silent on every failure. A locked file makes this a fresh install, which is the state
    the app already handles, and refusing to start over a directory move would be worse
    than the settings it is trying to preserve.
    """
    if directory.exists():
        return
    legacy = directory.parent.parent / PRODUCT
    if not legacy.is_dir():
        return
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(legacy), str(directory))
        logger.info("Moved settings from %s to %s", legacy, directory)
    except OSError:
        logger.warning("Could not move settings from %s to %s; starting fresh", legacy, directory, exc_info=True)


def _deep_merge(base: dict, overrides: dict) -> dict:
    """Recursively merge *overrides* into a deep copy of *base*.

    Deep, because *base* is ``_DEFAULTS``: a shallow copy would leave every section the
    overrides do not mention — and every default list — aliased to the module's own,
    where the first mutation edits the defaults themselves.
    """
    result = copy.deepcopy(base)
    for key, value in overrides.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _hand_to_core(settings: SettingsManager) -> None:
    """Give bartleby-core's modules what they read of BartleBot's settings.

    Launching reads them through core's ``LaunchSettings``, which this class answers, and
    Streamer Mode reads the setting each time a name is shown. Called whenever the
    singleton is made, so a fresh one (a test's) is the one they read. The screen fit is
    :func:`hand_fit_to_core`'s.
    """
    from bartleby.qt import streamer_mode  # noqa: PLC0415 - kept off this module's import path
    from bartleby.runtime.launcher import launch_profile  # noqa: PLC0415

    launch_profile.configure(settings)
    streamer_mode.configure(lambda: SettingsManager.instance().streamer_mode)
    hand_fit_to_core()


class _CurrentFitSettings:
    """Core's ``FitSettings``, answered by whichever ``SettingsManager`` is current at each read.

    Not the instance itself, as launching is handed: the fit is asked from widgets that
    never touch the singleton first, so it can be asked after a test has replaced the
    singleton and before anything has made the new one, and a captured instance would
    answer with the last test's sidebars.
    """

    @property
    def game_resolution(self) -> tuple[int, int]:
        return SettingsManager.instance().game_resolution

    def pane_sizes(self) -> dict[str, int]:
        return SettingsManager.instance().pane_sizes()


def _window_panes() -> list:
    from bartlebot.gui import window_panes  # noqa: PLC0415 - Qt, and a cycle at module scope

    return window_panes.panes()


def hand_fit_to_core() -> None:
    """Give core's screen fit BartleBot's settings and panes: the resolution, the pane sizes,
    and ``gui/window_panes.panes``, which measures the floors. Safe to call again."""
    from bartleby.qt import screen_fit  # noqa: PLC0415 - kept off this module's import path

    screen_fit.configure(_CurrentFitSettings(), _window_panes)


class SettingsManager:
    """Singleton that loads/saves application-level settings.

    Access the singleton via ``SettingsManager.instance()``.
    """

    _instance: SettingsManager | None = None

    def __init__(self) -> None:
        self._path = _appdata_dir() / "settings.json"
        self._data: dict[str, Any] = {}
        self._accounts = AccountStore(vendor_dir())
        self._load()

    # ------------------------------------------------------------------
    # Singleton
    # ------------------------------------------------------------------

    @staticmethod
    def autosave_dir() -> Path:
        """Return the dedicated auto-save directory, creating it if necessary."""
        d = _appdata_dir() / "autosave"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def settings_path(self) -> Path:
        """The file these settings are read from and saved to."""
        return self._path

    @classmethod
    def instance(cls) -> SettingsManager:
        if cls._instance is None:
            cls._instance = cls()
            _hand_to_core(cls._instance)
        return cls._instance

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        # deepcopy, not dict(): a shallow copy shares every nested section with _DEFAULTS,
        # so the first set_general() rewrites the module's own defaults for the life of
        # the process — and the next SettingsManager built with no file on disk starts
        # from the mutated ones.
        self._data = copy.deepcopy(_DEFAULTS)
        if self._path.exists():
            try:
                with open(self._path, encoding="utf-8") as fh:
                    on_disk = json.load(fh)
                self._data = _deep_merge(_DEFAULTS, on_disk)
            except Exception as exc:
                self._keep_unreadable(exc)

        # Validate structured sections; reset any that fail to their defaults.
        #
        # Every key in _DEFAULTS[section] must also be a field on the section's model.
        # Pydantic ignores an extra key rather than rejecting it, so a key present in
        # one and not the other is not an error -- it is simply never type-checked, and
        # a hand-edited settings.json can then put a string where a bool belongs and
        # have it reach the widget. streamer_mode and bot_library_path were both in
        # that state; test_every_default_is_declared_on_its_model is the guard.
        for section_key, model_cls in _SECTION_MODELS.items():
            try:
                model_cls(**self._data[section_key])
            except (ValidationError, TypeError) as exc:
                logger.warning(
                    "Settings section %r failed validation — resetting to defaults: %s",
                    section_key,
                    exc,
                )
                self._data[section_key] = copy.deepcopy(_DEFAULTS[section_key])

        self._migrate_accounts()
        self._seed_hotkey_nodes()
        self._drop_retired()

    def _seed_hotkey_nodes(self) -> None:
        """Give an install whose hotbar was never filled the default slots, once.

        ``save`` writes every default, so a settings file from before the defaults
        existed holds ten empty slots rather than no key, and merging alone would never
        reach it. An empty hotbar is taken as that file, once; the marker stops it
        being refilled after, so a user who clears every slot keeps them clear.
        """
        if self._data.get("hotkey_nodes_seeded"):
            return
        self._data["hotkey_nodes_seeded"] = True
        if not any(self._data.get("favorited_hotkey_nodes") or []):
            self._data["favorited_hotkey_nodes"] = list(DEFAULT_HOTKEY_NODES)

    def _drop_retired(self) -> None:
        """Take out what names a node or an authoring action this build no longer has.

        Teleport to Coordinates and XYZ sync went in Stage 7 of #322. A saved hotbar slot holding
        the node gets Walk to XYZ, the default slot's node now: ``save`` writes every default, so
        an install that never touched its hotbar holds it in slot 3. A saved key binding for XYZ
        sync is dropped, so its key is free for another action.
        """
        slots = self._data.get("favorited_hotkey_nodes")
        if isinstance(slots, list):
            self._data["favorited_hotkey_nodes"] = [RETIRED_HOTKEY_NODES.get(s, s) for s in slots]
        hotkeys = self._data.get("authoring", {}).get("hotkeys")
        if isinstance(hotkeys, dict):
            for action in RETIRED_AUTHORING_ACTIONS:
                hotkeys.pop(action, None)

    def _migrate_accounts(self) -> None:
        """Hand a settings file's own accounts and launch profiles to the shared store.

        Runs once per install, because it runs only when there is no shared file yet.
        Both keys are then dropped from the in-memory data, so the next ``save`` stops
        writing them and nothing can read the stale copy afterwards: two files each
        holding an account list, with no rule about which wins, is the state this is
        avoiding.

        Free while the repo is pre-1.0.0 -- see ``shared.account_store``.
        """
        if not self._accounts.exists:
            self._accounts.adopt(self._data.get("accounts"), self._data.get("launch_profiles"))
        self._data.pop("accounts", None)
        self._data.pop("launch_profiles", None)

    def _keep_unreadable(self, exc: Exception) -> None:
        """Start from the defaults, keeping the unreadable file beside the new one and saying so.

        The next save replaces settings.json, so without the copy a file the user could
        have mended by hand would be gone, and without the warning nothing would say why
        every setting went back to its default (#154).
        """
        kept = self._path.with_name(f"{self._path.name}.unreadable")
        try:
            shutil.copy2(self._path, kept)
        except OSError:
            kept = None
        logger.warning(
            "%s could not be read (%s); every setting starts from its default%s",
            self._path.name,
            exc,
            f". The unreadable file is kept as {kept.name}" if kept else "",
        )

    def save(self) -> None:
        # Through a temporary file: a crash part-way through used to leave a truncated
        # settings.json, which the next launch read as no settings at all (#154).
        atomic_write(self._data, self._path)

    # ------------------------------------------------------------------
    # Generic accessors
    # ------------------------------------------------------------------

    def get(self, *keys: str, default: Any = None) -> Any:
        node: Any = self._data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def set(self, *keys: str, value: Any) -> None:
        node = self._data
        for key in keys[:-1]:
            if key not in node or not isinstance(node[key], dict):
                node[key] = {}
            node = node[key]
        node[keys[-1]] = value

    # ------------------------------------------------------------------
    # Typed helpers
    # ------------------------------------------------------------------

    @property
    def game_resolution(self) -> tuple[int, int]:
        """The launch resolution, mapped onto the offered list if it has moved on.

        A stored value that is no longer offered is not left alone. 400x300 was offered
        before the interact prompt was found to cover the teleporter buttons there, and a
        settings file written then would otherwise keep launching a client whose hub and
        dorm buttons cannot be clicked -- silently, because the click lands on the prompt.
        The replacement is the smallest offered resolution at least as large on both axes
        (400x300 -> 534x300: the same height and UI scale, widened until the prompt
        clears), or the default if the stored size is larger than anything offered.
        """
        raw = self.get("game_embed", "resolution", default=[800, 600])
        try:
            stored = int(raw[0]), int(raw[1])
        except (TypeError, IndexError, ValueError):
            return 800, 600
        if stored in VALID_RESOLUTIONS:
            return stored
        at_least_as_big = [r for r in VALID_RESOLUTIONS if r[0] >= stored[0] and r[1] >= stored[1]]
        if not at_least_as_big:
            return 800, 600
        return min(at_least_as_big, key=lambda r: (r[0] * r[1], r))

    @game_resolution.setter
    def game_resolution(self, value: tuple[int, int]) -> None:
        self.set("game_embed", "resolution", value=list(value))

    @property
    def original_ui_size(self) -> int | None:
        """The user's own ``<UISize>``, captured before the first launch clamped it.

        Persisted here rather than re-read from config.xml because after one clamped
        session the file holds *our* value, so reading it back would treat a value we
        wrote as the user's preference -- and every launch after that would compound it.
        Deimos hit the identical bug shape with camera frustums.

        It also has to outlive the process: a crash that never reaches the restore leaves
        the user's game altered, and this is what the next start puts back.

        None means nothing has been captured, which is both the state before the first
        launch and the state after a restore.
        """
        raw = self.get("game_embed", "original_ui_size", default=None)
        try:
            return None if raw is None else int(raw)
        except (TypeError, ValueError):
            return None

    @original_ui_size.setter
    def original_ui_size(self, value: int | None) -> None:
        self.set("game_embed", "original_ui_size", value=None if value is None else int(value))

    @property
    def original_resolution(self) -> str | None:
        """The user's own ``<Resolution>``, captured before the first launch retiled it.

        Same shape and same reason as :attr:`original_ui_size`: every launch writes the
        tiled resolution into preferences.xml, so after one session the file holds *our*
        value and reading it back would adopt it as the user's preference. Kept as the
        raw ``WxH`` string the game wrote rather than a parsed pair, so whatever it was
        goes back byte-for-byte.

        None means nothing has been captured — the state before the first launch, and
        the state after a restore.
        """
        raw = self.get("game_embed", "original_resolution", default=None)
        return None if raw is None else str(raw)

    @original_resolution.setter
    def original_resolution(self, value: str | None) -> None:
        self.set("game_embed", "original_resolution", value=None if value is None else str(value))

    @property
    def original_fullscreen(self) -> int | None:
        """The user's own ``<IsFullscreen>``, captured before the first launch cleared it.

        A fullscreen game ignores the resolution we patch, so a tiled launch has to force
        windowed mode — which is the user's setting being overwritten, exactly as the UI
        scale is, and it gets the same capture-once/restore-on-quit treatment.

        None means nothing has been captured. See :attr:`original_ui_size`.
        """
        raw = self.get("game_embed", "original_fullscreen", default=None)
        try:
            return None if raw is None else int(raw)
        except (TypeError, ValueError):
            return None

    @original_fullscreen.setter
    def original_fullscreen(self, value: int | None) -> None:
        self.set("game_embed", "original_fullscreen", value=None if value is None else int(value))

    def get_general(self, key: str, default: Any = None) -> Any:
        return self.get("general", key, default=default)

    def set_general(self, key: str, value: Any) -> None:
        self.set("general", key, value=value)

    def layout_follows_setup(self, key: str) -> bool:
        """Whether setup may fit the pane size *key*: it is still the shipped one, or setup's own.

        *key* is one of :data:`FITTED_LAYOUT_KEYS`. A size the user chose in Settings ›
        General is theirs, and setup leaves it alone.
        """
        value = self.get_general(key, default=_DEFAULTS["general"][key])
        return value in (_DEFAULTS["general"][key], self.get_general(f"fitted_{key}"))

    def set_fitted_layout(self, sizes: dict[str, int]) -> None:
        """Store each of *sizes*, a pane size by its key, marked as setup's, and save."""
        for key, value in sizes.items():
            self.set_general(key, value)
            self.set_general(f"fitted_{key}", value)
        self.save()

    @property
    def resolution_follows_setup(self) -> bool:
        """Whether setup may fit the global resolution: still the shipped 800x600, or setup's own.

        One chosen in Settings › Game is the user's, and setup leaves it alone.
        """
        stored = self.get("game_embed", "resolution", default=_DEFAULTS["game_embed"]["resolution"])
        return stored in (_DEFAULTS["game_embed"]["resolution"], self.get("game_embed", "fitted_resolution"))

    def set_fitted_resolution(self, resolution: tuple[int, int]) -> None:
        """Store *resolution* as the global one, marked as setup's, and save."""
        self.game_resolution = resolution
        self.set("game_embed", "fitted_resolution", value=list(resolution))
        self.save()

    @property
    def default_safety_delay(self) -> float:
        return float(self.get_general("default_safety_delay", default=3.0))

    @default_safety_delay.setter
    def default_safety_delay(self, value: float) -> None:
        self.set_general("default_safety_delay", value)

    @property
    def auto_group_players(self) -> bool:
        """Whether to form an in-game group at run start and after a client recovers."""
        return bool(self.get_general("auto_group_players", default=True))

    @auto_group_players.setter
    def auto_group_players(self, value: bool) -> None:
        self.set_general("auto_group_players", bool(value))

    @property
    def relog_interval_hours(self) -> float:
        """How often a run relogs every client, in hours. 0 turns it off.

        A game client degrades the longer it stays logged in and a relog is the only
        thing that clears it, so this is a maintenance interval rather than a preference
        about behavior.
        """
        return float(self.get_general("relog_interval_hours", default=4.0))

    @relog_interval_hours.setter
    def relog_interval_hours(self, value: float) -> None:
        self.set_general("relog_interval_hours", max(0.0, float(value)))

    @property
    def auto_select_character(self) -> bool:
        """Whether a launched client is driven through to in-game without user input."""
        return bool(self.get_general("auto_select_character", default=True))

    @auto_select_character.setter
    def auto_select_character(self, value: bool) -> None:
        self.set_general("auto_select_character", bool(value))

    @property
    def resize_clients(self) -> bool:
        """Whether running games follow their tiles' size, during a run down to the run floor (``controller/resizing.py``)."""
        return bool(self.get_general("resize_clients", default=False))

    @resize_clients.setter
    def resize_clients(self, value: bool) -> None:
        self.set_general("resize_clients", bool(value))

    @property
    def disable_quick_friend_teleport(self) -> bool:
        """Whether launched clients get the game's quick friend teleport option turned off.

        With it on, double-clicking a friends list row teleports instead of opening that
        friend's profile, which is what the friends list nodes are trying to do.
        """
        return bool(self.get_general("disable_quick_friend_teleport", default=True))

    @disable_quick_friend_teleport.setter
    def disable_quick_friend_teleport(self, value: bool) -> None:
        self.set_general("disable_quick_friend_teleport", bool(value))

    @property
    def theme(self) -> str:
        """``system``, ``light``, ``dark`` or ``custom``: core's ``SettingsStore``, which the Theme tab writes."""
        return self.get_general("theme", default="system")

    @theme.setter
    def theme(self, value: str) -> None:
        self.set_general("theme", value)

    @property
    def custom_theme(self) -> dict[str, str]:
        """The colors a custom theme overrides, by token name; only the overridden ones are stored."""
        return self.get("custom_theme", default={})

    @custom_theme.setter
    def custom_theme(self, value: dict[str, str]) -> None:
        self.set("custom_theme", value=dict(value))

    @property
    def show_setting_descriptions(self) -> bool:
        """Whether the Settings dialog shows every row's description, apart from the sidebar's ``show_option_descriptions``."""
        return bool(self.get_general("show_setting_descriptions", default=False))

    @show_setting_descriptions.setter
    def show_setting_descriptions(self, value: bool) -> None:
        self.set_general("show_setting_descriptions", bool(value))

    @staticmethod
    def default_for(name: str) -> Any:
        """The shipped default of core's ``SettingsStore`` setting *name*, as ``default_for`` gives it."""
        return default_for(*_STORE_DEFAULTS[name])

    @property
    def streamer_mode(self) -> bool:
        """Whether wizard names are replaced with positional placeholders in the UI.

        Off by default: a name is genuinely useful for telling characters apart, and
        someone who is not sharing their screen has nothing to gain from hiding it.
        See bartleby/qt/streamer_mode.py for what it applies to and why the placeholder
        is positional rather than a mask.
        """
        return bool(self.get_general("streamer_mode", default=False))

    @streamer_mode.setter
    def streamer_mode(self, value: bool) -> None:
        self.set_general("streamer_mode", bool(value))

    @property
    def log_max_lines(self) -> int:
        """How many lines the Log tab keeps (core's ``LogSettings``); older ones scroll away."""
        return int(self.get_general("log_max_lines", default=5000))

    @property
    def clear_log_on_run(self) -> bool:
        """Whether the Log tab is cleared as each run starts."""
        return bool(self.get_general("clear_log_on_run", default=True))

    @property
    def record_combat_decisions(self) -> bool:
        """Whether the session file gets wizsprinter's turn trace: why each turn cast what it did.

        Off by default, since it runs to a few kilobytes a round for each client. Developer
        mode records it either way. ``logging_setup.set_turn_trace`` is what applies it.
        """
        return bool(self.get_general("record_combat_decisions", default=False))

    @record_combat_decisions.setter
    def record_combat_decisions(self, value: bool) -> None:
        self.set_general("record_combat_decisions", bool(value))

    @property
    def check_for_updates_at_startup(self) -> bool:
        """Whether an installed build looks for a newer release once, after its window is up."""
        return bool(self.get("updates", "check_at_startup", default=True))

    @check_for_updates_at_startup.setter
    def check_for_updates_at_startup(self, value: bool) -> None:
        self.set("updates", "check_at_startup", value=bool(value))

    @property
    def last_offered_update(self) -> str | None:
        """The newest version the update popup has opened for, or None before the first."""
        value = self.get("updates", "last_offered")
        return value if isinstance(value, str) and value else None

    @last_offered_update.setter
    def last_offered_update(self, value: str | None) -> None:
        self.set("updates", "last_offered", value=value)

    @property
    def default_friend_name(self) -> str:
        """Wizard name teleport_to_friend ports to when a bot names no hooked player.

        Machine configuration rather than bot content: the target is normally an idler
        account of the user's own, so it describes this machine's situation the way
        Safety Delay does. No bot file stores it, and none may — see the "No real player
        data" section of CLAUDE.md, and the guard in tests/test_bot_library.py.
        """
        return str(self.get_general("default_friend_name", default="") or "")

    @default_friend_name.setter
    def default_friend_name(self, value: str) -> None:
        self.set_general("default_friend_name", str(value or "").strip())

    @property
    def favorite_realm(self) -> str:
        """Realm key (its English name, e.g. "Balestrom") the user farms in; "" for none.

        Machine configuration, like the friend name above: a shared bot file naming a
        realm would herd every user who runs it into one place, which is the opposite of
        what a favorite realm is for. The node reads it as the ``Favorite Realm`` bot
        option, so a per-bot override in Option Values still wins over this.
        """
        return str(self.get_general("favorite_realm", default="") or "")

    @favorite_realm.setter
    def favorite_realm(self, value: str) -> None:
        self.set_general("favorite_realm", str(value or "").strip())

    @property
    def recent_friend_names(self) -> list[str]:
        """Previously used teleport targets, newest first. Capped at 20.

        Autocomplete only. Nothing reads this at run time — a suggestion list must never
        be able to decide where a bot teleports.
        """
        return list(self.get("recent_friend_names", default=[]))

    def add_recent_friend_name(self, name: str) -> None:
        """Prepend name to recent_friend_names, deduplicating and capping at 20.

        Matching is case-insensitive so a differently-cased retype does not add a second
        entry, and the newest spelling wins.
        """
        name = (name or "").strip()
        if not name:
            return
        recent = [n for n in self.recent_friend_names if n.lower() != name.lower()]
        recent.insert(0, name)
        self.set("recent_friend_names", value=recent[:20])
        self.save()

    @property
    def account_store(self) -> AccountStore:
        """The shared store these two properties are a facade over.

        Public because a caller that changes accounts *and* profiles in one action wants
        the pair written once -- see ``delete_account``, which strips a deleted username
        from every profile that names it.
        """
        return self._accounts

    @property
    def accounts(self) -> list[dict]:
        """List of {username, alias?} dicts (no passwords).

        Kept on ``SettingsManager`` although the records moved to the vendor-level store:
        every surface that draws an account already asks the settings singleton, and the
        split is not their business. ``account_store`` is the seam itself.
        """
        return self._accounts.accounts

    @accounts.setter
    def accounts(self, value: list[dict]) -> None:
        self._accounts.set_accounts(value)

    @property
    def launch_profiles(self) -> list[dict]:
        """List of {name, accounts: [username, ...]} dicts."""
        return self._accounts.launch_profiles

    @launch_profiles.setter
    def launch_profiles(self, value: list[dict]) -> None:
        self._accounts.set_launch_profiles(value)

    def reload_accounts(self) -> bool:
        """Read the vendor's accounts file again. Whether its accounts or profiles changed.

        The store is read once at start and refreshed only by its own writes, so an
        account BartleBuddy adds while this app runs stays invisible until something asks
        for the file again (#303). Every write reaches disk as it is made, so a fresh store
        loses nothing the old one held.
        """
        before = (self._accounts.accounts, self._accounts.launch_profiles)
        self._accounts = AccountStore(self._accounts.path.parent)
        return (self._accounts.accounts, self._accounts.launch_profiles) != before

    @property
    def recent_launches(self) -> list[dict]:
        """List of {type, id} dicts for recently launched accounts/profiles."""
        return list(self.get("recent_launches", default=[]))

    def add_recent_launch(self, entry_type: str, identifier: str) -> None:
        """Prepend an entry to recent_launches, deduplicating and capping at 5."""
        entry = {"type": entry_type, "id": identifier}
        recent = [e for e in self.recent_launches if not (e.get("type") == entry_type and e.get("id") == identifier)]
        recent.insert(0, entry)
        self.set("recent_launches", value=recent[:5])
        self.save()

    @property
    def recent_bot_files(self) -> list[str]:
        """List of recently opened bot file paths (absolute), newest first. Non-existent paths are pruned.

        In developer mode only the files inside the project root are listed, so the user's own bots
        stay out of sight; they stay in the stored list for the next normal run.
        """
        stored = self._stored_recent_bot_files()
        if dev_mode():
            return [p for p in stored if is_inside(p, project_root())]
        return stored

    def _stored_recent_bot_files(self) -> list[str]:
        raw: list[str] = list(self.get("recent_bot_files", default=[]))
        seen: set[str] = set()
        resolved: list[str] = []
        for p in raw:
            abs_p = str(Path(p).resolve())
            if Path(abs_p).exists() and abs_p not in seen:
                seen.add(abs_p)
                resolved.append(abs_p)
        if resolved != raw:
            self.set("recent_bot_files", value=resolved)
            self.save()
        return resolved

    def add_recent_bot_file(self, path: str) -> list[str]:
        """Prepend path to recent_bot_files, deduplicating and capping at 8. Returns updated list."""
        norm = str(Path(path).resolve())
        recent = [p for p in self._stored_recent_bot_files() if p != norm]
        recent.insert(0, norm)
        self.set("recent_bot_files", value=recent[:8])
        self.save()
        return self.recent_bot_files

    def set_autosave_origin(self, stem: str, original_path: str) -> None:
        """Record which original bot file an auto-save stem was derived from."""
        origins = dict(self.get("autosave_origins", default={}))
        origins[stem] = str(Path(original_path).resolve())
        self.set("autosave_origins", value=origins)
        self.save()

    def get_autosave_origin(self, stem: str) -> str | None:
        """Look up the original bot file path recorded for an auto-save stem, if any."""
        origins: dict = self.get("autosave_origins", default={})
        return origins.get(stem)

    def remove_autosave_origin(self, stem: str) -> None:
        """Forget the recorded origin for an auto-save stem (called once its file is deleted)."""
        origins = dict(self.get("autosave_origins", default={}))
        if origins.pop(stem, None) is not None:
            self.set("autosave_origins", value=origins)
            self.save()

    @property
    def recently_used_nodes(self) -> list[str]:
        """List of recently added node types, newest first. Capped at 10."""
        return list(self.get("recently_used_nodes", default=[]))

    def add_recently_used_node(self, node_type: str) -> None:
        """Prepend node_type to recently_used_nodes, deduplicating and capping at 10."""
        recent = [n for n in self.recently_used_nodes if n != node_type]
        recent.insert(0, node_type)
        self.set("recently_used_nodes", value=recent[:10])
        self.save()

    @property
    def favorite_nodes(self) -> list[str]:
        """List of favorited node_type keys, in insertion order."""
        return list(self.get("favorite_nodes", default=[]))

    def is_favorite_node(self, node_type: str) -> bool:
        return node_type in self.favorite_nodes

    def toggle_favorite_node(self, node_type: str) -> bool:
        """Toggle node_type in favorites. Returns True if now favorited."""
        favs = list(self.favorite_nodes)
        if node_type in favs:
            favs.remove(node_type)
            is_fav = False
        else:
            favs.append(node_type)
            is_fav = True
        self.set("favorite_nodes", value=favs)
        self.save()
        return is_fav

    def favorite_strategies(self, kind: str) -> list[str]:
        """Favorited combat strategy ids of one kind (a ``StrategyKind`` value), in insertion order.

        Per user, and saved on the click rather than with the strategy dialog's Save:
        a favorite is a preference about the library, not a change to it (#125). An id
        whose strategy has since been deleted is left in place and simply matches nothing.
        """
        favs = self.get("favorite_strategies", kind, default=[])
        return [f for f in favs if isinstance(f, str)] if isinstance(favs, list) else []

    def is_favorite_strategy(self, kind: str, strategy_id: str) -> bool:
        return strategy_id in self.favorite_strategies(kind)

    def toggle_favorite_strategy(self, kind: str, strategy_id: str) -> bool:
        """Toggle one strategy in its kind's favorites and save. Returns True if now favorited."""
        favs = self.favorite_strategies(kind)
        if strategy_id in favs:
            favs.remove(strategy_id)
            is_fav = False
        else:
            favs.append(strategy_id)
            is_fav = True
        self.set("favorite_strategies", kind, value=favs)
        self.save()
        return is_fav

    @property
    def favorited_hotkey_nodes(self) -> list[str]:
        """10-slot list of node type keys bound to hotkeys 1–9 and 0. Empty string = unassigned."""
        raw = self.get("favorited_hotkey_nodes", default=[""] * 10)
        result = list(raw) + [""] * 10
        return result[:10]

    def set_favorited_hotkey_node(self, slot: int, node_type: str) -> None:
        """Assign node_type to the given 0-based slot (0 = key 1, …, 9 = key 0)."""
        slots = self.favorited_hotkey_nodes
        slots[slot] = node_type
        self.set("favorited_hotkey_nodes", value=slots)
        self.save()

    def clear_favorited_hotkey_node(self, slot: int) -> None:
        """Clear the assignment for the given 0-based slot."""
        self.set_favorited_hotkey_node(slot, "")

    @property
    def speed_multiplier(self) -> float:
        """The walking-speed multiple the authoring speed toggle applies, clamped to its range."""
        low, high = SPEED_MULTIPLIER_RANGE
        try:
            value = float(self.get("authoring", "speed_multiplier", default=high))
        except (TypeError, ValueError):
            return high
        return min(max(value, low), high)

    @speed_multiplier.setter
    def speed_multiplier(self, value: float) -> None:
        self.set("authoring", "speed_multiplier", value=float(value))

    @property
    def authoring_hotkeys(self) -> dict[str, str]:
        """Each authoring action's key binding, e.g. ``{"tp_to_focused": "F2"}``. Empty = unbound.

        Every known action is present: one missing from the file falls back to its default.
        """
        stored = self.get("authoring", "hotkeys", default={}) or {}
        return {action: str(stored.get(action, default)) for action, default in DEFAULT_AUTHORING_HOTKEYS.items()}

    def set_authoring_hotkey(self, action: str, binding: str) -> None:
        """Bind *action* to *binding* (``""`` unbinds it). Not saved; the caller saves.

        Only a binding that differs from the default is stored, and one set back to its
        default is dropped. Storing the whole set froze every default the first time the
        Authoring tab was applied, so when the defaults were renumbered a user who had never
        chosen a key kept speed-authoring on its old F5 -- on top of auto-dialogue's new F5.
        """
        stored = dict(self.get("authoring", "hotkeys", default={}) or {})
        if binding == DEFAULT_AUTHORING_HOTKEYS.get(action):
            stored.pop(action, None)
        else:
            stored[action] = binding
        self.set("authoring", "hotkeys", value=stored)

    @property
    def recent_zones(self) -> list[str]:
        """List of recently seen zone path strings, newest first. Capped at 30."""
        return list(self.get("recent_zones", default=[]))

    def add_recent_zone(self, zone: str) -> None:
        """Prepend zone to recent_zones, deduplicating and capping at 30. No-op if already at top."""
        zone = zone.strip()
        if not zone or zone == "—":
            return
        recent = self.recent_zones
        if recent and recent[0] == zone:
            return
        recent = [z for z in recent if z != zone]
        recent.insert(0, zone)
        self.set("recent_zones", value=recent[:30])
        self.save()

    # ------------------------------------------------------------------
    # Active bot strategy helpers
    # ------------------------------------------------------------------

    def get_active_strategy(self, bot_id: str) -> str | None:
        """Return the active BotCombatStrategy UUID for the given bot, or None."""
        return self.get("active_bot_strategies", bot_id)

    def set_active_strategy(self, bot_id: str, strategy_id: str | None) -> None:
        """Set (or clear) the active BotCombatStrategy UUID for a bot and persist."""
        mapping = dict(self.get("active_bot_strategies") or {})
        if strategy_id is None:
            mapping.pop(bot_id, None)
        else:
            mapping[bot_id] = strategy_id
        self.set("active_bot_strategies", value=mapping)
        self.save()

    # ------------------------------------------------------------------
    # Quicksell warnings
    # ------------------------------------------------------------------

    @property
    def show_quicksell_explanation(self) -> bool:
        """Whether the safety check explains quicksell before each run of a bot that sells."""
        return bool(self.get_general("show_quicksell_explanation", default=True))

    @show_quicksell_explanation.setter
    def show_quicksell_explanation(self, value: bool) -> None:
        self.set_general("show_quicksell_explanation", bool(value))

    def accepted_quicksell_sales(self, bot_id: str) -> list[str]:
        """The sell flags this bot declares on, against the user's settings, that the user has accepted."""
        names = self.get("accepted_quicksell_sales", bot_id)
        return [str(n) for n in names] if isinstance(names, list) else []

    def accept_quicksell_sales(self, bot_id: str, names: Iterable[str]) -> None:
        """Add *names* to what the user has accepted this bot selling. Not saved: the caller saves."""
        mapping = dict(self.get("accepted_quicksell_sales") or {})
        accepted = self.accepted_quicksell_sales(bot_id)
        mapping[bot_id] = [*accepted, *(n for n in names if n not in accepted)]
        self.set("accepted_quicksell_sales", value=mapping)

    # ------------------------------------------------------------------
    # Bot option overrides
    # ------------------------------------------------------------------

    def get_option_override(self, bot_id: str, name: str) -> Any:
        """Return the user's stored value for one bot option, or UNSET.

        ``UNSET`` rather than ``None``: a stored ``[]`` or ``false`` is an explicit
        choice, and only the *absence* of the key means "I have no value here".
        """
        row = self.get("bot_option_overrides", bot_id) or {}
        if not isinstance(row, dict) or name not in row:
            return bot_options.UNSET
        return row[name]

    def set_option_override(self, bot_id: str, name: str, value: Any) -> None:
        """Store the user's value for one bot option and persist."""
        overrides = dict(self.get("bot_option_overrides") or {})
        row = dict(overrides.get(bot_id) or {})
        row[name] = value
        overrides[bot_id] = row
        self.set("bot_option_overrides", value=overrides)
        self.save()

    def drop_option_override(self, bot_id: str, name: str) -> None:
        """Forget the user's value for one bot option, so it resolves again."""
        overrides = dict(self.get("bot_option_overrides") or {})
        row = dict(overrides.get(bot_id) or {})
        if name not in row:
            return
        row.pop(name)
        if row:
            overrides[bot_id] = row
        else:
            overrides.pop(bot_id, None)
        self.set("bot_option_overrides", value=overrides)
        self.save()

    def rename_option_override(self, bot_id: str, old_name: str, new_name: str) -> None:
        """Move the user's stored value from *old_name* to *new_name*.

        Renaming an option in the editor already fixes up every transition that
        guards on it; the override store has to join that fixup or the rename
        silently resets the user's value -- the failure mode that ruled out
        per-node-id keys for the friend name in the local friend-name work.
        """
        if old_name == new_name:
            return
        overrides = dict(self.get("bot_option_overrides") or {})
        row = dict(overrides.get(bot_id) or {})
        if old_name not in row:
            return
        row[new_name] = row.pop(old_name)
        overrides[bot_id] = row
        self.set("bot_option_overrides", value=overrides)
        self.save()

    def forget_bot(self, bot_id: str) -> None:
        """Drop everything stored against a bot's id: its option values, accepted sales and active strategy.

        For a bot deleted from the library (#268), whose id nothing can reach again.
        """
        for key in ("bot_option_overrides", "accepted_quicksell_sales", "active_bot_strategies"):
            mapping = dict(self.get(key) or {})
            if mapping.pop(bot_id, None) is not None:
                self.set(key, value=mapping)
        self.save()

    # There is deliberately no prune_option_overrides() analogue of
    # prune_active_strategies. A strategy id names a file that can genuinely
    # vanish; an option name is composed from whichever nodes are in the graph
    # right now, on every graph edit -- so cutting a node and pasting it back
    # would drop the user's value in between. A dead row cannot affect a
    # resolution either, since resolution only asks about names that exist.
    # Overrides go when the user deletes the option.

    def prune_active_strategies(self, known_strategy_ids: Iterable[str]) -> int:
        """Drop remembered selections whose BotCombatStrategy file no longer exists.

        Returns the number of entries removed.

        Deliberately prunes on the *strategy* id only, never the bot id.
        ``bot_strategies/`` is the single authoritative home for BCS files, so a
        strategy id matching nothing there is definitively dead.  A bot id, by
        contrast, may simply belong to a bot saved outside ``bots/`` that the
        user has not opened this session — dropping those would silently break
        the binding for every bot kept elsewhere on disk.
        """
        mapping = self.get("active_bot_strategies") or {}
        known = set(known_strategy_ids)
        kept = {bot_id: sid for bot_id, sid in mapping.items() if sid in known}
        removed = len(mapping) - len(kept)
        if removed:
            self.set("active_bot_strategies", value=kept)
            self.save()
        return removed

    # ------------------------------------------------------------------
    # Window sizing helper
    # ------------------------------------------------------------------

    def minimum_window_size(
        self,
        client_count: int = 1,
        dpr: float = 1.0,
        right_sidebar_floor: int | None = None,
        left_sidebar_floor: int | None = None,
    ) -> tuple[int, int]:
        """Return (min_width, min_height) based on the configured game resolution.

        This is the floor the window may be *dragged* to, so it is measured against the
        panel minimums rather than the configured layout sizes -- unlike core's
        ``layout_budget``, which asks the opposite question and must not assume the user
        will crush their sidebars. See bartleby/runtime/game/game_sizing.py for the two directions.

        *client_count* is 1 by default because that is the floor the window is *given*:
        embedding more raises the game view's own minimum and Qt grows the window to
        match, which is the documented behavior that lets a launch bigger than the
        current window correct itself.
        """
        panes = pane_sizing.panes(
            left_sidebar_floor if left_sidebar_floor is not None else LEFT_SIDEBAR_MIN_WIDTH,
            right_sidebar_floor if right_sidebar_floor is not None else RIGHT_SIDEBAR_MIN_WIDTH,
        )
        return game_sizing.required_window_size(self.game_resolution, client_count, panes, dpr)

    def pane_sizes(self) -> dict[str, int]:
        """Each pane's size as configured, by its key: what core's screen fit budgets against.

        The configured sidebar widths and canvas height, never the floors -- see core's
        ``game_sizing.screen_budget`` for why. Core's ``layout_budget`` holds each at its
        floor, since a stored width below one describes a layout the app cannot produce.
        A key never written reads its default: the reference sidebar floors, and the
        canvas height a new install opens at.
        """
        return {
            pane_sizing.LEFT_SIDEBAR: int(self.get_general(pane_sizing.LEFT_SIDEBAR, default=LEFT_SIDEBAR_MIN_WIDTH)),
            pane_sizing.RIGHT_SIDEBAR: int(
                self.get_general(pane_sizing.RIGHT_SIDEBAR, default=RIGHT_SIDEBAR_MIN_WIDTH)
            ),
            pane_sizing.BOT_CANVAS: int(self.get_general(pane_sizing.BOT_CANVAS, default=BOTCANVAS_DEFAULT_HEIGHT)),
        }


# Core's settings surfaces (the rows, the Theme and Game tabs, setup's shared pages) read
# whichever singleton is current, as the screen fit does: a test replaces it.
settings_store.configure(SettingsManager.instance)
