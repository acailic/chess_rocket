"""Threat detection for Chess Speedrun — spot-the-threat drill backend.

Provides:
  find_threats(board, engine=None, severity_threshold=150) -> dict
  grade_answer(threat, squares, no_threat) -> dict
  record_result(store_path, source, correct, drill_id=None) -> None
  load_stats(store_path) -> dict

The null-move method gives the opponent a free move and asks what they would
do with it.  Pure python-chess layer catches: check as a threat, mate-in-1,
hanging pieces, pieces attacked by lower-value pieces.  An optional engine
adds an eval-swing check for subtler threats.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import chess

# ---------------------------------------------------------------------------
# Piece values (centipawns)
# ---------------------------------------------------------------------------

_PIECE_VALUES: dict[chess.PieceType, int] = {
    chess.PAWN: 100,
    chess.KNIGHT: 300,
    chess.BISHOP: 320,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 10_000,
}

_STATS_HISTORY_LENGTH = 20
_GAME_CHECKS_LENGTH = 1000
# In-game questions: only threats worth at least this much, and not before
# the third move (nothing instructive to ask yet).
ASK_MIN_SEVERITY = 150
ASK_FROM_MOVE = 3
# Recent vs previous window (threats) for the "threats spotted" trend.
SPOTTED_WINDOW = 20


def _sq(square: chess.Square) -> str:
    return chess.square_name(square)


def _pv(piece_type: chess.PieceType) -> int:
    return _PIECE_VALUES.get(piece_type, 0)


def _empty_threat() -> dict:
    return {
        "has_threat": False,
        "severity_cp": 0,
        "mate_threat": False,
        "threat_moves_san": [],
        "threat_moves_uci": [],
        "from_squares": [],
        "to_squares": [],
        "target_squares": [],
        "explanation": "No significant threat detected.",
    }


# ---------------------------------------------------------------------------
# Pure python-chess threat detection
# ---------------------------------------------------------------------------


def _find_pure_python_threats(board: chess.Board) -> dict:
    """Detect threats using only python-chess (no engine required).

    Returns the find_threats dict shape.
    """
    player = board.turn
    opponent = not player

    # Case 1: player is currently in check — the check IS the threat.
    if board.is_check():
        checkers = list(board.checkers())
        king_sq = board.king(player)
        from_sqs = [_sq(sq) for sq in checkers]
        king_name = _sq(king_sq) if king_sq is not None else ""
        to_sqs = [king_name] if king_name else []
        target_sqs = [king_name] if king_name else []

        threat_sans: list[str] = []
        threat_ucis: list[str] = []
        for sq in checkers:
            if king_sq is None:
                continue
            move = chess.Move(sq, king_sq)
            threat_ucis.append(move.uci())
            try:
                # We build a temporary board where it is the opponent's turn
                # so we can generate the SAN of the checking move.
                tmp = board.copy()
                tmp.turn = opponent
                threat_sans.append(tmp.san(move))
            except Exception:
                threat_sans.append(move.uci())

        return {
            "has_threat": True,
            "severity_cp": 10_000,
            "mate_threat": False,
            "threat_moves_san": threat_sans,
            "threat_moves_uci": threat_ucis,
            "from_squares": from_sqs,
            "to_squares": to_sqs,
            "target_squares": target_sqs,
            "explanation": (
                f"You are in check! ({', '.join(threat_sans or threat_ucis)})."
            ),
        }

    # Flip turn to give the opponent a free move.
    null_board = board.copy()
    null_board.push(chess.Move.null())
    # null_board.turn == opponent

    # -----------------------------------------------------------------------
    # Case 2: opponent has mate in 1
    # -----------------------------------------------------------------------
    mate_threats: list[dict] = []
    for move in null_board.legal_moves:
        null_board.push(move)
        is_mate = null_board.is_checkmate()
        null_board.pop()
        if not is_mate:
            continue
        try:
            san = null_board.san(move)
        except Exception:
            san = move.uci()
        king_sq = board.king(player)
        tgt = [_sq(king_sq)] if king_sq is not None else [_sq(move.to_square)]
        mate_threats.append({
            "severity_cp": 10_000,
            "san": san,
            "uci": move.uci(),
            "from_sq": _sq(move.from_square),
            "to_sq": _sq(move.to_square),
            "target_sqs": tgt,
        })

    if mate_threats:
        return {
            "has_threat": True,
            "severity_cp": 10_000,
            "mate_threat": True,
            "threat_moves_san": [t["san"] for t in mate_threats],
            "threat_moves_uci": [t["uci"] for t in mate_threats],
            "from_squares": list(dict.fromkeys(t["from_sq"] for t in mate_threats)),
            "to_squares": list(dict.fromkeys(t["to_sq"] for t in mate_threats)),
            "target_squares": list(
                dict.fromkeys(sq for t in mate_threats for sq in t["target_sqs"])
            ),
            "explanation": (
                f"Your opponent threatens {mate_threats[0]['san']} — checkmate!"
            ),
        }

    # -----------------------------------------------------------------------
    # Case 3: hanging / under-defended pieces or attacked by lower-value piece
    # -----------------------------------------------------------------------
    capture_threats: list[dict] = []

    for move in null_board.legal_moves:
        if not null_board.is_capture(move):
            continue

        captured_piece = null_board.piece_at(move.to_square)
        if captured_piece is None or captured_piece.color != player:
            continue

        attacker_piece = null_board.piece_at(move.from_square)
        if attacker_piece is None:
            continue

        captured_val = _pv(captured_piece.piece_type)
        attacker_val = _pv(attacker_piece.piece_type)

        # Is the target piece defended by the player?
        is_defended = bool(null_board.attackers(player, move.to_square))

        if not is_defended:
            gain = captured_val
        elif attacker_val < captured_val:
            gain = captured_val - attacker_val
        else:
            continue

        if gain < 50:
            continue

        try:
            san = null_board.san(move)
        except Exception:
            san = move.uci()

        target_sq = _sq(move.to_square)
        piece_name = chess.PIECE_NAMES[captured_piece.piece_type] or "piece"

        if not is_defended:
            expl = (
                f"Your {piece_name} on {target_sq} is hanging (undefended):"
                f" {san} wins it."
            )
        else:
            expl = (
                f"Your {piece_name} on {target_sq} is attacked by a"
                f" lower-value piece: {san} wins material."
            )

        capture_threats.append({
            "severity_cp": gain,
            "san": san,
            "uci": move.uci(),
            "from_sq": _sq(move.from_square),
            "to_sq": target_sq,
            "target_sq": target_sq,
            "explanation": expl,
        })

    if not capture_threats:
        return _empty_threat()

    capture_threats.sort(key=lambda t: t["severity_cp"], reverse=True)
    top = capture_threats[0]

    return {
        "has_threat": True,
        "severity_cp": top["severity_cp"],
        "mate_threat": False,
        "threat_moves_san": [t["san"] for t in capture_threats],
        "threat_moves_uci": [t["uci"] for t in capture_threats],
        "from_squares": list(dict.fromkeys(t["from_sq"] for t in capture_threats)),
        "to_squares": list(dict.fromkeys(t["to_sq"] for t in capture_threats)),
        "target_squares": list(dict.fromkeys(t["target_sq"] for t in capture_threats)),
        "explanation": top["explanation"],
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def find_threats(
    board: chess.Board,
    engine=None,
    severity_threshold: int = 150,
) -> dict:
    """Find opponent threats against the player (side to move).

    Uses the null-move method: gives the opponent a free move and checks for
    mate-in-1, hanging pieces, and pieces attacked by lower-value pieces.
    With an engine, also performs an eval-swing check.

    If the player is in check, the check itself is returned as the threat.

    Args:
        board: Current position.  Side to move = "the player."
        engine: Optional ChessEngine instance (from scripts.engine).
        severity_threshold: Minimum centipawn swing to report a threat in
            the engine-assisted path (default 150).

    Returns:
        Dict with keys: has_threat (bool), severity_cp (int),
        mate_threat (bool), threat_moves_san (list[str]),
        threat_moves_uci (list[str]), from_squares (list[str]),
        to_squares (list[str]), target_squares (list[str]),
        explanation (str).
    """
    pure = _find_pure_python_threats(board)
    if pure["has_threat"] or engine is None:
        return pure

    # Engine-assisted eval-swing path.
    try:
        null_board = board.copy()
        null_board.push(chess.Move.null())

        base_lines = engine.analyze_position(board, depth=12, multipv=1)
        null_lines = engine.analyze_position(null_board, depth=12, multipv=1)

        if not base_lines or not null_lines:
            return pure

        player_score_before = base_lines[0].get("score_cp") or 0
        # null_lines score is from opponent's POV; negate for player's POV
        player_score_after = -(null_lines[0].get("score_cp") or 0)

        swing = player_score_before - player_score_after
        if swing < severity_threshold:
            return pure

        pv = null_lines[0].get("pv", [])
        if not pv:
            return pure

        threat_san = pv[0]
        mate_flag = null_lines[0].get("mate") is not None

        try:
            threat_move = null_board.parse_san(threat_san)
            threat_uci = threat_move.uci()
            from_sq = _sq(threat_move.from_square)
            to_sq = _sq(threat_move.to_square)
            tgt_sqs = [to_sq]
        except Exception:
            threat_uci = threat_san
            from_sq = ""
            to_sq = ""
            tgt_sqs = []

        return {
            "has_threat": True,
            "severity_cp": int(swing),
            "mate_threat": mate_flag,
            "threat_moves_san": [threat_san],
            "threat_moves_uci": [threat_uci],
            "from_squares": [from_sq] if from_sq else [],
            "to_squares": [to_sq] if to_sq else [],
            "target_squares": tgt_sqs,
            "explanation": (
                f"Engine: opponent's best response ({threat_san}) gains"
                f" ~{swing // 100:.0f} pawns."
            ),
        }
    except Exception:
        return pure


def grade_answer(
    threat: dict,
    squares: list[str],
    no_threat: bool,
) -> dict:
    """Grade a player's answer to a spot-the-threat question.

    Correct if:
    - There IS a threat and the player clicked any square in the union of
      from_squares, to_squares, target_squares.
    - There is NO threat and the player said no_threat=True.

    Args:
        threat: Result of find_threats().
        squares: Square names the player clicked (e.g. ["e4"]).
        no_threat: True if the player said there is no threat.

    Returns:
        Dict with: correct (bool), expected (str), explanation (str).
    """
    has_threat = threat.get("has_threat", False)
    expl_threat = threat.get("explanation", "")

    if not has_threat and no_threat:
        return {
            "correct": True,
            "expected": "no-threat",
            "explanation": "Correct! There is no significant threat.",
        }

    if not has_threat:
        return {
            "correct": False,
            "expected": "no-threat",
            "explanation": "Incorrect. There is no significant threat in this position.",
        }

    if has_threat and no_threat:
        return {
            "correct": False,
            "expected": "threat",
            "explanation": f"Incorrect — there IS a threat: {expl_threat}",
        }

    if not squares:
        return {
            "correct": False,
            "expected": "threat",
            "explanation": f"Incorrect — no squares clicked. The threat: {expl_threat}",
        }

    relevant = set(
        (threat.get("from_squares") or [])
        + (threat.get("to_squares") or [])
        + (threat.get("target_squares") or [])
    )

    if set(squares) & relevant:
        return {
            "correct": True,
            "expected": "threat",
            "explanation": f"Correct! {expl_threat}",
        }

    return {
        "correct": False,
        "expected": "threat",
        "explanation": (
            f"Not quite. The key squares are: {', '.join(sorted(relevant))}. {expl_threat}"
        ),
    }


def question_kind(board: chess.Board, threat: dict) -> str | None:
    """Should the player be asked "what does your opponent threaten?" here.

    Returns "threat" (always worth asking), "quiet" (a candidate for an
    occasional "nothing" question, so that being asked is not a giveaway) or
    None: check is obvious, pawn-sized or purely positional threats are too
    ambiguous to grade.
    """
    if board.is_check() or board.is_game_over() or board.fullmove_number < ASK_FROM_MOVE:
        return None
    if not threat.get("has_threat"):
        return "quiet"
    # Quiet engine moves ("h6 gains 1.5 pawns") name no piece in danger: unfair.
    concrete = any(
        (piece := board.piece_at(chess.parse_square(name))) is not None
        and piece.color == board.turn
        for name in threat.get("target_squares") or []
    )
    return "threat" if concrete and threat.get("severity_cp", 0) >= ASK_MIN_SEVERITY else None


def explain_sr(board: chess.Board, threat: dict) -> str:
    """One Serbian sentence naming the opponent's threat."""
    from scripts.coach_voice import srb_piece

    if not threat.get("has_threat"):
        return "Nema ozbiljne pretnje."
    san = (threat.get("threat_moves_san") or ["?"])[0]
    if threat.get("mate_threat"):
        if san.endswith("#"):
            return f"Protivnik preti {san} — mat!"
        return f"Protivnik preti {san}: jak šah koji vodi ka matu ili gubitku figure."
    for name in threat.get("target_squares") or []:
        piece = board.piece_at(chess.parse_square(name))
        if piece is not None and piece.color == board.turn:
            word = srb_piece(chess.piece_name(piece.piece_type), "nom")
            return f"Protivnik preti {san}. U opasnosti: {word} na {name}."
    return f"Protivnik preti {san} i dobija prednost."


# ---------------------------------------------------------------------------
# Stats helpers
# ---------------------------------------------------------------------------


def _empty_stats() -> dict:
    return {
        "totals": {
            "drill": {"spotted": 0, "missed": 0},
            "game": {"spotted": 0, "missed": 0},
        },
        "current_streak": 0,
        "best_streak": 0,
        "last_20": [],
    }


def load_stats(store_path: str | Path) -> dict:
    """Load threat drill stats from JSON file.

    Returns empty stats if the file is missing or corrupt.

    Args:
        store_path: Path to the JSON stats file.

    Returns:
        Stats dict with keys: totals, current_streak, best_streak, last_20.
    """
    path = Path(store_path)
    if not path.exists():
        return _empty_stats()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _empty_stats()
        return data
    except (json.JSONDecodeError, OSError):
        return _empty_stats()


def record_result(
    store_path: str | Path,
    source: str,
    correct: bool,
    drill_id: str | None = None,
) -> None:
    """Record a drill or in-game result, updating streaks and history.

    Writes atomically to avoid partial writes on crash.

    Args:
        store_path: Path to the JSON stats file.
        source: "drill" or "game".
        correct: Whether the player spotted the threat correctly.
        drill_id: Optional drill identifier for the history entry.
    """
    path = Path(store_path)
    stats = load_stats(path)

    totals = stats.setdefault("totals", {})
    src_totals = totals.setdefault(source, {"spotted": 0, "missed": 0})
    if correct:
        src_totals["spotted"] = src_totals.get("spotted", 0) + 1
    else:
        src_totals["missed"] = src_totals.get("missed", 0) + 1

    streak = stats.get("current_streak", 0)
    best = stats.get("best_streak", 0)
    if correct:
        streak += 1
        if streak > best:
            best = streak
    else:
        streak = 0
    stats["current_streak"] = streak
    stats["best_streak"] = best

    last_20: list[dict] = stats.get("last_20", [])
    entry: dict = {"source": source, "correct": correct}
    if drill_id is not None:
        entry["drill_id"] = drill_id
    last_20.append(entry)
    stats["last_20"] = last_20[-_STATS_HISTORY_LENGTH:]

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(
            json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def record_game_check(
    store_path: str | Path,
    has_threat: bool,
    correct: bool,
    skipped: bool = False,
    game_id: str | None = None,
) -> None:
    """Log one in-game question. Skips are logged but never graded."""
    path = Path(store_path)
    if not skipped:
        record_result(path, source="game", correct=correct)
    stats = load_stats(path)
    checks = stats.get("game_checks")
    if not isinstance(checks, list):
        checks = []
    checks.append({
        "game_id": game_id,
        "has_threat": has_threat,
        "result": "skipped" if skipped else ("correct" if correct else "wrong"),
    })
    stats["game_checks"] = checks[-_GAME_CHECKS_LENGTH:]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _pct(checks: list[dict]) -> int | None:
    if not checks:
        return None
    return round(100 * sum(c.get("result") == "correct" for c in checks) / len(checks))


def spotted_summary(stats: dict, window: int = SPOTTED_WINDOW) -> dict:
    """Share of real in-game threats the player spotted (quiet questions excluded)."""
    checks = [c for c in stats.get("game_checks") or [] if isinstance(c, dict)]
    answered = [c for c in checks if c.get("result") != "skipped"]
    threats = [c for c in answered if c.get("has_threat")]
    return {
        "threats": len(threats),
        "spotted": sum(c.get("result") == "correct" for c in threats),
        "pct": _pct(threats),
        "recent_pct": _pct(threats[-window:]),
        "previous_pct": _pct(threats[-2 * window : -window]) if len(threats) > window else None,
        "false_alarms": sum(
            not c.get("has_threat") and c.get("result") == "wrong" for c in answered
        ),
        "skipped": len(checks) - len(answered),
        "window": window,
    }
