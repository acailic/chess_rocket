"""MCP wiring tests for weakness profile tools.

Run:
    uv run pytest tests/test_mcp_weakness.py -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_server_path = _PROJECT_ROOT / "mcp-server" / "server.py"
_spec = importlib.util.spec_from_file_location("mcp_server_weakness_test", _server_path)
_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_server)

get_weakness_profile = _server.get_weakness_profile
recommend_drills = _server.recommend_drills

FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


@pytest.fixture()
def profile_data(tmp_path, monkeypatch):
    """Isolated data dir pre-seeded with SRS cards and a session log.

    _PROJECT_ROOT is also redirected so the real puzzles/from-games.json
    (46 backfilled rows on a dev machine) does not leak into the profile.
    """
    monkeypatch.setattr(_server, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(_server, "_PROJECT_ROOT", tmp_path)
    (tmp_path / "srs_cards.json").write_text(json.dumps([
        {"fen": FEN, "cp_loss": 400, "motif": "fork", "classification": "blunder"},
        {"fen": FEN, "cp_loss": 200, "motif": None, "classification": "mistake"},
    ]), encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "session_001.json").write_text(json.dumps(
        {"session_id": "session_001", "accuracy_pct": 65.0}), encoding="utf-8")
    yield tmp_path


class TestGetWeaknessProfile:
    def test_builds_and_persists(self, profile_data):
        profile = get_weakness_profile()
        categories = [w["category"] for w in profile["weaknesses"]]
        assert "tactic:fork" in categories
        assert "severity:blunder" in categories
        assert profile["trend"] == [65.0]
        stored = json.loads(
            (profile_data / "weakness_profile.json").read_text(encoding="utf-8"))
        assert stored["weaknesses"] == profile["weaknesses"]

    def test_cached_read(self, profile_data):
        get_weakness_profile()  # build + persist
        (profile_data / "weakness_profile.json").write_text(
            json.dumps({"generated_at": "cached", "stats": {}, "weaknesses": []}),
            encoding="utf-8")
        assert get_weakness_profile()["generated_at"] == "cached"
        assert get_weakness_profile(refresh=True)["generated_at"] != "cached"

    def test_corrupt_cache_rebuilds(self, profile_data):
        (profile_data / "weakness_profile.json").write_text("{bad", encoding="utf-8")
        profile = get_weakness_profile()
        assert profile["stats"]["srs_cards_used"] == 2


class TestRecommendDrillsTool:
    def test_drills_reference_puzzle_files(self, profile_data):
        result = recommend_drills(n=3)
        assert result["top_weaknesses"]
        fork_drill = next(
            d for d in result["drills"] if d["category"] == "tactic:fork")
        assert fork_drill["puzzle_file"] == "puzzles/forks.json"

    def test_empty_profile_yields_default_plan(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_server, "_DATA_DIR", tmp_path)
        monkeypatch.setattr(_server, "_PROJECT_ROOT", tmp_path)
        result = recommend_drills(n=3)
        assert result["top_weaknesses"] == []
        assert result["drills"], "default beginner plan must be non-empty"
        assert all(d.get("action") for d in result["drills"])


class TestFromGamesShape:
    """The real from-games.json shape (regression: cp_loss was missing)."""

    def test_real_shape_row_counts_as_game_mistake(self, profile_data):
        # Exactly the fields generate_puzzles_from_game writes (post-fix)
        row = {
            "fen": FEN,
            "solution_moves": ["f5d6"],
            "solution_san": ["Nd6"],
            "motif": "fork",
            "difficulty": "advanced",
            "cp_loss": 428,
            "explanation": "In your game, you played Nxg3+ (cp_loss: 428).",
            "source": "game",
            "source_file": "game_x.pgn",
            "move_number": 12,
        }
        (profile_data / "from_games_input.json").write_text(json.dumps([row]), encoding="utf-8")
        from scripts.weakness_profile import build_profile
        profile = build_profile([], [row])
        assert profile["stats"]["game_mistakes_used"] == 1
        assert profile["stats"]["skipped_entries"] == 0
        cats = [w["category"] for w in profile["weaknesses"]]
        assert "phase:opening" in cats  # move_number present and used
