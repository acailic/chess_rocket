"""Integration tests for coach messages in dashboard_server.py.

Calls process_move() directly for unit tests; spins a real HTTP server for
endpoint tests. Never touches the real data/ directory.
"""

from __future__ import annotations

import json
import shutil
import threading
import urllib.request
from pathlib import Path

import chess
import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_state(**kwargs) -> dict:
    """Minimal game state for process_move unit tests."""
    board = chess.Board()
    for san in kwargs.pop("moves", []):
        board.push_san(san)
    defaults = {
        "game_id": "test-game-unit",
        "fen": board.fen(),
        "move_list": [],
        "player_color": "white",
        "target_elo": 0,
        "move_annotations": [],
        "coach_messages": [],
        "coach_flags": [],
        "coach_last_low_ply": None,
        "coaching_tip": None,
        "is_game_over": False,
        "fen_history": [chess.STARTING_FEN],
        "game_number": 1,
    }
    defaults.update(kwargs)
    return defaults


def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _post(base: str, path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


# ---------------------------------------------------------------------------
# HTTP server fixture (Stockfish disabled)
# ---------------------------------------------------------------------------


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """Ephemeral dashboard server with isolated temp data, Stockfish disabled."""
    import scripts.dashboard_server as ds

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    games_dir = data_dir / "games"
    games_dir.mkdir()
    (data_dir / "learning").mkdir()

    monkeypatch.setattr(ds, "_DATA_DIR", data_dir)
    monkeypatch.setattr(ds, "_GAME_FILE", data_dir / "current_game.json")
    monkeypatch.setattr(ds, "_PENDING_MOVE_FILE", data_dir / "pending_move.json")
    monkeypatch.setattr(ds, "_GAMES_DIR", games_dir)
    monkeypatch.setattr(ds, "_ACTIVE_GAME_ID_FILE", data_dir / "active_game_id.txt")

    def _no_stockfish():
        raise FileNotFoundError("no stockfish in test")

    monkeypatch.setattr(ds, "find_stockfish", _no_stockfish)
    monkeypatch.setattr(ds, "_learning_engine_instance", None)
    monkeypatch.setattr(
        ds,
        "_learning_engine_factory",
        lambda: (_ for _ in ()).throw(FileNotFoundError("no sf")),
    )

    # Minimal data files
    (data_dir / "srs_cards.json").write_text("[]", encoding="utf-8")
    (data_dir / "progress.json").write_text(
        json.dumps({"estimated_elo": 400}), encoding="utf-8"
    )

    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    t.join(timeout=5)


# ---------------------------------------------------------------------------
# Unit tests (call process_move directly)
# ---------------------------------------------------------------------------


def test_after_move_message_added():
    """process_move adds at least one after_move message to coach_messages."""
    from scripts.dashboard_server import process_move

    state = _make_state()
    new_state, err = process_move("e4", state)
    assert err is None
    assert "coach_messages" in new_state
    msgs = new_state["coach_messages"]
    assert any(m["moment"] == "after_move" for m in msgs)


def test_game_over_only_summary():
    """Fool's-mate final move: only summary message, no engine_move."""
    from scripts.dashboard_server import process_move

    # Set up position: 1.f3 e5 2.g4 — black to play Qh4#
    board = chess.Board()
    for san in ["f3", "e5", "g4"]:
        board.push_san(san)

    state = _make_state(
        fen=board.fen(),
        move_list=["f3", "e5", "g4"],
        player_color="black",
        moves=[],  # already applied above
    )

    new_state, err = process_move("Qh4#", state)
    assert err is None
    assert new_state["is_game_over"] is True
    msgs = new_state["coach_messages"]
    assert any(m["moment"] == "summary" for m in msgs)
    assert not any(m["moment"] == "engine_move" for m in msgs)


def test_no_stockfish_no_crash(monkeypatch):
    """When find_stockfish raises, process_move completes without exception."""
    import scripts.dashboard_server as ds

    monkeypatch.setattr(ds, "find_stockfish", lambda: (_ for _ in ()).throw(FileNotFoundError()))

    state = _make_state()
    new_state, err = ds.process_move("e4", state)
    assert err is None
    assert "coach_messages" in new_state


def test_messages_capped_at_60():
    """coach_messages is never longer than 60 entries."""
    from scripts.dashboard_server import process_move

    state = _make_state()
    # Pre-fill with 59 messages (all at ply 0 for simplicity)
    state["coach_messages"] = [
        {
            "id": f"after_move-{i}",
            "moment": "after_move",
            "ply": i,
            "type": "info",
            "priority": "low",
            "text": f"msg {i}",
            "actions": [],
            "reveal": None,
        }
        for i in range(59)
    ]
    new_state, err = process_move("e4", state)
    assert err is None
    assert len(new_state["coach_messages"]) <= 60


def test_send_tip_legacy_appears_in_feed():
    """A coaching_tip already in game_state appears in coach_messages."""
    from scripts.dashboard_server import process_move

    state = _make_state()
    state["coaching_tip"] = {
        "type": "teach",
        "message": "Razmisli o razvoju figura.",
        "source": "mcp",
    }

    new_state, err = process_move("e4", state)
    assert err is None
    msgs = new_state["coach_messages"]
    assert any("Razmisli" in m.get("text", "") for m in msgs)


def test_coach_state_keys_in_output():
    """New state contains all three coach state keys."""
    from scripts.dashboard_server import process_move

    state = _make_state()
    new_state, err = process_move("e4", state)
    assert err is None
    assert "coach_messages" in new_state
    assert "coach_flags" in new_state
    assert "coach_last_low_ply" in new_state


# ---------------------------------------------------------------------------
# Undo test (HTTP, needs game file)
# ---------------------------------------------------------------------------


def test_undo_drops_messages(tmp_path, monkeypatch):
    """Undo removes coach messages with ply >= the undone player ply."""
    import scripts.dashboard_server as ds

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    games_dir = data_dir / "games"
    games_dir.mkdir()
    (data_dir / "learning").mkdir()
    (data_dir / "srs_cards.json").write_text("[]")
    (data_dir / "progress.json").write_text(json.dumps({"estimated_elo": 400}))

    monkeypatch.setattr(ds, "_DATA_DIR", data_dir)
    monkeypatch.setattr(ds, "_GAME_FILE", data_dir / "current_game.json")
    monkeypatch.setattr(ds, "_PENDING_MOVE_FILE", data_dir / "pending_move.json")
    monkeypatch.setattr(ds, "_GAMES_DIR", games_dir)
    monkeypatch.setattr(ds, "_ACTIVE_GAME_ID_FILE", data_dir / "active_game_id.txt")
    monkeypatch.setattr(ds, "find_stockfish", lambda: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setattr(ds, "_learning_engine_instance", None)
    monkeypatch.setattr(
        ds, "_learning_engine_factory",
        lambda: (_ for _ in ()).throw(FileNotFoundError()),
    )

    # Build a game with 2 player moves: e4 (ply 0), Nf3 (ply 2 after e5)
    board = chess.Board()
    board.push_san("e4")
    board.push_san("e5")
    board.push_san("Nf3")

    game_state = {
        "game_id": "test-undo-game",
        "fen": board.fen(),
        "move_list": ["e4", "e5", "Nf3"],
        "player_color": "white",
        "target_elo": 0,
        "move_annotations": [
            {"ply": 0, "move": "e4", "classification": "best", "best_move": "e4", "cp_loss": 0},
            {"ply": 2, "move": "Nf3", "classification": "best", "best_move": "Nf3", "cp_loss": 0},
        ],
        "coach_messages": [
            {
                "id": "after_move-0",
                "moment": "after_move",
                "ply": 0,
                "type": "info",
                "priority": "low",
                "text": "Dobro.",
                "actions": [],
                "reveal": None,
            },
            {
                "id": "after_move-2",
                "moment": "after_move",
                "ply": 2,
                "type": "info",
                "priority": "low",
                "text": "Izvrsno.",
                "actions": [],
                "reveal": None,
            },
        ],
        "coach_flags": [],
        "coach_last_low_ply": 2,
        "coaching_tip": None,
        "is_game_over": False,
        "fen_history": [chess.STARTING_FEN, board.fen()],
        "game_number": 1,
        "last_move": None,
        "last_move_san": "Nf3",
        "board_display": "",
        "legal_moves": [],
    }
    (data_dir / "current_game.json").write_text(json.dumps(game_state))

    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    try:
        result = _post(base, "/api/undo", {})
        assert result.get("ok") is True
        new_state = result["state"]
        msgs = new_state.get("coach_messages", [])
        plies_in_msgs = [m["ply"] for m in msgs]
        # ply 2 (Nf3) should be dropped
        assert 2 not in plies_in_msgs
        # ply 0 (e4) should still be there
        assert 0 in plies_in_msgs
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


# ---------------------------------------------------------------------------
# HTTP endpoint tests
# ---------------------------------------------------------------------------


def test_hint_endpoint_returns_from_square_only(server):
    """GET /api/coach/hint returns {from_square: ...}; null without Stockfish."""
    _post(server, "/api/new-game", {"elo": 800, "color": "white"})
    result = _get(server, "/api/coach/hint")
    assert "from_square" in result
    # Stockfish disabled in fixture → from_square is null
    assert result["from_square"] is None


def test_hint_endpoint_no_game_returns_400(server):
    """GET /api/coach/hint with no active game returns 400."""
    import urllib.error

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        _get(server, "/api/coach/hint")
    assert exc_info.value.code == 400


# ---------------------------------------------------------------------------
# Stockfish-dependent test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    shutil.which("stockfish") is None,
    reason="Stockfish not installed — skip engine reply test",
)
def test_engine_reply_message_with_stockfish():
    """With Stockfish, engine reply generates an engine_move coach message."""
    from scripts.dashboard_server import process_move

    state = _make_state(target_elo=800)
    new_state, err = process_move("e4", state)
    assert err is None
    msgs = new_state["coach_messages"]
    assert any(m["moment"] == "engine_move" for m in msgs)


@pytest.mark.skipif(shutil.which("stockfish") is None, reason="Stockfish not installed")
def test_critical_moment_gets_previous_eval(monkeypatch):
    """prev_cp comes from the state's eval_score (pawns → cp), not None.

    Without it, "opportunity" fires on every move once the player is ahead.
    """
    import scripts.coach as coach
    import scripts.dashboard_server as ds

    seen = {}

    def _spy(board, lines, prev_cp):
        seen["prev_cp"] = prev_cp
        return None

    monkeypatch.setattr(coach, "critical_moment", _spy)
    state = _make_state(target_elo=800, eval_score=2.5)
    new_state, err = ds.process_move("e4", state)
    assert err is None
    assert seen.get("prev_cp") == 250


def test_auto_english_tip_not_carried_into_feed():
    """The previous move's auto-generated tip (no source) is not re-added."""
    from scripts.dashboard_server import process_move

    state = _make_state()
    state["coaching_tip"] = {"type": "praise", "message": "d4 — solid. Improve it."}
    new_state, err = process_move("e4", state)
    assert err is None
    assert not any("Improve it" in m.get("text", "") for m in new_state["coach_messages"])
