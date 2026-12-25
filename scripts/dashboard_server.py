"""HTTP server for the Chess Rocket web dashboard.

Serves dashboard.html, JSON API endpoints, and SSE stream for live game data.
Processes chess moves via python-chess and Stockfish engine.
Launch: uv run python scripts/dashboard_server.py [--port 8088]
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import random
import shutil
import tempfile
import threading
import time
import uuid
from datetime import date
from pathlib import Path

import chess
import chess.engine

# Coach modules — imported lazily via helpers below to avoid startup cost
# when dashboard_server is used without them.
def _get_coach_modules():
    """Return (describe_move, critical_moment, phase_remarks, game_summary,
    TemplateVoice, find_threats) or raise ImportError."""
    from scripts.coach import describe_move, critical_moment, phase_remarks, game_summary  # noqa: PLC0415
    from scripts.coach_voice import TemplateVoice  # noqa: PLC0415
    from scripts.threats import find_threats  # noqa: PLC0415
    return describe_move, critical_moment, phase_remarks, game_summary, TemplateVoice, find_threats


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DATA_DIR = Path(os.environ.get("CHESS_ROCKET_DATA_DIR") or _PROJECT_ROOT / "data")
_PUZZLES_DIR = _PROJECT_ROOT / "puzzles"
_REPERTOIRE_FILE = _PROJECT_ROOT / "lessons" / "repertoire.json"
_DASHBOARD_HTML = Path(__file__).resolve().parent / "dashboard.html"

_PENDING_MOVE_FILE = _DATA_DIR / "pending_move.json"
_GAME_FILE = _DATA_DIR / "current_game.json"
_GAMES_DIR = _DATA_DIR / "games"
_ACTIVE_GAME_ID_FILE = _DATA_DIR / "active_game_id.txt"

# Threading lock for game state writes
_game_lock = threading.Lock()


def find_stockfish() -> str:
    """Find Stockfish binary.

    Searches known install paths, then falls back to PATH lookup.

    Returns:
        Path to Stockfish binary.

    Raises:
        FileNotFoundError: If Stockfish is not found anywhere.
    """
    candidates = [
        "/opt/homebrew/bin/stockfish",
        "/usr/local/bin/stockfish",
        "/usr/bin/stockfish",
        "/usr/games/stockfish",
    ]
    for path_str in candidates:
        if Path(path_str).is_file():
            return path_str

    which_result = shutil.which("stockfish")
    if which_result is not None:
        return which_result

    raise FileNotFoundError(
        "Stockfish not found. Install with: sudo apt install stockfish"
    )


def _load_progress_elo() -> int:
    """Read estimated_elo from data/progress.json; default 400."""
    try:
        p = _DATA_DIR / "progress.json"
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            return int(data.get("estimated_elo", 400))
    except Exception:
        pass
    return 400


def _coaching_tip_to_message(tip: dict, ply: int) -> dict:
    """Convert a legacy coaching_tip dict to a coach message dict."""
    _type_map = {
        "teach": "teach",
        "praise": "praise",
        "warn": "warn",
        "correct": "info",
        "info": "info",
    }
    _priority_map = {
        "teach": "high",
        "praise": "low",
        "warn": "high",
        "correct": "normal",
        "info": "normal",
    }
    tip_type = tip.get("type", "info")
    return {
        "id": f"after_move-{ply}-legacy",
        "moment": "after_move",
        "ply": ply,
        "type": _type_map.get(tip_type, "info"),
        "priority": _priority_map.get(tip_type, "normal"),
        "text": tip.get("message", ""),
        "actions": [],
        "reveal": None,
    }


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON to a file atomically using temp file + os.replace."""
    payload = json.dumps(data, indent=2).encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent), suffix=".tmp", prefix=".dashboard_"
    )
    try:
        os.write(fd, payload)
        os.close(fd)
        os.replace(tmp_path, str(path))
    except BaseException:
        # Clean up temp file on any error
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _classify_move(cp_loss: int) -> str:
    """Classify a move by centipawn loss."""
    if cp_loss == 0:
        return "best"
    if cp_loss <= 30:
        return "great"
    if cp_loss <= 80:
        return "good"
    if cp_loss <= 150:
        return "inaccuracy"
    if cp_loss <= 300:
        return "mistake"
    return "blunder"


def _filter_due_srs_cards(cards: list, now=None) -> list:
    """Select due SRS cards using the shared SRS date parser.

    Delegates to scripts.srs.is_card_due so the web flow and the SRS CLI
    agree on ISO strings, legacy numeric epochs, and unparseable values
    (treated as due). Prevents the old string-vs-float comparison crash.
    """
    from datetime import datetime, timezone

    from scripts.srs import is_card_due

    if now is None:
        now = datetime.now(timezone.utc)
    return [c for c in cards if isinstance(c, dict) and is_card_due(c, now)]


_learning_service_instance = None
_learning_engine_instance = None
_learning_engine_lock = threading.Lock()
_minigame_service_instance = None


def _minigame_service():
    """Lazily build the shared MiniGameService (needs Stockfish to play)."""
    global _minigame_service_instance
    if _minigame_service_instance is None:
        from scripts.mini_games import MiniGameService

        _minigame_service_instance = MiniGameService(
            store=_learning_service().store,
            engine_factory=_learning_engine_factory,
        )
    return _minigame_service_instance


def _learning_engine_factory():
    """Shared cached ChessEngine for lesson answer verification.

    Raises (-> feedback layer treats as no engine) when Stockfish is
    missing; the engine process is reused across requests.
    """
    global _learning_engine_instance
    with _learning_engine_lock:
        if _learning_engine_instance is None:
            from scripts.engine import ChessEngine

            _learning_engine_instance = ChessEngine()
        return _learning_engine_instance


def _learning_service():
    """Lazily build the shared LessonService (single profile per process)."""
    global _learning_service_instance
    if _learning_service_instance is None:
        from scripts.learning_sessions import LessonService
        from scripts.learning_store import LearningStore

        _learning_service_instance = LessonService(
            store=LearningStore(data_dir=_DATA_DIR / "learning"),
            engine_factory=_learning_engine_factory,
        )
    return _learning_service_instance


def _sanitize_learning_view(view):
    """Strip server-only task answers before sending a view to the browser.

    The server decides move outcomes; the client must never receive the
    stored solutions (acceptable_moves_uci) ahead of a reveal. Handles the
    nested 'active' view inside today() responses.
    """
    if not isinstance(view, dict):
        return view
    sanitized = dict(view)
    task = sanitized.get("current_task")
    if isinstance(task, dict):
        task = dict(task)
        task.pop("acceptable_moves_uci", None)
        task.pop("solution_san", None)
        sanitized["current_task"] = task
    active = sanitized.get("active")
    if isinstance(active, dict):
        sanitized["active"] = _sanitize_learning_view(active)
    for personal in sanitized.get("personal_tasks", []) or []:
        if isinstance(personal, dict):
            personal.pop("acceptable_moves_uci", None)
    return sanitized


def _convert_solution_to_san(fen: str, uci_moves: list[str]) -> list[str] | None:
    """Convert a puzzle's UCI solution moves to SAN by replaying them.

    Returns None if the FEN is invalid or any solution move is illegal —
    python-chess raises AssertionError (not ValueError) for san()/push() on
    illegal moves, and invalid FENs raise plain ValueError (there is no
    chess.InvalidBoardError). Callers should skip puzzles for which this
    returns None.
    """
    if not fen or not uci_moves:
        return list(uci_moves)
    try:
        board = chess.Board(fen)
    except ValueError:
        return None
    san_list: list[str] = []
    for uci_str in uci_moves:
        try:
            move = chess.Move.from_uci(uci_str)
            san_list.append(board.san(move))
            board.push(move)
        except (ValueError, AssertionError):
            return None
    return san_list


def _generate_coaching_tip(
    classification: str,
    move_san: str,
    best_san: str | None,
    cp_loss: int,
    player_color: str,
    board_before_move: chess.Board,
) -> dict | None:
    """Generate a contextual coaching tip for the player's move.

    Returns a dict with 'type' and 'message', or None for good moves.
    """
    # Insights about how stronger players think
    if best_san is None:
        best_san = "something else"

    import random as _rng
    _tips = {
        "best": [
            "Quick: what's your opponent planning next?",
            "Nice. Now check — are all your pieces safe?",
            "Think ahead: what's your plan for the next 2-3 moves?",
        ],
        "great": [
            "Always scan the whole board, not just where the action is.",
            "Before trading, count attackers vs defenders.",
            "Which of your pieces is doing the least? Improve it.",
        ],
        "good": [
            "What's your opponent threatening right now?",
            "Why did they play their last move?",
            "Did you consider at least 2 options before choosing?",
        ],
    }

    if classification == "best":
        return {"type": "correct", "message": f"{move_san} — best move! {_rng.choice(_tips['best'])}"}
    if classification == "great":
        return {"type": "praise", "message": f"{move_san} — solid. {_rng.choice(_tips['great'])}"}
    if classification == "good":
        if best_san and best_san != move_san:
            return {"type": "info", "message": f"{move_san} is fine. {best_san} was slightly better. {_rng.choice(_tips['good'])}"}
        return {"type": "info", "message": f"{move_san} — ok. {_rng.choice(_tips['good'])}"}
    if classification == "inaccuracy":
        return {"type": "warn", "message": f"{move_san} works, but {best_san} is stronger. What's your opponent planning?"}
    if classification == "mistake":
        p = max(1, round(cp_loss / 100))
        return {"type": "teach", "message": f"{move_san} gives away ~{p} pawn{'s' if p > 1 else ''}. {best_san} was the move. Check: is anything hanging? What are they threatening?"}
    # blunder
    p = max(1, round(cp_loss / 100))
    return {"type": "teach", "message": f"{move_san} blunders ~{p} pawn{'s' if p > 1 else ''}. {best_san} was best. Do a blunder check: look at what they can take before you move."}


def _generate_thinking_guidance(board: chess.Board) -> dict:
    """Generate structured thinking guidance for a position.

    Analyzes material, piece activity, pawn structure, king safety,
    threats, and center control to teach the player how to evaluate
    positions like a stronger player.
    """
    turn = "White" if board.turn == chess.WHITE else "Black"
    opp = "Black" if board.turn == chess.WHITE else "White"

    insights: list[dict] = []
    step_by_step: list[str] = []

    # 1. Material assessment
    piece_vals = {
        chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3,
        chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0,
    }
    w_mat = sum(
        piece_vals.get(board.piece_at(s).piece_type, 0)
        for s in chess.SQUARES
        if board.piece_at(s) and board.piece_at(s).color == chess.WHITE
    )
    b_mat = sum(
        piece_vals.get(board.piece_at(s).piece_type, 0)
        for s in chess.SQUARES
        if board.piece_at(s) and board.piece_at(s).color == chess.BLACK
    )
    diff = w_mat - b_mat
    if diff > 0:
        step_by_step.append(f"1. Material: +{diff} for White. Trade pieces to simplify into a winning endgame.")
    elif diff < 0:
        step_by_step.append(f"1. Material: +{abs(diff)} for Black. Avoid trades — create complications.")
    else:
        step_by_step.append("1. Material: Even. It's about tactics and piece placement now.")

    # 2. King safety
    turn_king_sq = board.king(board.turn)
    opp_king_sq = board.king(not board.turn)
    turn_pawn_shield = 0
    opp_pawn_shield = 0
    if turn_king_sq is not None:
        for s in chess.SQUARES:
            p = board.piece_at(s)
            if (
                p
                and p.piece_type == chess.PAWN
                and p.color == board.turn
                and chess.square_distance(s, turn_king_sq) <= 2
            ):
                turn_pawn_shield += 1
    if opp_king_sq is not None:
        for s in chess.SQUARES:
            p = board.piece_at(s)
            if (
                p
                and p.piece_type == chess.PAWN
                and p.color != board.turn
                and chess.square_distance(s, opp_king_sq) <= 2
            ):
                opp_pawn_shield += 1

    if turn_pawn_shield < 2 and _count_pieces(board) > 10:
        step_by_step.append("2. King: Low pawn shield — castle or build cover. Exposed kings get mated.")
    else:
        step_by_step.append("2. King: Reasonably safe. Still watch for sacrifices.")

    # 3. Piece activity — find best and worst pieces
    turn_pieces: list[tuple[str, int]] = []
    piece_names = {
        chess.PAWN: "Pawn", chess.KNIGHT: "Knight", chess.BISHOP: "Bishop",
        chess.ROOK: "Rook", chess.QUEEN: "Queen",
    }
    for sq in chess.SQUARES:
        p = board.piece_at(sq)
        if p and p.color == board.turn and p.piece_type != chess.KING:
            # Count squares attacked/defended by this piece
            attacks = len(board.attacks(sq))
            name = piece_names.get(p.piece_type, "Piece")
            sq_name = chess.square_name(sq)
            turn_pieces.append((f"{name} on {sq_name}", attacks))

    if turn_pieces:
        turn_pieces.sort(key=lambda x: x[1], reverse=True)
        best_piece = turn_pieces[0]
        worst_piece = turn_pieces[-1]
        step_by_step.append(
            f"3. Pieces: Best — {best_piece[0]} ({best_piece[1]} sq). "
            f"Worst — {worst_piece[0]} ({worst_piece[1]} sq). "
            f"Try to improve your worst piece."
        )

    # 4. Center control
    center_squares = [chess.D4, chess.E4, chess.D5, chess.E5]
    w_center = sum(
        1 for cs in center_squares
        if board.is_attacked_by(chess.WHITE, cs)
    )
    b_center = sum(
        1 for cs in center_squares
        if board.is_attacked_by(chess.BLACK, cs)
    )
    turn_center = w_center if board.turn == chess.WHITE else b_center
    opp_center = b_center if board.turn == chess.WHITE else w_center
    if turn_center > opp_center:
        step_by_step.append(f"4. Center: You control {turn_center}/4 — use it to attack.")
    else:
        step_by_step.append(f"4. Center: They control {opp_center}/4 vs your {turn_center}. Challenge with pawn breaks.")

    # 5. Tactical threats
    checks = []
    captures = []
    for move in board.legal_moves:
        if board.gives_check(move):
            san = board.san(move)
            checks.append(san)
        if board.is_capture(move):
            san = board.san(move)
            captures.append(san)

    threat_text = ""
    if checks:
        threat_text += f"Checks: {', '.join(checks[:3])}. "
    if captures:
        threat_text += f"Captures: {', '.join(captures[:3])}. "

    if threat_text:
        step_by_step.append(f"5. Tactics: {threat_text}Always check forcing moves first.")
    else:
        step_by_step.append("5. Tactics: Nothing forcing. Improve your worst piece.")

    # 6. Engine top moves with explanation
    engine_insight = ""
    top_move_arrows = []
    try:
        stockfish_path = find_stockfish()
        engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
        try:
            results = engine.analyse(
                board, chess.engine.Limit(depth=18), multipv=3
            )
            top_moves = []
            for r in results:
                if r.get("pv"):
                    mv = r["pv"][0]
                    san = board.san(mv)
                    score = r.get("score", {})
                    score_str = ""
                    if score and score.relative is not None:
                        rel = score.relative
                        if rel.score() is not None:
                            cp = rel.score()
                            pawns = cp / 100
                            score_str = f"+{pawns:.1f}" if pawns >= 0 else f"{pawns:.1f}"
                        elif rel.mate() is not None:
                            m = rel.mate()
                            score_str = f"M{abs(m)}"
                    top_moves.append(f"{san} ({score_str})")
                    top_move_arrows.append({
                        "san": san,
                        "from": chess.square_name(mv.from_square),
                        "to": chess.square_name(mv.to_square),
                        "score": score_str,
                    })

            engine_insight = f"Top moves: {', '.join(top_moves)}. "

            # Add positional eval
            eval_info = results[0].get("score", {})
            if eval_info and eval_info.relative is not None:
                rel = eval_info.relative
                if rel.score() is not None:
                    cp = rel.score()
                    if board.turn == chess.BLACK:
                        cp = -cp
                    if cp > 200:
                        engine_insight += f"{turn} winning."
                    elif cp > 80:
                        engine_insight += f"{turn} clear advantage."
                    elif cp > 30:
                        engine_insight += f"{turn} slightly better."
                    elif cp > -30:
                        engine_insight += "Roughly equal."
                    elif cp > -80:
                        engine_insight += f"{opp} slightly better."
                    else:
                        engine_insight += f"{opp} big advantage."
                elif rel.mate() is not None:
                    m = rel.mate()
                    if m > 0:
                        engine_insight += f"Forced mate in {m}!"
                    else:
                        engine_insight += f"{turn} gets mated in {abs(m)}!"

        finally:
            engine.quit()
    except (FileNotFoundError, Exception):
        engine_insight = "Engine unavailable."

    master_process = (
        "Think like this every move:\n"
        "1. What are they threatening?\n"
        "2. Is anything hanging?\n"
        "3. Any checks, captures, threats?\n"
        "4. What's my worst piece?\n"
        "5. What's my plan?"
    )

    return {
        "turn": turn,
        "step_by_step": step_by_step,
        "engine_insight": engine_insight,
        "top_move_arrows": top_move_arrows,
        "master_process": master_process,
        "material": {"white": w_mat, "black": b_mat},
        "center_control": {"white": w_center, "black": b_center},
        "forcing_moves": {
            "checks": checks[:5],
            "captures": captures[:5],
        },
    }


def _count_pieces(board: chess.Board) -> int:
    """Count total non-pawn, non-king pieces on the board."""
    return sum(
        1
        for sq in chess.SQUARES
        if board.piece_at(sq)
        and board.piece_at(sq).piece_type
        not in (chess.PAWN, chess.KING)
    )


def _phase_from_fen(fen: str, ply: int) -> str:
    """Classify a position as opening/middlegame/endgame.

    Endgame by material (few non-pawn pieces left), opening by ply count.
    """
    try:
        board = chess.Board(fen)
    except ValueError:
        return "middlegame"
    if _count_pieces(board) <= 6:
        return "endgame"
    if ply < 20:
        return "opening"
    return "middlegame"


def _annotate_player_move(
    board_before: chess.Board,
    player_move: chess.Move,
    move_san: str,
    old_annotations: list,
    ply_index: int,
    player_color: str,
) -> tuple[list, dict | None]:
    """Analyze the player's move with Stockfish and return updated annotations + tip.

    Returns (updated_annotations_list, coaching_tip_dict_or_None).
    """
    try:
        stockfish_path = find_stockfish()
    except FileNotFoundError:
        return old_annotations, None

    try:
        engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
        try:
            # Get top 3 moves before the player's move
            results = engine.analyse(
                board_before, chess.engine.Limit(depth=15), multipv=3
            )
            best_move = results[0]["pv"][0] if results[0].get("pv") else None
            best_san = board_before.san(best_move) if best_move else None

            # Get eval of best move (from player's perspective)
            best_eval_cp = 0
            eval_info = results[0].get("score", {})
            if eval_info and eval_info.relative is not None:
                rel = eval_info.relative
                if rel.score() is not None:
                    best_eval_cp = rel.score()
                elif rel.mate() is not None:
                    best_eval_cp = 10000 if rel.mate() > 0 else -10000

            # Flip eval for black's perspective
            if board_before.turn == chess.BLACK:
                best_eval_cp = -best_eval_cp

            # Check if player move is in top 3
            top_moves = [r["pv"][0] for r in results if r.get("pv")]
            is_top = player_move in top_moves

            # Evaluate position after player's move
            board_after = board_before.copy()
            board_after.push(player_move)
            result_after = engine.analyse(
                board_after, chess.engine.Limit(depth=15)
            )
            after_eval = result_after.get("score", {})
            after_eval_cp = 0
            if after_eval and after_eval.relative is not None:
                rel = after_eval.relative
                if rel.score() is not None:
                    after_eval_cp = rel.score()
                elif rel.mate() is not None:
                    after_eval_cp = 10000 if rel.mate() > 0 else -10000

            # Flip for perspective
            if board_after.turn == chess.BLACK:
                after_eval_cp = -after_eval_cp

            # Calculate cp_loss
            if is_top:
                cp_loss = 0
            else:
                cp_loss = max(0, best_eval_cp - after_eval_cp)

            classification = _classify_move(cp_loss)

            # Build best arrow (from/to squares)
            best_arrow = None
            if best_move and not is_top:
                best_arrow = {
                    "from": best_move.from_square
                    and chess.square_name(best_move.from_square),
                    "to": chess.square_name(best_move.to_square),
                }

            annotation = {
                "ply": ply_index,
                "move": move_san,
                "classification": classification,
                "best_move": best_san,
                "cp_loss": cp_loss,
                "best_arrow": best_arrow,
            }

            new_annotations = list(old_annotations)
            new_annotations.append(annotation)

            # Generate coaching tip
            tip = _generate_coaching_tip(
                classification,
                move_san,
                best_san,
                cp_loss,
                player_color,
                board_before,
            )

            return new_annotations, tip

        finally:
            engine.quit()
    except Exception:
        return old_annotations, None


def _compute_material(board: chess.Board) -> dict:
    """Compute material value and captured pieces for both sides."""
    piece_values = {
        chess.PAWN: 1,
        chess.KNIGHT: 3,
        chess.BISHOP: 3,
        chess.ROOK: 5,
        chess.QUEEN: 9,
        chess.KING: 0,
    }
    material = {"white": 0, "black": 0}
    for square in chess.SQUARES:
        piece = board.piece_at(square)
        if piece:
            val = piece_values.get(piece.piece_type, 0)
            color_key = "white" if piece.color == chess.WHITE else "black"
            material[color_key] += val
    return material


def _compute_captured_pieces(board: chess.Board) -> dict:
    """Compute captured pieces by comparing board to starting position."""
    start = chess.Board()
    start_counts: dict[tuple[chess.Color, chess.PieceType], int] = {}
    for sq in chess.SQUARES:
        p = start.piece_at(sq)
        if p:
            key = (p.color, p.piece_type)
            start_counts[key] = start_counts.get(key, 0) + 1

    current_counts: dict[tuple[chess.Color, chess.PieceType], int] = {}
    for sq in chess.SQUARES:
        p = board.piece_at(sq)
        if p:
            key = (p.color, p.piece_type)
            current_counts[key] = current_counts.get(key, 0) + 1

    piece_symbols = {
        chess.PAWN: "P",
        chess.KNIGHT: "N",
        chess.BISHOP: "B",
        chess.ROOK: "R",
        chess.QUEEN: "Q",
    }
    captured: dict[str, list[str]] = {"white": [], "black": []}
    for color in [chess.WHITE, chess.BLACK]:
        for pt in [chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN]:
            start_n = start_counts.get((color, pt), 0)
            cur_n = current_counts.get((color, pt), 0)
            diff = start_n - cur_n
            if diff > 0:
                # Pieces of this color were captured -> opponent captured them
                captured_by = "white" if color == chess.BLACK else "black"
                symbol = piece_symbols[pt]
                for _ in range(diff):
                    captured[captured_by].append(symbol)
    return captured


def _build_board_display(board: chess.Board) -> str:
    """Build a text representation of the board."""
    lines: list[str] = []
    for rank in range(7, -1, -1):
        row_pieces: list[str] = []
        for file in range(8):
            piece = board.piece_at(chess.square(file, rank))
            row_pieces.append(piece.symbol() if piece else ".")
        lines.append(" ".join(row_pieces))
    return "\n".join(lines)


def _compute_eval(board: chess.Board, player_color: str) -> float | None:
    """Compute position eval from player's perspective using Stockfish."""
    try:
        stockfish_path = find_stockfish()
    except FileNotFoundError:
        return None
    try:
        engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
        try:
            result = engine.analyse(board, chess.engine.Limit(depth=15))
            score = result.get("score", {})
            if score and score.relative is not None:
                rel = score.relative
                if rel.score() is not None:
                    cp = rel.score()
                    # Convert to white's perspective
                    if board.turn == chess.BLACK:
                        cp = -cp
                    # Convert to player's perspective
                    if player_color == "black":
                        cp = -cp
                    return round(cp / 100, 1)
                elif rel.mate() is not None:
                    m = rel.mate()
                    # Positive mate = side to move is winning
                    val = 10.0 if m > 0 else -10.0
                    if board.turn == chess.BLACK:
                        val = -val
                    if player_color == "black":
                        val = -val
                    return val
        finally:
            engine.quit()
    except Exception:
        pass
    return None


def _compute_accuracy(annotations: list) -> dict:
    """Compute accuracy percentages from move annotations for both sides."""
    weights = {"best": 1.0, "great": 0.95, "good": 0.8, "inaccuracy": 0.6, "mistake": 0.35, "blunder": 0.0}
    white_scores, black_scores = [], []
    for a in annotations:
        cls = a.get("classification", "good")
        w = weights.get(cls, 0.7)
        ply = a.get("ply", 0)
        if ply % 2 == 0:
            white_scores.append(w)
        else:
            black_scores.append(w)
    acc_w = round(sum(white_scores) / len(white_scores) * 100, 1) if white_scores else 0.0
    acc_b = round(sum(black_scores) / len(black_scores) * 100, 1) if black_scores else 0.0
    return {"white": acc_w, "black": acc_b}


def _identify_opening(board: chess.Board, openings_trie: dict | None = None) -> dict | None:
    """Try to identify the opening from the current move sequence."""
    trie_path = _DATA_DIR / "openings_trie.json"
    db_path = _DATA_DIR / "openings.db"
    if not trie_path.exists() or not db_path.exists():
        return None
    try:
        import sqlite3
        trie = json.loads(trie_path.read_text()) if openings_trie is None else openings_trie
        # Walk trie using move stack UCI
        node = trie
        last_match = None
        for mv in board.move_stack:
            uci = mv.uci()
            if uci in node:
                node = node[uci]
                if "_name" in node:
                    last_match = {"name": node["_name"], "eco": node.get("_eco", "")}
            else:
                break
        return last_match
    except Exception:
        return None


def build_updated_state(
    board: chess.Board,
    old_state: dict,
    player_move: chess.Move,
    eval_score: float | None = None,
    accuracy: dict | None = None,
    current_opening: dict | None = None,
) -> dict:
    """Build an updated game state dict from the current board position.

    Args:
        board: Board with all moves applied (player + engine if applicable).
        old_state: Previous game state dict.
        player_move: The player's move that was applied.

    Returns:
        New game state dict ready to be written to current_game.json.
    """
    is_game_over = board.is_game_over()
    outcome = board.outcome() if is_game_over else None

    result = None
    if outcome is not None:
        result = outcome.result()

    # Build updated move list from old state + new moves
    move_list = list(old_state.get("move_list", []))
    # The player move SAN should already be computed before pushing
    # We track moves pushed from old_state fen to current board
    temp_board = chess.Board(old_state["fen"])
    while temp_board.move_stack != board.move_stack:
        if len(temp_board.move_stack) < len(board.move_stack):
            next_move = board.move_stack[len(temp_board.move_stack)]
            san = temp_board.san(next_move)
            move_list.append(san)
            temp_board.push(next_move)
        else:
            break

    last_engine_move = None
    last_move_san = move_list[-1] if move_list else old_state.get("last_move_san")
    last_move_uci = None
    if board.move_stack:
        last_move_uci = board.move_stack[-1].uci()

    legal_moves = [board.san(m) for m in board.legal_moves]

    # Check if the player is in check/checkmate/stalemate
    is_check = board.is_check()
    is_checkmate = board.is_checkmate()
    is_stalemate = board.is_stalemate()

    material = _compute_material(board)
    captured_pieces = _compute_captured_pieces(board)

    new_state = {
        "game_id": old_state.get("game_id", ""),
        "fen": board.fen(),
        "board_display": _build_board_display(board),
        "move_list": move_list,
        "last_move": last_move_uci,
        "last_move_san": last_move_san,
        "eval_score": eval_score if eval_score is not None else old_state.get("eval_score"),
        "player_color": old_state.get("player_color", "white"),
        "target_elo": old_state.get("target_elo", 800),
        "is_game_over": is_game_over,
        "result": result,
        "legal_moves": legal_moves,
        "accuracy": accuracy if accuracy else old_state.get("accuracy", {"white": 0.0, "black": 0.0}),
        "session_number": old_state.get("session_number", 1),
        "streak": old_state.get("streak", 0),
        "lesson_name": old_state.get("lesson_name", ""),
        "current_opening": current_opening if current_opening is not None else old_state.get("current_opening"),
        "material": material,
        "captured_pieces": captured_pieces,
        "is_check": is_check,
        "is_checkmate": is_checkmate,
        "is_stalemate": is_stalemate,
        "move_annotations": old_state.get("move_annotations", []),
        "fen_history": old_state.get("fen_history", []) + [board.fen()],
        "game_number": old_state.get("game_number", 1),
    }
    return new_state


def _ensure_games_dir() -> None:
    """Ensure the games directory exists."""
    _GAMES_DIR.mkdir(parents=True, exist_ok=True)


def _get_active_game_id() -> str | None:
    """Get the active game ID from active_game_id.txt."""
    if _ACTIVE_GAME_ID_FILE.exists():
        try:
            return _ACTIVE_GAME_ID_FILE.read_text().strip()
        except OSError:
            pass
    return None


def _set_active_game_id(game_id: str) -> None:
    """Set the active game ID in active_game_id.txt."""
    _ensure_games_dir()
    _ACTIVE_GAME_ID_FILE.write_text(game_id)


def _get_game_file(game_id: str) -> Path:
    """Get the path to a game file."""
    return _GAMES_DIR / f"{game_id}.json"


def _create_initial_game_state(target_elo: int, player_color: str) -> dict:
    """Create an initial game state for a new game."""
    game_id = str(uuid.uuid4())
    board = chess.Board()

    return {
        "game_id": game_id,
        "fen": board.fen(),
        "board_display": _build_board_display(board),
        "move_list": [],
        "last_move": None,
        "last_move_san": None,
        "eval_score": None,
        "player_color": player_color,
        "target_elo": target_elo,
        "is_game_over": False,
        "result": None,
        "legal_moves": [board.san(m) for m in board.legal_moves],
        "accuracy": {"white": 0.0, "black": 0.0},
        "session_number": 1,
        "streak": 0,
        "lesson_name": "",
        "current_opening": None,
        "material": _compute_material(board),
        "captured_pieces": _compute_captured_pieces(board),
        "is_check": False,
        "is_checkmate": False,
        "is_stalemate": False,
        "move_annotations": [],
        "fen_history": [board.fen()],
        "game_number": 1,
        "coach_messages": [],
        "coach_flags": [],
        "coach_last_low_ply": None,
    }


def _sync_progress() -> None:
    """Record finished games in progress.json (best effort)."""
    from scripts.progress import sync_progress

    try:
        with _game_lock:
            sync_progress(_DATA_DIR)
    except (OSError, TypeError, ValueError) as exc:
        print(f"[progress] could not record game: {exc}")


def _sync_active_game() -> None:
    """Sync the active game from games directory to current_game.json."""
    active_game_id = _get_active_game_id()
    if active_game_id:
        game_file = _get_game_file(active_game_id)
        if game_file.exists():
            try:
                game_state = json.loads(game_file.read_text())
                _atomic_write_json(_GAME_FILE, game_state)
            except (json.JSONDecodeError, OSError):
                pass


def process_move(move_san: str, game_state: dict) -> tuple[dict | None, str | None]:
    """Process a player move and optionally get engine response.

    Validates the move with python-chess, applies it, then if the game
    is against an engine (target_elo set), gets the engine response.

    Args:
        move_san: Move in SAN notation.
        game_state: Current game state dict.

    Returns:
        Tuple of (updated_state_dict, error_string).
        On success error_string is None; on failure updated_state_dict is None.
    """
    board = chess.Board(game_state["fen"])

    # Parse and validate the move
    try:
        move = board.parse_san(move_san)
    except (ValueError, chess.InvalidMoveError) as exc:
        return None, f"Illegal move: {move_san} ({exc})"

    if move not in board.legal_moves:
        return None, f"Illegal move: {move_san}"

    # Record the SAN before pushing (board state changes after push)
    player_san = board.san(move)
    player_color = game_state.get("player_color", "white")
    ply_index = len(game_state.get("move_list", []))

    # Collect existing coach state from game_state
    coach_messages: list[dict] = list(game_state.get("coach_messages", []))
    coach_flags: list[str] = list(game_state.get("coach_flags", []))
    coach_last_low_ply: int | None = game_state.get("coach_last_low_ply")

    # Build the voice (elo from progress.json; default 400)
    try:
        (
            _describe_move, _critical_moment, _phase_remarks, _game_summary,
            TemplateVoice, _find_threats,
        ) = _get_coach_modules()
        voice = TemplateVoice(elo=_load_progress_elo())
        coach_available = True
    except Exception:
        coach_available = False
        voice = None  # type: ignore[assignment]

    # Annotate the player's move (evaluate before pushing)
    board_before = board.copy()
    annotations, coaching_tip = _annotate_player_move(
        board_before, move, player_san,
        game_state.get("move_annotations", []),
        ply_index, player_color,
    )

    board.push(move)

    # Compute accuracy from annotations
    accuracy = _compute_accuracy(annotations)

    # --- After-move coach message ---
    if coach_available:
        try:
            player_facts = _describe_move(board_before, move)
            annotation = annotations[-1] if annotations else None
            after_msg = voice.after_move(  # type: ignore[union-attr]
                player_facts, annotation, ply_index, coach_last_low_ply
            )
            if after_msg:
                if after_msg["priority"] == "low":
                    coach_last_low_ply = ply_index
                coach_messages.append(after_msg)
        except Exception:
            pass

        # coaching_tip set by MCP send_tip (source "mcp") is kept in the feed.
        # Auto-generated English tips from the previous move are not carried:
        # the Serbian after_move message replaces them.
        gs_tip = game_state.get("coaching_tip")
        if (
            gs_tip
            and isinstance(gs_tip, dict)
            and gs_tip.get("message")
            and gs_tip.get("source") == "mcp"
        ):
            coach_messages.append(_coaching_tip_to_message(gs_tip, ply_index))

        # Phase remarks
        try:
            new_codes = _phase_remarks(board, player_color, coach_flags)
            for code in new_codes:
                phase_msg = voice.phase(code, ply_index)  # type: ignore[union-attr]
                coach_messages.append(phase_msg)
                coach_flags.append(code)
        except Exception:
            pass

    # Check if game is over after player move
    if board.is_game_over():
        # Add summary coach message
        if coach_available:
            try:
                outcome_result = board.outcome()
                result_str = outcome_result.result() if outcome_result else "*"
                summary_facts = _game_summary(annotations, result_str, player_color)
                summary_msg = voice.summary(summary_facts, ply_index)  # type: ignore[union-attr]
                coach_messages.append(summary_msg)
            except Exception:
                pass

        coach_messages = coach_messages[-60:]
        eval_score = _compute_eval(board, player_color)
        opening = _identify_opening(board)
        new_state = build_updated_state(board, game_state, move,
                                        eval_score=eval_score, accuracy=accuracy,
                                        current_opening=opening)
        new_state["move_annotations"] = annotations
        new_state["coaching_tip"] = coaching_tip
        new_state["coach_messages"] = coach_messages
        new_state["coach_flags"] = coach_flags
        new_state["coach_last_low_ply"] = coach_last_low_ply
        return new_state, None

    # Get engine response if target_elo is configured
    engine_move_applied: chess.Move | None = None
    board_before_engine = board.copy()
    critical_lines: list[dict] = []

    target_elo = game_state.get("target_elo", 0)
    if target_elo:
        try:
            stockfish_path = find_stockfish()
            engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
            try:
                if target_elo >= 1320:
                    engine.configure(
                        {"UCI_LimitStrength": True, "UCI_Elo": target_elo}
                    )
                    result = engine.play(board, chess.engine.Limit(time=1.0))
                    engine_move_applied = result.move
                    board.push(engine_move_applied)
                else:
                    # Sub-1320: depth limiting + random move blending
                    engine.configure({"UCI_LimitStrength": False})
                    depth = max(1, min(5, target_elo // 250))
                    random_pct = max(0.0, 0.85 - (target_elo / 1320) * 0.85)
                    if random.random() < random_pct:
                        legal = list(board.legal_moves)
                        em = random.choice(legal)
                        engine_move_applied = em
                        board.push(em)
                    else:
                        eng_result = engine.play(
                            board, chess.engine.Limit(depth=depth)
                        )
                        engine_move_applied = eng_result.move
                        board.push(engine_move_applied)

                # Reuse engine for critical-moment analysis (multipv=2, 0.25s)
                engine.configure({"UCI_LimitStrength": False})
                try:
                    raw = engine.analyse(
                        board, chess.engine.Limit(time=0.25), multipv=2
                    )
                    for r in raw:
                        score_obj = r.get("score")
                        if score_obj and r.get("pv"):
                            rel = score_obj.relative
                            if rel.score() is not None:
                                cp = rel.score()
                            elif rel.mate() is not None:
                                cp = 10000 if rel.mate() > 0 else -10000
                            else:
                                cp = 0
                            critical_lines.append(
                                {"move_uci": r["pv"][0].uci(), "cp": cp}
                            )
                except Exception:
                    pass
            finally:
                engine.quit()
        except FileNotFoundError:
            # Stockfish not found - apply only player move, no engine response
            pass
        except Exception:
            # Engine error - apply only player move, no engine response
            pass

    # --- Engine-move coach messages ---
    if coach_available and engine_move_applied is not None:
        try:
            engine_facts = _describe_move(board_before_engine, engine_move_applied)
            try:
                threat = _find_threats(board)
                # Enrich threat dict with the target piece name (Serbian conv.)
                if (
                    threat
                    and threat.get("has_threat")
                    and not threat.get("mate_threat", False)
                ):
                    _tgts = threat.get("target_squares", [])
                    if _tgts:
                        try:
                            _tsq = chess.parse_square(_tgts[0])
                            _tp = board.piece_at(_tsq)
                            if _tp:
                                threat["target_piece"] = chess.PIECE_NAMES[_tp.piece_type]
                        except Exception:
                            pass
            except Exception:
                threat = None
            engine_msg = voice.engine_move(  # type: ignore[union-attr]
                engine_facts, threat, ply_index + 1
            )
            coach_messages.append(engine_msg)
        except Exception:
            pass

        if critical_lines:
            try:
                # Player's eval at their previous turn (pawns → cp). Without
                # it "opportunity" would fire on every move once ahead.
                _prev_eval = game_state.get("eval_score")
                prev_cp = (
                    round(_prev_eval * 100)
                    if isinstance(_prev_eval, (int, float))
                    else None
                )
                critical = _critical_moment(board, critical_lines, prev_cp)
                if critical:
                    before_msg = voice.before_move(  # type: ignore[union-attr]
                        critical, ply_index + 1
                    )
                    if before_msg:
                        coach_messages.append(before_msg)
            except Exception:
                pass

    # Cap coach_messages at 60
    coach_messages = coach_messages[-60:]

    # Compute eval, accuracy, opening for the final position
    eval_score = _compute_eval(board, player_color)
    opening = _identify_opening(board)
    new_state = build_updated_state(board, game_state, move,
                                    eval_score=eval_score, accuracy=accuracy,
                                    current_opening=opening)
    new_state["move_annotations"] = annotations
    new_state["coaching_tip"] = coaching_tip
    new_state["coach_messages"] = coach_messages
    new_state["coach_flags"] = coach_flags
    new_state["coach_last_low_ply"] = coach_last_low_ply
    return new_state, None


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    """Serves dashboard HTML, JSON API endpoints, and SSE stream."""

    def _reject_foreign_request(self) -> bool:
        """Send 403 and return True unless the request is from this dashboard.

        Without this, any website open in the browser could drive the local
        API (CSRF via Origin, DNS rebinding via Host). No CORS headers are
        ever sent, so other origins cannot read responses either.
        """
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        trusted = (self.headers.get("Host") or "").lower() in hosts and (
            origin is None or origin.lower() in {f"http://{h}" for h in hosts}
        )
        has_body = self.headers.get("Content-Length", "0") != "0"
        if self.command == "POST" and has_body:
            trusted = trusted and self.headers.get_content_type() == "application/json"
        if not trusted:
            self.close_connection = True
            self.send_error(403)
        return not trusted

    def do_GET(self) -> None:
        if self._reject_foreign_request():
            return
        # Strip query string for routing
        path = self.path.split("?", 1)[0]

        if path == "/" or path == "/index.html":
            self._serve_file(_DASHBOARD_HTML, "text/html; charset=utf-8")
        elif path == "/api/game":
            self._serve_json(_GAME_FILE)
        elif path == "/api/game/stream":
            self._serve_sse()
        elif path == "/api/progress":
            self._serve_progress()
        elif path == "/api/srs":
            self._serve_srs_cards()
        elif path == "/api/curriculum":
            self._serve_curriculum()
        elif path == "/api/puzzles":
            self._serve_puzzles()
        elif path == "/api/mistakes":
            self._serve_mistakes()
        elif path == "/api/learning/today":
            self._json_response(_sanitize_learning_view(_learning_service().today()))
        elif path == "/api/learning/session":
            self._handle_learning_session_get()
        elif path == "/api/learning/progress":
            self._json_response(_minigame_service().progress_overview())
        elif path == "/api/learning/weekly":
            from scripts.weekly_review import build_weekly_review

            self._json_response(
                build_weekly_review(
                    store=_learning_service().store,
                    srs_path=_DATA_DIR / "srs_cards.json",
                )
            )
        elif path == "/api/games":
            self._serve_games()
        elif path.startswith("/api/references/"):
            self._serve_reference(path)
        elif path.startswith("/assets3d/"):
            self._serve_3d_asset(path)
        elif path == "/api/threats/stats":
            self._handle_threats_stats()
        elif path == "/api/threats/drill":
            self._handle_threats_drill()
        elif path == "/api/coach/hint":
            self._handle_coach_hint()
        elif path == "/api/lines":
            self._handle_lines_overview()
        elif path == "/api/lines/next":
            self._handle_lines_next()
        elif path == "/api/viz/drill":
            self._handle_viz_drill()
        elif path == "/api/viz/stats":
            from scripts.viz_trainer import load_stats as _viz_load_stats

            self._json_response(_viz_load_stats(self._viz_stats_path()))
        elif path == "/api/training/today":
            self._handle_training_today(start=False)
        elif path == "/api/blunders":
            from scripts.blunder_trend import blunder_trend

            try:
                limit = max(1, min(int(self._query_params().get("limit", 30)), 200))
            except ValueError:
                limit = 30
            self._json_response(blunder_trend(_GAMES_DIR, limit=limit))
        else:
            self.send_error(404)

    def _serve_3d_asset(self, path: str) -> None:
        """Serve 3D chess assets (GLB piece models) from assets/3d/."""
        rel = path[len("/assets3d/"):]
        base = _DASHBOARD_HTML.parent.parent / "assets" / "3d"
        target = (base / rel).resolve()
        if not str(target).startswith(str(base.resolve())) or not target.is_file():
            self.send_error(404)
            return
        self._serve_file(target, "model/gltf-binary")

    def do_POST(self) -> None:
        if self._reject_foreign_request():
            return
        if self.path == "/api/move":
            self._handle_move()
        elif self.path == "/api/evaluate-move":
            self._handle_evaluate_move()
        elif self.path == "/api/new-game":
            self._handle_new_game()
        elif self.path == "/api/switch-game":
            self._handle_switch_game()
        elif self.path == "/api/thinking-coach":
            self._handle_thinking_coach()
        elif self.path == "/api/undo":
            self._handle_undo()
        elif self.path == "/api/learning/start":
            self._handle_learning_start()
        elif self.path == "/api/learning/action":
            self._handle_learning_action()
        elif self.path == "/api/learning/apply/start":
            self._handle_minigame_start()
        elif self.path == "/api/learning/apply/move":
            self._handle_minigame_move()
        elif self.path == "/api/learning/apply/retry":
            self._handle_minigame_retry()
        elif self.path == "/api/threats/analyze":
            self._handle_threats_analyze()
        elif self.path == "/api/threats/check":
            self._handle_threats_check()
        elif self.path == "/api/threats/result":
            self._handle_threats_result()
        elif self.path == "/api/lines/result":
            self._handle_lines_result()
        elif self.path == "/api/training/start":
            self._read_empty_body()
            self._handle_training_today(start=True)
        elif self.path == "/api/training/result":
            self._handle_training_result()
        elif self.path == "/api/viz/check":
            self._handle_viz_check()
        else:
            self.send_error(404)

    def _handle_minigame_start(self) -> None:
        """Start an apply-a-skill mini-game from a lesson position."""
        data = self._read_json_body()
        if data is None:
            return
        try:
            record = _minigame_service().start(data.get("lesson_id", ""))
        except ValueError as exc:
            self._json_response({"status": "error", "error": str(exc)}, 400)
            return
        self._json_response(record)

    def _handle_minigame_move(self) -> None:
        """Apply one mini-game move (player) + engine reply, idempotently."""
        data = self._read_json_body()
        if data is None:
            return
        result = _minigame_service().move(
            data.get("id", ""),
            data.get("move_uci", ""),
            data.get("action_id", ""),
        )
        code = 200 if result.get("status") != "error" else 400
        self._json_response(result, code)

    def _handle_minigame_retry(self) -> None:
        """Reset a finished mini-game for another attempt."""
        data = self._read_json_body()
        if data is None:
            return
        try:
            record = _minigame_service().retry(data.get("id", ""))
        except ValueError as exc:
            self._json_response({"status": "error", "error": str(exc)}, 400)
            return
        self._json_response(record)

    # -----------------------------------------------------------------------
    # Coach hint endpoint
    # -----------------------------------------------------------------------

    def _handle_coach_hint(self) -> None:
        """GET /api/coach/hint — return the best move's from-square for the current FEN.

        Returns {"from_square": str} on success, {"from_square": null} if
        Stockfish is unavailable, or 400 if no active game.
        """
        if not _GAME_FILE.exists():
            self._json_response({"error": "no active game"}, 400)
            return

        try:
            game_state = json.loads(_GAME_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            self._json_response({"error": str(exc)}, 400)
            return

        fen = game_state.get("fen", "")
        if not fen:
            self._json_response({"error": "no active game"}, 400)
            return

        try:
            board = chess.Board(fen)
        except ValueError:
            self._json_response({"error": "invalid fen"}, 400)
            return

        try:
            stockfish_path = find_stockfish()
            engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
            try:
                raw = engine.analyse(board, chess.engine.Limit(time=0.25), multipv=1)
                best_move = raw[0]["pv"][0] if raw and raw[0].get("pv") else None
            finally:
                engine.quit()
            from_sq = chess.square_name(best_move.from_square) if best_move else None
        except FileNotFoundError:
            from_sq = None
        except Exception:
            from_sq = None

        self._json_response({"from_square": from_sq})

    # -----------------------------------------------------------------------
    # Threat-awareness endpoints
    # -----------------------------------------------------------------------

    # ── Opening lines trainer ───────────────────────────────────────────

    def _query_params(self) -> dict:
        from urllib.parse import parse_qs, urlsplit

        return {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}

    def _lines_progress_path(self) -> Path:
        return _DATA_DIR / "learning" / "lines_progress.json"

    def _load_repertoire_or_error(self):
        from scripts.lines_trainer import load_repertoire

        try:
            return load_repertoire(_REPERTOIRE_FILE)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self._json_response({"error": f"repertoire unavailable: {exc}"}, 500)
            return None

    def _handle_lines_overview(self) -> None:
        """GET /api/lines → every line with its schedule state."""
        from scripts.lines_trainer import lines_overview, load_progress

        lines = self._load_repertoire_or_error()
        if lines is None:
            return
        progress = load_progress(self._lines_progress_path())
        self._json_response(lines_overview(lines, progress))

    def _handle_lines_next(self) -> None:
        """GET /api/lines/next?color=&id= → {line, mode} or {line: null}.

        With ``id`` the named line is returned (learn mode if never played,
        otherwise review); without it the scheduler picks the next one.
        """
        from datetime import datetime

        from scripts.lines_trainer import line_status, load_progress, next_line

        lines = self._load_repertoire_or_error()
        if lines is None:
            return
        params = self._query_params()
        progress = load_progress(self._lines_progress_path())
        line_id = params.get("id")
        if line_id:
            match = next((ln for ln in lines if ln["id"] == line_id), None)
            if match is None:
                self._json_response({"error": "unknown line"}, 404)
                return
            status = line_status(progress["lines"].get(line_id), datetime.now())
            self._json_response({"line": match, "mode": "learn" if status == "new" else "review"})
            return
        color = params.get("color")
        picked = next_line(lines, progress, color=color if color in ("white", "black") else None)
        if picked is None:
            self._json_response({"line": None, "mode": None})
            return
        line, mode = picked
        self._json_response({"line": line, "mode": mode})

    def _handle_lines_result(self) -> None:
        """POST /api/lines/result {line_id, mistakes} → updated schedule entry."""
        from scripts.lines_trainer import record_line_result

        data = self._read_json_body()
        if data is None:
            return
        lines = self._load_repertoire_or_error()
        if lines is None:
            return
        line_id = data.get("line_id")
        if not any(ln["id"] == line_id for ln in lines):
            self._json_response({"error": "unknown line"}, 400)
            return
        try:
            mistakes = int(data.get("mistakes", 0))
        except (TypeError, ValueError):
            self._json_response({"error": "mistakes must be an integer"}, 400)
            return
        entry = record_line_result(self._lines_progress_path(), line_id, mistakes)
        self._json_response({"line_id": line_id, **entry})

    # ── Visualization trainer ───────────────────────────────────────────

    def _training_path(self) -> Path:
        return _DATA_DIR / "learning" / "daily_training.json"

    def _handle_training_today(self, start: bool) -> None:
        """GET /api/training/today (preview) and POST /api/training/start."""
        from scripts.daily_training import today_view
        from scripts.lines_trainer import lines_overview, load_progress

        lines = self._load_repertoire_or_error()
        if lines is None:
            return
        counts = lines_overview(lines, load_progress(self._lines_progress_path()))["counts"]
        cards = self._mistakes_data()["cards"]
        self._json_response(
            today_view(self._training_path(), cards, counts["due"] + counts["new"], start=start)
        )

    def _handle_training_result(self) -> None:
        """POST /api/training/result {step, key, correct} or {step, skip: true}."""
        from scripts.daily_training import record

        data = self._read_json_body()
        if data is None:
            return
        try:
            view = record(
                self._training_path(), str(data.get("step", "")),
                key=str(data.get("key") or ""), correct=data.get("correct") is True,
                skip=data.get("skip") is True, cards=self._mistakes_data()["cards"],
            )
        except ValueError as exc:
            self._json_response({"error": str(exc)}, 400)
            return
        self._json_response(view)

    def _viz_stats_path(self) -> Path:
        return _DATA_DIR / "learning" / "viz_stats.json"

    def _viz_level(self, raw) -> int | None:
        from scripts.viz_trainer import LEVELS

        try:
            level = int(raw)
        except (TypeError, ValueError):
            return None
        return level if level in LEVELS else None

    def _handle_viz_drill(self) -> None:
        """GET /api/viz/drill?level=1&exclude=a,b → drill without the answer."""
        from scripts.viz_trainer import pick_drill

        params = self._query_params()
        level = self._viz_level(params.get("level", "1"))
        if level is None:
            self._json_response({"error": "level must be 1 or 2"}, 400)
            return
        exclude = set(filter(None, params.get("exclude", "").split(",")))
        drill = pick_drill(_PUZZLES_DIR, level, exclude)
        if drill is None:
            self._json_response({"error": "no drills"}, 404)
            return
        self._json_response(drill)

    def _handle_viz_check(self) -> None:
        """POST /api/viz/check {id, level, answer | give_up} → grade + full line; records stats."""
        from scripts.viz_trainer import check_answer, find_item, record_result

        data = self._read_json_body()
        if data is None:
            return
        level = self._viz_level(data.get("level"))
        if level is None:
            self._json_response({"error": "level must be 1 or 2"}, 400)
            return
        item = find_item(_PUZZLES_DIR, str(data.get("id", "")))
        if item is None:
            self._json_response({"error": "unknown drill"}, 404)
            return
        give_up = bool(data.get("give_up"))
        try:
            result = check_answer(item, level, "" if give_up else str(data.get("answer", "")))
        except ValueError as exc:
            self._json_response({"error": str(exc)}, 400)
            return
        if result["legal"] or give_up:
            # An unparseable answer is a typo, not a miss: let them retype.
            result["stats"] = record_result(
                self._viz_stats_path(), level, result["correct"], item["id"]
            )
        self._json_response(result)

    def _threats_engine(self):
        """Return a ChessEngine for threat analysis, or None if unavailable."""
        try:
            return _learning_engine_factory()
        except Exception:
            return None

    def _threats_stats_path(self) -> Path:
        return _DATA_DIR / "learning" / "threat_stats.json"

    def _load_drill_by_id(self, drill_id: str) -> dict | None:
        """Load a drill item from threat-drills.json by id.

        Returns the matching item dict or None if not found.
        """
        drills_path = _PUZZLES_DIR / "threat-drills.json"
        if not drills_path.exists():
            return None
        try:
            drills = json.loads(drills_path.read_text(encoding="utf-8"))
            if not isinstance(drills, list):
                return None
            for item in drills:
                if isinstance(item, dict) and item.get("id") == drill_id:
                    return item
        except (json.JSONDecodeError, OSError):
            pass
        return None

    def _drill_to_threat(self, item: dict) -> dict:
        """Build a find_threats-compatible dict from a stored drill item.

        Preserves the stored ground truth so grading is reliable even when
        the engine-free detector would miss the threat.
        """
        threat_san = item.get("threat_san") or ""
        threat_uci = item.get("threat_uci") or ""
        has_threat = bool(item.get("has_threat", False))
        motif = item.get("motif") or ""
        mate_threat = motif in ("mate", "back-rank")

        from_sqs = [threat_uci[:2]] if len(threat_uci) >= 4 else []
        to_sqs = [threat_uci[2:4]] if len(threat_uci) >= 4 else []
        target_sqs = list(item.get("target_squares") or [])

        if not has_threat:
            explanation = "No significant threat detected."
        else:
            motif_phrases: dict[str, str] = {
                "mate": " Checkmate threat!",
                "back-rank": " Back-rank weakness!",
                "fork": " Fork!",
                "pin": " Pin!",
                "skewer": " Skewer!",
                "hanging-piece": " Hanging piece!",
            }
            motif_phrase = motif_phrases.get(motif, "")
            explanation = (
                f"If you ignore it, your opponent plays {threat_san}.{motif_phrase}"
            )

        return {
            "has_threat": has_threat,
            "severity_cp": 10_000 if mate_threat else 150,
            "mate_threat": mate_threat,
            "threat_moves_san": [threat_san] if threat_san else [],
            "threat_moves_uci": [threat_uci] if threat_uci else [],
            "from_squares": from_sqs,
            "to_squares": to_sqs,
            "target_squares": target_sqs,
            "explanation": explanation,
        }

    def _handle_threats_analyze(self) -> None:
        """POST /api/threats/analyze {fen} → find_threats result."""
        data = self._read_json_body()
        if data is None:
            return
        fen = (data.get("fen") or "").strip()
        if not fen:
            self._json_response({"error": "fen required"}, 400)
            return
        try:
            board = chess.Board(fen)
        except ValueError:
            self._json_response({"error": "invalid fen"}, 400)
            return
        from scripts.threats import find_threats, question_kind

        engine = self._threats_engine()
        threat = find_threats(board, engine=engine)
        self._json_response({**threat, "ask": question_kind(board, threat)})

    def _handle_threats_check(self) -> None:
        """POST /api/threats/check {fen, squares, no_threat, drill_id?} → grade_answer + threat.

        When drill_id is provided and found in threat-drills.json, the stored
        ground-truth threat is used for grading instead of the engine-free
        detector (which catches only ~65% of drill threats).
        """
        data = self._read_json_body()
        if data is None:
            return
        fen = (data.get("fen") or "").strip()
        if not fen:
            self._json_response({"error": "fen required"}, 400)
            return
        try:
            chess.Board(fen)
        except ValueError:
            self._json_response({"error": "invalid fen"}, 400)
            return
        from scripts.threats import explain_sr, find_threats, grade_answer

        squares = data.get("squares") or []
        no_threat = bool(data.get("no_threat", False))

        # Use stored drill ground truth when drill_id is provided
        drill_id = data.get("drill_id")
        if drill_id:
            drill_item = self._load_drill_by_id(drill_id)
            if drill_item is not None:
                threat = self._drill_to_threat(drill_item)
                grading = grade_answer(threat, squares, no_threat)
                self._json_response({
                    **grading, "threat": threat,
                    "explanation_sr": explain_sr(chess.Board(drill_item["fen"]), threat),
                })
                return

        board = chess.Board(fen)
        engine = self._threats_engine()
        threat = find_threats(board, engine=engine)
        grading = grade_answer(threat, squares, no_threat)
        self._json_response(
            {**grading, "threat": threat, "explanation_sr": explain_sr(board, threat)}
        )

    def _handle_threats_result(self) -> None:
        """POST /api/threats/result {source, correct, drill_id?, fen?} → stats.

        Records the result, and when source=="drill" and incorrect, adds an
        SRS card with motif "threat-awareness".  When drill_id is provided the
        stored ground-truth item is used for the card (best move / explanation)
        so the SRS card is accurate even without an engine.
        """
        data = self._read_json_body()
        if data is None:
            return
        from scripts.threats import (
            find_threats,
            load_stats,
            record_game_check,
            record_result,
            spotted_summary,
        )

        source = data.get("source", "drill")
        correct = bool(data.get("correct", False))
        drill_id = data.get("drill_id")
        fen = (data.get("fen") or "").strip()

        stats_path = self._threats_stats_path()
        if source == "game" and "has_threat" in data:
            with _game_lock:
                record_game_check(
                    stats_path,
                    has_threat=bool(data["has_threat"]),
                    correct=correct,
                    skipped=bool(data.get("skipped", False)),
                    game_id=data.get("game_id"),
                )
            stats = load_stats(stats_path)
            self._json_response({**stats, "game_summary": spotted_summary(stats)})
            return
        record_result(stats_path, source=source, correct=correct, drill_id=drill_id)

        if source == "drill" and not correct:
            try:
                # Prefer stored drill data for the SRS card — engine-free
                # detector is unreliable, stored ground truth is not.
                drill_item = self._load_drill_by_id(drill_id) if drill_id else None
                if drill_item is not None:
                    threat = self._drill_to_threat(drill_item)
                    srs_fen = fen or (drill_item.get("fen") or "")
                elif fen:
                    board = chess.Board(fen)
                    engine = self._threats_engine()
                    threat = find_threats(board, engine=engine)
                    srs_fen = fen
                else:
                    threat = None
                    srs_fen = ""

                if threat and srs_fen:
                    threat_san = (threat.get("threat_moves_san") or [""])[0]
                    from scripts.srs import SRSManager

                    srs = SRSManager(str(_DATA_DIR / "srs_cards.json"))
                    srs.add_card(
                        fen=srs_fen,
                        player_move=threat_san or "?",
                        best_move=threat_san or "?",
                        cp_loss=threat.get("severity_cp", 150),
                        classification="mistake",
                        motif="threat-awareness",
                        explanation=threat.get("explanation", ""),
                    )
            except Exception:
                pass  # SRS failure is non-fatal

        self._json_response(load_stats(stats_path))

    def _handle_threats_stats(self) -> None:
        """GET /api/threats/stats → stats."""
        from scripts.threats import load_stats, spotted_summary

        stats = load_stats(self._threats_stats_path())
        self._json_response({**stats, "game_summary": spotted_summary(stats)})

    def _handle_threats_drill(self) -> None:
        """GET /api/threats/drill?exclude=id1,id2&level=1 → random drill (no solutions)."""
        drills_path = _PUZZLES_DIR / "threat-drills.json"
        if not drills_path.exists():
            self._json_response({"error": "no drills"}, 404)
            return
        try:
            drills = json.loads(drills_path.read_text(encoding="utf-8"))
            if not isinstance(drills, list) or not drills:
                self._json_response({"error": "no drills"}, 404)
                return
        except (json.JSONDecodeError, OSError):
            self._json_response({"error": "no drills"}, 404)
            return

        from scripts.daily_training import pick_threat_drill

        params = self._query_params()
        exclude = set(params.get("exclude", "").split(",")) - {""}
        level = {"1": 1, "2": 2}.get(params.get("level", ""))
        chosen = pick_threat_drill([d for d in drills if isinstance(d, dict)], level, exclude)
        if chosen is None:
            self._json_response({"error": "no drills"}, 404)
            return
        # Only id + fen: has_threat, motif ("quiet") and source ("opening:*")
        # would all give the answer away.
        safe = {"id": chosen.get("id"), "fen": chosen.get("fen")}
        self._json_response(safe)

    # -----------------------------------------------------------------------

    def _handle_learning_start(self) -> None:
        """Create (or resume) today's guided learning session."""
        self._read_empty_body()
        try:
            view = _learning_service().start()
        except ValueError as exc:
            self._json_response({"status": "error", "error": str(exc)}, 400)
            return
        self._json_response(_sanitize_learning_view(view))

    def _handle_learning_action(self) -> None:
        """Apply one student action (move/hint/reveal/skip) idempotently."""
        data = self._read_json_body()
        if data is None:
            return
        result = _learning_service().action(data)
        if "session" in result and result["session"] is not None:
            result["session"] = _sanitize_learning_view(result["session"])
        code = 200 if result.get("status") != "error" else 400
        self._json_response(result, code)

    def _handle_learning_session_get(self) -> None:
        """Return the saved state (and summary when completed) of a session."""
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = dict(
            pair.split("=", 1) for pair in query.split("&") if "=" in pair
        )
        session_id = params.get("id", "")
        view = _learning_service().session_view(session_id)
        if view is None:
            self._json_response({"error": "session not found"}, 404)
            return
        self._json_response(_sanitize_learning_view(view))

    def _read_empty_body(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = self.rfile.read(length) if length else b"{}"
            return json.loads(body)
        except (json.JSONDecodeError, OSError) as exc:
            self._json_response({"error": str(exc)}, 400)
            return None

    def _handle_move(self) -> None:
        """Process a chess move: validate, apply, get engine response, return state."""
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            move_data = json.loads(body)
            move_san = move_data.get("move", "").strip()
            if not move_san:
                self._json_response({"error": "empty move"}, 400)
                return
        except (json.JSONDecodeError, KeyError) as exc:
            self._json_response({"error": str(exc)}, 400)
            return

        # Read current game state
        if not _GAME_FILE.exists():
            self._json_response({"error": "no active game"}, 400)
            return

        with _game_lock:
            game_state = json.loads(_GAME_FILE.read_text())

            if game_state.get("is_game_over"):
                self._json_response({"error": "game is over"}, 400)
                return

            # Process the move
            new_state, error = process_move(move_san, game_state)

            if error or new_state is None:
                self._json_response({"error": error or "move failed"}, 400)
                return

            # Write updated state atomically
            _atomic_write_json(_GAME_FILE, new_state)

            # Also write to the per-game file for multi-game support
            game_id = new_state.get("game_id")
            if game_id:
                game_file = _get_game_file(game_id)
                _atomic_write_json(game_file, new_state)

            # Also write to pending_move.json for backward compat
            try:
                _PENDING_MOVE_FILE.write_text(
                    json.dumps({"move": move_san, "timestamp": time.time()})
                )
            except OSError:
                pass

        if new_state.get("is_game_over"):
            _sync_progress()

        # Return the updated state along with ok flag
        self._json_response({"ok": True, "move": move_san, "state": new_state})

    def _handle_undo(self) -> None:
        """Take back the last player move (and the engine's reply).

        Reverts the game to the position before the player's most recent
        move, truncating the move list, annotations, and FEN history to
        match. Implements the "Intervene: offer undo" coaching policy.
        """
        length = int(self.headers.get("Content-Length", 0))
        if length:
            try:
                self.rfile.read(length)
            except OSError:
                pass

        if not _GAME_FILE.exists():
            self._json_response({"error": "no active game"}, 400)
            return

        with _game_lock:
            try:
                game_state = json.loads(_GAME_FILE.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                self._json_response({"error": str(exc)}, 400)
                return

            move_list = game_state.get("move_list", [])
            if not move_list:
                self._json_response({"error": "nothing to take back"}, 400)
                return

            # Find the ply of the player's most recent move
            parity = 0 if game_state.get("player_color", "white") == "white" else 1
            last_player_ply = None
            for ply in range(len(move_list) - 1, -1, -1):
                if ply % 2 == parity:
                    last_player_ply = ply
                    break
            if last_player_ply is None:
                self._json_response({"error": "no player move to take back"}, 400)
                return

            # Rebuild the revert position by replaying the truncated move
            # list. fen_history cannot be indexed by ply: the server appends
            # one FEN per /api/move call (after the engine's reply), not per
            # ply, so replay is the only reliable reconstruction.
            board = chess.Board()
            try:
                for san in move_list[:last_player_ply]:
                    board.push_san(san)
            except ValueError:
                self._json_response(
                    {"error": "cannot reconstruct position: corrupt move list"}, 400
                )
                return

            truncated_moves = move_list[:last_player_ply]
            truncated_annotations = [
                a
                for a in game_state.get("move_annotations", [])
                if isinstance(a, dict) and a.get("ply", -1) < last_player_ply
            ]

            is_game_over = board.is_game_over()
            result = (
                board.outcome().result()
                if is_game_over and board.outcome() is not None
                else None
            )

            new_state = dict(game_state)
            new_state["fen"] = board.fen()
            new_state["board_display"] = _build_board_display(board)
            new_state["move_list"] = truncated_moves
            new_state["last_move"] = None
            new_state["last_move_san"] = (
                truncated_moves[-1] if truncated_moves else None
            )
            new_state["is_game_over"] = is_game_over
            new_state["result"] = result
            new_state["legal_moves"] = [board.san(m) for m in board.legal_moves]
            new_state["accuracy"] = _compute_accuracy(truncated_annotations)
            new_state["current_opening"] = _identify_opening(board)
            new_state["material"] = _compute_material(board)
            new_state["captured_pieces"] = _compute_captured_pieces(board)
            new_state["is_check"] = board.is_check()
            new_state["is_checkmate"] = board.is_checkmate()
            new_state["is_stalemate"] = board.is_stalemate()
            new_state["move_annotations"] = truncated_annotations
            # Keep fen_history in its per-move-call convention: [start] plus
            # one FEN per completed player+engine round, last entry = the
            # restored position.
            keep_count = last_player_ply // 2 + 1
            new_fen_history = list(
                game_state.get("fen_history", [])[:keep_count]
            )
            if new_fen_history:
                new_fen_history[-1] = board.fen()
            else:
                new_fen_history = [board.fen()]
            new_state["fen_history"] = new_fen_history
            new_state["undo_count"] = game_state.get("undo_count", 0) + 1
            new_state["coaching_tip"] = {
                "type": "undo",
                "message": "Position restored. Take your time — look at checks, "
                "captures and threats before moving.",
            }
            # Drop coach messages that belong to the undone plies
            remaining_msgs = [
                m for m in game_state.get("coach_messages", [])
                if isinstance(m, dict) and m.get("ply", 0) < last_player_ply
            ]
            new_state["coach_messages"] = remaining_msgs
            new_state["coach_flags"] = list(game_state.get("coach_flags", []))
            # Reset last_low_ply to the last remaining low-priority ply
            low_msgs = [m for m in remaining_msgs if m.get("priority") == "low"]
            new_state["coach_last_low_ply"] = low_msgs[-1]["ply"] if low_msgs else None
            # Re-evaluate the restored position (best effort)
            eval_score = _compute_eval(board, game_state.get("player_color", "white"))
            new_state["eval_score"] = eval_score

            _atomic_write_json(_GAME_FILE, new_state)

            game_id = new_state.get("game_id")
            if game_id:
                game_file = _get_game_file(game_id)
                _atomic_write_json(game_file, new_state)

        self._json_response({"ok": True, "state": new_state})

    def _handle_evaluate_move(self) -> None:
        """Evaluate a chess move using Stockfish engine for blunder checking.

        Expects JSON body with:
        - fen: Current board position (FEN string)
        - move: Move to evaluate in SAN notation

        Returns:
        - submitted_move: The move that was evaluated
        - best_move: Best move in SAN notation
        - best_move_san: Best move in SAN notation (duplicate for compatibility)
        - cp_loss: Centipawn loss
        - classification: Move quality category
        - is_top_move: Whether the move is in top 3
        - eval_after: Evaluation after the move (in pawns)
        - warning: Human-readable warning if cp_loss >= 200
        """
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            data = json.loads(body)
            fen = data.get("fen", "").strip()
            move_san = data.get("move", "").strip()

            if not fen:
                self._json_response({"error": "missing fen"}, 400)
                return
            if not move_san:
                self._json_response({"error": "missing move"}, 400)
                return
        except (json.JSONDecodeError, KeyError) as exc:
            self._json_response({"error": str(exc)}, 400)
            return

        try:
            # Parse the position
            board = chess.Board(fen)

            # Parse and validate the move
            try:
                move = board.parse_san(move_san)
            except (ValueError, chess.InvalidMoveError) as exc:
                self._json_response({"error": f"invalid move: {exc}"}, 400)
                return

            if move not in board.legal_moves:
                self._json_response({"error": f"illegal move: {move_san}"}, 400)
                return

            # Find Stockfish
            try:
                stockfish_path = find_stockfish()
            except FileNotFoundError as exc:
                self._json_response({"error": str(exc)}, 500)
                return

            # Analyze the position to find top 3 moves (depth 15 as specified)
            engine = chess.engine.SimpleEngine.popen_uci(stockfish_path)
            try:
                # Get top 3 moves
                results = engine.analyse(board, chess.engine.Limit(depth=15), multipv=3)

                # Extract best move info
                best_result = results[0]
                best_move_uci = best_result["pv"][0].uci() if best_result.get("pv") else None
                best_move_san = board.san(best_result["pv"][0]) if best_result.get("pv") else None

                # Get evaluation of best move
                eval_cp = None
                evaluation = best_result.get("score", {})
                if evaluation and evaluation.relative is not None:
                    rel = evaluation.relative
                    if rel.score() is not None:
                        eval_cp = rel.score()
                    elif rel.mate() is not None:
                        eval_cp = 10000 if rel.mate() > 0 else -10000

                # Check if submitted move is in top 3
                submitted_move_uci = move.uci()
                top_moves = [r["pv"][0].uci() for r in results if r.get("pv")]
                is_top_move = submitted_move_uci in top_moves

                # Calculate cp_loss
                cp_loss = 0
                if not is_top_move:
                    # Make the player's move and evaluate
                    board_after_move = board.copy()
                    board_after_move.push(move)

                    # Evaluate after player's move (no multipv = returns dict)
                    result_after = engine.analyse(
                        board_after_move, chess.engine.Limit(depth=15)
                    )
                    eval_after = result_after.get("score", {})

                    if eval_after and eval_after.relative is not None:
                        rel_after = eval_after.relative
                        if rel_after.score() is not None:
                            eval_after_cp = rel_after.score()
                        elif rel_after.mate() is not None:
                            eval_after_cp = 10000 if rel_after.mate() > 0 else -10000
                        else:
                            eval_after_cp = 0
                    else:
                        eval_after_cp = 0

                    # For the opponent, flip the sign
                    if board_after_move.turn == chess.BLACK:
                        eval_after_cp = -eval_after_cp

                    # Calculate cp_loss (difference from best move)
                    if eval_cp is not None:
                        cp_loss = eval_cp - eval_after_cp
                    else:
                        cp_loss = 0

                # Classify the move
                classification = _classify_move(cp_loss)

                # Generate warning for significant mistakes
                warning = None
                if cp_loss >= 200:
                    if classification == "blunder":
                        warning = "That's a blunder — you're losing big. Look for tactical threats."
                    else:
                        warning = "This loses material. Check for threats first."

                # Convert eval_after to pawns (divide by 100)
                eval_after_pawns = abs(cp_loss / 100.0) if cp_loss > 0 else 0.0

                response_data = {
                    "submitted_move": move_san,
                    "best_move": best_move_san,
                    "best_move_san": best_move_san,  # Duplicate for compatibility
                    "cp_loss": cp_loss,
                    "classification": classification,
                    "is_top_move": is_top_move,
                    "eval_after": eval_after_pawns,
                    "warning": warning,
                }

                self._json_response(response_data)

            finally:
                engine.quit()

        except Exception as exc:
            self._json_response({"error": str(exc)}, 500)

    def _handle_new_game(self) -> None:
        """Create a new game and set it as active."""
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            data = json.loads(body)
            target_elo = int(data.get("elo", 800))
            player_color = data.get("color", "white")
            previous_game_id = data.get("previous_game_id")
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            self._json_response({"error": str(exc)}, 400)
            return

        with _game_lock:
            # Determine next game number from previous game
            next_game_number = 1
            if previous_game_id:
                prev_file = _get_game_file(previous_game_id)
                if prev_file.exists():
                    try:
                        prev_state = json.loads(prev_file.read_text())
                        next_game_number = prev_state.get("game_number", 1) + 1
                    except (json.JSONDecodeError, OSError):
                        pass

            # Create initial game state
            game_state = _create_initial_game_state(target_elo, player_color)
            game_state["game_number"] = next_game_number
            game_id = game_state["game_id"]

            # When the player plays black, the engine (white) moves first.
            if player_color == "black" and target_elo:
                board0 = chess.Board()
                engine_move0: chess.Move | None = None
                board0_before = board0.copy()
                try:
                    sf_path = find_stockfish()
                    eng0 = chess.engine.SimpleEngine.popen_uci(sf_path)
                    try:
                        if target_elo >= 1320:
                            eng0.configure(
                                {"UCI_LimitStrength": True, "UCI_Elo": target_elo}
                            )
                            r0 = eng0.play(board0, chess.engine.Limit(time=1.0))
                            engine_move0 = r0.move
                            board0.push(engine_move0)
                        else:
                            eng0.configure({"UCI_LimitStrength": False})
                            depth0 = max(1, min(5, target_elo // 250))
                            rp0 = max(0.0, 0.85 - (target_elo / 1320) * 0.85)
                            if random.random() < rp0:
                                legal0 = list(board0.legal_moves)
                                engine_move0 = random.choice(legal0)
                                board0.push(engine_move0)
                            else:
                                er0 = eng0.play(
                                    board0, chess.engine.Limit(depth=depth0)
                                )
                                engine_move0 = er0.move
                                board0.push(engine_move0)
                    finally:
                        eng0.quit()
                except (FileNotFoundError, Exception):
                    pass

                if engine_move0 is not None:
                    move_san0 = board0_before.san(engine_move0)
                    game_state["fen"] = board0.fen()
                    game_state["board_display"] = _build_board_display(board0)
                    game_state["move_list"] = [move_san0]
                    game_state["last_move_san"] = move_san0
                    game_state["last_move"] = engine_move0.uci()
                    game_state["legal_moves"] = [
                        board0.san(m) for m in board0.legal_moves
                    ]
                    game_state["material"] = _compute_material(board0)
                    game_state["captured_pieces"] = _compute_captured_pieces(board0)
                    game_state["is_check"] = board0.is_check()
                    game_state["is_checkmate"] = board0.is_checkmate()
                    game_state["is_stalemate"] = board0.is_stalemate()
                    game_state["fen_history"] = [chess.STARTING_FEN, board0.fen()]
                    # Add engine-move coach message
                    try:
                        (
                            _dm, _cm, _pr, _gs, TemplateVoice0, _ft,
                        ) = _get_coach_modules()
                        v0 = TemplateVoice0(elo=_load_progress_elo())
                        ef0 = _dm(board0_before, engine_move0)
                        em0 = v0.engine_move(ef0, None, ply=0)
                        game_state["coach_messages"] = [em0]
                    except Exception:
                        pass

            # Ensure games directory exists
            _ensure_games_dir()

            # Write game to its own file
            game_file = _get_game_file(game_id)
            _atomic_write_json(game_file, game_state)

            # Set as active game
            _set_active_game_id(game_id)

            # Also write to current_game.json for backward compat
            _atomic_write_json(_GAME_FILE, game_state)

        self._json_response({"ok": True, "game_id": game_id, "state": game_state})

    def _handle_switch_game(self) -> None:
        """Switch to a different active game."""
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            data = json.loads(body)
            game_id = data.get("game_id", "").strip()
            if not game_id:
                self._json_response({"error": "missing game_id"}, 400)
                return
        except (json.JSONDecodeError, KeyError) as exc:
            self._json_response({"error": str(exc)}, 400)
            return

        with _game_lock:
            # Check if game file exists
            game_file = _get_game_file(game_id)
            if not game_file.exists():
                self._json_response({"error": "game not found"}, 404)
                return

            try:
                # Load game state
                game_state = json.loads(game_file.read_text())

                # Set as active game
                _set_active_game_id(game_id)

                # Also write to current_game.json for backward compat
                _atomic_write_json(_GAME_FILE, game_state)

            except (json.JSONDecodeError, OSError) as exc:
                self._json_response({"error": str(exc)}, 500)
                return

        self._json_response({"ok": True, "game_id": game_id, "state": game_state})

    def _handle_thinking_coach(self) -> None:
        """Generate strategic thinking guidance for the current position.

        Uses Stockfish analysis + positional heuristics to teach the player
        how to think about the position like a stronger player would.
        """
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            data = json.loads(body)
            fen = data.get("fen", "").strip()
            if not fen:
                # Fall back to current game state
                if _GAME_FILE.exists():
                    game_state = json.loads(_GAME_FILE.read_text())
                    fen = game_state.get("fen", "")
                if not fen:
                    self._json_response({"error": "no position"}, 400)
                    return
        except (json.JSONDecodeError, KeyError):
            self._json_response({"error": "invalid request"}, 400)
            return

        try:
            board = chess.Board(fen)
        except ValueError:
            self._json_response({"error": "invalid fen"}, 400)
            return

        guidance = _generate_thinking_guidance(board)
        self._json_response(guidance)

    def _handle_delete_game(self, game_id: str) -> None:
        """Close a game: finished games are archived, unfinished ones deleted.

        The blunder chart, mistake trainer and progress need finished games.
        """
        with _game_lock:
            game_file = _get_game_file(game_id)
            if not game_file.exists():
                self._json_response({"error": "game not found"}, 404)
                return

            try:
                try:
                    finished = bool(json.loads(game_file.read_text()).get("is_game_over"))
                except (json.JSONDecodeError, AttributeError):
                    finished = False
                if finished:
                    archive = _GAMES_DIR / "closed"
                    archive.mkdir(exist_ok=True)
                    os.replace(game_file, archive / game_file.name)
                else:
                    game_file.unlink()

                # If this was the active game, clear the active game ID
                active_game_id = _get_active_game_id()
                if active_game_id == game_id:
                    try:
                        _ACTIVE_GAME_ID_FILE.unlink()
                    except OSError:
                        pass

            except OSError as exc:
                self._json_response({"error": str(exc)}, 500)
                return

        self._json_response({"ok": True, "deleted_game_id": game_id})

    def _serve_games(self) -> None:
        """Serve list of all active games."""
        _ensure_games_dir()

        # Import current_game.json into games dir if not already tracked
        active_game_id = _get_active_game_id()
        if _GAME_FILE.exists():
            try:
                cg_state = json.loads(_GAME_FILE.read_text())
                cg_id = cg_state.get("game_id")
                if cg_id and not (_GAMES_DIR / "closed" / f"{cg_id}.json").exists():
                    if not _get_game_file(cg_id).exists():
                        cg_state.setdefault("game_number", 1)
                        _atomic_write_json(_get_game_file(cg_id), cg_state)
                    if not active_game_id:
                        _set_active_game_id(cg_id)
                        active_game_id = cg_id
            except (json.JSONDecodeError, OSError):
                pass

        games = []

        try:
            for idx, game_file in enumerate(
                sorted(_GAMES_DIR.glob("*.json"), key=lambda f: f.stat().st_ctime)
            ):
                try:
                    game_state = json.loads(game_file.read_text())
                    game_info = {
                        "game_id": game_state.get("game_id", game_file.stem),
                        "game_number": game_state.get("game_number", idx + 1),
                        "fen": game_state.get("fen", ""),
                        "move_count": len(game_state.get("move_list", [])),
                        "player_color": game_state.get("player_color", "white"),
                        "result": game_state.get("result"),
                        "is_game_over": game_state.get("is_game_over", False),
                        "target_elo": game_state.get("target_elo", 800),
                        "label": game_state.get("label"),
                    }
                    games.append(game_info)
                except (json.JSONDecodeError, OSError):
                    continue
        except OSError:
            pass

        response = {
            "games": games,
            "active_game_id": active_game_id,
        }

        self._json_response(response)

    def _serve_sse(self) -> None:
        """Server-Sent Events endpoint for real-time game updates.

        Watches current_game.json for modification time changes and pushes
        the full state to the client each time it changes.
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_mtime: float = 0.0

        try:
            while True:
                try:
                    if _GAME_FILE.exists():
                        mtime = _GAME_FILE.stat().st_mtime
                        if mtime > last_mtime:
                            data = _GAME_FILE.read_text()
                            # Validate it's proper JSON before sending
                            json.loads(data)
                            self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_mtime = mtime
                except (OSError, json.JSONDecodeError):
                    pass
                time.sleep(0.2)
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Client disconnected
            pass

    def _json_response(self, data: dict, code: int = 200) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _serve_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self.send_error(404, f"File not found: {path.name}")
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        # Always revalidate the dashboard so browsers never run stale JS
        # after the HTML is updated (pieceTheme and libs are still cached).
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _serve_json(self, path: Path) -> None:
        if not path.exists():
            payload = json.dumps(None).encode("utf-8")
        else:
            payload = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)

    def _serve_progress(self) -> None:
        """Serve progress.json with the streak zeroed once a day is missed."""
        from scripts.progress import shown_streak

        path = _DATA_DIR / "progress.json"
        try:
            progress = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            progress = None
        if isinstance(progress, dict):
            progress["current_streak"] = shown_streak(progress, date.today())
        self._json_response(progress)

    def _serve_reference(self, path: str) -> None:
        """Serve a reference markdown file as structured JSON.

        Supported names: curriculum, common-mistakes, tactical-patterns,
        opening-guide, elo-milestones, chess-pedagogy, learning-science.
        """
        refs_dir = _PROJECT_ROOT / "references"
        name = path.split("/")[-1]
        # Allow with or without .md extension
        if not name.endswith(".md"):
            name += ".md"
        ref_path = refs_dir / name

        if not ref_path.exists() or not ref_path.is_file():
            self._json_response({"error": f"reference not found: {name}"}, 404)
            return

        try:
            content = ref_path.read_text()
            self._json_response({
                "name": name.replace(".md", ""),
                "content": content,
            })
        except OSError as exc:
            self._json_response({"error": str(exc)}, 500)

    def _serve_srs_cards(self) -> None:
        """Serve SRS cards with due card filtering."""
        srs_path = _DATA_DIR / "srs_cards.json"
        if not srs_path.exists():
            self._json_response({"cards": [], "due_count": 0})
            return

        try:
            cards = json.loads(srs_path.read_text())
            due_cards = _filter_due_srs_cards(cards)
            self._json_response(
                {
                    "cards": cards,
                    "due_count": len(due_cards),
                    "total_count": len(cards),
                }
            )
        except (json.JSONDecodeError, KeyError):
            self._json_response({"cards": [], "due_count": 0, "total_count": 0})

    def _serve_curriculum(self) -> None:
        """Serve learning progress data enriched with curriculum context."""
        progress_path = _DATA_DIR / "progress.json"
        if not progress_path.exists():
            self._json_response({"error": "Progress file not found"}, 404)
            return

        try:
            progress = json.loads(progress_path.read_text())
            current_phase = progress.get("current_phase", 1)
            current_lesson = progress.get("current_lesson", "1.1")
            estimated_elo = progress.get("estimated_elo", 0)

            # Enrich with curriculum context
            phase_names = {
                1: "Foundation",
                2: "Tactical Basics",
                3: "Intermediate",
            }

            lesson_titles = {
                "1.1": "Board Setup & Piece Movement",
                "1.2": "Check & Checkmate",
                "1.3": "Piece Values",
                "1.4": "One-Move Tactics",
                "1.5": "Checkmate Patterns",
                "1.6": "Opening Principles",
                "2.1": "Knight Forks",
                "2.2": "Queen & Rook Forks",
                "2.3": "Pins",
                "2.4": "Skewers & Discovered Attacks",
                "2.5": "Pawn Structure",
                "2.6": "Opening Systems",
                "2.7": "Fundamental Endgames",
                "3.1": "Positional Principles",
                "3.2": "Piece Activity",
                "3.3": "Advanced Tactics",
                "3.4": "Rook Endgames",
                "3.5": "Opening Repertoire",
                "3.6": "Endgame Conversion",
                "3.7": "Strategic Planning",
            }

            phase_milestones = {1: 600, 2: 1000, 3: 1500}

            # Calculate progress toward next milestone
            next_milestone_elo = phase_milestones.get(current_phase, 1500)
            current_milestone_elo = phase_milestones.get(current_phase - 1, 0)
            milestone_range = next_milestone_elo - current_milestone_elo
            progress_in_range = max(
                0, min(estimated_elo, next_milestone_elo) - current_milestone_elo
            )
            progress_pct = (
                int((progress_in_range / milestone_range * 100))
                if milestone_range > 0
                else 0
            )

            # Build enriched response
            enriched_data = {
                **progress,
                "phase_name": phase_names.get(current_phase, "Unknown"),
                "lesson_title": lesson_titles.get(current_lesson, "Unknown"),
                "next_milestone_elo": next_milestone_elo,
                "progress_pct": progress_pct,
            }

            self._json_response(enriched_data)
        except (json.JSONDecodeError, KeyError) as exc:
            self._json_response({"error": str(exc)}, 500)

    def _serve_puzzles(self) -> None:
        """Serve puzzles from the puzzles directory with optional filtering.

        Query parameters:
        - motif: Filter by motif (e.g., "forks", "pins", "back-rank", etc.)
        - mode: "sorted" (default, by difficulty ascending) or "interleaved" (random mix)
        - count: Number of puzzles to return (default: 10, max: 50)
        - min_difficulty: Minimum difficulty rating filter
        - max_difficulty: Maximum difficulty rating filter
        """
        # Parse query parameters
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = {}
        for pair in query.split("&"):
            if "=" in pair:
                key, value = pair.split("=", 1)
                params[key] = value

        motif = params.get("motif", "")
        mode = params.get("mode", "sorted")
        count = min(int(params.get("count", 10)), 50)  # Max 50
        min_difficulty = int(params.get("min_difficulty", 0))
        max_difficulty = int(params.get("max_difficulty", 3000))

        # Load puzzle files
        all_puzzles = []
        if not _PUZZLES_DIR.exists():
            self._json_response({"puzzles": [], "total": 0, "mode": mode})
            return

        # If motif specified, load only that file
        if motif:
            motif_file = _PUZZLES_DIR / f"{motif}.json"
            if motif_file.exists():
                try:
                    puzzles = json.loads(motif_file.read_text())
                    if isinstance(puzzles, list):
                        all_puzzles = puzzles
                except (json.JSONDecodeError, OSError):
                    pass
        else:
            # Load all puzzle files for interleaved mode
            for puzzle_file in _PUZZLES_DIR.glob("*.json"):
                try:
                    puzzles = json.loads(puzzle_file.read_text())
                    if isinstance(puzzles, list):
                        all_puzzles.extend(puzzles)
                except (json.JSONDecodeError, OSError):
                    continue

        # Filter by difficulty range
        filtered_puzzles = []
        for puzzle in all_puzzles:
            rating = puzzle.get("difficulty_rating", 0)
            if min_difficulty <= rating <= max_difficulty:
                filtered_puzzles.append(puzzle)

        # Apply mode logic
        if mode == "interleaved":
            # Random mix from all motifs
            random.shuffle(filtered_puzzles)
            selected_puzzles = filtered_puzzles[:count]
        else:  # mode == "sorted"
            # Sort by difficulty_rating ascending
            filtered_puzzles.sort(key=lambda p: p.get("difficulty_rating", 0))
            selected_puzzles = filtered_puzzles[:count]

        # Build response puzzles with SAN-converted solution moves
        response_puzzles = []
        for puzzle in selected_puzzles:
            # Convert UCI solution moves to SAN for frontend matching
            fen = puzzle.get("fen", "")
            uci_moves = puzzle.get("solution_moves", [])
            san_solutions = _convert_solution_to_san(fen, uci_moves)
            if san_solutions is None:
                # Corrupt puzzle data (illegal move or bad FEN) — skip it
                continue

            response_puzzle = {
                "fen": fen,
                "solution_moves": san_solutions,
                "motif": puzzle.get("motif"),
                "difficulty": puzzle.get("difficulty"),
                "difficulty_rating": puzzle.get("difficulty_rating"),
                "explanation": puzzle.get("explanation"),
            }
            response_puzzles.append(response_puzzle)

        # Build response
        response = {
            "puzzles": response_puzzles,
            "total": len(all_puzzles),
            "mode": mode,
        }

        self._json_response(response)

    def _serve_mistakes(self) -> None:
        """Serve aggregated mistake cards + stats mined from saved games.

        Each card is a replayable "find the best move" position built from a
        move annotation (inaccuracy/mistake/blunder) in a saved game.

        Query parameters:
        - game_id: Only include mistakes from this game (optional)
        - limit: Max cards to return (default 30, max 100)
        """
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = {}
        for pair in query.split("&"):
            if "=" in pair:
                key, value = pair.split("=", 1)
                params[key] = value

        game_filter = params.get("game_id", "")
        try:
            limit = min(int(params.get("limit", 30)), 100)
        except ValueError:
            limit = 30

        self._json_response(self._mistakes_data(game_filter, limit))

    def _mistakes_data(self, game_filter: str = "", limit: int = 100) -> dict:
        """Mistake cards (worst first) and stats from all saved games."""
        classification_rank = {"blunder": 0, "mistake": 1, "inaccuracy": 2}
        cards = []
        totals = {"blunder": 0, "mistake": 0, "inaccuracy": 0}
        phase_stats: dict[str, dict] = {}
        games_analyzed = 0
        player_moves_total = 0

        if _GAMES_DIR.exists():
            for game_file in sorted(
                [*_GAMES_DIR.glob("*.json"), *_GAMES_DIR.glob("closed/*.json")]
            ):
                try:
                    state = json.loads(game_file.read_text())
                except (json.JSONDecodeError, OSError):
                    continue
                if not isinstance(state, dict):
                    continue
                game_id = state.get("game_id", game_file.stem)
                if game_filter and game_id != game_filter:
                    continue
                games_analyzed += 1

                annotations = state.get("move_annotations", [])
                move_list = state.get("move_list", [])
                player_moves_total += len(annotations)

                # Reconstruct "position before ply p" by replay: fen_history
                # is appended once per /api/move call (after the engine's
                # reply), so indexing it by ply drifts — replaying move_list
                # is the only reliable mapping.
                fen_before_by_ply: dict[int, str] = {}
                replay_ok = True
                replay_board = chess.Board()
                for i, san in enumerate(move_list):
                    fen_before_by_ply[i] = replay_board.fen()
                    try:
                        replay_board.push_san(san)
                    except ValueError:
                        replay_ok = False
                        break

                try:
                    modified = time.strftime(
                        "%Y-%m-%d %H:%M", time.localtime(game_file.stat().st_mtime)
                    )
                except OSError:
                    modified = ""

                for ann in annotations:
                    if not isinstance(ann, dict):
                        continue
                    classification = ann.get("classification")
                    if classification not in classification_rank:
                        continue
                    totals[classification] += 1

                    ply = ann.get("ply")
                    cp_loss = ann.get("cp_loss", 0) or 0
                    fen_before = (
                        fen_before_by_ply.get(ply)
                        if isinstance(ply, int) and replay_ok
                        else None
                    )
                    phase = (
                        _phase_from_fen(fen_before, ply)
                        if fen_before and isinstance(ply, int)
                        else "middlegame"
                    )
                    stats = phase_stats.setdefault(
                        phase, {"count": 0, "cp_loss_sum": 0}
                    )
                    stats["count"] += 1
                    stats["cp_loss_sum"] += cp_loss

                    # Training cards need a reconstructable position and a
                    # known better move; skip corrupt/incomplete annotations.
                    best_move = ann.get("best_move")
                    move_played = ann.get("move")
                    if (
                        not fen_before
                        or not best_move
                        or not move_played
                        or best_move == move_played
                        or cp_loss < 80
                    ):
                        continue

                    cards.append(
                        {
                            "game_id": game_id,
                            "game_number": state.get("game_number", 1),
                            "date": modified,
                            "ply": ply,
                            "move_number": (ply // 2 + 1) if isinstance(ply, int) else 0,
                            "phase": phase,
                            "fen": fen_before,
                            "move_played": move_played,
                            "best_move": best_move,
                            "cp_loss": cp_loss,
                            "classification": classification,
                            "result": state.get("result"),
                        }
                    )

        # Worst first: blunders before mistakes, biggest losses on top
        cards.sort(
            key=lambda c: (
                classification_rank.get(c["classification"], 9),
                -c["cp_loss"],
            )
        )

        phases = {
            phase: {
                "count": s["count"],
                "avg_cp_loss": round(s["cp_loss_sum"] / s["count"]) if s["count"] else 0,
            }
            for phase, s in phase_stats.items()
        }
        focus = None
        if phase_stats:
            worst_phase = max(
                phase_stats, key=lambda p: phase_stats[p]["cp_loss_sum"]
            )
            focus = worst_phase

        return {
            "stats": {
                "games_analyzed": games_analyzed,
                "player_moves": player_moves_total,
                "totals": totals,
                "phases": phases,
                "focus": focus,
            },
            "cards": cards[:limit],
        }

    def do_DELETE(self) -> None:
        if self._reject_foreign_request():
            return
        # Extract game_id from path like /api/game/{game_id}
        if self.path.startswith("/api/game/"):
            game_id = self.path.split("/")[-1]
            self._handle_delete_game(game_id)
        else:
            self.send_error(404)

    def log_message(self, format: str, *args: object) -> None:
        # Silence per-request logs; only show startup message
        pass


class ThreadedHTTPServer(http.server.ThreadingHTTPServer):
    """Threaded server to handle SSE connections without blocking other requests."""

    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser(description="Chess Rocket Dashboard Server")
    parser.add_argument("--port", type=int, default=8088, help="Port (default: 8088)")
    args = parser.parse_args()

    _sync_progress()
    server = ThreadedHTTPServer(("127.0.0.1", args.port), DashboardHandler)
    print(f"Chess Rocket Dashboard: http://localhost:{args.port}")
    print(f"  SSE stream: http://localhost:{args.port}/api/game/stream")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        from scripts.engine import close_all_engines

        server.server_close()
        close_all_engines()


if __name__ == "__main__":
    main()
