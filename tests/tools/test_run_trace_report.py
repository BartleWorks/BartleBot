"""Tests for tools/run_trace_report.py: reading a run trace back into where the time went."""

import json
import sys

import pytest

from bartlebot.paths import project_root

sys.path.insert(0, str(project_root()))

from tools import run_trace_report as report  # noqa: E402


def _span(id, name, t, dur, *, parent=None, slot=None, reads=0, **attrs):
    record = {
        "kind": "span",
        "id": id,
        "parent": parent,
        "name": name,
        "slot": slot,
        "t": t,
        "dur": dur,
        "reads": reads,
        "read_s": reads * 0.0001,
    }
    if attrs:
        record["attrs"] = attrs
    return record


def _key(t, slot, key, caller, span=None, via=None):
    return {"kind": "key", "t": t, "dur": 0.01, "slot": slot, "span": span, "key": key, "caller": caller, "via": via}


@pytest.fixture
def trace(tmp_path):
    records = [
        {"kind": "start", "wall": "2026-10-23T09:00:00.000"},
        # The pre-run: the deck page opened for the check, then again for the write.
        _span(1, "pre_run", 0.0, 6.0),
        _span(2, "pre_run.decks", 0.0, 4.0, parent=1),
        _span(3, "deck.apply", 0.0, 4.0, parent=2, slot=2),
        # The tracer writes a child with its parent's player, as these are.
        _span(4, "deck.match_check", 0.1, 0.5, parent=3, slot=2),
        _span(5, "deck.write", 0.7, 3.2, parent=3, slot=2),
        _key(0.2, 2, "P", "combat.deck_io.deck_page_open:1926", span=4),
        _key(0.5, 2, "P", "combat.deck_io.deck_page_open:1934", span=4),
        _key(
            0.8, 2, "P", "combat.deck_io._open_and_write:2212", span=5, via="scripting.deck_builder.open_deck_page:40"
        ),
        # A fight under a node: two players, two rounds. P2 commits last in round 1.
        _span(10, "node.handle_combat", 10.0, 30.0, state="state_10"),
        _span(11, "combat.fight", 11.0, 20.0, parent=10, slot=1),
        _span(12, "combat.round", 12.0, 1.0, parent=11, slot=1, round=1),
        _span(13, "combat.round", 20.0, 0.5, parent=11, slot=1, round=2),
        _span(21, "combat.fight", 11.0, 20.0, parent=10, slot=2),
        _span(22, "combat.round", 12.2, 3.0, parent=21, slot=2, round=1),
        _span(23, "combat.priority", 12.3, 2.5, parent=22, slot=2, n=1, result="True"),
        _span(24, "combat.cast", 12.4, 0.6, parent=23, slot=2),
        _span(25, "combat.round", 20.1, 0.6, parent=21, slot=2, round=2),
        {
            "kind": "walk",
            "t": 12.35,
            "dur": 0.2,
            "slot": 2,
            "span": 23,
            "name": "CountText",
            "caller": "nodes.combat_runner.try_execute_config:740",
            "via": None,
            "found": 1,
        },
        {"kind": "stall", "t": 12.5, "dur": 0.3},
        {"kind": "tick", "t": 1.0, "reads": 40, "read_s": 0.004},
        {"kind": "tick", "t": 2.0, "reads": 60, "read_s": 0.006},
    ]
    path = tmp_path / "run_test.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return report.load(path)


def test_the_pre_run_lists_every_input_in_order_with_its_caller(trace):
    text = "\n".join(report.pre_run(trace))
    assert text.index("deck.match_check") < text.index("deck.write")
    lines = [line for line in text.splitlines() if "key P" in line]
    assert len(lines) == 3 + 3  # in order, then counted by caller
    assert "via scripting.deck_builder.open_deck_page:40" in lines[2]


def test_a_round_is_split_into_ours_and_the_games(trace):
    first, second = report.rounds(trace)
    assert (first.number, second.number) == (1, 2)
    assert first.last == 2
    # From P1 starting at 12.0 to P2 committing at 15.2.
    assert first.ours == pytest.approx(3.2)
    # From that commit to round 2's first start, at 20.0.
    assert first.game == pytest.approx(4.8)
    # The last round's game time runs to the end of the fight.
    assert second.game == pytest.approx(31.0 - 20.7)


def test_the_slowest_round_breaks_a_priority_into_its_casts_and_the_rest(trace):
    text = "\n".join(report.slowest_rounds(trace, 1))
    assert "round 1" in text and "last to commit P2" in text
    (row,) = [line for line in text.splitlines() if line.strip().startswith("#1")]
    assert row.split("casts")[1].split()[:2] == ["600", "ms"]
    assert row.split("rest")[1].split()[:2] == ["1.90", "s"]


def test_walks_are_grouped_by_what_was_looked_for_and_who_looked(trace):
    (header, row) = report.walks(trace)
    assert "name=CountText" in row and "try_execute_config" in row


def test_a_stall_names_the_innermost_spans_holding_the_loop(trace):
    text = "\n".join(report.stalls(trace))
    assert "combat.cast P2" in text
    assert "combat.round P1" in text
    assert "combat.fight" not in text


def test_nodes_total_their_reads_and_inputs(trace):
    (header, row) = report.nodes(trace)
    assert row.split()[:2] == ["handle_combat", "1"]


def test_the_whole_report_renders(trace):
    text = report.report(trace)
    for title in ("Summary", "Pre-run", "Nodes", "Combat", "slowest rounds", "UI-tree walks", "Stalls", "Background"):
        assert f"== {title}" in text or title in text
    assert "100 reads outside any span" in text


def _walk_trace(tmp_path, *walks):
    records = [{"kind": "start", "wall": "2026-11-25T09:00:00.000"}, *walks]
    path = tmp_path / "run_walks.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return report.load(path)


def test_moves_count_the_fights_a_walk_started_that_it_was_not_walking_into(tmp_path):
    trace = _walk_trace(
        tmp_path,
        _span(1, "walk", 1.0, 2.0, slot=1, zone="Z", goal=[1, 2, 3], fight=True, end="a fight started"),
        _span(2, "walk", 4.0, 3.0, slot=2, zone="Z", goal=[4, 5, 6], fight=False, end="a fight started"),
        _span(3, "walk", 8.0, 5.0, slot=1, zone="Z", goal=[7, 8, 9], fight=False, end="arrived"),
    )

    lines = report.moves(trace)

    assert lines[0].startswith("3 walks (10.00 s), 1 of them into a fight: 2 a fight started, 1 arrived")
    assert lines[1] == "Fights started by a walk not into one (unplanned): 1"
    assert lines[2].split() == ["+", "4.00", "P2", "in", "Z", "toward", "[4,", "5,", "6]"]


def test_moves_say_what_watching_mobs_cost_the_walks(tmp_path):
    trace = _walk_trace(
        tmp_path,
        _span(1, "walk", 0.0, 4.0, end="arrived", mob_reads=20, mob_read_s=0.2, mob_read_max=0.03, list_read_s=0.1),
        _span(2, "walk", 5.0, 6.0, end="arrived", mob_reads=30, mob_read_s=0.3, mob_read_max=0.05, list_read_s=0.2),
    )

    assert report.moves(trace)[-1] == (
        "Watching mobs: 50 reads, 500 ms in all (5% of the time walking), the longest 50 ms; "
        "of it, listing the entities 300 ms"
    )


def test_a_trace_with_no_walks_says_so(trace):
    assert report.moves(trace) == ["No walks in this trace."]


def test_background_reads_say_their_count_and_time_per_second_and_the_busiest_tick(trace):
    text = "\n".join(report.background(trace))
    # 100 reads in 10 ms over the 2 s the ticks cover.
    assert "100 reads outside any span (10 ms) in 2.00 s: about 50 a second, taking 5.0 ms of each second" in text
    assert "(0.5% of the loop)" in text
    assert "The busiest tick, at +2 s: 60 reads in 6 ms over 1.00 s" in text


def test_no_ticks_say_so(trace):
    trace.ticks.clear()
    assert report.background(trace) == ["No background reads recorded."]


def _input_trace(tmp_path, *inputs):
    path = tmp_path / "run_leases.jsonl"
    path.write_text("\n".join(json.dumps({"span": None, "dur": 0.0, **r}) for r in inputs) + "\n", encoding="utf-8")
    return report.load(path)


def test_leases_count_inputs_by_their_holder_and_list_the_unleased_by_who_sent_them(tmp_path):
    loaded = _input_trace(
        tmp_path,
        {"kind": "click", "t": 1.0, "slot": 1, "window": "Card", "caller": "c", "owner": "COMBAT", "detail": "casting"},
        {"kind": "click", "t": 2.0, "slot": 1, "window": "Card", "caller": "c", "owner": "COMBAT", "detail": "casting"},
        {
            "kind": "key",
            "t": 3.0,
            "slot": 2,
            "key": "vk0x20",
            "posted": True,
            "caller": "r",
            "owner": "RECOVERY",
            "detail": "relog",
        },
        {"kind": "click", "t": 4.0, "slot": 1, "window": "btnSell", "caller": "nodes.quicksell.run:9", "owner": None},
        {"kind": "click", "t": 5.0, "slot": 2, "window": "btnSell", "caller": "nodes.quicksell.run:9", "owner": None},
    )

    lines = report.leases(loaded)

    assert lines[0] == "3 of 5 inputs under a lease; 2 under none"
    assert "      2  COMBAT (casting)" in lines
    assert "      1  RECOVERY (relog)" in lines
    assert lines[-1] == "      2  click btnSell  nodes.quicksell.run:9"


def test_a_trace_from_before_lease_holders_says_so(trace):
    assert "predates lease holders" in report.leases(trace)[0]


def test_resizes_list_each_apply_and_any_input_sent_to_that_player_while_it_ran(tmp_path):
    loaded = _input_trace(
        tmp_path,
        _span(1, "resize.apply", 10.0, 0.2, slot=1, size=[854, 480]),
        _span(2, "resize.apply", 20.0, 0.1, slot=2, size=[800, 600]),
        {"kind": "click", "t": 10.1, "slot": 1, "window": "btnSell", "caller": "q", "owner": None},
        {"kind": "click", "t": 10.1, "slot": 2, "window": "Card", "caller": "c", "owner": "COMBAT"},
        {"kind": "click", "t": 10.5, "slot": 1, "window": "Card", "caller": "c", "owner": "COMBAT"},
    )

    lines = report.resizes(loaded)

    assert lines[0] == "2 applies, 300 ms in all, the longest 200 ms"
    assert "  +   10.00  P1  to 854x480  200 ms" in lines
    assert lines[-2] == "1 inputs sent to a game while it resized:"
    assert lines[-1] == "  +   10.10  P1  click btnSell  q  (no lease)"


def test_resizes_with_every_input_outside_an_apply_say_so(tmp_path):
    loaded = _input_trace(
        tmp_path,
        _span(1, "resize.apply", 10.0, 0.2, slot=1, size=[854, 480]),
        {"kind": "click", "t": 10.3, "slot": 1, "window": "Card", "caller": "c", "owner": "COMBAT"},
    )

    assert report.resizes(loaded)[-1] == "No input was sent to a game while it resized."


def test_a_run_with_no_resize_says_so(trace):
    assert report.resizes(trace) == ["No resizes in this trace."]
