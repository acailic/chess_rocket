"""Accuracy, evaluation, streak, and SRS review behaviour the learner sees.

Run:
    uv run pytest tests/test_learner_feedback.py -v
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from scripts.models import MoveEvaluation
from scripts.progress import current_streak, next_streak

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "chess_server_feedback", _PROJECT_ROOT / "mcp-server" / "server.py"
)
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)


class _StubEngine:
    """Scripted losses; every position is +1.50 for the side to move."""

    LOSSES = {"f3": 200, "e4": 0}

    def set_difficulty(self, elo):
        pass

    def analyze_position(self, board, depth=20, multipv=3):
        return [{"score_cp": 150, "mate": None, "pv": []}]

    def get_engine_move(self, board):
        return next(iter(board.legal_moves))

    def evaluate_move(self, board, move):
        san = board.san(move)
        loss = self.LOSSES.get(san, 0)
        return MoveEvaluation(
            move_san=san, best_move_san="e4", cp_loss=loss, eval_before=0.0,
            eval_after=-loss / 100, classification="mistake" if loss else "best",
            is_best=not loss,
        )


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "ChessEngine", _StubEngine)
    server._games.clear()
    yield
    server._games.clear()


def _progress(tmp_path):
    return json.loads((tmp_path / "progress.json").read_text(encoding="utf-8"))


class TestAccuracy:
    def test_only_the_played_move_counts(self):
        gid = server.new_game()["game_id"]
        server.evaluate_move(gid, "f3")
        server.evaluate_move(gid, "e4")
        assert server._games[gid]["move_evals"] == []
        server.make_move(gid, "e4")
        assert [e["move_san"] for e in server._games[gid]["move_evals"]] == ["e4"]
        assert server.get_board(gid)["accuracy"] == 100.0

    def test_evaluating_twice_counts_once(self):
        gid = server.new_game()["game_id"]
        server.evaluate_move(gid, "e4")
        server.evaluate_move(gid, "e4")
        server.make_move(gid, "e4")
        assert len(server._games[gid]["move_evals"]) == 1

    def test_unplayed_evaluation_does_not_leak_to_later_ply(self):
        gid = server.new_game()["game_id"]
        server.evaluate_move(gid, "Nf3")
        server.make_move(gid, "e4")
        server.engine_move(gid)
        server.make_move(gid, "Nf3")
        assert server._games[gid]["move_evals"] == []


class TestEvalScore:
    def test_score_is_from_whites_view(self):
        gid = server.new_game()["game_id"]
        assert server.make_move(gid, "e4")["eval_score"] == -1.5
        assert server.engine_move(gid)["eval_score"] == 1.5

    def test_checkmate_goes_to_the_winner(self):
        gid = server.set_position("7k/5Q2/6K1/8/8/8/8/8 w - - 0 1")["game_id"]
        assert server.make_move(gid, "Qg7#")["eval_score"] == 100.0


class TestSaveSession:
    def test_saving_a_game_twice_is_one_session(self, tmp_path):
        gid = server.new_game()["game_id"]
        first = server.save_session(gid, accuracy_pct=50.0)
        second = server.save_session(gid, accuracy_pct=80.0)
        assert first["session_id"] == second["session_id"]
        progress = _progress(tmp_path)
        assert (progress["total_games"], progress["streak"]) == (1, 1)
        assert progress["accuracy_history"] == [80.0]


class TestStreakRules:
    TODAY = date(2026, 3, 10)

    def _iso(self, days_ago):
        noon = datetime(2026, 3, 10, 12).astimezone()
        return (noon - timedelta(days=days_ago)).isoformat()

    @pytest.mark.parametrize("days_ago,practised,shown", [
        (0, 4, 4), (1, 5, 4), (2, 1, 0),
    ])
    def test_consecutive_days(self, days_ago, practised, shown):
        assert next_streak(4, self._iso(days_ago), self.TODAY) == practised
        assert current_streak(4, self._iso(days_ago), self.TODAY) == shown

    @pytest.mark.parametrize("last", [None, "not a date", 5])
    def test_missing_or_bad_date(self, last):
        assert next_streak(9, last, self.TODAY) == 1
        assert current_streak(9, last, self.TODAY) == 0


class TestSrsReview:
    def _due_card(self):
        srs = server._srs_manager()
        card = srs.add_card("fen", "f3", "e4", 200, "mistake")
        card["next_review"] = "2020-01-01T00:00:00+00:00"
        srs._save()
        return card["id"]

    def test_review_reschedules_due_card(self):
        card_id = self._due_card()
        due = server.get_due_cards()
        assert due["due_count"] == 1 and due["cards"][0]["id"] == card_id
        assert server.review_card(card_id, 4)["passed"] is True
        assert server.get_due_cards()["due_count"] == 0

    def test_errors_are_returned(self):
        assert "error" in server.review_card("missing", 4)
        assert "error" in server.review_card(self._due_card(), 9)
