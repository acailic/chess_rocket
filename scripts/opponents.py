"""Styled engine opponents (plan §5 Faza 4).

A style is realized as a preference-ordered choice among legal engine
candidates, bounded by quality: the picked move may be weaker than the
engine's best, but never by more than the style's centipawn cap. Styles are
teaching partners, not difficulty hacks:

- queen-rush: brings the queen out early (opening phase only)
- attacker: prefers checks and captures among near-best moves
- careless: sometimes leaves a minor piece loosely defended/en prise

Fallback: when analysis is unavailable the plain engine move is returned.
"""

from __future__ import annotations

import random

import chess

# Maximum centipawn drop from the engine's best move a style may choose.
# queen-rush needs headroom: early queen sorties are usually ~1-1.5 pawns
# worse, which is exactly the weakness being taught against.
OPINION_STYLE_BOUNDS = {
    "queen-rush": 250,
    "attacker": 150,
    "careless": 250,
}

_QUEEN_RUSH_MAX_MOVE = 10  # opening phase only
_CANDIDATE_MOVES = 8  # wide enough that early-queen moves appear as candidates


def _parse_candidates(board: chess.Board, lines: list[dict]) -> list[tuple[chess.Move, int]]:
    candidates: list[tuple[chess.Move, int]] = []
    for line in lines:
        pv = line.get("pv") or []
        if not pv:
            continue
        try:
            move = board.parse_san(pv[0])
        except ValueError:
            continue
        if move in board.legal_moves:
            candidates.append((move, int(line.get("score_cp") or 0)))
    return candidates


def _leaves_piece_loose(board: chess.Board, move: chess.Move) -> bool:
    """True if `move` leaves one of the mover's pieces attacked and undefended."""
    after = board.copy()
    after.push(move)
    mover = not after.turn
    for square, piece in after.piece_map().items():
        if piece.color != mover or piece.piece_type in (
            chess.KING,
            chess.PAWN,
            chess.QUEEN,
        ):
            continue
        attackers = after.attackers(not mover, square)
        if attackers and not after.attackers(mover, square):
            return True
    return False


def pick_styled_move(
    board: chess.Board,
    engine,
    style: str,
    rng_seed: int | None = None,
) -> chess.Move:
    """Pick a move for the styled opponent.

    Args:
        board: Position to move in (side to move = opponent).
        engine: Object with analyse_position(board, depth, multipv) and
            (fallback) get_engine_move(board).
        style: One of OPINION_STYLE_BOUNDS.
        rng_seed: Seed for the tie-break RNG (deterministic per seed).

    Returns:
        A legal move — style-preferred within the quality bound, else best.
    """
    rng = random.Random(rng_seed if rng_seed is not None else 0)

    from scripts.training_feedback import analysis_lines

    lines = analysis_lines(
        engine, board.copy(), depth=10, multipv=_CANDIDATE_MOVES
    )

    candidates = _parse_candidates(board, lines)
    if not candidates:
        try:
            return engine.get_engine_move(board)
        except Exception:
            return next(iter(board.legal_moves))

    best_score = max(score for _move, score in candidates)
    cap = OPINION_STYLE_BOUNDS.get(style, 0)
    eligible = [
        move for move, score in candidates if best_score - score <= cap
    ]
    if not eligible:
        return candidates[0][0]  # best move

    if style == "queen-rush" and board.fullmove_number <= _QUEEN_RUSH_MAX_MOVE:
        for move in eligible:
            piece = board.piece_at(move.from_square)
            if piece and piece.piece_type == chess.QUEEN:
                return move

    if style == "attacker":
        forced = [
            move
            for move in eligible
            if board.gives_check(move)
            or board.piece_at(move.to_square) is not None
        ]
        if forced:
            return forced[0]

    if style == "careless":
        loose = [move for move in eligible if _leaves_piece_loose(board, move)]
        if loose and rng.random() < 0.6:
            return loose[0]

    # Tie-break among eligible by seeded RNG, best-first bias
    return eligible[rng.randrange(len(eligible))] if len(eligible) > 1 else eligible[0]
