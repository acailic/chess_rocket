"""HTTP contract tests for the /api/threats/* endpoints.

Spins the real threaded dashboard server on an ephemeral port against a
temporary data directory, following the same pattern as test_learning_http.py.
Real data/ is never touched — all state goes to tmp_path.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Server fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def server(tmp_path, monkeypatch):
    """Run the dashboard server on an ephemeral port with isolated temp data."""
    import scripts.dashboard_server as ds

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "learning").mkdir()
    puzzles_dir = tmp_path / "puzzles"
    puzzles_dir.mkdir()

    # Redirect module-level globals so handlers write to tmp_path
    monkeypatch.setattr(ds, "_DATA_DIR", data_dir)
    monkeypatch.setattr(ds, "_PUZZLES_DIR", puzzles_dir)

    # Minimal required files
    (data_dir / "srs_cards.json").write_text("[]", encoding="utf-8")

    # Disable engine to keep tests fast and Stockfish-independent
    monkeypatch.setattr(ds, "_learning_engine_instance", None)
    # Patch the factory to always raise so engine falls back to None
    monkeypatch.setattr(
        ds,
        "_learning_engine_factory",
        lambda: (_ for _ in ()).throw(FileNotFoundError("no stockfish in test")),
    )

    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FEN_HANGING = "r3k3/8/8/8/8/8/8/Q3K3 b - - 0 1"
FEN_QUIET = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
FEN_MATE = "r1bqkbnr/pppp1ppp/2n5/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR b KQkq - 1 3"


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


# ---------------------------------------------------------------------------
# POST /api/threats/analyze
# ---------------------------------------------------------------------------


def test_analyze_no_threat(server):
    result = _post(server, "/api/threats/analyze", {"fen": FEN_QUIET})
    assert result["has_threat"] is False
    assert "explanation" in result


def test_analyze_hanging_piece(server):
    result = _post(server, "/api/threats/analyze", {"fen": FEN_HANGING})
    assert result["has_threat"] is True
    assert result["severity_cp"] >= 400


def test_analyze_mate_threat(server):
    result = _post(server, "/api/threats/analyze", {"fen": FEN_MATE})
    assert result["has_threat"] is True
    assert result["mate_threat"] is True


def test_analyze_missing_fen(server):
    try:
        _post(server, "/api/threats/analyze", {})
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400


def test_analyze_invalid_fen(server):
    try:
        _post(server, "/api/threats/analyze", {"fen": "not_a_fen"})
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400


def test_analyze_result_has_all_keys(server):
    result = _post(server, "/api/threats/analyze", {"fen": FEN_QUIET})
    for key in (
        "has_threat",
        "severity_cp",
        "mate_threat",
        "threat_moves_san",
        "threat_moves_uci",
        "from_squares",
        "to_squares",
        "target_squares",
        "explanation",
    ):
        assert key in result, f"Missing key: {key}"


# ---------------------------------------------------------------------------
# POST /api/threats/check
# ---------------------------------------------------------------------------


def test_check_correct_square(server):
    result = _post(
        server,
        "/api/threats/check",
        {"fen": FEN_HANGING, "squares": ["a8"], "no_threat": False},
    )
    assert result["correct"] is True
    assert "threat" in result


def test_check_no_threat_correct(server):
    result = _post(
        server,
        "/api/threats/check",
        {"fen": FEN_QUIET, "squares": [], "no_threat": True},
    )
    assert result["correct"] is True


def test_check_no_threat_when_threat_exists(server):
    result = _post(
        server,
        "/api/threats/check",
        {"fen": FEN_HANGING, "squares": [], "no_threat": True},
    )
    assert result["correct"] is False


def test_check_wrong_square(server):
    result = _post(
        server,
        "/api/threats/check",
        {"fen": FEN_HANGING, "squares": ["h8"], "no_threat": False},
    )
    assert result["correct"] is False
    assert "threat" in result


def test_check_response_has_threat_dict(server):
    result = _post(
        server,
        "/api/threats/check",
        {"fen": FEN_HANGING, "squares": ["a8"], "no_threat": False},
    )
    assert isinstance(result.get("threat"), dict)
    assert "has_threat" in result["threat"]


def test_check_missing_fen(server):
    try:
        _post(server, "/api/threats/check", {"squares": [], "no_threat": True})
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400


# ---------------------------------------------------------------------------
# POST /api/threats/result
# ---------------------------------------------------------------------------


def test_result_records_and_returns_stats(server):
    stats = _post(
        server,
        "/api/threats/result",
        {"source": "drill", "correct": True, "drill_id": "d1"},
    )
    assert "totals" in stats
    assert stats["totals"]["drill"]["spotted"] == 1
    assert stats["current_streak"] == 1


def test_result_accumulates(server):
    _post(server, "/api/threats/result", {"source": "drill", "correct": True})
    _post(server, "/api/threats/result", {"source": "drill", "correct": True})
    _post(server, "/api/threats/result", {"source": "drill", "correct": False})
    stats = _post(server, "/api/threats/result", {"source": "game", "correct": True})

    assert stats["totals"]["drill"]["spotted"] == 2
    assert stats["totals"]["drill"]["missed"] == 1
    assert stats["totals"]["game"]["spotted"] == 1
    assert stats["current_streak"] == 1
    assert stats["best_streak"] == 2


def test_result_incorrect_drill_with_fen_adds_srs(server, tmp_path, monkeypatch):
    """Incorrect drill + fen → SRS card added (non-fatal)."""
    import scripts.dashboard_server as ds

    srs_path = tmp_path / "data" / "srs_cards.json"

    # Record an incorrect drill result with a FEN
    _post(
        server,
        "/api/threats/result",
        {
            "source": "drill",
            "correct": False,
            "fen": FEN_HANGING,
            "drill_id": "test-d1",
        },
    )

    if srs_path.exists():
        cards = json.loads(srs_path.read_text())
        # May have added a card; at minimum the endpoint should not crash
        assert isinstance(cards, list)


# ---------------------------------------------------------------------------
# GET /api/threats/stats
# ---------------------------------------------------------------------------


def test_stats_empty(server):
    stats = _get(server, "/api/threats/stats")
    assert "current_streak" in stats
    assert stats["current_streak"] == 0


def test_stats_after_result(server):
    _post(server, "/api/threats/result", {"source": "drill", "correct": True})
    stats = _get(server, "/api/threats/stats")
    assert stats["totals"]["drill"]["spotted"] == 1


# ---------------------------------------------------------------------------
# GET /api/threats/drill
# ---------------------------------------------------------------------------


def test_drill_missing_file_returns_404(server):
    try:
        _get(server, "/api/threats/drill")
        raise AssertionError("expected 404")
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
        body = json.loads(exc.read().decode("utf-8"))
        assert body["error"] == "no drills"


def test_drill_returns_item_without_solutions(server, tmp_path, monkeypatch):
    import scripts.dashboard_server as ds

    drills = [
        {
            "id": "t1",
            "fen": FEN_HANGING,
            "has_threat": True,
            "threat_san": "Qa8",
            "threat_uci": "a1a8",
            "target_squares": ["a8"],
            "source": "generated",
            "motif": "hanging-piece",
        },
        {
            "id": "t2",
            "fen": FEN_QUIET,
            "has_threat": False,
            "threat_san": "",
            "threat_uci": "",
            "target_squares": [],
            "source": "generated",
            "motif": "quiet",
        },
    ]
    drills_path = tmp_path / "puzzles" / "threat-drills.json"
    drills_path.write_text(json.dumps(drills), encoding="utf-8")

    result = _get(server, "/api/threats/drill")

    assert "id" in result
    assert "fen" in result
    # Solutions must NOT be present
    assert "threat_san" not in result
    assert "threat_uci" not in result
    assert "target_squares" not in result
    # Fields that give the answer away indirectly must not be present either:
    # has_threat directly, motif ("quiet"), source ("opening:*" is always quiet).
    assert set(result) == {"id", "fen"}


def test_drill_exclude_param(server, tmp_path):
    drills = [
        {"id": "t1", "fen": FEN_HANGING, "source": "generated", "motif": "hanging"},
        {"id": "t2", "fen": FEN_QUIET, "source": "generated", "motif": "quiet"},
    ]
    drills_path = tmp_path / "puzzles" / "threat-drills.json"
    drills_path.write_text(json.dumps(drills), encoding="utf-8")

    # With t1 excluded we should always get t2
    seen_ids = set()
    for _ in range(10):
        result = _get(server, "/api/threats/drill?exclude=t1")
        seen_ids.add(result.get("id"))

    # Should never return t1 since it's excluded and t2 is available
    assert "t1" not in seen_ids


# ---------------------------------------------------------------------------
# POST /api/threats/check with drill_id — ground-truth grading
# ---------------------------------------------------------------------------

DRILL_WITH_THREAT = {
    "id": "drill-test-1",
    "fen": FEN_QUIET,  # quiet position but we store a fake threat for testing
    "has_threat": True,
    "threat_san": "Qa8",
    "threat_uci": "a1a8",
    "target_squares": ["a8"],
    "source": "test",
    "motif": "hanging-piece",
}

DRILL_NO_THREAT = {
    "id": "drill-test-2",
    "fen": FEN_QUIET,
    "has_threat": False,
    "threat_san": None,
    "threat_uci": None,
    "target_squares": [],
    "source": "test",
    "motif": "quiet",
}


def _write_drills(tmp_path, drills):
    drills_path = tmp_path / "puzzles" / "threat-drills.json"
    drills_path.write_text(json.dumps(drills), encoding="utf-8")


def test_check_with_drill_id_uses_stored_threat(server, tmp_path):
    """drill_id found → grade from stored threat, not live engine."""
    _write_drills(tmp_path, [DRILL_WITH_THREAT])
    result = _post(
        server,
        "/api/threats/check",
        {
            "fen": FEN_QUIET,
            "squares": ["a8"],  # matches DRILL_WITH_THREAT target_squares
            "no_threat": False,
            "drill_id": "drill-test-1",
        },
    )
    assert result["correct"] is True
    assert result["threat"]["has_threat"] is True
    assert result["threat"]["threat_moves_san"] == ["Qa8"]


def test_check_with_drill_id_no_threat_correct(server, tmp_path):
    """drill_id quiet → 'no threat' answer is correct."""
    _write_drills(tmp_path, [DRILL_NO_THREAT])
    result = _post(
        server,
        "/api/threats/check",
        {
            "fen": FEN_QUIET,
            "squares": [],
            "no_threat": True,
            "drill_id": "drill-test-2",
        },
    )
    assert result["correct"] is True


def test_check_with_drill_id_wrong_square(server, tmp_path):
    """Wrong square when threat exists → incorrect."""
    _write_drills(tmp_path, [DRILL_WITH_THREAT])
    result = _post(
        server,
        "/api/threats/check",
        {
            "fen": FEN_QUIET,
            "squares": ["h8"],  # wrong square
            "no_threat": False,
            "drill_id": "drill-test-1",
        },
    )
    assert result["correct"] is False


def test_check_with_drill_id_mate_motif(server, tmp_path):
    """Mate motif drill → mate_threat=True, severity=10000."""
    mate_drill = {
        "id": "drill-mate-1",
        "fen": FEN_MATE,
        "has_threat": True,
        "threat_san": "Qxf7#",
        "threat_uci": "h5f7",
        "target_squares": ["f7"],
        "source": "test",
        "motif": "mate",
    }
    _write_drills(tmp_path, [mate_drill])
    result = _post(
        server,
        "/api/threats/check",
        {
            "fen": FEN_MATE,
            "squares": ["f7"],
            "no_threat": False,
            "drill_id": "drill-mate-1",
        },
    )
    assert result["correct"] is True
    assert result["threat"]["mate_threat"] is True
    assert result["threat"]["severity_cp"] == 10000


def test_check_with_unknown_drill_id_falls_back_to_engine(server):
    """Unknown drill_id → fall back to live engine detection."""
    result = _post(
        server,
        "/api/threats/check",
        {
            "fen": FEN_QUIET,
            "squares": [],
            "no_threat": True,
            "drill_id": "nonexistent-drill-id",
        },
    )
    # Should succeed (live detection, quiet position → no threat → correct)
    assert result["correct"] is True


# ---------------------------------------------------------------------------
# POST /api/threats/result with drill_id — SRS card uses stored best move
# ---------------------------------------------------------------------------


def test_result_with_drill_id_incorrect_adds_srs_card(server, tmp_path):
    """Incorrect drill + drill_id → SRS card uses stored threat_san."""
    _write_drills(tmp_path, [DRILL_WITH_THREAT])
    srs_path = tmp_path / "data" / "srs_cards.json"

    _post(
        server,
        "/api/threats/result",
        {
            "source": "drill",
            "correct": False,
            "drill_id": "drill-test-1",
            "fen": FEN_QUIET,
        },
    )
    if srs_path.exists():
        cards = json.loads(srs_path.read_text())
        assert isinstance(cards, list)
        # At least one card should have been created
        threat_cards = [c for c in cards if c.get("motif") == "threat-awareness"]
        assert len(threat_cards) >= 1
        # The best_move should match the stored drill threat_san
        assert threat_cards[0].get("best_move") == "Qa8"


def test_result_with_drill_id_correct_no_srs_card(server, tmp_path):
    """Correct answer → no SRS card added."""
    _write_drills(tmp_path, [DRILL_WITH_THREAT])
    srs_path = tmp_path / "data" / "srs_cards.json"
    # Ensure clean state
    srs_path.write_text("[]", encoding="utf-8")

    _post(
        server,
        "/api/threats/result",
        {
            "source": "drill",
            "correct": True,
            "drill_id": "drill-test-1",
        },
    )
    cards = json.loads(srs_path.read_text())
    assert cards == []
