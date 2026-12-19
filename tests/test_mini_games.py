"""Mini-games: apply a skill against a bot from a set position (plan Faza 3).

Requirements tested:
- isolated from the live free game (data/current_game.json untouched)
- goals: deliver mate / win material / keep a piece safe, each with a ply
  limit; failure returns engine analysis + retry
- engine opponent required; without Stockfish start refuses cleanly
- idempotent moves (replay never double-applies)
- progress map: skills endpoint reports lesson results and mini-game outcomes
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import chess
import pytest

from scripts.learning_store import LearningStore
from scripts.mini_games import MiniGameService

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _ScriptedBot:
    """Fake engine opponent with a scripted UCI reply sequence."""

    def __init__(self, replies_uci: list[str]):
        self._replies = list(replies_uci)
        self._i = 0

    def set_difficulty(self, elo):
        pass

    def get_engine_move(self, board: chess.Board) -> chess.Move:
        if self._i < len(self._replies):
            uci = self._replies[self._i]
            self._i += 1
            move = chess.Move.from_uci(uci)
            if move in board.legal_moves:
                return move
        return next(iter(board.legal_moves))

    def analyse_position(self, board, depth=20, multipv=3):
        return [{"score_cp": 0, "mate": None, "pv": ["e2e4"]}]

    def close(self):
        pass


def _make_svc(tmp_path, engine=None) -> MiniGameService:
    return MiniGameService(
        store=LearningStore(data_dir=tmp_path / "learning"),
        lessons_dir=_PROJECT_ROOT / "lessons",
        engine_factory=(lambda: engine) if engine is not None else None,
    )


def test_start_creates_isolated_minigame(tmp_path):
    game_file = tmp_path / "current_game.json"
    game_file.write_text('{"game_id": "live"}', encoding="utf-8")

    svc = _make_svc(tmp_path, engine=_ScriptedBot([]))
    mg = svc.start("lesson-mate-in-1")
    assert mg["status"] == "active"
    assert mg["goal"]["type"] == "mate"
    # Isolation: the live game file is untouched, no game_id consumed
    assert json.loads(game_file.read_text()) == {"game_id": "live"}
    assert "game_id" not in mg


def test_start_without_engine_fails_cleanly(tmp_path):
    svc = _make_svc(tmp_path, engine=None)
    with pytest.raises(ValueError, match="[Ee]ngine"):
        svc.start("lesson-mate-in-1")


def test_mate_goal_won(tmp_path):
    # Bot shuffles pawns; player mates on the back rank
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["h7h6", "h6h5"]))
    mg = svc.start("lesson-mate-in-1")
    result = svc.move(mg["id"], "a1a8", action_id="m1")
    assert result["status"] == "won"
    assert result["game"]["status"] == "won"
    assert "game_id" not in result["game"]


def test_wrong_move_continues_until_ply_limit_then_failed_with_analysis(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["h7h6", "h6h5", "g7g6"]))
    mg = svc.start("lesson-mate-in-1")
    r1 = svc.move(mg["id"], "a1a3", action_id="m1")
    assert r1["status"] == "active"  # not mate yet, plies remain
    r2 = svc.move(mg["id"], "a3a4", action_id="m2")
    assert r2["status"] == "active"
    r3 = svc.move(mg["id"], "a4a5", action_id="m3")
    assert r3["status"] == "failed"
    assert r3.get("analysis") is not None  # engine line for the retry offer


def test_replay_of_move_does_not_double_apply(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["h7h6", "h6h5"]))
    mg = svc.start("lesson-mate-in-1")
    first = svc.move(mg["id"], "a1a8", action_id="m1")
    replay = svc.move(mg["id"], "a1a8", action_id="m1")
    assert replay["status"] == "won"
    assert replay.get("replayed") is True
    assert len(replay["game"]["plies"]) == 1


def test_illegal_and_offturn_moves_rejected(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["h7h6"]))
    mg = svc.start("lesson-mate-in-1")
    r = svc.move(mg["id"], "e2e5", action_id="bad1")
    assert r["status"] == "illegal"


def test_retry_resets_position(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["h7h6", "h6h5", "h5h4"]))
    mg = svc.start("lesson-mate-in-1")
    svc.move(mg["id"], "a1a3", action_id="x1")
    svc.move(mg["id"], "a3a4", action_id="x2")
    failed = svc.move(mg["id"], "a4a5", action_id="x3")
    assert failed["status"] == "failed"
    fresh = svc.retry(mg["id"])
    assert fresh["status"] == "active"
    assert fresh["plies"] == []
    # And the reset game is winnable
    won = svc.move(mg["id"], "a1a8", action_id="y1")
    assert won["status"] == "won"


def test_safe_piece_goal_survival(tmp_path):
    # hanging-pieces apply: keep the attacked knight alive for 3 moves
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["g7g6", "h7h6", "f7f5"]))
    mg = svc.start("lesson-hanging-pieces")
    assert mg["goal"]["type"] == "safe"
    r = svc.move(mg["id"], "b5c3", action_id="s1")  # knight steps out of reach
    assert r["status"] in ("active", "won")
    r = svc.move(mg["id"], "c3d5", action_id="s2")
    assert r["status"] in ("active", "won")
    r = svc.move(mg["id"], "d5e3", action_id="s3")
    assert r["status"] == "won"


def test_safe_piece_goal_lost_when_captured(tmp_path):
    # Player leaves the knight hanging; the bot takes it
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["b8b5"]))
    mg = svc.start("lesson-hanging-pieces")
    r = svc.move(mg["id"], "a2a3", action_id="s1")  # ignore the threat
    assert r["status"] == "lost"
    assert r["game"]["status"] == "lost"


def test_all_base_lessons_ship_apply_positions():
    from scripts.learning_sessions import load_lessons

    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    for lesson_id in (
        "lesson-hanging-pieces",
        "lesson-fork",
        "lesson-mate-in-1",
    ):
        apply_block = lessons[lesson_id].get("apply")
        assert isinstance(apply_block, dict), lesson_id
        board = chess.Board(apply_block["fen"])
        assert board.is_valid(), lesson_id
        assert apply_block["goal"]["type"] in ("mate", "safe", "win_material")
        assert apply_block["max_plies"] >= 2
        assert apply_block["player_color"] in ("white", "black")


def test_styled_opponent_recorded_and_playable(tmp_path):
    """Apply definitions carry a style + pedagogical goal (plan Faza 4)."""
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["g7g6"]))
    mg = svc.start("lesson-hanging-pieces")
    assert mg["opponent_style"] == "careless"
    assert mg["pedagogical_goal"]
    # ScriptedBot has a trivial analyse_position -> picker falls back or
    # picks scripted line; the game must proceed either way.
    r = svc.move(mg["id"], "b5c3", action_id="st1")
    assert r["status"] in ("active", "won")


def test_failed_game_returns_analysis_with_real_engine_spelling(tmp_path):
    """Regression: ChessEngine.analyze_position (US spelling) must produce
    the analysis line on failed games (call site used UK spelling)."""

    class _USBot:
        def set_difficulty(self, elo):
            pass

        def get_engine_move(self, board):
            return next(iter(board.legal_moves))

        def analyze_position(self, board, depth=12, multipv=1):
            return [{"score_cp": -50, "mate": None, "pv": ["h7h6"]}]

        def close(self):
            pass

    svc = _make_svc(tmp_path, engine=_USBot())
    mg = svc.start("lesson-mate-in-1")
    svc.move(mg["id"], "a1a3", action_id="u1")
    svc.move(mg["id"], "a3a4", action_id="u2")
    failed = svc.move(mg["id"], "a4a5", action_id="u3")
    assert failed["status"] == "failed"
    assert failed.get("analysis"), "analysis line must reach the client"


def test_start_without_stockfish_is_clean_valueerror(tmp_path):
    def _missing():
        raise FileNotFoundError("Stockfish not found")

    svc = MiniGameService(
        store=LearningStore(data_dir=tmp_path / "learning"),
        lessons_dir=_PROJECT_ROOT / "lessons",
        engine_factory=_missing,
    )
    with pytest.raises(ValueError, match="[Ss]tockfish"):
        svc.start("lesson-mate-in-1")


def test_skills_progress_endpoint_data(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["h7h6"]))
    mg = svc.start("lesson-mate-in-1")
    svc.move(mg["id"], "a1a8", action_id="z1")
    progress = svc.progress_overview()
    assert any(
        m["status"] == "won" for m in progress["mini_games"]
    )
    assert "skills" in progress


def test_fork_capture_wins_material_and_updates_fen(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["e8d7", "h8h7"]))
    mg = svc.start("lesson-fork")
    mg["opponent_style"] = None
    svc.store.persist_minigame_locked(mg)

    first = svc.move(mg["id"], "b5c7", action_id="fork1")
    assert first["status"] == "active"
    won = svc.move(mg["id"], "c7a8", action_id="fork2")
    assert won["status"] == "won"
    assert won["material_won"] == 5
    expected = chess.Board(mg["start_fen"])
    for uci in won["game"]["plies"]:
        expected.push_uci(uci)
    assert won["game"]["fen"] == expected.fen()
    reset = svc.retry(mg["id"])
    assert reset["fen"] == reset["start_fen"]
    assert reset["plies"] == []


def test_start_does_not_close_shared_engine(tmp_path):
    engine = _ScriptedBot([])
    engine.close = MagicMock()
    svc = _make_svc(tmp_path, engine=engine)
    svc.start("lesson-mate-in-1")
    engine.close.assert_not_called()


def test_black_safe_goal_counts_black_moves(tmp_path):
    svc = _make_svc(tmp_path, engine=_ScriptedBot(["g2g3"]))
    mg = svc.start("lesson-hanging-pieces")
    mg["start_fen"] = chess.Board(mg["start_fen"]).mirror().fen()
    mg["fen"] = mg["start_fen"]
    mg["player_color"] = "black"
    mg["opponent_style"] = None
    mg["goal"] = {"type": "safe", "target_from": "b4", "survive_moves": 1}
    svc.store.persist_minigame_locked(mg)
    result = svc.move(mg["id"], "b4c6", action_id="black-safe")
    assert result["status"] == "won"
