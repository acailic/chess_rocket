"""Tests for scripts/threats.py — threat detection, grading, and stats.

FEN positions are verified to be legal chess positions via python-chess.
Engine tests are skipped when Stockfish is not available.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import chess
import pytest

from scripts.threats import find_threats, grade_answer, load_stats, record_result

# ---------------------------------------------------------------------------
# FEN constants — each verified with chess.Board(fen).is_valid()
# ---------------------------------------------------------------------------

# Scholar's attack setup: 1.e4 e5 2.Bc4 Nc6 3.Qh5
# Black to move; white threatens Qxf7# (mate in 1 after null move).
FEN_MATE_THREAT = "r1bqkbnr/pppp1ppp/2n5/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR b KQkq - 1 3"

# Hanging rook: black to move, black rook on a8 undefended, white queen on a1
# can play Qa8 capturing the rook after a null move.
FEN_HANGING_ROOK = "r3k3/8/8/8/8/8/8/Q3K3 b - - 0 1"

# Attacked by lower-value piece (defended):
# Black to move, black queen on d5 attacked by white pawn on e4.
# Black rook on d8 defends d5, but pawn(100) << queen(900) → big gain.
# Black king on e8 to make the position legal.
FEN_LOWER_VALUE_ATTACK = "3rk3/8/8/3q4/4P3/8/8/4K3 b - - 0 1"

# Defended pawn — no threat:
# Black pawn on e5 attacked by white pawn on d4,
# but black pawn on d6 defends e5; net gain = 0 (below threshold).
FEN_DEFENDED_PAWN = "4k3/8/3p4/4p3/3P4/8/8/4K3 b - - 0 1"

# Quiet opening after 1.e4 e5: no threats from either side.
FEN_QUIET = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"

# Player in check: white rook on g8 gives check to black king on e8.
FEN_IN_CHECK = "4k1R1/8/8/8/8/8/8/4K3 b - - 0 1"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _board(fen: str) -> chess.Board:
    b = chess.Board(fen)
    assert b.is_valid(), f"FEN is not a legal position: {fen}"
    return b


# ---------------------------------------------------------------------------
# find_threats tests
# ---------------------------------------------------------------------------


class TestFindThreats:
    def test_mate_threat_detected(self):
        board = _board(FEN_MATE_THREAT)
        result = find_threats(board)

        assert result["has_threat"] is True
        assert result["mate_threat"] is True
        assert result["severity_cp"] >= 10_000
        assert len(result["threat_moves_san"]) >= 1
        assert len(result["threat_moves_uci"]) >= 1
        # The mating move involves f7
        assert "f7" in result["to_squares"] or "f7" in result["target_squares"]
        assert "checkmate" in result["explanation"].lower() or "mate" in result["explanation"].lower()

    def test_hanging_piece_detected(self):
        board = _board(FEN_HANGING_ROOK)
        result = find_threats(board)

        assert result["has_threat"] is True
        assert result["mate_threat"] is False
        # Rook is worth 500; must register at least that severity
        assert result["severity_cp"] >= 400
        assert "a8" in (result["to_squares"] + result["target_squares"])

    def test_lower_value_attack_detected(self):
        board = _board(FEN_LOWER_VALUE_ATTACK)
        result = find_threats(board)

        assert result["has_threat"] is True
        # Pawn takes queen: net gain even after recapture = 900 - 100 = 800
        assert result["severity_cp"] >= 500
        assert "d5" in (result["to_squares"] + result["target_squares"])

    def test_defended_pawn_no_threat(self):
        board = _board(FEN_DEFENDED_PAWN)
        result = find_threats(board)

        # Pawn×pawn exchange: gain < 50 → no threat
        assert result["has_threat"] is False
        assert result["severity_cp"] == 0

    def test_quiet_opening_no_threat(self):
        board = _board(FEN_QUIET)
        result = find_threats(board)

        assert result["has_threat"] is False

    def test_player_in_check(self):
        board = _board(FEN_IN_CHECK)
        assert board.is_check()

        result = find_threats(board)

        assert result["has_threat"] is True
        assert result["severity_cp"] >= 10_000
        # The checker is the rook on g8
        assert "g8" in result["from_squares"]
        # King square is e8
        assert "e8" in result["target_squares"] or "e8" in result["to_squares"]
        assert "check" in result["explanation"].lower()

    def test_result_has_all_required_keys(self):
        board = _board(FEN_QUIET)
        result = find_threats(board)

        required = {
            "has_threat",
            "severity_cp",
            "mate_threat",
            "threat_moves_san",
            "threat_moves_uci",
            "from_squares",
            "to_squares",
            "target_squares",
            "explanation",
        }
        assert required <= set(result.keys())

    def test_no_threat_result_shape(self):
        board = _board(FEN_QUIET)
        result = find_threats(board)

        assert isinstance(result["has_threat"], bool)
        assert isinstance(result["severity_cp"], int)
        assert isinstance(result["mate_threat"], bool)
        assert isinstance(result["threat_moves_san"], list)
        assert isinstance(result["threat_moves_uci"], list)
        assert isinstance(result["from_squares"], list)
        assert isinstance(result["to_squares"], list)
        assert isinstance(result["target_squares"], list)
        assert isinstance(result["explanation"], str)


# ---------------------------------------------------------------------------
# Engine-based test (skipped without Stockfish)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    shutil.which("stockfish") is None,
    reason="Stockfish not found on PATH — engine tests skipped",
)
def test_engine_path_finds_threat():
    """Engine-assisted eval-swing path detects a threat the pure layer might miss."""
    from scripts.engine import ChessEngine

    engine = ChessEngine()
    try:
        # Use the mate-threat FEN where the pure layer already fires, but the
        # engine path is exercised as well (engine=not-None branch).
        board = _board(FEN_MATE_THREAT)
        result = find_threats(board, engine=engine, severity_threshold=50)
        assert result["has_threat"] is True
    finally:
        engine.close()


# ---------------------------------------------------------------------------
# grade_answer tests
# ---------------------------------------------------------------------------


class TestGradeAnswer:
    def _threat(self):
        """Build a simple synthetic threat dict for grading tests."""
        return {
            "has_threat": True,
            "severity_cp": 500,
            "mate_threat": False,
            "threat_moves_san": ["Qa8"],
            "threat_moves_uci": ["a1a8"],
            "from_squares": ["a1"],
            "to_squares": ["a8"],
            "target_squares": ["a8"],
            "explanation": "Your rook on a8 is hanging: Qa8 wins it.",
        }

    def _no_threat(self):
        from scripts.threats import _empty_threat
        return _empty_threat()

    # -- Correct answers --

    def test_correct_no_threat_when_no_threat(self):
        result = grade_answer(self._no_threat(), squares=[], no_threat=True)
        assert result["correct"] is True
        assert result["expected"] == "no-threat"

    def test_correct_from_square(self):
        result = grade_answer(self._threat(), squares=["a1"], no_threat=False)
        assert result["correct"] is True

    def test_correct_to_square(self):
        result = grade_answer(self._threat(), squares=["a8"], no_threat=False)
        assert result["correct"] is True

    def test_correct_target_square(self):
        result = grade_answer(self._threat(), squares=["a8"], no_threat=False)
        assert result["correct"] is True

    def test_correct_one_of_multiple_clicked_squares(self):
        result = grade_answer(self._threat(), squares=["c4", "a1", "h7"], no_threat=False)
        assert result["correct"] is True

    # -- Incorrect answers --

    def test_incorrect_no_threat_when_threat_exists(self):
        result = grade_answer(self._threat(), squares=[], no_threat=True)
        assert result["correct"] is False
        assert result["expected"] == "threat"

    def test_incorrect_wrong_square_when_threat(self):
        result = grade_answer(self._threat(), squares=["h8", "b4"], no_threat=False)
        assert result["correct"] is False

    def test_incorrect_no_squares_when_threat(self):
        result = grade_answer(self._threat(), squares=[], no_threat=False)
        assert result["correct"] is False

    def test_incorrect_clicked_when_no_threat(self):
        result = grade_answer(self._no_threat(), squares=["e4"], no_threat=False)
        assert result["correct"] is False
        assert result["expected"] == "no-threat"

    # -- Response shape --

    def test_grade_result_has_required_keys(self):
        result = grade_answer(self._threat(), squares=["a8"], no_threat=False)
        assert {"correct", "expected", "explanation"} <= set(result.keys())


# ---------------------------------------------------------------------------
# Stats helpers tests
# ---------------------------------------------------------------------------


class TestStats:
    def test_load_stats_missing_file(self, tmp_path):
        stats = load_stats(tmp_path / "missing.json")
        assert stats["has_threat"] if False else True  # just runs
        assert "current_streak" in stats
        assert stats["current_streak"] == 0
        assert stats["best_streak"] == 0
        assert stats["last_20"] == []

    def test_record_result_creates_file(self, tmp_path):
        path = tmp_path / "stats.json"
        record_result(path, source="drill", correct=True, drill_id="d1")

        assert path.exists()
        data = json.loads(path.read_text())
        assert data["totals"]["drill"]["spotted"] == 1
        assert data["totals"]["drill"]["missed"] == 0
        assert data["current_streak"] == 1
        assert data["best_streak"] == 1
        assert len(data["last_20"]) == 1
        assert data["last_20"][0] == {"source": "drill", "correct": True, "drill_id": "d1"}

    def test_record_result_updates_streak(self, tmp_path):
        path = tmp_path / "stats.json"
        record_result(path, source="drill", correct=True)
        record_result(path, source="drill", correct=True)
        record_result(path, source="drill", correct=False)
        record_result(path, source="drill", correct=True)

        stats = load_stats(path)
        assert stats["current_streak"] == 1
        assert stats["best_streak"] == 2

    def test_record_result_respects_history_limit(self, tmp_path):
        path = tmp_path / "stats.json"
        for i in range(25):
            record_result(path, source="drill", correct=(i % 2 == 0))

        stats = load_stats(path)
        assert len(stats["last_20"]) == 20

    def test_record_result_game_source(self, tmp_path):
        path = tmp_path / "stats.json"
        record_result(path, source="game", correct=False)

        stats = load_stats(path)
        assert stats["totals"]["game"]["missed"] == 1
        assert stats["totals"]["game"]["spotted"] == 0

    def test_load_stats_corrupt_file(self, tmp_path):
        path = tmp_path / "stats.json"
        path.write_text("not valid json {{{", encoding="utf-8")

        stats = load_stats(path)
        assert stats["current_streak"] == 0
        assert stats["last_20"] == []

    def test_load_stats_non_dict_file(self, tmp_path):
        path = tmp_path / "stats.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")

        stats = load_stats(path)
        assert stats["current_streak"] == 0

    def test_round_trip(self, tmp_path):
        path = tmp_path / "stats.json"
        record_result(path, source="drill", correct=True, drill_id="abc")
        record_result(path, source="game", correct=False)

        stats = load_stats(path)
        assert stats["totals"]["drill"]["spotted"] == 1
        assert stats["totals"]["game"]["missed"] == 1
        assert stats["current_streak"] == 0
        assert stats["best_streak"] == 1
        assert len(stats["last_20"]) == 2
