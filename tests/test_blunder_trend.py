"""Tests for scripts/blunder_trend.py and the /api/blunders endpoint."""

from __future__ import annotations

import json
import os
import threading
import urllib.request

import pytest

from scripts.blunder_trend import blunder_trend, summarize


def _write_game(games_dir, name, classes, mtime, finished=True):
    games_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "game_id": name,
        "is_game_over": finished,
        "result": "1-0" if finished else None,
        "player_color": "white",
        "move_annotations": [
            {"ply": i * 2, "classification": c, "cp_loss": 0} for i, c in enumerate(classes)
        ],
    }
    path = games_dir / f"{name}.json"
    path.write_text(json.dumps(state))
    os.utime(path, (mtime, mtime))
    return path


def _classes(blunders, mistakes=0, total=10):
    return ["blunder"] * blunders + ["mistake"] * mistakes + ["best"] * (total - blunders - mistakes)


def test_counts_and_order_by_mtime(tmp_path):
    g = tmp_path / "games"
    _write_game(g, "late", _classes(0), 2000)
    _write_game(g, "early", _classes(2, 1) + ["inaccuracy"], 1000)
    data = blunder_trend(g)
    ids = [x["game_id"] for x in data["games"]]
    assert ids == ["early", "late"]
    early = data["games"][0]
    assert (early["blunders"], early["mistakes"], early["inaccuracies"]) == (2, 1, 1)
    assert early["player_moves"] == 11
    assert early["index"] == 1
    assert data["summary"]["clean_games"] == 1


def test_short_and_corrupt_games_skipped(tmp_path):
    g = tmp_path / "games"
    _write_game(g, "short", ["blunder"] * 3, 1000)
    (g / "bad.json").write_text("{not json")
    (g / "list.json").write_text("[]")
    _write_game(g, "ok", _classes(1), 2000)
    data = blunder_trend(g)
    assert [x["game_id"] for x in data["games"]] == ["ok"]


def test_missing_dir_is_empty(tmp_path):
    data = blunder_trend(tmp_path / "nope")
    assert data["games"] == []
    assert data["summary"]["trend"] == "not_enough"
    assert data["summary"]["avg_blunders"] is None


def test_limit_keeps_latest_but_summary_uses_all(tmp_path):
    g = tmp_path / "games"
    for i in range(8):
        _write_game(g, f"g{i}", _classes(i % 3), 1000 + i)
    data = blunder_trend(g, limit=3)
    assert [x["game_id"] for x in data["games"]] == ["g5", "g6", "g7"]
    assert data["summary"]["games"] == 8


@pytest.mark.parametrize(
    "prev,recent,trend",
    [
        ([4] * 5, [1] * 5, "better"),
        ([1] * 5, [3] * 5, "worse"),
        ([2] * 5, [2] * 5, "flat"),
        ([0] * 5, [0] * 5, "flat"),
        ([0] * 5, [1] * 5, "worse"),
        ([], [2] * 5, "not_enough"),
    ],
)
def test_trend(prev, recent, trend):
    games = [{"blunders": b} for b in prev + recent]
    s = summarize(games, window=5)
    assert s["trend"] == trend
    if prev:
        assert s["avg_previous"] == sum(prev) / 5
    assert s["avg_recent"] == sum(recent) / 5


def test_api_blunders(tmp_path, monkeypatch):
    import scripts.dashboard_server as ds

    g = tmp_path / "games"
    _write_game(g, "a", _classes(2), 1000)
    _write_game(g, "b", _classes(1), 2000)
    monkeypatch.setattr(ds, "_GAMES_DIR", g)
    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        with urllib.request.urlopen(base + "/api/blunders?limit=1", timeout=10) as r:
            data = json.loads(r.read())
        assert [x["game_id"] for x in data["games"]] == ["b"]
        assert data["summary"]["games"] == 2
        with urllib.request.urlopen(base + "/api/blunders?limit=abc", timeout=10) as r:
            assert len(json.loads(r.read())["games"]) == 2
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
