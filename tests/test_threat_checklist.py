"""In-game threat question: when to ask, what to log, archiving closed games."""

from __future__ import annotations

import json
import threading
import urllib.request

import chess
import pytest

from scripts.blunder_trend import blunder_trend
from scripts.threats import (
    explain_sr,
    find_threats,
    load_stats,
    question_kind,
    record_game_check,
    spotted_summary,
)

QUIET = "r1bqkbnr/pppp1ppp/2n5/4p3/4P3/2N5/PPPP1PPP/R1BQKBNR w KQkq - 2 3"
MATE = "r1bqk1nr/pppp1ppp/2n5/2b1p3/2B1P2q/2N5/PPPP1PPP/R1BQK1NR w KQkq - 6 4"
HANGING_ROOK = "4k3/8/8/3b4/8/8/6R1/K7 w - - 0 20"
HANGING_PAWN = "4k3/8/8/3b4/8/8/6P1/K7 w - - 0 20"
IN_CHECK = "4k3/8/8/8/8/8/4r3/4K3 w - - 0 20"


def _kind(fen):
    board = chess.Board(fen)
    return question_kind(board, find_threats(board))


@pytest.mark.parametrize("fen,kind", [
    (QUIET, "quiet"), (MATE, "threat"), (HANGING_ROOK, "threat"),
    (HANGING_PAWN, None), (IN_CHECK, None), (chess.STARTING_FEN, None),
])
def test_question_kind(fen, kind):
    assert _kind(fen) == kind


def test_positional_engine_threat_is_not_asked():
    threat = {"has_threat": True, "severity_cp": 200, "target_squares": ["h6"]}
    assert question_kind(chess.Board(QUIET), threat) is None


def test_serbian_explanations():
    for fen, text in [(MATE, "mat!"), (HANGING_ROOK, "top na g2"), (QUIET, "Nema")]:
        board = chess.Board(fen)
        assert text in explain_sr(board, find_threats(board))


def test_summary_counts_only_real_answered_threats(tmp_path):
    path = tmp_path / "stats.json"
    record_game_check(path, has_threat=True, correct=True)
    record_game_check(path, has_threat=True, correct=False)
    record_game_check(path, has_threat=False, correct=True)
    record_game_check(path, has_threat=False, correct=False)
    record_game_check(path, has_threat=True, correct=False, skipped=True)
    stats = load_stats(path)
    s = spotted_summary(stats)
    assert (s["threats"], s["spotted"], s["pct"]) == (2, 1, 50)
    assert (s["false_alarms"], s["skipped"], s["previous_pct"]) == (1, 1, None)
    assert stats["totals"]["game"] == {"spotted": 2, "missed": 2}  # skip not graded


def test_summary_trend():
    checks = [{"has_threat": True, "result": r} for r in ["wrong"] * 4 + ["correct"] * 4]
    s = spotted_summary({"game_checks": checks}, window=4)
    assert (s["previous_pct"], s["recent_pct"]) == (0, 100)
    assert spotted_summary({})["pct"] is None


@pytest.fixture()
def server(tmp_path, monkeypatch):
    import scripts.dashboard_server as ds

    (tmp_path / "games").mkdir()
    monkeypatch.setattr(ds, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(ds, "_GAMES_DIR", tmp_path / "games")
    monkeypatch.setattr(ds, "_GAME_FILE", tmp_path / "current_game.json")
    monkeypatch.setattr(ds, "_ACTIVE_GAME_ID_FILE", tmp_path / "active_game_id.txt")
    monkeypatch.setattr(ds.DashboardHandler, "_threats_engine", lambda self: None)
    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", tmp_path
    httpd.shutdown()
    httpd.server_close()


def _call(url, body=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"},
    ), timeout=10) as r:
        return json.loads(r.read())


def test_http_ask_check_and_result(server):
    base, _ = server
    assert _call(base + "/api/threats/analyze", {"fen": MATE})["ask"] == "threat"
    graded = _call(base + "/api/threats/check", {"fen": MATE, "squares": ["f2"], "no_threat": False})
    assert graded["correct"] and "mat!" in graded["explanation_sr"]
    _call(base + "/api/threats/result", {"source": "game", "correct": True, "has_threat": True, "game_id": "g"})
    assert _call(base + "/api/threats/stats")["game_summary"]["pct"] == 100


def test_closing_archives_finished_and_deletes_unfinished(server):
    base, data = server
    games = data / "games"
    for name, over in [("done", True), ("open", False)]:
        (games / f"{name}.json").write_text(json.dumps({
            "game_id": name, "is_game_over": over, "player_color": "white",
            "move_list": ["e4"] * 10,
            "move_annotations": [{"ply": i, "classification": "blunder"} for i in range(5)],
        }))
    (data / "current_game.json").write_text((games / "done.json").read_text())
    for name in ("done", "open"):
        _call(f"{base}/api/game/{name}", method="DELETE")
    assert [g["game_id"] for g in _call(base + "/api/games")["games"]] == []
    assert [g["game_id"] for g in blunder_trend(games)["games"]] == ["done"]
