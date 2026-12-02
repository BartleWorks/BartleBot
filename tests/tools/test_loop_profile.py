"""Tests for tools/loop_profile.py: py-spy's samples of the main thread, by what held it."""

import json
import sys

import pytest

from bartlebot.paths import project_root

sys.path.insert(0, str(project_root()))

from tools import loop_profile as lp  # noqa: E402

PROC = 'process 4356:""C:\\GitHub\\BartleBot\\.venv\\Scripts\\python.exe" bartlebot.py "'
SP = "C:\\GitHub\\BartleBot\\.venv\\Lib\\site-packages\\"
REPO = "C:\\GitHub\\BartleBot\\"
LIB = "C:\\Python313\\Lib\\"

# The frames every task step on the main thread starts with, as py-spy writes them.
LOOP = [
    f"<module> ({REPO}bartlebot.py:79)",
    f"_QEventLoop.run_until_complete ({SP}qasync\\__init__.py:428)",
    f"_QEventLoop.run_forever ({SP}qasync\\__init__.py:404)",
]
STEP = LOOP + [f"_SimpleTimer.timerEvent ({SP}qasync\\__init__.py:307)", f"Handle._run ({LIB}asyncio\\events.py:89)"]
READ = [
    f"MemoryReader.read_bytes ({SP}wizwalker\\memory\\memory_reader.py:520)",
    f"Pymem.read_bytes ({SP}pymem\\__init__.py:527)",
]
MONITOR = f"{REPO}bartlebot\\bot\\client_health_monitor.py"
MACHINE = f"{REPO}bartlebot\\bot\\machine.py"


def _line(frames, count, thread="(8112): MainThread"):
    return ";".join([PROC, f"thread {thread}", *frames]) + f" {count}"


def _frames(line):
    return lp.parse(line)[0].frames


def test_a_line_parses_into_its_thread_frames_and_count():
    [sample] = lp.parse(_line([*STEP, f"ClientHealthMonitor._disconnect_dialog_watcher ({MONITOR}:360)"], 7))
    assert sample.thread == "MainThread"
    assert sample.count == 7
    assert sample.frames[0] == lp.Frame("<module>", "C:/GitHub/BartleBot/bartlebot.py")
    assert sample.frames[-1].name == "_disconnect_dialog_watcher"


def test_lines_without_a_thread_or_a_count_are_skipped():
    assert lp.parse("py-spy> Sampling process\n\n" + ";".join([PROC, *LOOP]) + " 3") == []


@pytest.mark.parametrize(
    ("frames", "expected"),
    [
        ([f"ClientHealthMonitor._disconnect_dialog_watcher ({MONITOR}:360)"], ("health monitor", "disconnect modal")),
        ([f"ClientHealthMonitor._restricted_zone_watcher ({MONITOR}:530)"], ("health monitor", "restricted zone")),
        ([f"ClientHealthMonitor.run ({MONITOR}:283)"], ("health monitor", "the rest")),
        ([f"BotMachine._ambient_dialog_watcher ({MACHINE}:1090)"], ("machine watchers", "ambient dialog")),
        ([f"BotMachine._combat_idle_watcher ({MACHINE}:1370)"], ("machine watchers", "combat idle")),
        ([f"MobWatch._run ({SP}bartleby\\runtime\\movement\\walk.py:500)"], ("walking", "MobWatch")),
        ([f"walk_to ({SP}bartleby\\runtime\\movement\\walk.py:300)"], ("walking", "the walk's reads")),
        (
            [f"ClientSection._refresh_one ({REPO}bartlebot\\gui\\sidebar\\sections\\client_section.py:215)"],
            ("client refresh", "client cards"),
        ),
        ([f"quicksell ({REPO}bartlebot\\nodes\\utility\\quicksell.py:80)"], ("nodes", "node code")),
        ([f"BotMachine.run ({MACHINE}:847)"], ("nodes", "the machine")),
        ([f"GraphView.paintEvent ({REPO}bartlebot\\gui\\canvas\\graph_view.py:404)"], ("painting", "paintEvent")),
        ([f"run_heartbeat ({SP}bartleby\\runtime\\run_trace.py:187)"], ("dev tracers", "run trace heartbeat")),
    ],
)
def test_a_sample_counts_toward_the_group_its_frames_name(frames, expected):
    assert lp.classify(_frames(_line([*STEP, *frames, *READ], 1))) == expected


def test_the_first_rule_wins_so_a_fight_the_watcher_started_is_combat():
    frames = [
        f"BotMachine._ambient_combat_watcher ({MACHINE}:1150)",
        f"AmbientCombat.run ({REPO}bartlebot\\bot\\ambient_combat.py:220)",
    ]
    assert lp.classify(_frames(_line([*STEP, *frames], 1))) == ("combat", "ambient fights")


def test_a_walk_inside_a_node_is_walking():
    frames = [
        f"go_to ({REPO}bartlebot\\nodes\\utility\\go_to.py:40)",
        f"walk_to ({SP}bartleby\\runtime\\movement\\walk.py:300)",
    ]
    assert lp.classify(_frames(_line([*STEP, *frames], 1)))[0] == "walking"


def test_a_sample_inside_the_event_loop_alone_is_qts_own_work():
    assert lp.classify(_frames(_line(LOOP, 1))) == lp.QT_OWN


def test_what_no_rule_names_is_other_by_its_outermost_frame_of_ours():
    frames = [
        f"ClientManager._run_recovery_queue ({REPO}bartlebot\\clients\\client_manager.py:270)",
        f"recover ({REPO}bartlebot\\clients\\recovery.py:50)",
    ]
    assert lp.classify(_frames(_line([*STEP, *frames], 1))) == ("other", "ClientManager._run_recovery_queue")


def test_a_checkout_folder_named_bartlebot_does_not_make_a_library_ours():
    lower = "c:/github/bartlebot/.venv/lib/site-packages/"
    assert not lp.Frame("run", lower + "qasync/__init__.py").ours
    assert lp.Frame("walk_to", lower + "bartleby/runtime/movement/walk.py").ours
    assert lp.Frame("quicksell", "c:/github/bartlebot/bartlebot/nodes/utility/quicksell.py").ours


def test_a_profile_counts_the_main_threads_groups_its_reads_and_the_other_threads():
    text = "\n".join(
        [
            _line([*STEP, f"ClientHealthMonitor._network_link_watcher ({MONITOR}:410)", *READ], 30),
            _line([*STEP, f"ClientHealthMonitor._network_link_watcher ({MONITOR}:410)"], 10),
            _line(LOOP, 60),
            _line(["HeldKeyWatchdog._run (input.py:283)"], 5, thread="(2028): held-keys"),
        ]
    )
    result = lp.profile(lp.parse(text), wall=1000)
    assert result.busy == 100
    assert result.groups["health monitor"] == 40
    assert result.reads["health monitor"] == 30
    assert result.labels["health monitor"] == {"network link": 40}
    assert result.threads == {"held-keys": 5}


def test_the_report_gives_each_group_as_a_share_of_the_loop_and_of_its_busy_time():
    text = "\n".join(
        [
            _line([*STEP, f"ClientHealthMonitor._network_link_watcher ({MONITOR}:410)", *READ], 30),
            _line([*STEP, f"ClientHealthMonitor._status ({MONITOR}:480)"], 10),
            _line(LOOP, 60),
        ]
    )
    out = lp.report(lp.profile(lp.parse(text), wall=1000), seconds=20, rate=50)
    assert "busy 100 (10.0% of the loop's time), of it reading memory 30 (3.0%)" in out
    [monitor] = [line for line in out.splitlines() if line.startswith("  health monitor")]
    assert monitor.split()[-3:] == ["4.0%", "40.0%", "3.0%"]
    assert "    network link" in out  # a group with two labels lists both
    assert "Other threads" in out and "  none" in out


def test_record_writes_the_length_and_rate_beside_the_samples_and_runs_py_spy(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(lp.subprocess, "run", lambda cmd, check: ran.append(cmd))
    raw = lp.record(pid=1234, seconds=600, rate=50, directory=tmp_path / "profile")
    assert json.loads(lp.meta_path(raw).read_text(encoding="utf-8"))["seconds"] == 600
    [cmd] = ran
    assert cmd[1:3] == [lp.PY_SPY, "record"]
    assert cmd[cmd.index("--pid") + 1] == "1234"
    assert "--subprocesses" in cmd and "--threads" in cmd
    # Blocking mode: nonblocking undercounted the busy loop (the module docstring).
    assert "--nonblocking" not in cmd
    assert cmd[-1] == str(raw)


def test_report_reads_the_length_from_beside_the_newest_recording(tmp_path, capsys):
    raw = tmp_path / "loop_2026-12-02_11-00-00.txt"
    raw.write_text(_line(LOOP, 10), encoding="utf-8")
    lp.meta_path(raw).write_text(json.dumps({"seconds": 2, "rate": 50}), encoding="utf-8")
    assert lp.main(["--dir", str(tmp_path), "report"]) == 0
    assert "2 s at 50 Hz, 100 samples; busy 10 (10.0%" in capsys.readouterr().out


def test_report_without_a_length_asks_for_one(tmp_path, capsys):
    raw = tmp_path / "loop_x.txt"
    raw.write_text(_line(LOOP, 10), encoding="utf-8")
    assert lp.main(["report", str(raw)]) == 1
    assert "--seconds" in capsys.readouterr().err
    assert lp.main(["report", str(raw), "--seconds", "1", "--rate", "100"]) == 0


def test_report_with_no_recordings_says_so(tmp_path, capsys):
    assert lp.main(["--dir", str(tmp_path), "report"]) == 1
    assert "No recordings" in capsys.readouterr().err
