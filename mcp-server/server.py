"""MCP server for Chess Speedrun Learning System.

Exposes Stockfish chess tools to Claude Code via FastMCP.
Games are stored in memory keyed by UUID. Board state is synced
to data/current_game.json after every move for dashboard consumption.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

# Add project root and mcp-server dir to path for imports
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_MCP_SERVER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(_MCP_SERVER_DIR))

import chess
import chess.pgn
from mcp.server.fastmcp import FastMCP

from scripts.engine import ChessEngine
from scripts.models import GameState, MoveEvaluation
from scripts.openings import OpeningsDB
from scripts.srs import SRSManager

from openings_tools import register_openings_tools  # noqa: E402
from response_schemas import (  # noqa: E402
    minify_analysis,
    minify_game_state,
    minify_move_evaluation,
    minify_save_session,
)

mcp = FastMCP("chess-speedrun")

# In-memory game store: game_id -> {engine, board, metadata}
_games: dict[str, dict] = {}

_DATA_DIR = Path(os.environ.get("CHESS_ROCKET_DATA_DIR") or _PROJECT_ROOT / "data")

# Opening recognition (graceful degradation if DB not built)
_openings_db = OpeningsDB()

register_openings_tools(mcp, _games, _DATA_DIR, _PROJECT_ROOT)


_PIECE_VALUES = {
    chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3,
    chess.ROOK: 5, chess.QUEEN: 9,
}

_PIECE_SYMBOLS = {
    chess.PAWN: "P", chess.KNIGHT: "N", chess.BISHOP: "B",
    chess.ROOK: "R", chess.QUEEN: "Q",
}

_STARTING_PIECES = {
    "white": ["P"] * 8 + ["N"] * 2 + ["B"] * 2 + ["R"] * 2 + ["Q"],
    "black": ["P"] * 8 + ["N"] * 2 + ["B"] * 2 + ["R"] * 2 + ["Q"],
}


def _count_material(board: chess.Board) -> dict:
    """Count material value for each side (excludes kings)."""
    material = {"white": 0, "black": 0}
    for sq in chess.SQUARES:
        piece = board.piece_at(sq)
        if piece and piece.piece_type != chess.KING:
            color = "white" if piece.color == chess.WHITE else "black"
            material[color] += _PIECE_VALUES.get(piece.piece_type, 0)
    return material


def _get_captured_pieces(board: chess.Board) -> dict:
    """Determine captured pieces by diffing current board vs starting set."""
    current = {"white": [], "black": []}
    for sq in chess.SQUARES:
        piece = board.piece_at(sq)
        if piece and piece.piece_type != chess.KING:
            color = "white" if piece.color == chess.WHITE else "black"
            symbol = _PIECE_SYMBOLS.get(piece.piece_type, "?")
            current[color].append(symbol)

    captured = {"white": [], "black": []}
    for color in ("white", "black"):
        remaining = list(current[color])
        for p in _STARTING_PIECES[color]:
            if p in remaining:
                remaining.remove(p)
            else:
                # This piece was captured — attribute to opposing side
                opponent = "black" if color == "white" else "white"
                captured[opponent].append(p)
    return captured


def _build_move_annotations(game: dict) -> list[dict]:
    """Build move annotation list from stored move_evals.

    Includes best_move and best_arrow (from/to squares of the engine's
    recommended move) so the dashboard can draw arrows for suboptimal plays.
    The board is replayed from the starting position so that SAN-to-move
    conversion is accurate at each ply.
    """
    annotations = []
    move_evals = game.get("move_evals", [])
    if not move_evals:
        return annotations

    board: chess.Board = game["board"]
    starting_fen = game["starting_fen"]

    # Replay from start to build a per-ply board map
    replay = chess.Board(starting_fen)
    ply_boards: list[chess.Board] = [replay.copy()]
    for m in board.move_stack:
        replay.push(m)
        ply_boards.append(replay.copy())

    for ev in move_evals:
        ply = ev.get("ply", 0)
        best_move_san = ev.get("best_move_san", "")
        cp_loss = ev.get("cp_loss", 0)
        move_san = ev.get("move_san", "")

        best_arrow = None
        if best_move_san and ply < len(ply_boards):
            try:
                ply_board = ply_boards[ply]
                best_chess_move = ply_board.parse_san(best_move_san)
                best_arrow = {
                    "from": chess.square_name(best_chess_move.from_square),
                    "to": chess.square_name(best_chess_move.to_square),
                }
            except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
                pass

        annotations.append({
            "move": move_san,
            "classification": ev.get("classification", ""),
            "cp_loss": cp_loss,
            "ply": ply,
            "color": ev.get("color", "white"),
            "best_move": best_move_san,
            "best_arrow": best_arrow,
        })
    return annotations


def _build_game_state(game_id: str, game: dict) -> dict:
    """Build a GameState dict from the in-memory game record.

    Args:
        game_id: UUID of the game.
        game: Internal game record with engine, board, metadata.

    Returns:
        Dict representation of GameState.
    """
    board: chess.Board = game["board"]
    move_list = []
    temp = chess.Board(game["starting_fen"])
    for m in board.move_stack:
        move_list.append(temp.san(m))
        temp.push(m)

    last_move = None
    last_move_san = None
    if board.move_stack:
        last_uci = board.move_stack[-1]
        last_move = last_uci.uci()
        temp2 = board.copy()
        temp2.pop()
        last_move_san = temp2.san(last_uci)

    legal_moves = [board.san(m) for m in board.legal_moves]

    result = None
    if board.is_game_over():
        result = board.result()

    # Identify current opening from move sequence (trie lookup, O(d))
    current_opening = None
    uci_moves = [m.uci() for m in board.move_stack]
    if uci_moves:
        match = _openings_db.identify_opening(uci_moves)
        if match is not None:
            current_opening = {
                "eco": match["eco"],
                "name": match["name"],
                "family": match["family"],
                "moves_matched": match["moves_matched"],
            }

    # last_move_from / last_move_to: from/to squares of the last move
    last_move_from = None
    last_move_to = None
    if board.move_stack:
        last = board.move_stack[-1]
        last_move_from = chess.square_name(last.from_square)
        last_move_to = chess.square_name(last.to_square)

    # king_in_check_square: square of the king currently in check (if any)
    king_in_check_square = None
    if board.is_check():
        king_sq = board.king(board.turn)
        if king_sq is not None:
            king_in_check_square = chess.square_name(king_sq)

    # fen_history: FEN after each position (starting position + after each move)
    fen_history = []
    hist_board = chess.Board(game["starting_fen"])
    fen_history.append(hist_board.fen())
    for m in board.move_stack:
        hist_board.push(m)
        fen_history.append(hist_board.fen())

    state = GameState(
        game_id=game_id,
        fen=board.fen(),
        board_display=str(board),
        move_list=move_list,
        last_move=last_move,
        last_move_san=last_move_san,
        eval_score=game.get("eval_score"),
        player_color=game["player_color"],
        target_elo=game["target_elo"],
        is_game_over=board.is_game_over(),
        result=result,
        legal_moves=legal_moves,
        accuracy=game.get("accuracy", {"white": 0.0, "black": 0.0}),
        session_number=game.get("session_number", 1),
        streak=game.get("streak", 0),
        lesson_name=game.get("lesson_name", ""),
        current_opening=current_opening,
        material=_count_material(board),
        captured_pieces=_get_captured_pieces(board),
        is_check=board.is_check(),
        is_checkmate=board.is_checkmate(),
        is_stalemate=board.is_stalemate(),
        move_annotations=_build_move_annotations(game),
        last_move_from=last_move_from,
        last_move_to=last_move_to,
        king_in_check_square=king_in_check_square,
        fen_history=fen_history,
        coaching_tip=game.get("coaching_tip"),
    )
    return asdict(state)


def _sync_game_json(game_state: dict) -> None:
    """Write game state to data/current_game.json atomically.

    Uses temp file + os.replace() for atomic write.

    Args:
        game_state: GameState dict to persist.
    """
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    target = _DATA_DIR / "current_game.json"
    tmp = _DATA_DIR / "current_game.tmp"
    tmp.write_text(
        json.dumps(game_state, indent=2, default=str, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, target)


def _auto_save_pgn(game_id: str, game: dict) -> None:
    """Auto-save PGN file when a game ends.

    Builds PGN from the board's move stack and writes it atomically
    to data/games/. Includes player and engine Elo in headers.

    Args:
        game_id: UUID of the game.
        game: Internal game record.
    """
    board: chess.Board = game["board"]
    pgn_game = chess.pgn.Game()

    # Set up the game from starting FEN if not standard
    starting_fen = game["starting_fen"]
    if starting_fen != chess.STARTING_FEN:
        pgn_game.setup(chess.Board(starting_fen))

    # Read player Elo from progress.json
    player_elo = "unknown"
    progress_path = _DATA_DIR / "progress.json"
    try:
        if progress_path.exists():
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
            player_elo = str(progress.get("current_elo", progress.get("estimated_elo", "unknown")))
    except (json.JSONDecodeError, OSError):
        pass

    target_elo = game["target_elo"]
    player_color = game["player_color"]

    # PGN headers
    now = datetime.now(timezone.utc)
    pgn_game.headers["Event"] = "Chess Speedrun"
    pgn_game.headers["Site"] = "Chess Rocket"
    pgn_game.headers["Date"] = now.strftime("%Y.%m.%d")
    pgn_game.headers["White"] = (
        f"Player (Elo {player_elo})" if player_color == "white"
        else f"Stockfish (Elo {target_elo})"
    )
    pgn_game.headers["Black"] = (
        f"Player (Elo {player_elo})" if player_color == "black"
        else f"Stockfish (Elo {target_elo})"
    )
    if board.is_game_over():
        pgn_game.headers["Result"] = board.result()

    # Replay moves into PGN
    node = pgn_game
    for m in board.move_stack:
        node = node.add_variation(m)

    # Write atomically to data/games/
    games_dir = _DATA_DIR / "games"
    games_dir.mkdir(parents=True, exist_ok=True)
    timestamp = now.strftime("%Y%m%d_%H%M%S")
    filename = f"game_{timestamp}_{game_id[:8]}.pgn"
    target = games_dir / filename
    tmp = games_dir / f"{filename}.tmp"
    tmp.write_text(str(pgn_game) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def _get_game(game_id: str) -> dict | None:
    """Look up a game by ID.

    Args:
        game_id: UUID string.

    Returns:
        Game record dict or None if not found.
    """
    return _games.get(game_id)


def _recompute_accuracy(game: dict) -> None:
    """Recompute accuracy percentages from stored move evaluations.

    Updates game['accuracy'] dict with per-color accuracy based on
    the proportion of moves with cp_loss <= 30 (great or best).

    Args:
        game: Internal game record with 'move_evals' list.
    """
    move_evals = game.get("move_evals", [])
    counts = {"white": 0, "black": 0}
    good = {"white": 0, "black": 0}

    for ev in move_evals:
        color = ev.get("color", "white")
        counts[color] += 1
        if ev.get("cp_loss", 999) <= 30:
            good[color] += 1

    accuracy = {}
    for color in ("white", "black"):
        if counts[color] > 0:
            accuracy[color] = round(good[color] / counts[color] * 100, 1)
        else:
            accuracy[color] = 0.0

    game["accuracy"] = accuracy


# ---------------------------------------------------------------------------
# US-004: Core game tools
# ---------------------------------------------------------------------------


@mcp.tool()
def new_game(
    target_elo: int = 800,
    player_color: str = "white",
    starting_fen: str | None = None,
) -> dict:
    """Start a new chess game against Stockfish.

    Args:
        target_elo: Engine strength (100-3500). Default 800.
        player_color: 'white' or 'black'. Default 'white'.
        starting_fen: Optional custom starting position FEN.

    Returns:
        GameState dict with initial board position.
    """
    game_id = str(uuid.uuid4())

    fen = starting_fen or chess.STARTING_FEN
    try:
        board = chess.Board(fen)
        if not board.is_valid():
            return {"error": f"Invalid FEN position: {fen}"}
    except ValueError as exc:
        return {"error": f"Invalid FEN: {exc}"}

    # Started only for a valid position: a leaked engine keeps the process alive.
    engine = ChessEngine()
    engine.set_difficulty(target_elo)

    game = {
        "engine": engine,
        "board": board,
        "player_color": player_color,
        "target_elo": target_elo,
        "starting_fen": fen,
        "eval_score": None,
        "accuracy": {"white": 0.0, "black": 0.0},
        "session_number": 1,
        "streak": 0,
        "lesson_name": "",
        "move_evals": [],
    }
    _games[game_id] = game

    state = _build_game_state(game_id, game)
    _sync_game_json(state)
    return minify_game_state(state)


@mcp.tool()
def get_board(game_id: str) -> dict:
    """Get the current board state for a game.

    Args:
        game_id: UUID of the game.

    Returns:
        GameState dict with current position, legal moves, and metadata.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    return minify_game_state(_build_game_state(game_id, game))


@mcp.tool()
def make_move(game_id: str, move: str) -> dict:
    """Make a player move in SAN notation.

    Args:
        game_id: UUID of the game.
        move: Move in SAN notation (e.g., 'e4', 'Nf3', 'O-O').

    Returns:
        Updated GameState dict after the move.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if board.is_game_over():
        return {"error": f"Game is already over. Result: {board.result()}"}

    try:
        chess_move = board.parse_san(move)
    except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
        legal = [board.san(m) for m in board.legal_moves]
        return {"error": f"Illegal move: {move}. Legal moves: {legal}"}

    if chess_move not in board.legal_moves:
        legal = [board.san(m) for m in board.legal_moves]
        return {"error": f"Illegal move: {move}. Legal moves: {legal}"}

    board.push(chess_move)

    if board.is_game_over():
        _auto_save_pgn(game_id, game)

    state = _build_game_state(game_id, game)
    _sync_game_json(state)
    return minify_game_state(state)


@mcp.tool()
def engine_move(game_id: str) -> dict:
    """Have the engine make its move.

    Args:
        game_id: UUID of the game.

    Returns:
        Updated GameState dict after the engine's move.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if board.is_game_over():
        return {"error": f"Game is already over. Result: {board.result()}"}

    engine: ChessEngine = game["engine"]
    chess_move = engine.get_engine_move(board)
    board.push(chess_move)

    if board.is_game_over():
        _auto_save_pgn(game_id, game)

    state = _build_game_state(game_id, game)
    _sync_game_json(state)
    return minify_game_state(state)


# ---------------------------------------------------------------------------
# US-005: Analysis tools
# ---------------------------------------------------------------------------


@mcp.tool()
def analyze_position(
    fen: str,
    depth: int = 20,
    multipv: int = 3,
) -> dict:
    """Analyze any chess position at full strength.

    Does not require an active game. Creates a temporary engine for analysis.

    Args:
        fen: FEN string of the position to analyze.
        depth: Analysis depth (default 20).
        multipv: Number of principal variations (default 3).

    Returns:
        Dict with fen, depth, and lines (each with rank, score_cp, moves, mate_in).
    """
    try:
        board = chess.Board(fen)
        if not board.is_valid():
            return {"error": f"Invalid FEN position: {fen}"}
    except ValueError as exc:
        return {"error": f"Invalid FEN: {exc}"}

    engine = ChessEngine()
    try:
        raw_lines = engine.analyze_position(board, depth=depth, multipv=multipv)
        lines = []
        for i, line in enumerate(raw_lines, 1):
            lines.append({
                "rank": i,
                "score_cp": line["score_cp"],
                "moves": line["pv"],
                "mate_in": line["mate"],
            })
        return minify_analysis({"fen": fen, "depth": depth, "lines": lines})
    finally:
        engine.close()


@mcp.tool()
def evaluate_move(game_id: str, move: str) -> dict:
    """Evaluate a move's quality without making it.

    Args:
        game_id: UUID of the game.
        move: Move in SAN notation to evaluate.

    Returns:
        MoveEvaluation dict with cp_loss, classification, best_move, etc.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if board.is_game_over():
        return {"error": f"Game is already over. Result: {board.result()}"}

    try:
        chess_move = board.parse_san(move)
    except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
        legal = [board.san(m) for m in board.legal_moves]
        return {"error": f"Illegal move: {move}. Legal moves: {legal}"}

    engine: ChessEngine = game["engine"]
    evaluation = engine.evaluate_move(board, chess_move)

    # Store evaluation for accuracy tracking
    color = "white" if board.turn == chess.WHITE else "black"
    ply = len(board.move_stack)
    eval_record = {
        "move_san": evaluation.move_san,
        "best_move_san": evaluation.best_move_san,
        "cp_loss": evaluation.cp_loss,
        "classification": evaluation.classification,
        "color": color,
        "ply": ply,
    }
    game.setdefault("move_evals", []).append(eval_record)

    # Recompute accuracy and sync to TUI
    _recompute_accuracy(game)
    state = _build_game_state(game_id, game)
    _sync_game_json(state)

    return minify_move_evaluation(asdict(evaluation))


@mcp.tool()
def send_tip(game_id: str, message: str, tip_type: str = "teach") -> dict:
    """Send a coaching tip to the dashboard for the student.

    Displays a message in the dashboard Coach panel alongside the board.
    Use this to surface teaching explanations, praise, warnings, and
    corrections visually in the browser.

    Args:
        game_id: UUID of the game.
        message: Coaching message to display (supports basic formatting).
        tip_type: One of 'teach' (explanation), 'praise' (positive reinforcement),
                  'warn' (alert about a threat), 'correct' (showing the right move),
                  'info' (general information). Defaults to 'teach'.

    Returns:
        Dict with ok status.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    valid_types = {"teach", "praise", "warn", "correct", "info"}
    if tip_type not in valid_types:
        return {"error": f"Invalid tip_type: {tip_type}. Must be one of {valid_types}"}

    game["coaching_tip"] = {"message": message, "type": tip_type, "source": "mcp"}

    state = _build_game_state(game_id, game)
    _sync_game_json(state)

    return {"ok": True, "tip_type": tip_type}


@mcp.tool()
def set_difficulty(game_id: str, target_elo: int) -> dict:
    """Change engine difficulty mid-game.

    Args:
        game_id: UUID of the game.
        target_elo: New target Elo (clamped to 100-3500).

    Returns:
        Confirmation dict with new difficulty settings.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    clamped_elo = max(100, min(3500, target_elo))
    engine: ChessEngine = game["engine"]
    engine.set_difficulty(clamped_elo)
    game["target_elo"] = clamped_elo

    return {
        "game_id": game_id,
        "target_elo": clamped_elo,
        "message": f"Difficulty set to Elo {clamped_elo}",
    }


# ---------------------------------------------------------------------------
# US-006: Utility tools
# ---------------------------------------------------------------------------


@mcp.tool()
def get_game_pgn(game_id: str) -> dict:
    """Export game as PGN string.

    Args:
        game_id: UUID of the game.

    Returns:
        Dict with pgn string.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]
    pgn_game = chess.pgn.Game()

    # Set headers
    pgn_game.headers["Event"] = "Chess Speedrun"
    pgn_game.headers["White"] = (
        "Player" if game["player_color"] == "white" else f"Stockfish (Elo {game['target_elo']})"
    )
    pgn_game.headers["Black"] = (
        "Player" if game["player_color"] == "black" else f"Stockfish (Elo {game['target_elo']})"
    )

    if board.is_game_over():
        pgn_game.headers["Result"] = board.result()

    # Replay moves into PGN
    node = pgn_game
    temp = chess.Board(game["starting_fen"])
    for m in board.move_stack:
        node = node.add_variation(m)
        temp.push(m)

    return {"pgn": str(pgn_game)}


@mcp.tool()
def get_legal_moves(game_id: str, square: str | None = None) -> dict:
    """List legal moves, optionally filtered by source square.

    Args:
        game_id: UUID of the game.
        square: Optional square name (e.g., 'e2') to filter moves from.

    Returns:
        Dict with list of legal moves in SAN notation.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if square is not None:
        try:
            sq = chess.parse_square(square)
        except ValueError:
            return {"error": f"Invalid square: {square}"}

        moves = [
            board.san(m) for m in board.legal_moves if m.from_square == sq
        ]
    else:
        moves = [board.san(m) for m in board.legal_moves]

    return {"game_id": game_id, "square": square, "legal_moves": moves}


@mcp.tool()
def undo_move(game_id: str) -> dict:
    """Undo the last move. If last two were player+engine, undoes both.

    Args:
        game_id: UUID of the game.

    Returns:
        Updated GameState dict after undo.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if not board.move_stack:
        return {"error": "No moves to undo"}

    # Undo last move
    board.pop()

    # If there's still a move and it's now the opponent's turn
    # (meaning we undid one of a pair), undo the second too
    # so the player is back on their turn
    player_is_white = game["player_color"] == "white"
    player_turn = chess.WHITE if player_is_white else chess.BLACK
    if board.move_stack and board.turn != player_turn:
        board.pop()

    # Filter out move evals that are no longer valid after undo
    current_ply = len(board.move_stack)
    move_evals = game.get("move_evals", [])
    game["move_evals"] = [ev for ev in move_evals if ev.get("ply", 0) < current_ply]
    _recompute_accuracy(game)

    state = _build_game_state(game_id, game)
    _sync_game_json(state)
    return minify_game_state(state)


@mcp.tool()
def set_position(fen: str) -> dict:
    """Create a new game from a custom FEN position.

    Useful for puzzle training. Engine defaults to full strength.

    Args:
        fen: FEN string for the position.

    Returns:
        GameState dict for the new game.
    """
    try:
        board = chess.Board(fen)
        if not board.is_valid():
            return {"error": f"Invalid FEN position: {fen}"}
    except ValueError as exc:
        return {"error": f"Invalid FEN: {exc}"}

    game_id = str(uuid.uuid4())
    engine = ChessEngine()
    # Full strength for puzzle/analysis mode
    engine.set_difficulty(3000)

    player_color = "white" if board.turn == chess.WHITE else "black"

    game = {
        "engine": engine,
        "board": board,
        "player_color": player_color,
        "target_elo": 3000,
        "starting_fen": fen,
        "eval_score": None,
        "accuracy": {"white": 0.0, "black": 0.0},
        "session_number": 1,
        "streak": 0,
        "lesson_name": "",
        "move_evals": [],
    }
    _games[game_id] = game

    state = _build_game_state(game_id, game)
    _sync_game_json(state)
    return minify_game_state(state)


@mcp.tool()
def srs_add_card(
    game_id: str,
    move: str,
    explanation: str = "",
) -> dict:
    """Save current position as an SRS mistake card.

    Used by the tutor to record mistakes for spaced repetition review.

    Args:
        game_id: UUID of the game.
        move: The player's move that was a mistake (SAN).
        explanation: Why the best move is better.

    Returns:
        The newly created SRS card dict.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    # Evaluate the move to get classification info
    try:
        chess_move = board.parse_san(move)
    except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
        return {"error": f"Invalid move: {move}"}

    engine: ChessEngine = game["engine"]
    evaluation = engine.evaluate_move(board, chess_move)

    srs = SRSManager(str(_DATA_DIR / "srs_cards.json"))
    card = srs.add_card(
        fen=board.fen(),
        player_move=evaluation.move_san,
        best_move=evaluation.best_move_san,
        cp_loss=evaluation.cp_loss,
        classification=evaluation.classification,
        motif=evaluation.tactical_motif,
        explanation=explanation,
    )
    return card


# ---------------------------------------------------------------------------
# US-015: save_session tool
# ---------------------------------------------------------------------------


@mcp.tool()
def save_session(
    game_id: str,
    estimated_elo: int | None = None,
    accuracy_pct: float | None = None,
    lesson_name: str = "",
    areas_for_improvement: list[str] | None = None,
    summary: str = "",
) -> dict:
    """Persist all session data (progress update + session log) in one call.

    Args:
        game_id: UUID of the game.
        estimated_elo: Updated Elo estimate for the player (or None to keep existing).
        accuracy_pct: Player accuracy percentage for this game.
        lesson_name: Name of the lesson/topic covered.
        areas_for_improvement: List of areas the player should work on.
        summary: Free-text summary of the session.

    Returns:
        Dict with message, session_id, session_file, and updated progress.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    # Load existing progress or defaults
    progress_path = _DATA_DIR / "progress.json"
    defaults = {
        "current_elo": 400,
        "estimated_elo": 400,
        "sessions_completed": 0,
        "streak": 0,
        "total_games": 0,
        "accuracy_history": [],
        "areas_for_improvement": [],
        "last_session": None,
    }
    try:
        if progress_path.exists():
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
            for k, v in defaults.items():
                progress.setdefault(k, v)
        else:
            progress = dict(defaults)
    except (json.JSONDecodeError, OSError):
        progress = dict(defaults)

    # Auto-compute accuracy_pct from stored move evals if not provided
    if accuracy_pct is None:
        move_evals = game.get("move_evals", [])
        player_color = game["player_color"]
        player_evals = [ev for ev in move_evals if ev.get("color") == player_color]
        if player_evals:
            good_moves = sum(1 for ev in player_evals if ev.get("cp_loss", 999) <= 30)
            accuracy_pct = round(good_moves / len(player_evals) * 100, 1)

    # Update progress
    if estimated_elo is not None:
        progress["current_elo"] = estimated_elo
        progress["estimated_elo"] = estimated_elo
    progress["sessions_completed"] += 1
    progress["streak"] += 1
    # The dashboard may have counted this finished game already.
    recorded = progress.get("recorded_games")
    already_counted = isinstance(recorded, list) and game_id in recorded
    if not already_counted:
        progress["total_games"] += 1
        if isinstance(recorded, list):
            recorded.append(game_id)
    if accuracy_pct is not None and not already_counted:
        progress["accuracy_history"].append(accuracy_pct)
    now_iso = datetime.now(timezone.utc).isoformat()
    progress["last_session"] = now_iso
    if areas_for_improvement is not None:
        progress["areas_for_improvement"] = areas_for_improvement

    # Write progress atomically
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_progress = _DATA_DIR / "progress.json.tmp"
    tmp_progress.write_text(
        json.dumps(progress, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_progress, progress_path)

    # Build session log
    session_num = progress["sessions_completed"]
    session_id = f"session_{session_num:03d}"

    result = None
    if board.is_game_over():
        result = board.result()
    total_moves = len(board.move_stack)

    session_log = {
        "session_id": session_id,
        "game_id": game_id,
        "date": now_iso,
        "result": result,
        "player_color": game["player_color"],
        "target_elo": game["target_elo"],
        "estimated_elo": progress["estimated_elo"],
        "total_moves": total_moves,
        "accuracy_pct": accuracy_pct,
        "lesson_name": lesson_name,
        "areas_for_improvement": areas_for_improvement or [],
        "summary": summary,
    }

    # Write session log
    sessions_dir = _DATA_DIR / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_file = f"{session_id}.json"
    tmp_session = sessions_dir / f"{session_file}.tmp"
    tmp_session.write_text(
        json.dumps(session_log, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_session, sessions_dir / session_file)

    return minify_save_session({
        "message": f"Session {session_id} saved successfully",
        "session_id": session_id,
        "session_file": f"data/sessions/{session_file}",
        "progress": progress,
    })


# ---------------------------------------------------------------------------
# US-016: create_srs_cards_from_game tool
# ---------------------------------------------------------------------------


@mcp.tool()
def create_srs_cards_from_game(game_id: str, cp_threshold: int = 80) -> dict:
    """Batch-analyze a completed game and create SRS cards for significant mistakes.

    Replays the game, evaluates each player move at full strength (depth 20),
    and creates SRS cards for moves with cp_loss >= cp_threshold.

    Args:
        game_id: UUID of the completed game.
        cp_threshold: Minimum centipawn loss to create a card (default 80).

    Returns:
        Dict with game_id, total_player_moves, mistakes_found, cards_created,
        mistakes list, and card_ids.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if not board.is_game_over():
        return {"error": "Game is not over yet. Finish the game before creating SRS cards."}

    # No moves means nothing to analyze
    if not board.move_stack:
        return {
            "game_id": game_id,
            "total_player_moves": 0,
            "mistakes_found": 0,
            "cards_created": 0,
            "mistakes": [],
            "card_ids": [],
        }

    # Create fresh engine at full strength for analysis
    analysis_engine = ChessEngine()
    analysis_engine.set_difficulty(3000)

    player_color = game["player_color"]
    player_is_white = player_color == "white"

    replay_board = chess.Board(game["starting_fen"])
    srs = SRSManager(str(_DATA_DIR / "srs_cards.json"))

    mistakes = []
    card_ids = []
    total_player_moves = 0
    move_number = 0

    try:
        for move in board.move_stack:
            move_number += 1
            is_white_turn = replay_board.turn == chess.WHITE

            # Only evaluate player moves
            if is_white_turn == player_is_white:
                total_player_moves += 1
                evaluation = analysis_engine.evaluate_move(replay_board, move)

                if evaluation.cp_loss >= cp_threshold:
                    fen = replay_board.fen()
                    explanation = (
                        f"Move {move_number}: played {evaluation.move_san} "
                        f"(best: {evaluation.best_move_san}, cp_loss: {evaluation.cp_loss})"
                    )

                    card = srs.add_card(
                        fen=fen,
                        player_move=evaluation.move_san,
                        best_move=evaluation.best_move_san,
                        cp_loss=evaluation.cp_loss,
                        classification=evaluation.classification,
                        motif=evaluation.tactical_motif,
                        explanation=explanation,
                    )
                    mistakes.append({
                        "fen": fen,
                        "move_number": move_number,
                        "player_move": evaluation.move_san,
                        "best_move": evaluation.best_move_san,
                        "cp_loss": evaluation.cp_loss,
                        "classification": evaluation.classification,
                    })
                    card_ids.append(card["id"])

            replay_board.push(move)
    finally:
        analysis_engine.close()

    return {
        "game_id": game_id,
        "total_player_moves": total_player_moves,
        "mistakes_found": len(mistakes),
        "cards_created": len(card_ids),
        "mistakes": mistakes,
        "card_ids": card_ids,
    }


@mcp.tool()
def generate_puzzles_from_game(game_id: str, cp_threshold: int = 100) -> dict:
    """Generate puzzles from a completed game and append to puzzles/from-games.json.

    Replays the game, evaluates each player move at full strength,
    and creates puzzle positions for moves with cp_loss >= cp_threshold.

    Args:
        game_id: UUID of the completed game.
        cp_threshold: Minimum centipawn loss to create a puzzle (default 100).

    Returns:
        Dict with game_id, puzzles_found, puzzles_added, total_game_puzzles,
        puzzle_file.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]

    if not board.is_game_over():
        return {"error": "Game is not over yet. Finish the game first."}

    if not board.move_stack:
        return {
            "game_id": game_id,
            "puzzles_found": 0,
            "puzzles_added": 0,
            "total_game_puzzles": 0,
            "puzzle_file": "puzzles/from-games.json",
        }

    from scripts.motif_detector import detect_motif

    puzzles_dir = _PROJECT_ROOT / "puzzles"
    puzzles_dir.mkdir(parents=True, exist_ok=True)
    from_games_path = puzzles_dir / "from-games.json"

    # Load existing puzzles for deduplication
    existing_puzzles: list[dict] = []
    if from_games_path.exists():
        try:
            with open(from_games_path, encoding="utf-8") as f:
                existing_puzzles = json.load(f)
        except (json.JSONDecodeError, OSError):
            existing_puzzles = []

    existing_fens: set[str] = set()
    for p in existing_puzzles:
        fen_parts = p.get("fen", "").split()
        existing_fens.add(" ".join(fen_parts[:4]))

    # Create analysis engine at full strength
    analysis_engine = ChessEngine()
    analysis_engine.set_difficulty(3000)

    player_color = game["player_color"]
    player_is_white = player_color == "white"
    replay_board = chess.Board(game["starting_fen"])

    new_puzzles: list[dict] = []
    move_number = 0

    try:
        for move in board.move_stack:
            move_number += 1
            is_white_turn = replay_board.turn == chess.WHITE

            if is_white_turn == player_is_white and not replay_board.is_game_over():
                evaluation = analysis_engine.evaluate_move(replay_board, move)

                if evaluation.cp_loss >= cp_threshold:
                    fen = replay_board.fen()
                    norm = " ".join(fen.split()[:4])

                    if norm not in existing_fens:
                        best_move_obj = chess.Move.from_uci(
                            replay_board.parse_san(evaluation.best_move_san).uci()
                        )
                        motif = detect_motif(replay_board, best_move_obj)

                        # Check for checkmate
                        board_check = replay_board.copy()
                        board_check.push(best_move_obj)
                        if board_check.is_checkmate() and motif is None:
                            motif = "checkmate"

                        puzzle = {
                            "fen": fen,
                            "solution_moves": [best_move_obj.uci()],
                            "solution_san": [evaluation.best_move_san],
                            "motif": motif or "tactics",
                            "difficulty": (
                                "beginner" if evaluation.cp_loss > 300
                                else "intermediate" if evaluation.cp_loss > 150
                                else "advanced"
                            ),
                            "explanation": (
                                f"In your game, you played {evaluation.move_san} "
                                f"(cp_loss: {evaluation.cp_loss}). The best move was "
                                f"{evaluation.best_move_san}."
                            ),
                            "source": "game",
                            "move_number": move_number,
                        }
                        new_puzzles.append(puzzle)
                        existing_fens.add(norm)

            replay_board.push(move)
    finally:
        analysis_engine.close()

    # Append new puzzles and write atomically
    all_puzzles = existing_puzzles + new_puzzles
    import tempfile

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=str(puzzles_dir), suffix=".tmp",
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(all_puzzles, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, str(from_games_path))
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    return {
        "game_id": game_id,
        "puzzles_found": len(new_puzzles),
        "puzzles_added": len(new_puzzles),
        "total_game_puzzles": len(all_puzzles),
        "puzzle_file": "puzzles/from-games.json",
    }


@mcp.tool()
def srs_to_puzzles(min_cp_loss: int = 100) -> dict:
    """Export SRS mistake cards as validated puzzles for blunder board review.

    Filters SRS cards where cp_loss >= min_cp_loss and converts them
    to chess_rocket puzzle format with full validation.

    Args:
        min_cp_loss: Minimum centipawn loss to include (default 100).

    Returns:
        Dict with puzzles list, total_cards, exported_count, skipped_count.
    """
    srs = SRSManager(str(_DATA_DIR / "srs_cards.json"))
    return srs.export_as_puzzles(min_cp_loss=min_cp_loss)


# ---------------------------------------------------------------------------
# Guided learning mission (thin calls into the shared service layer; the
# same LearningStore locking protects HTTP + MCP access)
# ---------------------------------------------------------------------------


def _learning_service():
    from scripts.learning_sessions import LessonService
    from scripts.learning_store import LearningStore

    return LessonService(
        store=LearningStore(data_dir=_DATA_DIR / "learning")
    )


@mcp.tool()
def learning_today() -> dict:
    """Read today's guided learning mission.

    Returns the active (unfinished) session if one exists, otherwise the
    recommendation (lesson, theme, reason) plus the due SRS card count.
    Reading never creates or mutates records.
    """
    return _learning_service().today()


@mcp.tool()
def learning_start() -> dict:
    """Start (or resume) today's guided learning mission."""
    try:
        return _learning_service().start()
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}


@mcp.tool()
def learning_action(
    action_id: str,
    action_type: str,
    session_id: str,
    task_id: str,
    expected_step: int,
    move_uci: str = "",
) -> dict:
    """Apply one student action in the guided learning mission.

    Args:
        action_id: Unique idempotency key (same id replays safely).
        action_type: One of move / hint / reveal / skip / why.
        session_id: Session id from learning_start.
        task_id: Current task id from the session view.
        expected_step: Session step the action belongs to (stale actions
            are rejected).
        move_uci: Move in UCI (e2e4) for move/why actions.

    Returns:
        Dict with status, feedback and the updated session view.
    """
    return _learning_service().action(
        {
            "action_id": action_id,
            "type": action_type,
            "session_id": session_id,
            "task_id": task_id,
            "expected_step": expected_step,
            "move_uci": move_uci,
        }
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
