"""Tests for scripts/progress.py (finished games -> progress.json)."""

from __future__ import annotations

import json
import os
from datetime import datetime

from scripts.progress import sync_progress


def _game(data, name, day, finished=True, moves=10, color="white"):
    (data / "games").mkdir(parents=True, exist_ok=True)
    path = data / "games" / f"{name}.json"
    path.write_text(json.dumps({
        "game_id": name, "is_game_over": finished, "player_color": color,
        "move_list": ["e4"] * moves, "accuracy": {"white": 80.0, "black": 60.0},
        "move_annotations": [{"ply": 0, "classification": "best"}],
    }))
    ts = datetime(2026, 12, day, 12).timestamp()
    os.utime(path, (ts, ts))


def _progress(data):
    return json.loads((data / "progress.json").read_text())


def test_records_once_and_keeps_other_fields(tmp_path):
    (tmp_path / "progress.json").write_text(json.dumps({"estimated_elo": 450, "total_games": 0}))
    _game(tmp_path, "a", 1)
    _game(tmp_path, "b", 1, color="black")
    assert sync_progress(tmp_path) == 2
    assert sync_progress(tmp_path) == 0
    p = _progress(tmp_path)
    assert p["estimated_elo"] == 450
    assert p["total_games"] == 2
    assert p["session_count"] == 1
    assert p["accuracy_history"] == [80.0, 60.0]


def test_day_streak(tmp_path):
    for name, day in [("a", 1), ("b", 2), ("c", 3), ("d", 7)]:
        _game(tmp_path, name, day)
    sync_progress(tmp_path)
    p = _progress(tmp_path)
    assert (p["session_count"], p["current_streak"], p["best_streak"]) == (4, 1, 3)
    assert p["last_session_date"] == "2026-12-07"


def test_unfinished_and_one_move_games_ignored(tmp_path):
    _game(tmp_path, "open", 1, finished=False)
    _game(tmp_path, "test-position", 1, moves=1)
    assert sync_progress(tmp_path) == 0
    assert not (tmp_path / "progress.json").exists()


def test_games_already_saved_by_mcp_not_counted_twice(tmp_path):
    (tmp_path / "progress.json").write_text(json.dumps({"total_games": 1}))
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "session_001.json").write_text(json.dumps({"game_id": "a"}))
    _game(tmp_path, "a", 1)
    _game(tmp_path, "b", 2)
    assert sync_progress(tmp_path) == 1
    assert _progress(tmp_path)["total_games"] == 2


def test_corrupt_progress_is_left_alone(tmp_path):
    (tmp_path / "progress.json").write_text("{broken")
    _game(tmp_path, "a", 1)
    assert sync_progress(tmp_path) == 0
    assert (tmp_path / "progress.json").read_text() == "{broken"
