"""Tests for engine-validated feedback (plan Phase 2).

training_feedback.py owns:
- alternative good answers: an unlisted legal move is engine-checked before
  being called wrong; without an engine it is saved as 'unverified', never
  marked incorrect
- 'show why my move doesn't work': the engine's refutation of a wrong move,
  step by step, from the student's perspective
- SRS quality mapping + one scheduled review per card per session
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import chess
import pytest

import scripts.training_feedback as tf
from scripts.learning_sessions import LessonService
from scripts.learning_store import LearningStore
from scripts.srs import SRSManager

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

_HANG_DEMO_FEN = "rnb1kbnr/ppp1pppp/8/3q4/8/2N5/PPPPPPPP/R1BQKBNR w KQkq - 0 1"
_HANG_DEMO_TASK = {
    "id": "demo",
    "fen": _HANG_DEMO_FEN,
    "acceptable_moves_uci": ["c3d5"],
    "solution_san": "Nxd5",
    "goal": "Capture the undefended piece",
    "hints": ["Which black piece has no defender?", "Knight on c3 attacks d5."],
    "explanation": "Nxd5 wins the queen.",
}


# ---------------------------------------------------------------------------
# Alternative-answer checking
# ---------------------------------------------------------------------------


class _ScriptedEngine:
    """Fake ChessEngine surface used by training_feedback."""

    def __init__(self, cp_loss: int, is_best: bool = False):
        self._cp_loss = cp_loss
        self._is_best = is_best

    def evaluate_move(self, board: chess.Board, move: chess.Move):
        ev = MagicMock()
        ev.cp_loss = self._cp_loss
        ev.is_best = self._is_best
        ev.classification = "best" if self._is_best else "good"
        return ev

    def analyse_position(self, board: chess.Board, depth=15, multipv=1):
        reply = next(iter(board.legal_moves))
        return [{"score_cp": -700, "mate": None, "pv": [board.san(reply)]}]

    def close(self):
        pass


def test_listed_move_correct_without_engine():
    outcome = tf.check_move(_HANG_DEMO_TASK, "c3d5", engine_factory=lambda: None)
    assert outcome["status"] == "correct"
    assert outcome["verified_by"] == "lesson"


def test_unlisted_move_unverified_when_engine_unavailable():
    # Plan: an unverified attempt is never marked incorrect
    outcome = tf.check_move(_HANG_DEMO_TASK, "a2a3", engine_factory=lambda: None)
    assert outcome["status"] == "unverified"
    assert outcome["retry"] is True


def test_unlisted_equally_good_move_accepted_via_engine():
    outcome = tf.check_move(
        _HANG_DEMO_TASK,
        "a2a3",
        engine_factory=lambda: _ScriptedEngine(cp_loss=10),
    )
    assert outcome["status"] == "correct"
    assert outcome["verified_by"] == "engine"


def test_unlisted_bad_move_incorrect_via_engine():
    outcome = tf.check_move(
        _HANG_DEMO_TASK,
        "a2a3",
        engine_factory=lambda: _ScriptedEngine(cp_loss=900),
    )
    assert outcome["status"] == "incorrect"
    assert outcome["verified_by"] == "engine"


def test_illegal_move_stays_illegal_without_engine():
    outcome = tf.check_move(_HANG_DEMO_TASK, "e2e5", engine_factory=lambda: None)
    assert outcome["status"] == "illegal"


def test_mate_in_one_requires_immediate_mate_despite_good_engine_score():
    task = json.loads((_PROJECT_ROOT / "lessons/lesson-mate-in-1.json").read_text())["demo"]
    outcome = tf.check_move(task, "e1e7", engine_factory=lambda: _ScriptedEngine(cp_loss=1))
    assert outcome["status"] == "incorrect"
    assert tf.check_move(task, "e1e8")["status"] == "correct"


def test_unlisted_mate_is_accepted_without_engine():
    task = {
        "fen": "7k/5Q2/6K1/8/8/8/8/8 w - - 0 1",
        "acceptable_moves_uci": ["f7g7"],
    }
    assert tf.check_move(task, "f7f8")["status"] == "correct"


# ---------------------------------------------------------------------------
# 'Show why' — engine refutation of a wrong move
# ---------------------------------------------------------------------------


class _RefutationEngine:
    """analyse_position returns a punishing reply to the wrong move."""

    def analyse_position(self, board: chess.Board, depth=15, multipv=1):
        reply = next(iter(board.legal_moves))
        return [{"score_cp": -700, "mate": None, "pv": [board.san(reply)]}]

    def close(self):
        pass


def test_explain_wrong_move_returns_validated_line():
    result = tf.explain_wrong_move(
        _HANG_DEMO_TASK["fen"],
        "a2a3",
        engine=_RefutationEngine(),
    )
    assert result is not None
    board = chess.Board(_HANG_DEMO_TASK["fen"])
    board.push_san("a2a3")
    board.push_san(result["reply_san"])  # must be a legal reply
    assert result["line_san"]
    assert result["text"]


def test_explain_wrong_move_needs_engine():
    assert (
        tf.explain_wrong_move(_HANG_DEMO_FEN, "a2a3", engine=None) is None
    )


def test_explain_wrong_move_rejects_illegal_move():
    assert (
        tf.explain_wrong_move(_HANG_DEMO_FEN, "e2e5", engine=_RefutationEngine())
        is None
    )


@pytest.mark.parametrize("opponent_score, wording", [(700, "worse"), (-700, "ahead"), (0, "equal")])
def test_refutation_score_is_from_students_perspective(opponent_score, wording):
    class Engine:
        def analyze_position(self, board, **kwargs):
            return [{"score_cp": opponent_score, "pv": [board.san(next(iter(board.legal_moves)))]}]

    result = tf.explain_wrong_move(_HANG_DEMO_FEN, "a2a3", Engine())
    assert result["eval_after_pawns"] == -opponent_score / 100
    assert wording in result["text"]


def test_refutation_rejects_invalid_pv():
    class Engine:
        def analyze_position(self, board, **kwargs):
            return [{"score_cp": 700, "pv": ["Qa9"]}]

    assert tf.explain_wrong_move(_HANG_DEMO_FEN, "a2a3", Engine()) is None


# ---------------------------------------------------------------------------
# SRS quality mapping
# ---------------------------------------------------------------------------


def test_srs_quality_mapping():
    assert tf.srs_quality(independent=True) == 5
    assert tf.srs_quality(independent=False, hints_used=1) == 3
    assert tf.srs_quality(independent=False, wrong_before_solve=True) == 2
    assert tf.srs_quality(revealed=True) == 1
    # Skipped / unverified never touch the schedule
    assert tf.srs_quality(skipped=True) is None
    assert tf.srs_quality(unverified=True) is None


# ---------------------------------------------------------------------------
# Session integration: engine path, why action, SRS review once
# ---------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch):
    learning_dir = tmp_path / "learning"
    games_dir = tmp_path / "games"
    games_dir.mkdir()
    progress = tmp_path / "progress.json"
    progress.write_text(json.dumps({"current_elo": 0}), encoding="utf-8")
    srs_path = tmp_path / "srs_cards.json"

    def make(engine_factory=None):
        return LessonService(
            store=LearningStore(data_dir=learning_dir),
            lessons_dir=_PROJECT_ROOT / "lessons",
            games_dir=games_dir,
            progress_path=progress,
            srs_path=srs_path,
            engine_factory=engine_factory,
        )

    return {
        "make": make,
        "learning_dir": learning_dir,
        "games_dir": games_dir,
        "srs_path": srs_path,
    }


def test_session_move_unverified_without_engine(env):
    svc = env["make"](engine_factory=lambda: None)
    s = svc.start()
    result = svc.action(
        {
            "action_id": "u1",
            "type": "move",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "a2a3",
        }
    )
    assert result["status"] == "unverified"
    assert result["session"]["current_step"] == 0


def test_session_move_bad_marked_incorrect_with_engine(env):
    svc = env["make"](engine_factory=lambda: _ScriptedEngine(cp_loss=900))
    s = svc.start()
    result = svc.action(
        {
            "action_id": "u2",
            "type": "move",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "a2a3",
        }
    )
    assert result["status"] == "incorrect"


def test_why_action_returns_refutation(env):
    svc = env["make"](engine_factory=lambda: _ScriptedEngine(cp_loss=900))
    s = svc.start()
    svc.action(
        {
            "action_id": "w0",
            "type": "move",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "a2a3",
        }
    )
    why = svc.action(
        {
            "action_id": "w1",
            "type": "why",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "a2a3",
        }
    )
    assert why["status"] == "why"
    assert why["feedback"]["reply_san"]
    assert why["feedback"]["restore_fen"] == _HANG_DEMO_FEN


def test_srs_card_reviewed_once_per_task_completion(env):
    # Seed an SRS card whose fen matches the hanging-pieces demo
    manager = SRSManager(cards_path=str(env["srs_path"]))
    card = manager.add_card(
        fen=_HANG_DEMO_FEN,
        player_move="a2a3",
        best_move="Nxd5",
        cp_loss=300,
        classification="blunder",
    )

    svc = env["make"]()
    s = svc.start()
    # Solve the demo independently -> one scheduled SRS review at quality 5
    svc.action(
        {
            "action_id": "sr1",
            "type": "move",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "c3d5",
        }
    )
    updated = SRSManager(cards_path=str(env["srs_path"]))._find_card(card["id"])
    assert updated["repetitions"] == 1
    assert updated["quality_history"][-1] == 5

    # Replay / duplicate completion: schedule must not move twice
    svc.action(
        {
            "action_id": "sr1",
            "type": "move",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "c3d5",
        }
    )
    still = SRSManager(cards_path=str(env["srs_path"]))._find_card(card["id"])
    assert still["repetitions"] == 1


def test_revealed_task_schedules_failed_review(env):
    manager = SRSManager(cards_path=str(env["srs_path"]))
    card = manager.add_card(
        fen=_HANG_DEMO_FEN,
        player_move="a2a3",
        best_move="Nxd5",
        cp_loss=300,
        classification="blunder",
    )
    svc = env["make"]()
    s = svc.start()
    svc.action(
        {
            "action_id": "rv1",
            "type": "reveal",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
        }
    )
    updated = SRSManager(cards_path=str(env["srs_path"]))._find_card(card["id"])
    assert updated["quality_history"][-1] == 1  # revealed -> not independent
    assert updated["repetitions"] == 0  # failed: interval reset


def test_no_matching_card_no_review_no_crash(env):
    svc = env["make"]()  # no srs cards at all
    s = svc.start()
    result = svc.action(
        {
            "action_id": "nc1",
            "type": "move",
            "session_id": s["id"],
            "task_id": "demo",
            "expected_step": 0,
            "move_uci": "c3d5",
        }
    )
    assert result["status"] == "correct"


def test_delayed_check_scheduled_as_srs_card_on_completion(env):
    svc = env["make"]()
    s = svc.start()
    sid = s["id"]
    # Solve everything; answers come from the service view (the test acts
    # as the trusted tutor side, like MCP would).
    def solve(service, session_id, prefix):
        step = 0
        while True:
            view = service.session_view(session_id)
            assert step < 20, "session did not terminate"
            if view["status"] != "active":
                break
            task = view["current_task"]
            result = service.action(
                {
                    "action_id": f"{prefix}-{step}",
                    "type": "move",
                    "session_id": session_id,
                    "task_id": task["id"],
                    "expected_step": step,
                    "move_uci": task["acceptable_moves_uci"][0],
                }
            )
            assert result["status"] == "correct", result
            step += 1

    solve(svc, sid, "dc")

    cards = json.loads(env["srs_path"].read_text()) if env["srs_path"].exists() else []
    delayed = [c for c in cards if c.get("motif") == "lesson:lesson-hanging-pieces"]
    assert delayed, "delayed check position must be scheduled for later review"
    assert delayed[0]["best_move"] == "Rxe4"

    # A second completed mission (different lesson after retention) must
    # not double-schedule the same delayed check.
    svc2 = env["make"]()
    s2 = svc2.start()
    solve(svc2, s2["id"], "dc2")
    cards2 = json.loads(env["srs_path"].read_text())
    delayed2 = [c for c in cards2 if c.get("motif") == "lesson:lesson-hanging-pieces"]
    assert len(delayed2) == 1
