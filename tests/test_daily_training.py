"""Daily training: plan, results, adaptive level, own-mistake schedule, HTTP."""

from __future__ import annotations

import json
import random
import urllib.error
from datetime import date, timedelta

import pytest

from scripts.daily_training import load_state, pick_threat_drill, record, today_view
from tests.test_threat_checklist import _call, server  # noqa: F401

DAY = date(2026, 12, 23)


def _card(n, kind="blunder"):
    return {"fen": f"fen{n}", "classification": kind, "best_move": "e4", "cp_loss": 500}


def _step(view, sid):
    return next(s for s in view["steps"] if s["id"] == sid)


def _answer(path, sid, n, correct=True, start=0, today=DAY):
    for i in range(start, start + n):
        view = record(path, sid, key=f"{sid}{i}", correct=correct, today=today)
    return view


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "learning" / "daily.json"


def test_preview_is_not_saved_and_start_freezes_plan(path):
    preview = today_view(path, [_card(1)], 5, today=DAY)
    assert not preview["started"] and not path.exists()
    assert [(s["id"], s["target"]) for s in preview["steps"]] == [
        ("threats", 14), ("mistakes", 1), ("viz", 4), ("lines", 2)]
    today_view(path, [_card(1)], 5, start=True, today=DAY)
    later = today_view(path, [_card(1), _card(2), _card(3)], 0, start=True, today=DAY)
    assert _step(later, "mistakes")["target"] == 1 and _step(later, "lines")["target"] == 2


def test_empty_steps_are_left_out(path):
    view = today_view(path, [_card(1, "inaccuracy")], 0, today=DAY)
    assert [s["id"] for s in view["steps"]] == ["threats", "viz"]


def test_answers_count_once_and_stop_at_target(path):
    with pytest.raises(ValueError):
        record(path, "viz", key="a", today=DAY)
    today_view(path, [], 0, start=True, today=DAY)
    record(path, "viz", key="viz0", correct=False, today=DAY)
    record(path, "viz", key="viz0", correct=True, today=DAY)
    step = _step(_answer(path, "viz", 9, start=1), "viz")
    assert (step["done"], step["correct"], step["handled"]) == (4, 3, True)
    for bad in ({"step_id": "nope", "key": "x"}, {"step_id": "threats"}):
        with pytest.raises(ValueError):
            record(path, today=DAY, **bad)


def test_level_rises_above_80_and_drops_below_50(path):
    today_view(path, [], 0, start=True, today=DAY)
    _answer(path, "threats", 2, correct=False)
    view = _answer(path, "threats", 8, start=2)
    assert _step(view, "threats")["level"] == 1  # exactly 80% stays
    view = _answer(path, "threats", 1, start=10)
    assert view["level_change"] == 1 and _step(view, "threats")["level"] == 2
    tomorrow = DAY + timedelta(days=1)
    today_view(path, [], 0, start=True, today=tomorrow)
    view = _answer(path, "threats", 10, correct=False, today=tomorrow)
    assert view["level_change"] == -1 and _step(view, "threats")["level"] == 1


def test_own_mistakes_come_back_on_schedule(path):
    cards = [_card(1), _card(2)]
    today_view(path, cards, 0, start=True, today=DAY)
    record(path, "mistakes", key="fen1", correct=True, today=DAY)
    record(path, "mistakes", key="fen2", correct=False, today=DAY)

    def due(days):
        view = today_view(path, cards, 0, today=DAY + timedelta(days=days))
        return [c["fen"] for s in view["steps"] if s["id"] == "mistakes" for c in s["cards"]]

    assert due(1) == ["fen2"]
    assert due(3) == ["fen1", "fen2"]


def test_streak_needs_finished_days(path):
    for offset in range(2):
        day = DAY + timedelta(days=offset)
        today_view(path, [], 0, start=True, today=day)
        record(path, "threats", skip=True, today=day)
        view = _answer(path, "viz", 4, today=day)
        assert view["finished"] and view["streak"] == offset + 1
    third = DAY + timedelta(days=2)
    assert today_view(path, [], 0, start=True, today=third)["streak"] == 2
    record(path, "threats", skip=True, today=third)
    view = record(path, "viz", skip=True, today=third)
    assert view["handled"] and not view["finished"]


def test_corrupt_state_is_kept_aside(path):
    path.parent.mkdir(parents=True)
    path.write_text("{oops")
    assert load_state(path)["days"] == {}
    assert path.with_suffix(".corrupt").read_text() == "{oops"


def test_threat_levels_pick_matching_motifs():
    drills = [{"id": m, "motif": m} for m in ("quiet", "hanging", "fork")]

    def picked(level, exclude=()):
        rng = random.Random(1)
        return {pick_threat_drill(drills, level, set(exclude), rng)["id"] for _ in range(200)}

    assert picked(1) == {"quiet", "hanging"}
    assert picked(2) == {"quiet", "hanging", "fork"}
    assert picked(1, ["quiet", "hanging"]) == {"fork"}  # nothing else is left
    assert pick_threat_drill([], 1) is None


def test_http_flow(server):  # noqa: F811
    base, data_dir = server
    assert _call(base + "/api/training/today")["started"] is False
    view = _call(base + "/api/training/start", method="POST")
    assert view["started"] and [s["id"] for s in view["steps"]] == ["threats", "viz", "lines"]
    drill = _call(base + "/api/threats/drill?exclude=&level=2")
    assert set(drill) == {"id", "fen"}
    graded = _call(base + "/api/threats/check", {"fen": drill["fen"], "no_threat": True, "drill_id": drill["id"]})
    assert graded["explanation_sr"].startswith(("Protivnik preti", "Nema"))
    view = _call(base + "/api/training/result", {"step": "threats", "key": drill["id"], "correct": True})
    assert _step(view, "threats")["correct"] == 1
    assert json.loads((data_dir / "learning" / "daily_training.json").read_text())["days"]
    with pytest.raises(urllib.error.HTTPError) as err:
        _call(base + "/api/training/result", {"step": "nope", "key": "x"})
    assert err.value.code == 400
