"""HTTP contract tests for the learning endpoints (plan §6).

Spins the real threaded dashboard server on an ephemeral port against a
temporary data directory, then exercises:

- GET  /api/learning/today      (read-only; creates nothing)
- POST /api/learning/start      (create-or-return active session)
- POST /api/learning/action     (idempotent move/hint/skip/reveal)
- GET  /api/learning/session?id=

Also asserts the server never leaks task solutions to the browser: the
outcome is decided server-side, so current_task carries no
acceptable_moves_uci.
"""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

import pytest


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """Run the dashboard server on an ephemeral port with temp data."""
    # Isolate every data path the module-level handlers use
    learning_dir = tmp_path / "learning"
    games_dir = tmp_path / "games"
    games_dir.mkdir()
    progress = tmp_path / "progress.json"
    progress.write_text(
        json.dumps({"current_elo": 0, "total_games": 0, "current_lesson": "1.4"}),
        encoding="utf-8",
    )
    (tmp_path / "srs_cards.json").write_text("[]", encoding="utf-8")

    import scripts.dashboard_server as ds
    from scripts.learning_sessions import LessonService
    from scripts.learning_store import LearningStore

    service = LessonService(
        store=LearningStore(data_dir=learning_dir),
        lessons_dir=Path(__file__).resolve().parent.parent / "lessons",
        games_dir=games_dir,
        progress_path=progress,
        srs_path=tmp_path / "srs_cards.json",
    )
    monkeypatch.setattr(ds, "_learning_service", lambda: service)

    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post(base: str, path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_today_is_read_only_and_hides_solutions(server):
    today = _get(server, "/api/learning/today")
    assert today["recommendation"]["lesson_id"]
    assert "acceptable_moves_uci" not in json.dumps(today)


def test_today_with_active_session_hides_solutions(server):
    """Regression: the nested 'active' view must be sanitized too."""
    _post(server, "/api/learning/start", {})
    today = _get(server, "/api/learning/today")
    assert today["active"] is not None
    assert "acceptable_moves_uci" not in json.dumps(today)


def test_start_creates_session(server):
    session = _post(server, "/api/learning/start", {})
    assert session["status"] == "active"
    assert session["task_ids"] == ["demo", "ch1", "ch2", "ch3"]
    task = session["current_task"]
    assert task["fen"]
    assert "acceptable_moves_uci" not in task
    assert task["hint_count"] >= 1


def test_full_flow_over_http(server):
    session = _post(server, "/api/learning/start", {})
    sid = session["id"]
    step = 0
    outcomes = []
    # Solve everything with correct moves; fetch answers is impossible, so
    # drive via known lesson content: demo Nxd5 for hanging-pieces (new user
    # always gets it first)
    for uci in ["c3d5", "e1e5", "c1c6", "d8d4"]:
        view = _get(server, f"/api/learning/session?id={sid}")
        task_id = view["current_task"]["id"]
        result = _post(
            server,
            "/api/learning/action",
            {
                "action_id": f"http-{step}",
                "type": "move",
                "session_id": sid,
                "task_id": task_id,
                "expected_step": step,
                "move_uci": uci,
            },
        )
        outcomes.append(result["status"])
        step += 1
    assert outcomes == ["correct"] * 4
    final = _get(server, f"/api/learning/session?id={sid}")
    assert final["status"] == "completed"
    assert final["summary"]["solved_independent"] == 4


def test_hint_and_wrong_move_over_http(server):
    session = _post(server, "/api/learning/start", {})
    sid = session["id"]
    hint = _post(
        server,
        "/api/learning/action",
        {
            "action_id": "http-hint",
            "type": "hint",
            "session_id": sid,
            "task_id": "demo",
            "expected_step": 0,
        },
    )
    assert hint["status"] == "hint"
    assert hint["feedback"]["text"]

    wrong = _post(
        server,
        "/api/learning/action",
        {
            "action_id": "http-wrong",
            "type": "move",
            "session_id": sid,
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "a2a3",
        },
    )
    # This test service has no engine: an unlisted legal move stays
    # unverified (never 'incorrect' without verification, plan Phase 2)
    assert wrong["status"] == "unverified"
    assert wrong["session"]["current_step"] == 0

    # Duplicate of that move: same stored outcome, no crash
    dup = _post(
        server,
        "/api/learning/action",
        {
            "action_id": "http-wrong",
            "type": "move",
            "session_id": sid,
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "a2a3",
        },
    )
    assert dup["status"] == "unverified"
    assert dup.get("replayed") is True


def test_apply_minigame_flow_over_http(server, tmp_path, monkeypatch):
    """Mini-game endpoints: start → win by mate, isolated from live games."""
    import scripts.dashboard_server as ds
    from scripts.mini_games import MiniGameService

    class _Bot:
        def set_difficulty(self, elo):
            pass

        def get_engine_move(self, board):
            import chess as _c

            return next(iter(board.legal_moves))

        def analyse_position(self, board, depth=12, multipv=1):
            return [{"score_cp": 0, "mate": None, "pv": ["h7h6"]}]

        def close(self):
            pass

    monkeypatch.setattr(
        ds,
        "_minigame_service",
        lambda: MiniGameService(
            store=ds._learning_service().store,
            lessons_dir=Path(__file__).resolve().parent.parent / "lessons",
            engine_factory=lambda: _Bot(),
        ),
    )

    mg = _post(server, "/api/learning/apply/start", {"lesson_id": "lesson-mate-in-1"})
    assert mg["status"] == "active"
    assert mg["goal"]["type"] == "mate"

    # Player mates instantly with Ra8#
    result = _post(
        server,
        "/api/learning/apply/move",
        {"id": mg["id"], "move_uci": "a1a8", "action_id": "mg-http-1"},
    )
    assert result["status"] == "won"
    assert result["game"]["plies"] == ["a1a8"]

    # Replay is a no-op
    replay = _post(
        server,
        "/api/learning/apply/move",
        {"id": mg["id"], "move_uci": "a1a8", "action_id": "mg-http-1"},
    )
    assert replay.get("replayed") is True

    # Retry resets for another attempt
    fresh = _post(server, "/api/learning/apply/retry", {"id": mg["id"]})
    assert fresh["status"] == "active"
    assert fresh["plies"] == []


def test_learning_progress_endpoint(server):
    progress = _get(server, "/api/learning/progress")
    assert "skills" in progress
    assert "mini_games" in progress


def test_mcp_learning_tools_share_service_layer(tmp_path, monkeypatch):
    """MCP thin wrappers: same service layer, isolated data dir."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "mcp_server_learning_test",
        Path(__file__).resolve().parent.parent / "mcp-server" / "server.py",
    )
    server_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server_mod)

    tmp_dir = tmp_path / "data"
    tmp_dir.mkdir()
    monkeypatch.setattr(server_mod, "_DATA_DIR", tmp_dir)

    today = server_mod.learning_today()
    assert today["recommendation"]["lesson_id"]
    assert today["active"] is None

    session = server_mod.learning_start()
    assert session["status"] == "active"

    result = server_mod.learning_action(
        action_id="mcp-1",
        action_type="move",
        session_id=session["id"],
        task_id="demo",
        expected_step=0,
        move_uci="c3d5",
    )
    assert result["status"] == "correct"

    # Idempotent replay through the MCP wrapper too
    replay = server_mod.learning_action(
        action_id="mcp-1",
        action_type="move",
        session_id=session["id"],
        task_id="demo",
        expected_step=0,
        move_uci="c3d5",
    )
    assert replay.get("replayed") is True


def test_unknown_session_returns_error(server):
    import urllib.error

    try:
        _post(
            server,
            "/api/learning/action",
            {
                "action_id": "x1",
                "type": "skip",
                "session_id": "nonexistent",
                "task_id": "demo",
                "expected_step": 0,
            },
        )
        raise AssertionError("expected HTTP 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
        body = json.loads(exc.read().decode("utf-8"))
        assert body["status"] == "error"
