"""Engine-validated feedback for learning tasks (plan §5 Faza 2).

Responsibilities:
- check_move: a listed answer is correct by verified-lesson authority; an
  unlisted legal move is engine-checked before being called wrong. Without
  an engine the attempt is saved as 'unverified' — never marked incorrect.
- explain_wrong_move ('Show why my move doesn't work'): the engine's best
  reply to the student's move, as a validated variation from the student's
  perspective, plus the restored start position for a retry.
- srs_quality: maps a task outcome onto the SM-2 quality scale. Skipped and
  unverified attempts never touch the schedule.
"""

from __future__ import annotations

import chess

# An unlisted move within this cp-loss of the best move counts as an
# equally good alternative (plan: don't reject legal, equally good moves).
_ALT_MOVE_CP_TOLERANCE = 60


def analysis_lines(engine, board: chess.Board, depth: int, multipv: int):
    """Call the engine's position analysis, tolerating both spellings.

    scripts.engine.ChessEngine exposes `analyze_position` (US); test fakes
    and some callers use `analyse_position`. Returns [] on failure.
    """
    fn = getattr(engine, "analyze_position", None) or getattr(
        engine, "analyse_position", None
    )
    if fn is None:
        return []
    try:
        return fn(board, depth=depth, multipv=multipv) or []
    except Exception:
        return []


def _make_engine(engine_factory):
    if engine_factory is None:
        return None
    try:
        return engine_factory()
    except Exception:
        return None


def check_move(task: dict, move_uci: str, engine_factory=None) -> dict:
    """Decide the outcome of a move in a lesson task.

    Returns a dict with status in:
      correct   (verified_by: lesson | engine)
      incorrect (verified_by: engine)
      unverified (engine unavailable for an unlisted move)
      illegal

    The engine's lifecycle belongs to the factory (it may hand out a shared
    cached instance), so it is never closed here.
    """
    try:
        board = chess.Board(task["fen"])
    except ValueError:
        return {"status": "error", "error": "invalid task fen"}

    try:
        move = chess.Move.from_uci((move_uci or "").strip())
    except ValueError:
        move = None
    if move is None or move not in board.legal_moves:
        return {"status": "illegal"}

    # A mate-in-one goal requires mate now, not a similarly winning engine
    # score (mate in three can have almost the same centipawn equivalent).
    # Derive this constraint from the verified solution, including imported
    # tasks whose schema predates explicit goal metadata.
    known_answers = task.get("acceptable_moves_uci", [])
    requires_mate = False
    for answer in known_answers:
        try:
            expected = board.copy()
            expected.push_uci(answer)
            requires_mate = requires_mate or expected.is_checkmate()
        except ValueError:
            continue
    if requires_mate:
        after = board.copy()
        after.push(move)
        return {
            "status": "correct" if after.is_checkmate() else "incorrect",
            "verified_by": "rules",
        }

    if move_uci in task.get("acceptable_moves_uci", []):
        return {"status": "correct", "verified_by": "lesson"}

    engine = _make_engine(engine_factory)
    if engine is None:
        return {
            "status": "unverified",
            "retry": True,
            "verified_by": None,
        }
    try:
        evaluation = engine.evaluate_move(board.copy(), move)
        cp_loss = int(evaluation.cp_loss or 0)
        if evaluation.is_best or cp_loss <= _ALT_MOVE_CP_TOLERANCE:
            return {
                "status": "correct",
                "verified_by": "engine",
                "cp_loss": cp_loss,
            }
        return {
            "status": "incorrect",
            "verified_by": "engine",
            "cp_loss": cp_loss,
            "retry": True,
        }
    except Exception:
        return {"status": "unverified", "retry": True, "verified_by": None}


def explain_wrong_move(fen: str, move_uci: str, engine=None) -> dict | None:
    """Refute the student's wrong move with a validated engine line.

    Returns None when no engine is available or the move is illegal; the
    caller must then hide the 'Show why' affordance instead of inventing an
    explanation.
    """
    if engine is None:
        return None
    try:
        board = chess.Board(fen)
        move = chess.Move.from_uci((move_uci or "").strip())
    except (ValueError, TypeError):
        return None
    if move not in board.legal_moves:
        return None

    board.push(move)
    lines = analysis_lines(engine, board.copy(), depth=15, multipv=1)
    if not lines:
        return None

    line = lines[0]
    pv = line.get("pv") or []
    if not pv:
        return None

    # Do not display an unvalidated or partial engine variation. Convert
    # each move back to canonical SAN while checking legality in sequence.
    validated_pv = []
    replay = board.copy()
    try:
        for san in pv[:3]:
            reply = replay.parse_san(san)
            validated_pv.append(replay.san(reply))
            replay.push(reply)
    except (ValueError, TypeError):
        return None
    reply_san = validated_pv[0]
    score_cp = line.get("score_cp")
    # ChessEngine reports from the side to move, which is now the opponent.
    eval_pawns = round(-score_cp / 100.0, 1) if score_cp is not None else None
    student_san = chess.Board(fen).san(move)

    mate = line.get("mate")
    if mate is not None:
        direction = "the opponent has" if mate > 0 else "you still have"
        assessment = f"{direction} a forced mate in {abs(mate)}"
    elif eval_pawns is not None:
        if eval_pawns > 0:
            assessment = f"you are still ahead by about {eval_pawns} pawns"
        elif eval_pawns < 0:
            assessment = f"you stand about {abs(eval_pawns)} pawns worse"
        else:
            assessment = "the position is approximately equal"
    else:
        assessment = "this is the engine's best response"

    text = (
        f"After {student_san}, the opponent answers {reply_san}; "
        f"{assessment}. The position is reset — try again."
    )

    return {
        "student_move_san": student_san,
        "reply_san": reply_san,
        "line_san": validated_pv,
        "eval_after_pawns": eval_pawns,
        "restore_fen": fen,
        "text": text,
    }


def srs_quality(
    independent: bool = False,
    hints_used: int = 0,
    wrong_before_solve: bool = False,
    revealed: bool = False,
    skipped: bool = False,
    unverified: bool = False,
) -> int | None:
    """Map a task outcome to an SM-2 quality score (plan Faza 2).

    independent correct = 5; correct with a small hint = 3; wrong before the
    solution = 2; solution revealed = 1; skipped or unverified = None (the
    schedule must not move).
    """
    if skipped or unverified:
        return None
    if revealed:
        return 1
    if independent:
        return 5
    if wrong_before_solve:
        return 2
    if hints_used > 0:
        return 3
    return None
