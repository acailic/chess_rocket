"""Accuracy, evaluation, streak, and SRS review behaviour the learner sees.

Run:
    uv run pytest tests/test_learner_feedback.py -v
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

import pytest

from scripts.models import MoveEvaluation
from scripts.progress import record_practice_day, shown_streak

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
    @pytest.mark.parametrize("color,sign", [("white", 1), ("black", -1)])
    def test_score_is_from_the_players_view(self, color, sign):
        gid = server.new_game(player_color=color)["game_id"]
        # Black to move and +1.50 for Black after 1.e4
        assert server.make_move(gid, "e4")["eval_score"] == -1.5 * sign
        assert server.engine_move(gid)["eval_score"] == 1.5 * sign

    def test_checkmate_goes_to_the_winner(self):
        gid = server.set_position("7k/5Q2/6K1/8/8/8/8/8 w - - 0 1")["game_id"]
        assert server.make_move(gid, "Qg7#")["eval_score"] == 10.0


class TestSaveSession:
    def test_saving_a_game_twice_is_one_session(self, tmp_path):
        gid = server.new_game()["game_id"]
        first = server.save_session(gid, accuracy_pct=50.0)
        second = server.save_session(gid, accuracy_pct=80.0)
        assert first["session_id"] == second["session_id"]
        progress = _progress(tmp_path)
        assert (progress["total_games"], progress["streak"]) == (1, 1)
        assert progress["accuracy_history"] == [80.0]

    def test_game_already_counted_by_dashboard(self, tmp_path):
        gid = server.new_game()["game_id"]
        (tmp_path / "progress.json").write_text(json.dumps({
            "total_games": 3, "accuracy_history": [70.0], "recorded_games": [gid],
        }), encoding="utf-8")
        server.save_session(gid, accuracy_pct=50.0)
        server.save_session(gid, accuracy_pct=60.0)
        progress = _progress(tmp_path)
        assert progress["total_games"] == 3
        assert progress["accuracy_history"] == [70.0]


class TestStreakRules:
    @pytest.mark.parametrize("today,practised,shown", [
        (date(2026, 3, 9), 4, 4),   # same day
        (date(2026, 3, 10), 5, 4),  # next day
        (date(2026, 3, 11), 1, 0),  # missed a day
    ])
    def test_consecutive_days(self, today, practised, shown):
        progress = {"current_streak": 4, "best_streak": 4,
                    "last_session_date": "2026-03-09"}
        assert shown_streak(progress, today) == shown
        record_practice_day(progress, today)
        assert progress["current_streak"] == practised

    def test_no_history(self):
        progress = {}
        assert shown_streak(progress, date(2026, 3, 9)) == 0
        record_practice_day(progress, date(2026, 3, 9))
        assert progress["current_streak"] == progress["session_count"] == 1


class TestDashboardFiles:
    def test_labelled_boards_each_get_a_current_file(self, tmp_path):
        one = server.new_game(label="Board 1")["game_id"]
        two = server.new_game(label="Board 2")["game_id"]
        path = tmp_path / "games" / f"{one}.json"
        path.write_text(json.dumps({"game_number": 7}), encoding="utf-8")
        server.make_move(one, "e4")
        state = json.loads(path.read_text(encoding="utf-8"))
        assert (state["move_list"], state["game_number"]) == (["e4"], 7)
        assert (tmp_path / "games" / f"{two}.json").exists()
        live = json.loads((tmp_path / "current_game.json").read_text(encoding="utf-8"))
        assert live["game_id"] == one

    def test_unlabelled_and_closed_games_get_no_tab(self, tmp_path):
        plain = server.new_game()["game_id"]
        assert not (tmp_path / "games" / f"{plain}.json").exists()
        gid = server.new_game(label="Board 1")["game_id"]
        closed = tmp_path / "games" / "closed"
        closed.mkdir()
        (tmp_path / "games" / f"{gid}.json").rename(closed / f"{gid}.json")
        server.make_move(gid, "e4")
        assert not (tmp_path / "games" / f"{gid}.json").exists()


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
