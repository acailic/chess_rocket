"""MCP server for Chess Speedrun Learning System.

Exposes Stockfish chess tools to Claude Code via FastMCP.
Games are stored in memory keyed by UUID. Board states for ALL games are synced
to data/current_games.json after every move for dashboard consumption.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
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

from scripts.engine import ChessEngine, close_all_engines
from scripts.models import GameState, MoveEvaluation
from scripts.motif_detector import detect_motif
from scripts.openings import OpeningsDB
from scripts.progress import record_practice_day
from scripts.srs import SRSManager
from scripts.weakness_profile import (
    accuracy_trend,
    build_profile as _build_weakness_profile,
    recommend_drills as _recommend_drills_for,
)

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
        label=game.get("label"),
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


_GAMES_STATE_FILE = "current_games.json"
_LEGACY_STATE_FILE = "current_game.json"
_FINISHED_KEEP = 3

# Serializes the store's load→mutate→write cycle across threads in this
# process (see _sync_games_json).
_store_lock = threading.Lock()


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text to path atomically.

    The temp file gets a unique name: a fixed one (e.g. current_games.tmp)
    let concurrent writers — dashboard process + MCP session, or threads —
    os.replace() each other's temp file and crash with FileNotFoundError.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _load_games_state() -> dict:
    """Load data/current_games.json, migrating from legacy current_game.json.

    Missing or corrupt file yields an empty store. One-time migration: when
    only the legacy single-game file exists, its game is imported as the sole
    entry so an upgrade mid-session keeps the dashboard populated.

    Returns:
        {"games": {game_id: GameState dict}, "focused": game_id | None,
         "updated_at": ISO timestamp | None}
    """
    target = _DATA_DIR / _GAMES_STATE_FILE
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("games"), dict):
                data.setdefault("focused", None)
                data.setdefault("updated_at", None)
                return data
        except (json.JSONDecodeError, OSError):
            pass
        return {"games": {}, "focused": None, "updated_at": None}

    legacy = _DATA_DIR / _LEGACY_STATE_FILE
    if legacy.exists():
        try:
            old = json.loads(legacy.read_text(encoding="utf-8"))
            gid = old.get("game_id")
            if gid:
                migrated = {"games": {gid: old}, "focused": gid, "updated_at": None}
                # Persist immediately so the dashboard (which reads the file,
                # not memory) sees the migrated game without waiting for a move.
                _DATA_DIR.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(
                    _DATA_DIR / _GAMES_STATE_FILE,
                    json.dumps(migrated, indent=2, default=str, ensure_ascii=False),
                )
                return migrated
        except (json.JSONDecodeError, OSError):
            pass
    return {"games": {}, "focused": None, "updated_at": None}


def _prune_finished_games(state: dict, keep: int = _FINISHED_KEEP) -> dict:
    """Keep at most `keep` finished games, dropping oldest-created first.

    The games dict preserves insertion (creation) order, so finished games are
    dropped from the front. Active games are never pruned. If the focused game
    is pruned, focus falls back to the most recently created remaining game.
    """
    finished_ids = [gid for gid, g in state["games"].items() if g.get("is_game_over")]
    excess = len(finished_ids) - keep
    if excess > 0:
        for gid in finished_ids[:excess]:
            del state["games"][gid]
    if state["focused"] not in state["games"]:
        remaining = list(state["games"])
        state["focused"] = remaining[-1] if remaining else None
    return state


def _sync_games_json(game_id: str, game_state: dict) -> None:
    """Upsert one game into data/current_games.json atomically.

    Sets focused to the game that just moved, drops stale games from previous
    server sessions (not in this process's in-memory store, not finished),
    prunes finished games beyond _FINISHED_KEEP, and writes via temp file +
    os.replace(). The lock makes the load→mutate→write cycle atomic within
    this process (dashboard threads); the unique tmp name keeps concurrent
    os.replace() from a *different* process from crashing.
    """
    with _store_lock:
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        state = _load_games_state()
        state["games"] = {
            gid: g for gid, g in state["games"].items()
            if gid in _games or g.get("is_game_over")
        }
        state["games"][game_id] = game_state
        state["focused"] = game_id
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        _prune_finished_games(state)
        _atomic_write_text(
            _DATA_DIR / _GAMES_STATE_FILE,
            json.dumps(state, indent=2, default=str, ensure_ascii=False),
        )
        _publish_to_dashboard(game_id, game_state)


def _publish_to_dashboard(game_id: str, game_state: dict) -> None:
    """Write the files the web dashboard reads.

    current_game.json drives the live board. Labelled (simul) games also get
    data/games/<id>.json so each board has a tab; other games get one only
    once the dashboard has opened it. Dashboard-only fields already in that
    file (game_number, coach_messages, ...) are kept.
    """
    game_file = _DATA_DIR / "games" / f"{game_id}.json"
    closed = (_DATA_DIR / "games" / "closed" / f"{game_id}.json").exists()
    merged = dict(game_state)
    if game_file.exists():
        with contextlib.suppress(json.JSONDecodeError, OSError):
            merged = {**json.loads(game_file.read_text(encoding="utf-8")), **game_state}
    text = json.dumps(merged, indent=2, default=str, ensure_ascii=False)
    _atomic_write_text(_DATA_DIR / _LEGACY_STATE_FILE, text)
    if game_file.exists() or (game_state.get("label") and not closed):
        game_file.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(game_file, text)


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
    _atomic_write_text(games_dir / filename, str(pgn_game) + "\n")


def _get_game(game_id: str) -> dict | None:
    """Look up a game by ID.

    Args:
        game_id: UUID string.

    Returns:
        Game record dict or None if not found.
    """
    return _games.get(game_id)


def _srs_manager() -> SRSManager:
    """SRS manager on this server's data directory, whatever the cwd."""
    return SRSManager(str(_DATA_DIR / "srs_cards.json"))


def _thinking_blocked(game: dict) -> bool:
    """True if training mode still needs reasoning for the current ply."""
    if not game.get("thinking_mode"):
        return False
    pending = game.get("pending_thinking")
    return pending is None or pending.get("ply") != len(game["board"].move_stack)


_EVAL_DEPTH = 12


def _update_eval_score(game: dict) -> None:
    """Refresh game['eval_score']: pawns from the player's point of view.

    Same convention as the dashboard server, including +/-10 for mate.
    """
    board: chess.Board = game["board"]
    if board.is_game_over() and not board.is_checkmate():
        game["eval_score"] = 0.0
        return
    if board.is_checkmate():
        score = -10.0
    else:
        line = game["engine"].analyze_position(board, depth=_EVAL_DEPTH, multipv=1)[0]
        mate = line.get("mate")
        score = line["score_cp"] / 100 if mate is None else (10.0 if mate > 0 else -10.0)
    player_turn = board.turn == (
        chess.WHITE if game["player_color"] == "white" else chess.BLACK
    )
    game["eval_score"] = score if player_turn else -score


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
    label: str | None = None,
) -> dict:
    """Start a new chess game against Stockfish.

    Args:
        target_elo: Engine strength (100-3500). Default 800.
        player_color: 'white' or 'black'. Default 'white'.
        starting_fen: Optional custom starting position FEN.
        label: Optional display name for the game (e.g. "Board 1 - 600"),
            shown in the dashboard tab bar during simultaneous exhibitions.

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
        "label": label,
        "starting_fen": fen,
        "eval_score": None,
        "accuracy": {"white": 0.0, "black": 0.0},
        "session_number": 1,
        "streak": 0,
        "lesson_name": "",
        "move_evals": [],
        "thinking_mode": False,
        "pending_thinking": None,
        "thinking_log": [],
    }
    _games[game_id] = game

    state = _build_game_state(game_id, game)
    _sync_games_json(game_id, state)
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

    # Think-aloud guard: training mode requires reasoning before the move.
    # Pending thinking is only valid for the ply it was submitted on.
    pending = game.get("pending_thinking")
    pending_valid = (
        pending is not None and pending.get("ply") == len(board.move_stack)
    )
    if _thinking_blocked(game):
        return {
            "error": "thinking_required",
            "message": "Submit candidates via submit_thinking before making "
                       "a move in training mode.",
        }

    # Only the evaluation of the move actually played counts toward accuracy
    played_eval = game.pop("pending_evals", {}).get(chess_move.uci())
    if played_eval is not None and played_eval["ply"] == len(board.move_stack):
        game["move_evals"].append(played_eval)
        _recompute_accuracy(game)

    board.push(chess_move)
    _update_eval_score(game)

    # Consume pending think-aloud into the per-move log
    if pending_valid:
        game["pending_thinking"] = None
        game.setdefault("thinking_log", []).append({
            "ply": len(board.move_stack) - 1,
            "thinking": pending,
            "played_differs_from_chosen": pending.get("chosen") != move,
        })

    if board.is_game_over():
        _auto_save_pgn(game_id, game)

    state = _build_game_state(game_id, game)
    _sync_games_json(game_id, state)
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

    # Think-aloud guard: the engine cannot play the student's move for them
    player_turn = board.turn == (
        chess.WHITE if game["player_color"] == "white" else chess.BLACK
    )
    if game.get("thinking_mode") and player_turn:
        return {
            "error": "thinking_required",
            "message": "Submit candidates via submit_thinking before making "
                       "a move in training mode.",
        }

    engine: ChessEngine = game["engine"]
    chess_move = engine.get_engine_move(board)
    board.push(chess_move)
    game.pop("pending_evals", None)
    _update_eval_score(game)

    if board.is_game_over():
        _auto_save_pgn(game_id, game)

    state = _build_game_state(game_id, game)
    _sync_games_json(game_id, state)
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

    The result counts toward accuracy only if this move is then played.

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

    # Held until make_move plays this move, then counted toward accuracy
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
    game.setdefault("pending_evals", {})[chess_move.uci()] = eval_record

    return minify_move_evaluation(asdict(evaluation))


# ---------------------------------------------------------------------------
# Think-aloud training mode
# ---------------------------------------------------------------------------

_THINKING_GRADE_A_CP = 50
_THINKING_GRADE_B_CP = 150


def _thinking_grade(candidate_losses: list[int], single_no_threat: bool) -> str:
    """Grade think-aloud quality: best candidate vs engine best.

    A <= 50cp, B <= 150cp, C otherwise. A single candidate with no stated
    threat forces C (no comparison happened in the student's head).
    """
    if single_no_threat or not candidate_losses:
        return "C"
    best = min(candidate_losses)
    if best <= _THINKING_GRADE_A_CP:
        return "A"
    if best <= _THINKING_GRADE_B_CP:
        return "B"
    return "C"


@mcp.tool()
def set_thinking_mode(game_id: str, enabled: bool) -> dict:
    """Enable/disable the think-aloud guard for a game.

    When enabled, make_move refuses moves until the student submits
    candidates + opponent threat + choice via submit_thinking. Per-game, so
    simul boards can mix training and normal play.

    Args:
        game_id: UUID of the game.
        enabled: True to require thinking before each move.

    Returns:
        {"game_id", "thinking_mode"} or {"error"}.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}
    game["thinking_mode"] = enabled
    if not enabled:
        game["pending_thinking"] = None
    return {"game_id": game_id, "thinking_mode": enabled}


@mcp.tool()
def submit_thinking(game_id: str, candidates: list[str], threat: str, chosen: str) -> dict:
    """Submit the student's think-aloud for the current move and grade it.

    Validates every candidate SAN, evaluates each with the game engine
    (analysis path — independent of play difficulty), grades the reasoning
    (A <= 50cp best candidate, B <= 150cp, C otherwise; single candidate
    with empty threat forces C), and stores it as pending for make_move.

    Args:
        game_id: UUID of the game.
        candidates: 1-3 candidate moves in SAN the student considered.
        threat: The opponent threat the student noticed (free text).
        chosen: The candidate the student intends to play (must be in list).

    Returns:
        {"grade", "candidates": [{"san", "cp_loss", "is_best"}],
         "best_move_san", "chosen_is_best", "eval_available"} or {"error"}.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]
    if board.is_game_over():
        return {"error": f"Game is already over. Result: {board.result()}"}

    if chosen not in candidates:
        return {"error": "chosen_not_in_candidates"}

    parsed = []
    for san in candidates:
        try:
            parsed.append(board.parse_san(san))
        except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
            legal = [board.san(m) for m in board.legal_moves]
            return {"error": f"Illegal move: {san}. Legal moves: {legal}"}

    engine: ChessEngine = game["engine"]
    evaluated: list[dict] = []
    best_move_san = None
    try:
        for san, move in zip(candidates, parsed):
            evaluation = engine.evaluate_move(board, move)
            best_move_san = evaluation.best_move_san  # same position — any eval knows best
            evaluated.append({
                "san": san,
                "cp_loss": evaluation.cp_loss,
                "is_best": evaluation.is_best,
            })
        eval_available = True
    except (RuntimeError, OSError):
        evaluated = [{"san": san, "cp_loss": None, "is_best": False} for san in candidates]
        eval_available = False

    grade = _thinking_grade(
        [e["cp_loss"] for e in evaluated if e["cp_loss"] is not None],
        single_no_threat=(len(candidates) == 1 and not threat.strip()),
    )

    game["pending_thinking"] = {
        "candidates": evaluated,
        "threat": threat,
        "chosen": chosen,
        "grade": grade,
        "eval_available": eval_available,
        "ply": len(board.move_stack),
    }

    chosen_eval = next((e for e in evaluated if e["san"] == chosen), None)
    return {
        "grade": grade,
        "candidates": evaluated,
        "best_move_san": best_move_san,
        "chosen_is_best": bool(chosen_eval and chosen_eval["is_best"]),
        "eval_available": eval_available,
    }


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
    _sync_games_json(game_id, state)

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
    game["thinking_log"] = [
        entry for entry in game.get("thinking_log", [])
        if entry["ply"] < current_ply
    ]
    game["pending_thinking"] = None
    game.pop("pending_evals", None)
    _recompute_accuracy(game)
    _update_eval_score(game)

    state = _build_game_state(game_id, game)
    _sync_games_json(game_id, state)
    return minify_game_state(state)


@mcp.tool()
def list_games() -> dict:
    """List every game in the dashboard store (active and recently finished).

    Use this to recover the board-to-game_id mapping in simultaneous
    exhibitions, e.g. after context compaction.

    Returns:
        Dict with focused game_id and a games list: game_id, label,
        target_elo, player_color, moves_played, turn, is_game_over, result.
    """
    state = _load_games_state()
    games = []
    for gid, g in state["games"].items():
        turn = "white"
        fen_parts = g.get("fen", "").split()
        if len(fen_parts) > 1 and fen_parts[1] == "b":
            turn = "black"
        games.append({
            "game_id": gid,
            "label": g.get("label"),
            "target_elo": g.get("target_elo"),
            "player_color": g.get("player_color"),
            "moves_played": len(g.get("move_list", [])),
            "turn": turn,
            "is_game_over": g.get("is_game_over", False),
            "result": g.get("result"),
        })
    return {"focused": state["focused"], "games": games}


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
        "thinking_mode": False,
        "pending_thinking": None,
        "thinking_log": [],
    }
    _games[game_id] = game

    state = _build_game_state(game_id, game)
    _sync_games_json(game_id, state)
    return minify_game_state(state)


def _best_move_motif(board: chess.Board, best_move_san: str) -> str | None:
    """Detect the tactical motif of the engine's best move in a position.

    MoveEvaluation.tactical_motif is always None (engine.evaluate_move does
    not detect motifs), so SRS cards mine the motif here — the motif of the
    move the player MISSED is the trainable pattern.
    """
    try:
        move = board.parse_san(best_move_san)
    except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
        return None
    return detect_motif(board, move)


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

    srs = _srs_manager()
    card = srs.add_card(
        fen=board.fen(),
        player_move=evaluation.move_san,
        best_move=evaluation.best_move_san,
        cp_loss=evaluation.cp_loss,
        classification=evaluation.classification,
        motif=evaluation.tactical_motif or _best_move_motif(board, evaluation.best_move_san),
        explanation=explanation,
    )
    return card


@mcp.tool()
def get_due_cards(limit: int = 10) -> dict:
    """List SRS cards due for review, oldest first.

    Show the student the position only; keep best_move until they answer.

    Args:
        limit: Maximum number of cards to return.

    Returns:
        Dict with due_count (all due cards) and cards.
    """
    due = _srs_manager().get_due_cards()
    fields = (
        "id", "fen", "player_move", "best_move", "cp_loss",
        "classification", "motif", "explanation",
    )
    cards = [{k: card.get(k) for k in fields} for card in due[:max(0, limit)]]
    return {"due_count": len(due), "cards": cards}


@mcp.tool()
def review_card(card_id: str, quality: int) -> dict:
    """Record an SRS review and schedule the card's next one.

    Args:
        card_id: Card id from get_due_cards.
        quality: Answer quality 0-5 (0-2 failed, 3-5 passed).

    Returns:
        Dict with card_id, passed, next_review, and interval_hours.
    """
    try:
        card = _srs_manager().review_card(card_id, quality)
    except ValueError as exc:
        return {"error": str(exc)}
    return {
        "card_id": card_id,
        "passed": quality >= 3,
        "next_review": card["next_review"],
        "interval_hours": card["interval_hours"],
    }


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
    # Saving the same game again updates its session instead of adding one
    saved = game.get("saved_session")
    if saved is None:
        progress["sessions_completed"] += 1
        # The dashboard may have counted this finished game already.
        recorded = progress.get("recorded_games")
        counted = isinstance(recorded, list) and game_id in recorded
        if not counted:
            progress["total_games"] += 1
            if isinstance(recorded, list):
                recorded.append(game_id)
        saved = {
            "number": progress["sessions_completed"],
            "accuracy_index": None,
            "accuracy_counted": counted,
        }
        game["saved_session"] = saved
    if accuracy_pct is not None and not saved["accuracy_counted"]:
        history = progress["accuracy_history"]
        index = saved["accuracy_index"]
        if index is not None and index < len(history):
            history[index] = accuracy_pct
        else:
            saved["accuracy_index"] = len(history)
            history.append(accuracy_pct)
    record_practice_day(progress, datetime.now().date())
    progress["streak"] = progress["current_streak"]
    now_iso = datetime.now(timezone.utc).isoformat()
    progress["last_session"] = now_iso
    if areas_for_improvement is not None:
        progress["areas_for_improvement"] = areas_for_improvement

    # Write progress atomically
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        progress_path,
        json.dumps(progress, indent=2, ensure_ascii=False),
    )

    # Build session log
    session_num = saved["number"]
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
    _atomic_write_text(
        sessions_dir / session_file,
        json.dumps(session_log, indent=2, ensure_ascii=False),
    )

    # Refresh the weakness profile so it reflects this session's mistakes
    try:
        _refresh_weakness_profile()
    except OSError:
        pass  # profile refresh must never fail the session save

    return minify_save_session({
        "message": f"Session {session_id} saved successfully",
        "session_id": session_id,
        "session_file": f"data/sessions/{session_file}",
        "progress": progress,
    })


# ---------------------------------------------------------------------------
# Weakness profile tools
# ---------------------------------------------------------------------------

_DEFAULT_DRILLS = [
    {
        "category": "default:tactics",
        "reason": "No mistake history yet — start with the fundamentals",
        "action": "Solve 5 puzzles from puzzles/forks.json (forks are the most common beginner tactic).",
        "puzzle_file": "puzzles/forks.json",
    },
    {
        "category": "default:openings",
        "reason": "Build a book baseline",
        "action": "Drill 5 next-book-move puzzles, then call suggest_opening for a repertoire.",
        "puzzle_file": "puzzles/opening-moves.json",
    },
    {
        "category": "default:safety",
        "reason": "Beginner games are decided by hanging pieces",
        "action": "In your next game, check every move: 'what does this piece no longer defend?'",
        "srs_review": True,
    },
]


def _read_weakness_inputs() -> tuple[list[dict], list[dict], list[dict]]:
    """Read SRS cards, mined game mistakes, and session logs from disk.

    Tolerates missing/corrupt files (empty lists) per project convention.
    """
    srs_cards: list[dict] = []
    srs_path = _DATA_DIR / "srs_cards.json"
    try:
        if srs_path.exists():
            loaded = json.loads(srs_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                srs_cards = loaded
    except (json.JSONDecodeError, OSError):
        pass

    game_mistakes: list[dict] = []
    from_games = _PROJECT_ROOT / "puzzles" / "from-games.json"
    try:
        if from_games.exists():
            loaded = json.loads(from_games.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                game_mistakes = loaded
    except (json.JSONDecodeError, OSError):
        pass

    session_logs: list[dict] = []
    sessions_dir = _DATA_DIR / "sessions"
    for log_path in sorted(sessions_dir.glob("*.json")):
        try:
            loaded = json.loads(log_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue  # one corrupt log must not hide the rest of the trend
        if isinstance(loaded, dict):
            session_logs.append(loaded)

    return srs_cards, game_mistakes, session_logs


def _refresh_weakness_profile() -> dict:
    """Recompute the weakness profile from disk inputs and persist it."""
    srs_cards, game_mistakes, session_logs = _read_weakness_inputs()
    profile = _build_weakness_profile(
        srs_cards,
        game_mistakes,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
    profile["trend"] = accuracy_trend(session_logs)
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        _DATA_DIR / "weakness_profile.json",
        json.dumps(profile, indent=2, ensure_ascii=False),
    )
    return profile


@mcp.tool()
def get_weakness_profile(refresh: bool = False) -> dict:
    """Get the player's weakness profile (ranked mistake categories).

    Reads the cached data/weakness_profile.json; recomputes when refresh=True
    or when no cache exists.

    Args:
        refresh: Force recomputation from SRS cards + mined game mistakes.

    Returns:
        Profile dict: generated_at, stats, weaknesses (ranked), trend
        (recent accuracy percentages).
    """
    path = _DATA_DIR / "weakness_profile.json"
    if refresh or not path.exists():
        return _refresh_weakness_profile()
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(cached, dict):
            return cached
    except (json.JSONDecodeError, OSError):
        pass
    return _refresh_weakness_profile()


@mcp.tool()
def recommend_drills(n: int = 3) -> dict:
    """Get a concrete drill plan for the player's top weaknesses.

    Maps each top weakness to puzzle files / SRS review / opening study.
    With no mistake history, returns a default beginner plan.

    Args:
        n: How many weaknesses to address (default 3).

    Returns:
        Dict with top_weaknesses (category strings) and drills
        ({category, reason, action, puzzle_file? | srs_review}).
    """
    profile = get_weakness_profile()
    drills = _recommend_drills_for(profile, n=n)
    if not drills:
        drills = list(_DEFAULT_DRILLS)
    top = [w["category"] for w in profile.get("weaknesses", [])[:n]]
    return {"top_weaknesses": top, "drills": drills}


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
    srs = _srs_manager()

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
                        motif=(
                            evaluation.tactical_motif
                            or _best_move_motif(replay_board, evaluation.best_move_san)
                        ),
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
                            "cp_loss": evaluation.cp_loss,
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
    srs = _srs_manager()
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
    try:
        mcp.run()
    finally:
        close_all_engines()
