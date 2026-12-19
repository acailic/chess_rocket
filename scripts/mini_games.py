"""Apply-a-skill mini-games (plan §5 Faza 3).

A mini-game plays a short game from a set position against the engine, with
a concrete goal (deliver mate / win material / keep a piece safe) and a ply
limit. State lives in data/learning/minigames.json through LearningStore —
completely isolated from the live free game in data/current_game.json: no
game_id is created, nothing touches the game files.

Failure returns the engine's analysis line and a retry resets the position.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import chess

from scripts.learning_store import LearningStore

_PIECE_VALUES = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
    chess.KING: 0,
}


def _material(board: chess.Board, color: chess.Color) -> int:
    return sum(
        _PIECE_VALUES[piece_type]
        for piece_type in range(1, 7)
        for _ in board.pieces(piece_type, color)
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MiniGameService:
    """Server-side mini-game engine with idempotent move application."""

    def __init__(
        self,
        store: LearningStore | None = None,
        lessons_dir: str | Path | None = None,
        engine_factory=None,
    ) -> None:
        root = Path(__file__).resolve().parent.parent
        self.store = store or LearningStore(
            data_dir=root / "data" / "learning"
        )
        self.lessons_dir = Path(lessons_dir) if lessons_dir else root / "lessons"
        self.engine_factory = engine_factory

    # -- setup ---------------------------------------------------------------

    def _definitions(self) -> dict[str, dict]:
        from scripts.learning_sessions import load_lessons

        defs = {}
        for lesson in load_lessons(self.lessons_dir).values():
            apply_block = lesson.get("apply")
            if isinstance(apply_block, dict):
                defs[lesson["id"]] = {**apply_block, "lesson_id": lesson["id"]}
        return defs

    def _engine(self):
        if self.engine_factory is None:
            raise ValueError("Mini-games need Stockfish (engine unavailable)")
        try:
            return self.engine_factory()
        except FileNotFoundError as exc:
            raise ValueError(
                "Mini-games need Stockfish (engine unavailable): " + str(exc)
            ) from exc

    def start(self, lesson_id: str) -> dict:
        definition = self._definitions().get(lesson_id)
        if definition is None:
            raise ValueError(f"no apply position for lesson: {lesson_id}")
        # Fail fast when no engine can be built
        # The factory owns the engine lifecycle and may return the same
        # instance used to verify lesson answers. Do not close that instance.
        self._engine()

        record = {
            "id": f"mg-{uuid.uuid4().hex}",
            "kind": "minigame",
            "schema_version": 1,
            "lesson_id": lesson_id,
            "title": definition.get("title", "Apply"),
            "fen": definition["fen"],
            "start_fen": definition["fen"],
            "player_color": definition.get("player_color", "white"),
            "goal": definition["goal"],
            "max_plies": definition.get("max_plies", 8),
            "opponent_elo": definition.get("opponent_elo", 600),
            "opponent_style": definition.get("opponent_style"),
            "pedagogical_goal": definition.get("pedagogical_goal", ""),
            "plies": [],
            "status": "active",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        return self.store.register_minigame(record)

    # -- moves ---------------------------------------------------------------

    def _board(self, record: dict) -> chess.Board:
        board = chess.Board(record["start_fen"])
        for uci in record.get("plies", []):
            board.push(chess.Move.from_uci(uci))
        return board

    def move(self, minigame_id: str, move_uci: str, action_id: str) -> dict:
        record = self.store.get_minigame(minigame_id)
        if record is None:
            return {"status": "error", "error": f"unknown mini-game: {minigame_id}"}
        if not action_id:
            action_id = uuid.uuid4().hex

        def apply_fn(rec: dict):
            return self._apply_move(rec, move_uci)

        try:
            stored, created, outcome = self.store.run_action(
                {
                    "action_id": action_id,
                    "type": "mg_move",
                    "session_id": minigame_id,
                    "task_id": "apply",
                    "move_uci": move_uci,
                },
                apply_fn=apply_fn,
                loader=self.store.get_minigame,
                persist=self.store.persist_minigame,
            )
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        fresh = self.store.get_minigame(minigame_id) or record
        if not created:
            if stored is None:
                # Uncommitted outcome (illegal/off-turn): freshly computed,
                # nothing was logged.
                return {**outcome, "game": fresh}
            feedback = stored.get("feedback") or {}
            return {
                "status": stored.get("outcome", "ok"),
                "game": fresh,
                "replayed": True,
                "analysis": feedback.get("analysis"),
            }
        return {**outcome, "game": fresh}

    def retry(self, minigame_id: str) -> dict:
        def reset(record):
            record.update(
                plies=[], fen=record["start_fen"], status="active", updated_at=_now_iso()
            )
            return {"status": "active"}, True

        # Read and reset inside the same lock, so a simultaneous move cannot
        # be overwritten by a snapshot read before acquiring the lock.
        self.store.run_action(
            {
                "action_id": uuid.uuid4().hex,
                "type": "mg_retry",
                "session_id": minigame_id,
                "task_id": "apply",
            },
            apply_fn=reset,
            loader=self.store.get_minigame,
            persist=self.store.persist_minigame,
        )
        return self.store.get_minigame(minigame_id)

    # -- goal machinery --------------------------------------------------------

    def _apply_move(self, record: dict, move_uci: str) -> tuple[dict, bool]:
        if record.get("status") != "active":
            return (
                {"status": record.get("status", "active"), "game": record},
                False,
            )

        try:
            board = self._board(record)
        except ValueError:
            return {"status": "error", "error": "corrupt mini-game plies"}, False

        try:
            move = chess.Move.from_uci((move_uci or "").strip())
        except ValueError:
            move = None
        player_turn = (
            chess.WHITE if record["player_color"] == "white" else chess.BLACK
        )
        if move is None or move not in board.legal_moves:
            return {"status": "illegal"}, False
        if board.turn != player_turn:
            return {"status": "illegal"}, False

        outcome: dict = {}
        analysis = None

        board.push(move)
        record.setdefault("plies", []).append(move.uci())

        if board.is_checkmate():
            record["status"] = "won"
            outcome = {"status": "won"}
        elif board.is_game_over():
            record["status"] = "failed"
            outcome = {"status": "failed"}
        else:
            engine = self._engine()
            try:
                style = record.get("opponent_style")
                if style:
                    # Styled opponent: preference-ordered choice among
                    # engine candidates with a quality bound (plan Faza 4).
                    import zlib

                    from scripts.opponents import pick_styled_move

                    seed = zlib.crc32(
                        f"{record['id']}:{len(record.get('plies', []))}".encode()
                    )
                    reply = pick_styled_move(
                        board.copy(), engine, style, rng_seed=seed
                    )
                else:
                    set_diff = getattr(engine, "set_difficulty", None)
                    if callable(set_diff):
                        try:
                            set_diff(record.get("opponent_elo", 600))
                        except Exception:
                            pass
                    reply = engine.get_engine_move(board.copy())
            except Exception:
                # Style/analysis failure must never break the game: fall
                # back to the plain engine move.
                set_diff = getattr(engine, "set_difficulty", None)
                if callable(set_diff):
                    try:
                        set_diff(record.get("opponent_elo", 600))
                    except Exception:
                        pass
                reply = engine.get_engine_move(board.copy())
            board.push(reply)
            record["plies"].append(reply.uci())

            goal = record.get("goal", {})
            goal_type = goal.get("type")
            if board.is_checkmate():
                record["status"] = "lost"
                outcome = {"status": "lost"}
            elif board.is_game_over():
                record["status"] = "failed"
                outcome = {"status": "failed"}
            elif goal_type == "mate":
                outcome = self._check_ply_limit(record, board)
            elif goal_type == "win_material":
                margin = goal.get("margin_pawns", 3)
                start_board = chess.Board(record["start_fen"])
                delta = (
                    _material(board, player_turn) - _material(board, not player_turn)
                    - _material(start_board, player_turn)
                    + _material(start_board, not player_turn)
                )
                if delta >= margin:
                    record["status"] = "won"
                    outcome = {"status": "won", "material_won": delta}
                else:
                    outcome = self._check_ply_limit(record, board)
            elif goal_type == "safe":
                outcome = self._check_safe_goal(record, board, player_turn, move)

        if record["status"] != "active" and outcome.get("status") in (
            "failed",
            "lost",
        ):
            analysis = self._analysis(board)
            if analysis is not None:
                outcome["analysis"] = analysis
                outcome.setdefault("feedback", {})["analysis"] = analysis

        record["fen"] = board.fen()
        record["updated_at"] = _now_iso()
        return outcome or {"status": "active"}, True

    def _check_ply_limit(self, record: dict, board: chess.Board) -> dict:
        if len(record.get("plies", [])) >= record.get("max_plies", 8):
            record["status"] = "failed"
            return {"status": "failed"}
        return {"status": "active"}

    def _check_safe_goal(
        self,
        record: dict,
        board: chess.Board,
        player_turn: chess.Color,
        last_move: chess.Move,
    ) -> dict:
        goal = record["goal"]
        start_board = chess.Board(record["start_fen"])
        target_from = goal.get("target_from")
        if not target_from:
            return self._check_ply_limit(record, board)
        piece = start_board.piece_at(chess.parse_square(target_from))
        if piece is None:
            return self._check_ply_limit(record, board)

        # Track the target piece through the plies
        tracker = start_board.copy()
        current = chess.parse_square(target_from)
        for uci in record.get("plies", []):
            m = chess.Move.from_uci(uci)
            if m.from_square == current:
                current = m.to_square
            elif m.to_square == current and tracker.piece_at(current):
                captured = tracker.piece_at(current)
                if captured and captured.color != piece.color:
                    record["status"] = "lost"
                    return {"status": "lost"}
            tracker.push(m)

        if board.piece_at(current) is None or board.piece_at(current) != piece:
            record["status"] = "lost"
            return {"status": "lost"}

        player_moves = sum(
            1
            for i, uci in enumerate(record.get("plies", []))
            if (i % 2 == 0) == (player_turn == start_board.turn)
        )
        if player_moves >= goal.get("survive_moves", 3):
            record["status"] = "won"
            return {"status": "won"}
        return self._check_ply_limit(record, board)

    def _analysis(self, board: chess.Board) -> dict | None:
        try:
            engine = self._engine()
        except ValueError:
            return None
        from scripts.training_feedback import analysis_lines

        lines = analysis_lines(engine, board.copy(), depth=12, multipv=1)
        if not lines:
            return None
        return {"score_cp": lines[0].get("score_cp"), "pv": lines[0].get("pv", [])}

    # -- progress --------------------------------------------------------------

    def progress_overview(self) -> dict:
        """Skills + mini-game results for the progress map (never Elo)."""
        return {
            "skills": self.store.all_skills(),
            "mini_games": [
                {
                    "id": g.get("id"),
                    "lesson_id": g.get("lesson_id"),
                    "title": g.get("title"),
                    "status": g.get("status"),
                    "plies": len(g.get("plies", [])),
                    "updated_at": g.get("updated_at"),
                }
                for g in self.store.all_minigames()
            ],
        }
