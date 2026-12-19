"""Tests for the opening lines trainer (repertoire + schedule)."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scripts.lines_trainer import (
    load_progress,
    load_repertoire,
    lines_overview,
    next_line,
    own_ply_count,
    record_line_result,
    validate_line,
)

REPERTOIRE = Path(__file__).resolve().parent.parent / "lessons" / "repertoire.json"
NOW = datetime(2026, 12, 19, 12, 0, 0)


def test_shipped_repertoire_is_valid():
    lines = load_repertoire(REPERTOIRE)
    assert len(lines) >= 10
    assert {ln["color"] for ln in lines} == {"white", "black"}
    assert any(ln.get("trap") for ln in lines)


def test_every_own_move_has_a_note():
    for ln in load_repertoire(REPERTOIRE):
        first = 0 if ln["color"] == "white" else 1
        for ply in range(first, len(ln["moves"]), 2):
            assert str(ply) in ln["notes"], f"{ln['id']} ply {ply} has no note"


def test_validate_line_reports_illegal_move():
    problems = validate_line({"id": "x", "color": "white", "moves": ["e4", "e4"]})
    assert problems and "illegal" in problems[0]


def test_validate_line_reports_bad_note_key_and_color():
    problems = validate_line({"id": "x", "color": "red", "moves": ["e4"], "notes": {"5": "?"}})
    assert any("color" in p for p in problems)
    assert any("note key" in p for p in problems)


def test_load_repertoire_rejects_duplicates(tmp_path):
    p = tmp_path / "rep.json"
    p.write_text('{"lines":[{"id":"a","color":"white","moves":["e4"]},'
                 '{"id":"a","color":"white","moves":["d4"]}]}')
    with pytest.raises(ValueError, match="duplicate"):
        load_repertoire(p)


def test_own_ply_count():
    assert own_ply_count({"color": "white", "moves": ["e4", "e5", "Nf3"]}) == 2
    assert own_ply_count({"color": "black", "moves": ["e4", "e5", "Nf3"]}) == 1


LINES = [
    {"id": "w1", "name": "W1", "color": "white", "moves": ["e4", "e5"]},
    {"id": "w2", "name": "W2", "color": "white", "moves": ["d4", "d5"]},
    {"id": "b1", "name": "B1", "color": "black", "moves": ["e4", "e5"]},
]


def test_next_line_offers_first_new_line_in_learn_mode():
    line, mode = next_line(LINES, {"lines": {}}, NOW)
    assert line["id"] == "w1" and mode == "learn"


def test_next_line_filters_by_color():
    line, _mode = next_line(LINES, {"lines": {}}, NOW, color="black")
    assert line["id"] == "b1"


def test_clean_run_schedules_tomorrow_then_climbs(tmp_path):
    store = tmp_path / "lines.json"
    e = record_line_result(store, "w1", 0, NOW)
    assert e["box"] == 1
    assert e["due"] == (NOW + timedelta(days=1)).isoformat(timespec="seconds")
    e = record_line_result(store, "w1", 0, NOW + timedelta(days=1))
    assert e["box"] == 2
    assert e["due"] == (NOW + timedelta(days=4)).isoformat(timespec="seconds")


def test_mistake_resets_box_and_retries_soon(tmp_path):
    store = tmp_path / "lines.json"
    record_line_result(store, "w1", 0, NOW)
    e = record_line_result(store, "w1", 2, NOW)
    assert e["box"] == 0 and e["mistakes_total"] == 2
    assert e["due"] == (NOW + timedelta(minutes=10)).isoformat(timespec="seconds")


def test_box_caps_at_thirty_days(tmp_path):
    store = tmp_path / "lines.json"
    e = {}
    for _ in range(8):
        e = record_line_result(store, "w1", 0, NOW)
    assert e["box"] == 5
    assert e["due"] == (NOW + timedelta(days=30)).isoformat(timespec="seconds")


def test_due_review_beats_new_line(tmp_path):
    store = tmp_path / "lines.json"
    record_line_result(store, "w2", 1, NOW)
    progress = load_progress(store)
    # 5 minutes later: w2 not due yet → new w1 offered
    line, mode = next_line(LINES, progress, NOW + timedelta(minutes=5))
    assert (line["id"], mode) == ("w1", "learn")
    line, mode = next_line(LINES, progress, NOW + timedelta(minutes=11))
    assert (line["id"], mode) == ("w2", "review")


def test_next_line_none_when_all_scheduled_later(tmp_path):
    store = tmp_path / "lines.json"
    for ln in LINES:
        record_line_result(store, ln["id"], 0, NOW)
    assert next_line(LINES, load_progress(store), NOW + timedelta(hours=1)) is None


def test_overview_counts(tmp_path):
    store = tmp_path / "lines.json"
    record_line_result(store, "w1", 0, NOW)
    ov = lines_overview(LINES, load_progress(store), NOW)
    assert ov["counts"] == {"new": 2, "due": 0, "later": 1}
    assert ov["lines"][0]["status"] == "later"


def test_corrupt_progress_file_is_treated_as_empty(tmp_path):
    store = tmp_path / "lines.json"
    store.write_text("{not json")
    assert load_progress(store) == {"lines": {}}
    record_line_result(store, "w1", 0, NOW)
    assert "w1" in load_progress(store)["lines"]
