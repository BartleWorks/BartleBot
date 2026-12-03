# The machine

Conventions for `bartlebot/bot/`: the FSM that runs a bot, and what it calls.

## `machine.log()` and the session file

`machine.log()` is the node-facing API and files the record under the running
node when the node's own task, or one it started, makes the call, and under the
machine anywhere else, so the ambient watchers and what they share with
`handle_combat` can use it. The machine's own bookkeeping uses `self._log_machine()`,
which never names a node. Timing constants are in core's `bartleby/runtime/timing.py`.

## The arbiter is handed in

`BotMachine(arbiter=...)` takes the app's one `Arbiter`, which `AppController` makes and the
authoring tools share (Stage 2 of #301); the machine never makes its own, and
`tests/test_app_controller.py` fails if anything but the controller does. A test hands it
`Arbiter()`. The run's end revokes every lease (`revoke_all`, after the watchers are cancelled),
so a stop leaves no key down; the stop itself awaits no lease. A client that unhooks is
forgotten on the arbiter by `clients/gone_clients.py`, and one lost during a run only once the
run has ended, since a revoke mid-run would cancel a node's step.

### Which owner each part of a run takes

A lease covers the steps that press or settle, and is let go between them; memory reads take
none, and neither do waits for the game. The trace names each input's lease, and
`tools/run_trace_report.py`'s *Leases* lists those sent under none.

| part of the run | owner and detail | where |
|---|---|---|
| a walk, a hop | `MOVEMENT` "walking", "hopping" | `nodes/walking.py` |
| each fight round, its casts and flee | `COMBAT` "casting" | `combat_runner.casting_hold`, for `handle_combat` and the ambient session |
| the idle popup's Flee | `COMBAT` "casting" | `_flee_idle_popups` |
| an ambient dialogue press | `HOTKEY` "dialogue", skipping a held client | core's `advance_dialogue(wait=False)`, from `_ambient_dialog_watcher` |
| a relog, Quit to back in the world | `RECOVERY` "relog" | `nodes/utility/relog.py`'s `log_out_and_in`, for the node and crash recovery |
| every other press of the run: a node's, the pre-run's group and port survey, a regroup | `HOTKEY` "press", one press at a time | `machine.press_hold`, installed by `run()` for its tasks, by the controller for the pre-run, and by `ClientManager` for crash recovery's queue, a task the client loop starts (core's `press_leases`) |
| the pre-run's deck apply, its settle reads and clicks | `HOTKEY` "deck apply", the whole apply | `controller/decks.py` |
| a game following its tile, never below the run floor | `DISPLAY`, one apply at a time | `controller/resizing.py`, core's `ClientResizer` (Stage 6) |

Outside a run, the editor's deck import and apply and the friend name field's read take
`HOTKEY` on the same arbiter (`controller/decks.py`, `AppController`).

- **A walk taken for a moment walks on.** A dialogue press or a resize (below `COMBAT`) takes a
  walk's client and gives it back; the walk waits and goes on from where it stands
  (`walking.RESUMES_BELOW`). A fight, a relog or a stop ends it.
- **A step a fight or a recovery takes reruns its node.** A `Preempted` by `COMBAT` or
  `RECOVERY` that reaches the run loop is handled as ambient combat's cancel is: no result, no
  transition, the state runs again. A stop's revoke ends the node with the run, and any other lost
  lease is its FAILURE.
- **A resize goes last, and between presses.** `DISPLAY` sits below every owner but
  `MOVEMENT`, so a press, a fight's round and a relog each go first, and an apply waiting for
  its client lands in the gap after; an apply under way can't be recalled, so one that has
  started finishes before the next press (about 30 to 90 ms). A fight's gaps are between
  rounds, so a game may resize mid-fight, as BartleBuddy's do: the user's choice for Stage 6,
  with a crash seen twice in BartleBuddy still not investigated. `run_trace_report.py`'s
  *Resizes* lists every apply and any input sent to that game while it ran.
- **The health monitor presses nothing**, so it takes no lease: its answer to a disconnect modal
  is to kill the process. The restricted-zone stop takes none either, and waits for none: it ends
  the waiting resizes as it starts the unhook (`Resizing.stop_now`), and gives no size back.
- **Crash recovery's relaunch posts its keys with none**: the client it drives through login
  and character select is not yet a client of the run, and the controller holds resizes for the
  batch (`ClientManager.set_launch_hold`, `Resizing.holding_for_launch`), since an apply writes
  the `preferences.xml` the launch reads. The regroup after it presses under the run's press
  lease like any other press, because `ClientManager` starts the recovery queue under the
  machine's press hold: started from the client loop, it would inherit none, and an overnight
  run's regroup went out unleased that way.

## Callback guards in BotMachine

Every callback stored on `BotMachine` and invoked from the `run()` loop must be wrapped in try/except. A bare callback call will crash the FSM on any GUI exception. Follow the existing pattern for `on_state_change` and `on_transition`:

```python
if self._on_my_callback:
    try:
        self._on_my_callback(arg1, arg2)
    except Exception:
        logger.exception("on_my_callback raised")
```

When adding a new callback to `BotMachine`, check that its invocation site has this guard.
