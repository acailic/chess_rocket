"""Weakness profile unit tests: classification axes, scoring, ranking.

Run:
    uv run pytest tests/test_weakness_profile.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from scripts.weakness_profile import (
    build_profile,
    classify_entry,
    classify_phase,
    classify_severity,
)

FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


class TestSeverity:
    def test_bands(self):
        assert classify_severity(500) == "blunder"
        assert classify_severity(300) == "blunder"
        assert classify_severity(299) == "mistake"
        assert classify_severity(151) == "mistake"
        assert classify_severity(150) == "inaccuracy"
        assert classify_severity(81) == "inaccuracy"

    def test_below_threshold_is_none(self):
        assert classify_severity(80) is None
        assert classify_severity(0) is None


class TestPhase:
    def test_bands(self):
        assert classify_phase(1) == "opening"
        assert classify_phase(12) == "opening"
        assert classify_phase(13) == "middlegame"
        assert classify_phase(30) == "middlegame"
        assert classify_phase(31) == "endgame"

    def test_unknown(self):
        assert classify_phase(None) == "unknown"


class TestClassifyEntry:
    def test_full_axes(self):
        entry = {"cp_loss": 400, "motif": "fork", "move_number": 5, "fen": FEN, "source": "game:x.pgn"}
        assert set(classify_entry(entry)) == {
            "severity:blunder", "tactic:fork", "phase:opening"
        }

    def test_no_motif_no_phase(self):
        entry = {"cp_loss": 200, "motif": None, "move_number": None, "fen": FEN, "source": "srs"}
        assert set(classify_entry(entry)) == {"severity:mistake"}

    def test_unknown_motif_ignored(self):
        # from-games entries sometimes carry the generic motif "tactics"
        entry = {"cp_loss": 400, "motif": "tactics", "move_number": None, "fen": FEN, "source": "srs"}
        assert classify_entry(entry) == ["severity:blunder"]

    def test_below_threshold_no_categories(self):
        entry = {"cp_loss": 30, "motif": "fork", "move_number": 5, "fen": FEN, "source": "srs"}
        assert classify_entry(entry) == []


class TestBuildProfile:
    def test_counts_and_ranking(self):
        cards = [
            {"fen": FEN, "cp_loss": 400, "motif": "fork"},
            {"fen": FEN, "cp_loss": 350, "motif": "fork"},
            {"fen": FEN, "cp_loss": 100, "motif": None},
        ]
        mistakes = [
            {"fen": FEN, "cp_loss": 200, "motif": "pin", "move_number": 5},
            {"fen": FEN, "cp_loss": 90, "motif": None, "move_number": 40},
        ]
        profile = build_profile(cards, mistakes, generated_at="2026-08-21T00:00:00+00:00")
        by_cat = {w["category"]: w for w in profile["weaknesses"]}
        fork = by_cat["tactic:fork"]
        assert fork["count"] == 2
        assert fork["avg_cp_loss"] == 375.0
        assert fork["score"] == pytest.approx(2 * 375.0 / 100)
        # fork (7.5) outranks pin (2.0); severity:blunder ties fork at 7.5
        ranks = {w["category"]: i for i, w in enumerate(profile["weaknesses"])}
        assert ranks["tactic:fork"] < ranks["tactic:pin"]
        assert profile["weaknesses"][0]["score"] == 7.5

    def test_cp_clamp(self):
        cards = [{"fen": FEN, "cp_loss": 900, "motif": None}]
        profile = build_profile(cards, [])
        blunder = next(w for w in profile["weaknesses"] if w["category"] == "severity:blunder")
        assert blunder["avg_cp_loss"] == 900.0
        assert blunder["score"] == pytest.approx(1 * 600 / 100)  # clamped to 600

    def test_malformed_rows_skipped(self):
        cards = [
            {"fen": FEN, "cp_loss": 400, "motif": None},
            {"cp_loss": 100, "motif": None},           # no fen
            {"fen": FEN, "motif": "fork"},             # no cp_loss
            {"fen": FEN, "cp_loss": "lots", "motif": None},  # non-int cp_loss
        ]
        profile = build_profile(cards, [])
        assert profile["stats"]["skipped_entries"] == 3
        assert profile["stats"]["srs_cards_used"] == 1

    def test_phase_unknown_not_ranked_but_counted(self):
        cards = [{"fen": FEN, "cp_loss": 400, "motif": None}]  # SRS card: no move_number
        profile = build_profile(cards, [])
        assert all(w["category"] != "phase:unknown" for w in profile["weaknesses"])
        assert profile["stats"]["phase_unknown_count"] >= 1

    def test_examples_capped_at_three(self):
        cards = [
            {"fen": FEN, "cp_loss": 400, "motif": "fork"},
            {"fen": FEN, "cp_loss": 380, "motif": "fork"},
            {"fen": FEN, "cp_loss": 360, "motif": "fork"},
            {"fen": FEN, "cp_loss": 340, "motif": "fork"},
        ]
        profile = build_profile(cards, [])
        fork = next(w for w in profile["weaknesses"] if w["category"] == "tactic:fork")
        assert len(fork["examples"]) == 3

    def test_empty_inputs(self):
        profile = build_profile([], [])
        assert profile["weaknesses"] == []
        assert profile["stats"]["skipped_entries"] == 0

    def test_max_ranked_entries(self):
        cards = [
            {"fen": FEN, "cp_loss": 300 + 10 * i, "motif": m}
            for i, m in enumerate(
                ["fork", "pin", "skewer", "back_rank_mate",
                 "discovered_attack", "double_check", "promotion", "checkmate"]
            )
        ]
        profile = build_profile(cards, [])
        assert len(profile["weaknesses"]) <= 8


from scripts.weakness_profile import accuracy_trend, recommend_drills


def _profile_with(categories: list[tuple[str, int, float]]) -> dict:
    return {
        "generated_at": None,
        "stats": {"srs_cards_used": 0, "game_mistakes_used": 0,
                  "skipped_entries": 0, "phase_unknown_count": 0},
        "weaknesses": [
            {"category": c, "count": n, "avg_cp_loss": avg,
             "score": n * min(avg, 600) / 100, "examples": []}
            for c, n, avg in categories
        ],
    }


class TestRecommendDrills:
    def test_maps_tactic_to_puzzle_file(self):
        drills = recommend_drills(_profile_with([("tactic:fork", 4, 250.0)]))
        assert drills[0]["puzzle_file"] == "puzzles/forks.json"
        assert "4" in drills[0]["reason"]

    def test_phase_opening_includes_suggest_opening_hint(self):
        drills = recommend_drills(_profile_with([("phase:opening", 3, 180.0)]))
        assert drills[0]["puzzle_file"] == "puzzles/opening-moves.json"
        assert "suggest_opening" in drills[0]["action"]

    def test_severity_blunder_reviews_srs(self):
        drills = recommend_drills(_profile_with([("severity:blunder", 2, 500.0)]))
        assert drills[0].get("srs_review") is True
        assert "puzzle_file" not in drills[0]

    def test_unknown_category_falls_back_to_srs(self):
        drills = recommend_drills(_profile_with([("phase:unknown", 9, 200.0)]))
        assert drills[0].get("srs_review") is True

    def test_respects_n(self):
        drills = recommend_drills(_profile_with([
            ("tactic:fork", 5, 300.0), ("tactic:pin", 4, 250.0), ("tactic:skewer", 3, 200.0),
        ]), n=2)
        assert [d["category"] for d in drills] == ["tactic:fork", "tactic:pin"]

    def test_empty_profile_yields_empty(self):
        # empty profile yields [] — the MCP layer substitutes defaults
        assert recommend_drills(_profile_with([])) == []
        assert recommend_drills(_profile_with([]), n=3) == []


class TestAccuracyTrend:
    def test_extracts_ordered_accuracies(self):
        logs = [
            {"session_id": "session_002", "accuracy_pct": 71.0},
            {"session_id": "session_001", "accuracy_pct": 65.0},
        ]
        assert accuracy_trend(logs) == [65.0, 71.0]

    def test_skips_missing_accuracy(self):
        logs = [{"session_id": "s1"}, {"session_id": "s2", "accuracy_pct": 80.0}]
        assert accuracy_trend(logs) == [80.0]

    def test_limit(self):
        logs = [{"session_id": f"s{i:03d}", "accuracy_pct": float(i)} for i in range(20)]
        assert accuracy_trend(logs, limit=5) == [15.0, 16.0, 17.0, 18.0, 19.0]

    def test_empty(self):
        assert accuracy_trend([]) == []
