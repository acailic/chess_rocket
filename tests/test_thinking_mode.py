"""Think-aloud training mode tests: grading, validation, mode toggle.

Run:
    uv run pytest tests/test_thinking_mode.py -v
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_server_path = _PROJECT_ROOT / "mcp-server" / "server.py"
_spec = importlib.util.spec_from_file_location("mcp_server_thinking_test", _server_path)
_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_server)

from scripts.models import MoveEvaluation

new_game = _server.new_game
set_thinking_mode = _server.set_thinking_mode
submit_thinking = _server.submit_thinking


def _eval(san: str, best: str, cp_loss: int) -> MoveEvaluation:
    return MoveEvaluation(
        move_san=san, best_move_san=best, cp_loss=cp_loss,
        eval_before=0.3, eval_after=0.3 - cp_loss / 1000,
        classification="best" if cp_loss == 0 else "blunder" if cp_loss >= 300 else "inaccuracy",
        is_best=cp_loss == 0, best_line=[best], tactical_motif=None,
    )


@pytest.fixture()
def stubbed_game():
    """A game whose engine returns scripted evaluations per SAN.

    Script (best move is always Nf3, cp_loss 0):
      Nf3 -> 0cp (A), e4 -> 40cp (A), d4 -> 120cp (B), g4 -> 400cp (C)
      Black replies after 1.e4: e5 -> 0cp, c5 -> 50cp
    """
    state = new_game(target_elo=600)
    game = _server._games[state["game_id"]]
    script = {
        "Nf3": _eval("Nf3", "Nf3", 0),
        "e4": _eval("e4", "Nf3", 40),
        "d4": _eval("d4", "Nf3", 120),
        "g4": _eval("g4", "Nf3", 400),
        "e5": _eval("e5", "e5", 0),
        "c5": _eval("c5", "e5", 50),
        "Nc6": _eval("Nc6", "Nf6", 20),
        "d6": _eval("d6", "Nf6", 80),
    }
    stub = MagicMock()
    stub.evaluate_move = lambda board, move: script[board.san(move)]
    stub.analyze_position.return_value = [{"score_cp": 0, "mate": None, "pv": []}]
    game["engine"] = stub
    yield state["game_id"], game
    _server._games.clear()


class TestSetThinkingMode:
    def test_roundtrip(self, stubbed_game):
        game_id, game = stubbed_game
        result = set_thinking_mode(game_id, True)
        assert result == {"game_id": game_id, "thinking_mode": True}
        assert game["thinking_mode"] is True
        assert set_thinking_mode(game_id, False)["thinking_mode"] is False

    def test_unknown_game(self):
        assert "error" in set_thinking_mode("nonexistent", True)


class TestSubmitThinkingGrades:
    def test_grade_a(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["e4", "Nf3"], "knight threat", "Nf3")
        assert result["grade"] == "A"
        assert result["chosen_is_best"] is True
        assert result["best_move_san"] == "Nf3"

    def test_grade_b(self, stubbed_game):
        game_id, _ = stubbed_game
        # Best candidate d4 is 120cp off engine best — no A-range move listed
        result = submit_thinking(game_id, ["d4", "g4"], "", "d4")
        assert result["grade"] == "B"

    def test_grade_c_all_bad_candidates(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["g4"], "nothing", "g4")
        assert result["grade"] == "C"

    def test_single_candidate_empty_threat_forces_c(self, stubbed_game):
        game_id, _ = stubbed_game
        # Nf3 would be grade A, but single candidate + no threat -> C
        result = submit_thinking(game_id, ["Nf3"], "", "Nf3")
        assert result["grade"] == "C"

    def test_candidates_detail(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["e4", "g4"], "threat", "e4")
        by_san = {c["san"]: c for c in result["candidates"]}
        assert by_san["Nf3" if "Nf3" in by_san else "e4"]["cp_loss"] in (0, 40)
        assert by_san["g4"]["is_best"] is False


class TestSubmitThinkingValidation:
    def test_illegal_candidate_rejected(self, stubbed_game):
        game_id, game = stubbed_game
        result = submit_thinking(game_id, ["Qxd8", "e4"], "threat", "e4")
        assert "error" in result and "Qxd8" in result["error"]
        assert game["pending_thinking"] is None

    def test_chosen_not_in_candidates(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["e4"], "threat", "d4")
        assert result.get("error") == "chosen_not_in_candidates"

    def test_unknown_game(self):
        assert "error" in submit_thinking("nonexistent", ["e4"], "t", "e4")

    def test_engine_failure_falls_back_to_c(self, stubbed_game):
        game_id, game = stubbed_game
        game["engine"].evaluate_move = MagicMock(side_effect=RuntimeError("engine died"))
        result = submit_thinking(game_id, ["e4"], "threat", "e4")
        assert result["grade"] == "C"
        assert result["eval_available"] is False


class TestPendingStorage:
    def test_accepted_thinking_is_pending(self, stubbed_game):
        game_id, game = stubbed_game
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        pending = game["pending_thinking"]
        assert pending is not None
        assert pending["chosen"] == "e4"
        assert pending["grade"] == "A"


make_move = _server.make_move
undo_move = _server.undo_move


class TestMakeMoveGuard:
    def test_blocked_without_thinking(self, stubbed_game):
        game_id, _ = stubbed_game
        set_thinking_mode(game_id, True)
        result = make_move(game_id, "e4")
        assert result.get("error") == "thinking_required"
        assert "submit_thinking" in result.get("message", "")

    def test_move_after_thinking(self, stubbed_game):
        game_id, _ = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        result = make_move(game_id, "e4")
        assert "error" not in result
        assert "e4" in result["move_list"]

    def test_thinking_consumed_after_move(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        make_move(game_id, "e4")
        assert game["pending_thinking"] is None
        blocked = make_move(game_id, "e5")
        assert blocked.get("error") == "thinking_required"

    def test_guard_off_no_regression(self, stubbed_game):
        game_id, _ = stubbed_game
        result = make_move(game_id, "e4")  # no thinking mode, no thinking
        assert "error" not in result

    def test_played_differs_from_chosen_flagged(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "Nf3")
        make_move(game_id, "e4")  # student switches impulsively
        entry = game["thinking_log"][0]
        assert entry["played_differs_from_chosen"] is True
        assert entry["ply"] == 0

    def test_thinking_log_entry_shape(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "bishop threat", "e4")
        make_move(game_id, "e4")
        entry = game["thinking_log"][0]
        assert entry["ply"] == 0
        assert entry["thinking"]["grade"] == "A"
        assert entry["thinking"]["threat"] == "bishop threat"

    def test_games_isolated(self, stubbed_game):
        game_id, _ = stubbed_game
        other = new_game(target_elo=800)  # guard NOT enabled
        set_thinking_mode(game_id, True)
        assert "error" not in make_move(other["game_id"], "d4")


engine_move = _server.engine_move


class TestEngineMoveGuard:
    def test_engine_move_blocked_on_player_turn(self, stubbed_game):
        game_id, _ = stubbed_game
        set_thinking_mode(game_id, True)
        result = engine_move(game_id)
        assert result.get("error") == "thinking_required"

    def test_engine_move_ok_on_engine_turn(self, stubbed_game):
        game_id, game = stubbed_game
        game["engine"].get_engine_move = lambda board: _server.chess.Move.from_uci("e7e5")
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        make_move(game_id, "e4")
        result = engine_move(game_id)
        assert "error" not in result
        assert "e5" in result["move_list"]

    def test_stale_pending_not_accepted(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        game["pending_thinking"]["ply"] = 99  # stale: board has moved on
        result = make_move(game_id, "e4")
        assert result.get("error") == "thinking_required"
        assert game["pending_thinking"] is not None


class TestUndoClearsThinking:
    def test_undo_trims_log_and_pending(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        make_move(game_id, "e4")
        submit_thinking(game_id, ["e5", "c5"], "threat2", "e5")
        make_move(game_id, "e5")
        submit_thinking(game_id, ["Nf3", "d4"], "threat3", "Nf3")
        make_move(game_id, "Nf3")
        submit_thinking(game_id, ["Nc6", "d6"], "threat4", "Nc6")
        make_move(game_id, "Nc6")
        assert len(game["thinking_log"]) == 4
        # undo pops the pair (Nc6 + Nf3) to return to the player's turn
        undo_move(game_id)
        assert [e["ply"] for e in game["thinking_log"]] == [0, 1]
        assert game["pending_thinking"] is None
