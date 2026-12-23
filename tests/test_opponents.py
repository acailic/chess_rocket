"""Styled opponents + weekly review (plan Phase 4).

Styles are realized as a choice among legal engine candidates with quality
bounds — never illegal moves, never suicidal ones:

- queen-rush: prefers queen moves in the opening phase (within bound)
- attacker: prefers checks/captures among near-best candidates
- careless: sometimes picks a candidate that leaves a minor piece en prise
  (within bound) — the punish-the-hanging-piece training partner

Weekly review: what is retained, what is scheduled for review, and one
concrete recommendation — all from saved learning data.
"""

from __future__ import annotations

import json
from pathlib import Path

import chess
import pytest

from scripts.opponents import OPINION_STYLE_BOUNDS, pick_styled_move
from scripts.learning_store import LearningStore
from scripts.weekly_review import build_weekly_review

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _CandidateEngine:
    """Engine stub exposing analyse_position with scripted SAN candidates."""

    def __init__(self, candidates_san: list[str], score_cp: int = 0):
        self._candidates = candidates_san
        self._score = score_cp

    def analyse_position(self, board, depth=10, multipv=5):
        out = []
        for i, san in enumerate(self._candidates):
            try:
                move = board.parse_san(san)
            except ValueError:
                continue
            out.append({"score_cp": self._score - i * 10, "mate": None, "pv": [san]})
        return out or [{"score_cp": 0, "mate": None, "pv": []}]


_START = chess.Board()


def test_style_names_and_bounds_defined():
    for style in ("queen-rush", "attacker", "careless"):
        assert style in OPINION_STYLE_BOUNDS
        cap = OPINION_STYLE_BOUNDS[style]
        assert 0 < cap <= 400  # bounded weakness, never a giveaway


_AFTER_E4_E5 = chess.Board(
    "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
)


def test_queen_rush_prefers_queen_move_within_bound():
    board = _AFTER_E4_E5.copy(stack=False)
    engine = _CandidateEngine(["Nf3", "d4", "Qh5"], score_cp=30)
    move = pick_styled_move(board, engine, "queen-rush", rng_seed=1)
    assert move == board.parse_san("Qh5")


def test_queen_rush_respects_quality_bound():
    board = _AFTER_E4_E5.copy(stack=False)
    engine = _CandidateEngine(
        ["Nf3", "Qh5"], score_cp=0
    )  # gap 10 only -> within bound
    move = pick_styled_move(board, engine, "queen-rush", rng_seed=1)
    assert move == board.parse_san("Qh5")

    class _Wide(_CandidateEngine):
        def analyse_position(self, board, depth=10, multipv=5):
            return [
                {"score_cp": 0, "mate": None, "pv": ["Nf3"]},
                {"score_cp": -500, "mate": None, "pv": ["Qh5"]},
            ]

    move2 = pick_styled_move(board, _Wide(["Nf3", "Qh5"]), "queen-rush", rng_seed=1)
    assert move2 == board.parse_san("Nf3")  # bound wins over style


def test_attacker_prefers_check_within_bound():
    # Position where a check exists among candidates
    board = chess.Board("rnbqkbnr/ppp2ppp/8/3pp3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 0 3")
    engine = _CandidateEngine(["d4", "Bb5+", "Nc3"], score_cp=20)
    move = pick_styled_move(board, engine, "attacker", rng_seed=1)
    assert move == board.parse_san("Bb5+")


def test_careless_can_leave_piece_en_prise_within_bound():
    # White candidate Nxe5 'hangs' the knight after ... (bounded by cap)
    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 0 3")
    engine = _CandidateEngine(["Nc3", "Nxe5"], score_cp=10)
    move = pick_styled_move(board, engine, "careless", rng_seed=3)
    # Either a normal move or the en-prise capture is fine — but the picker
    # must return a legal move within the candidate set
    assert move in (board.parse_san("Nc3"), board.parse_san("Nxe5"))


def test_styled_move_falls_back_to_best_without_engine():
    board = chess.Board()

    class _Broken:
        def analyse_position(self, board, depth=10, multipv=5):
            raise RuntimeError("engine down")

        def get_engine_move(self, board):
            return board.parse_san("e4")

    move = pick_styled_move(board, _Broken(), "attacker", rng_seed=1)
    assert move == board.parse_san("e4")


def test_real_engine_spelling_analyze_position_supported():
    """Regression: ChessEngine.analyze_position uses the US spelling; the
    style picker and 'why' refutation must accept it (they silently fell
    back to the plain engine move / unavailable before)."""
    board = _AFTER_E4_E5.copy(stack=False)

    class _USEngine:
        def analyze_position(self, board, depth=10, multipv=5):
            return [
                {"score_cp": 20, "mate": None, "pv": ["Nf3"]},
                {"score_cp": 10, "mate": None, "pv": ["Qh5"]},
            ]

    move = pick_styled_move(board, _USEngine(), "queen-rush", rng_seed=1)
    assert move == board.parse_san("Qh5")

    from scripts.training_feedback import explain_wrong_move

    class _USWhy:
        def analyze_position(self, board, depth=15, multipv=1):
            reply = next(iter(board.legal_moves))
            return [{"score_cp": -700, "mate": None, "pv": [board.san(reply)]}]

    result = explain_wrong_move(
        "rnb1kbnr/ppp1pppp/8/3q4/8/2N5/PPPPPPPP/R1BQKBNR w KQkq - 0 1",
        "a2a3",
        engine=_USWhy(),
    )
    assert result is not None
    assert result["reply_san"]


def test_pick_is_deterministic_per_seed():
    board = chess.Board()
    engine = _CandidateEngine(["d4", "e4", "Nf3", "c4", "Nc3"])
    m1 = pick_styled_move(board, engine, "careless", rng_seed=42)
    m2 = pick_styled_move(board, engine, "careless", rng_seed=42)
    assert m1 == m2


# ---------------------------------------------------------------------------
# Weekly review
# ---------------------------------------------------------------------------


def _skill(skill: str, status: str, seen: int, correct: int) -> dict:
    return {
        "skill": skill,
        "positions_seen": seen,
        "first_try_correct": correct,
        "distinct_tasks": [f"{skill}-{i}" for i in range(seen)],
        "status": status,
        "last_checked": "2026-11-20T10:00:00+00:00",
    }


def test_weekly_review_partitions_skills(tmp_path):
    store = LearningStore(data_dir=tmp_path / "learning")
    # "retained" needs a passed delayed check, not just a good first score.
    store.record_skill_evidence(
        "fork",
        {f"f{i}": {"independent": True, "delayed_passed": i == 0} for i in range(6)},
    )
    store.update_skill("pin", 5, 2, [f"p{i}" for i in range(5)])
    store.update_skill("mate-in-1", 2, 1, ["m1", "m2"])
    (tmp_path / "srs_cards.json").write_text(
        json.dumps(
            [
                {
                    "id": "c1",
                    "fen": "8/8/8/8/8/8/8/K6k w - - 0 1",
                    "next_review": "2000-01-01T00:00:00+00:00",
                    "ease_factor": 2.5,
                    "classification": "review",
                }
            ]
        ),
        encoding="utf-8",
    )

    review = build_weekly_review(
        store=store, srs_path=tmp_path / "srs_cards.json"
    )
    assert "fork" in review["retained"]
    assert "pin" in review["learning"]
    assert review["due_reviews"] == 1
    assert review["recommendation"]  # one concrete sentence


def test_weekly_review_empty_data_is_friendly(tmp_path):
    store = LearningStore(data_dir=tmp_path / "learning")
    review = build_weekly_review(
        store=store, srs_path=tmp_path / "nope.json"
    )
    assert review["retained"] == []
    assert review["recommendation"]
