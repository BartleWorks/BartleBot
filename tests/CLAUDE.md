@../../bartleby-core/tests/CLAUDE.md

# Testing

What every change ships with here. The ways this suite goes slow or flaky are core's
`tests/CLAUDE.md`, imported above.

- **A change a user can see ships with its site page.** The page under `site/pages/` that
  describes the behavior is updated, or a new one added and put in the nav, in the same
  branch, and a screenshot it makes wrong is retaken (the root `CLAUDE.md`'s Key
  Conventions; `site/CLAUDE.md` has how). `tests/test_site.py` and the strict build check
  the links, the nav and the images; whether the words still match the app is the
  read-through's to check.
- **Where a test goes:** the test for `bartlebot/a/b/c.py` is `tests/a/b/test_c.py`. A
  test named `test_<module>_<aspect>.py`, or one that drives a module through another
  name, sits beside that module's test. Tests of a top-level module (`app_controller`,
  `settings_manager`, `paths`), of `bartlebot.py` (`test_startup.py`), and of the whole
  repo (shipped bots and templates, install-dir writes, integration) stay in `tests/`; a `tools/`
  script's test goes in `tests/tools/`, and our wizsprinter fork's in `tests/wizsprinter/`.
  A new folder needs an empty `__init__.py`, or pytest quietly stops collecting it.
  Shared helpers (`conftest.py`, `port_sim.py`) stay at `tests/`.
  A drag on a card list is core's `bartleby.qt.testing.drag_helpers`, picking rows in a
  picker its `picker_helpers`, and a made-up art cache its `extracted_art`.

- **Nothing writes a position but the hop.** `tests/test_position_writes.py` scans all of
  `bartlebot/`, beside the family guards, and fails on any position write outside
  `walking.hop`: a `.teleport(`, wizsprinter's `tp_to*` and `goto_closest*` (read from
  `SprintyClient`, so a new one is caught too), a `write_position` or `write_xyz`, or an import
  of `wiz_navigator`. Its one exception, the free camera's own position, is named in the test
  with its reason, and an exception that matches nothing fails (Stage 7 of #322).
- Test doubles in `tests/conftest.py`: `FakeClient`, `FakeMachine`, `FakeEntity`
- **Every node test runs under the press guard** (`tests/nodes/conftest.py`,
  `tests/press_guard.py`), and fails on a key or click its node sent under no lease. The run's
  press hold is installed, so a press through core's helpers is leased as in a run; what fails
  is a send of the node's own outside `press_lease` or a step's lease. `FakeClient`'s inputs
  (`send_key`, `mouse_handler.click_window` and `click`, `use_potion`) are the guarded ones: a
  test that gives one a behavior of its own keeps it guarded with `press_guard.guarded(client,
  name)` and sets its `side_effect`, rather than putting a plain `AsyncMock` in its place.
- No Wizard101 process needed — all node tests use `FakeClient`
- `FakeMachine.get_option()` returns 0 for unknown options to avoid real delays
- **What a strategy casts** is a `tests/strategies/fight.py` test: describe a `Fight` (the
  team in slot order and which one is me, the enemies, the round, the hand, the pips, what
  hangs on whom) and `await cast(dsl, fight)` runs wizsprinter's real `handle_round` over
  it and returns the `Turn`. `shipped_dsl(id)` reads a shipped player strategy. A round
  costs about 1 ms, so cover each situation with its own fight rather than one long test.
  The fakes beneath it, at the memory reads, are `tests/wizsprinter/fakes.py`, which the
  wizsprinter tests share.
- A new dialog, card or row builder ships with a test that asks for the `parentless_shows`
  fixture, builds the surface, and asserts the list is empty. It catches a widget shown
  before it has a parent, which flashes a window on screen and leaves nothing in the
  finished tree to inspect. Core's `bartleby/qt/CLAUDE.md` has the rule;
  `test_building_the_dialog_never_shows_a_parentless_widget` is the pattern.
