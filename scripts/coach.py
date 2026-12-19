"""Chess move fact extractor for the live coach.

Pure python-chess functions; no engine calls.  Results are consumed by
coach_voice.py which turns them into Serbian text messages.
"""

from __future__ import annotations

import chess

# ---------------------------------------------------------------------------
# Piece values (cp) — same table as threats.py
# ---------------------------------------------------------------------------

_PIECE_VALUES: dict[chess.PieceType, int] = {
    chess.PAWN: 100,
    chess.KNIGHT: 300,
    chess.BISHOP: 320,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 10_000,
}

_CENTER_SQUARES = frozenset({chess.D4, chess.E4, chess.D5, chess.E5})

_MINOR_PIECES = frozenset({chess.KNIGHT, chess.BISHOP})

# Starting squares for minor pieces (used for the "undeveloped" check)
_MINOR_START: dict[chess.Color, list[chess.Square]] = {
    chess.WHITE: [chess.B1, chess.C1, chess.F1, chess.G1],
    chess.BLACK: [chess.B8, chess.C8, chess.F8, chess.G8],
}

# Queen starting squares
_QUEEN_START: dict[chess.Color, chess.Square] = {
    chess.WHITE: chess.D1,
    chess.BLACK: chess.D8,
}

# King starting squares
_KING_START: dict[chess.Color, chess.Square] = {
    chess.WHITE: chess.E1,
    chess.BLACK: chess.E8,
}

# Back rank by color
_BACK_RANK: dict[chess.Color, chess.Bitboard] = {
    chess.WHITE: chess.BB_RANK_1,
    chess.BLACK: chess.BB_RANK_8,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------



def _hanging(board: chess.Board, color: chess.Color) -> list[dict]:
    """Pieces of ``color`` (not the king) attacked and undefended, or attacked
    by a lower-valued piece."""
    out: list[dict] = []
    for sq in chess.SQUARES:
        p = board.piece_at(sq)
        if p is None or p.color != color or p.piece_type == chess.KING:
            continue
        attackers = board.attackers(not color, sq)
        if not attackers:
            continue
        value = _PIECE_VALUES.get(p.piece_type, 0)
        cheaper = any(
            _PIECE_VALUES.get(board.piece_at(a).piece_type, 0) < value
            for a in attackers
            if board.piece_at(a)
        )
        if not board.attackers(color, sq) or cheaper:
            out.append(
                {"square": chess.square_name(sq), "piece": chess.PIECE_NAMES[p.piece_type]}
            )
    return out

def describe_move(board_before: chess.Board, move: chess.Move) -> dict:
    """Describe a move in terms of tactical and strategic facts.

    Args:
        board_before: Board position *before* the move is made.
        move: The move to describe.

    Returns:
        dict with keys:
          san, piece, color, is_capture, captured, is_check, is_castle,
          develops, center, attacks, hangs, allows_mate
    """
    mover_color = board_before.turn
    enemy_color = not mover_color

    # Gather SAN and piece before modifying the board
    san = board_before.san(move)
    piece_obj = board_before.piece_at(move.from_square)
    piece_name = chess.PIECE_NAMES[piece_obj.piece_type] if piece_obj else "pawn"
    color = "white" if mover_color == chess.WHITE else "black"

    # Capture information
    is_capture = board_before.is_capture(move)
    captured_obj: chess.Piece | None = None
    if is_capture:
        if board_before.is_en_passant(move):
            ep_sq = chess.square(
                chess.square_file(move.to_square),
                chess.square_rank(move.from_square),
            )
            captured_obj = board_before.piece_at(ep_sq)
        else:
            captured_obj = board_before.piece_at(move.to_square)
    captured_name = chess.PIECE_NAMES[captured_obj.piece_type] if captured_obj else None

    # Castling
    is_castle = board_before.is_castling(move)

    # Build board after the move
    board_after = board_before.copy()
    board_after.push(move)
    is_check = board_after.is_check()

    to_sq = move.to_square

    # Develops: minor piece moves off its back rank
    develops = False
    if piece_obj and piece_obj.piece_type in _MINOR_PIECES and not is_castle:
        back_rank = _BACK_RANK[mover_color]
        if chess.BB_SQUARES[move.from_square] & back_rank:
            develops = True

    # Center: to-square is a center square, or moved piece attacks >= 2 center squares
    center = False
    if not is_castle:
        if to_sq in _CENTER_SQUARES:
            center = True
        else:
            center_attacks = sum(
                1
                for sq in _CENTER_SQUARES
                if sq in board_after.attacks(to_sq)
            )
            if center_attacks >= 2:
                center = True

    # Attacks: enemy pieces worth >= 300 attacked from new square
    attacks: list[dict] = []
    if not is_castle:
        for sq in board_after.attacks(to_sq):
            ep = board_after.piece_at(sq)
            if (
                ep
                and ep.color == enemy_color
                and _PIECE_VALUES.get(ep.piece_type, 0) >= 300
            ):
                attacks.append(
                    {
                        "square": chess.square_name(sq),
                        "piece": chess.PIECE_NAMES[ep.piece_type],
                    }
                )

    # Hangs: mover's pieces that are after the move undefended or attacked by
    # a lower-value piece. "new" is False for a piece that was already en prise
    # before the move (and did not move), so the coach does not blame this move.
    before = {h["square"] for h in _hanging(board_before, mover_color)}
    moved_to = chess.square_name(move.to_square)
    hangs = [
        dict(h, new=not (h["square"] in before and h["square"] != moved_to))
        for h in _hanging(board_after, mover_color)
    ]
    hangs.sort(key=lambda h: not h["new"])

    # Allows mate: does the opponent have a forced mate in 1 after this move?
    allows_mate = False
    for opp_move in board_after.legal_moves:
        board_tmp = board_after.copy()
        board_tmp.push(opp_move)
        if board_tmp.is_checkmate():
            allows_mate = True
            break

    return {
        "san": san,
        "piece": piece_name,
        "color": color,
        "is_capture": is_capture,
        "captured": captured_name,
        "is_check": is_check,
        "is_castle": is_castle,
        "develops": develops,
        "center": center,
        "attacks": attacks,
        "hangs": hangs,
        "allows_mate": allows_mate,
    }


def critical_moment(
    board: chess.Board,
    lines: list[dict],
    prev_cp: int | None,
) -> dict | None:
    """Decide if the current position is a critical moment.

    Args:
        board: Current board (side to move = player).
        lines: List of ``{"move_uci": str, "cp": int}`` dicts, best first.
               cp is from the side to move; mate → ±10000.
        prev_cp: Eval (from player's perspective) before the previous move,
                 or None if unknown.

    Returns:
        ``{"kind": "only_move"|"opportunity", "from_square": str}`` or None.
        "opportunity" wins when both conditions apply simultaneously.
    """
    if not lines:
        return None

    best_cp = lines[0]["cp"]
    best_uci = lines[0]["move_uci"]

    try:
        best_from = chess.square_name(chess.Move.from_uci(best_uci).from_square)
    except Exception:
        best_from = best_uci[:2]

    is_opportunity = best_cp >= 200 and (
        prev_cp is None or best_cp - prev_cp >= 200
    )

    is_only_move = (
        len(lines) >= 2
        and lines[0]["cp"] - lines[1]["cp"] >= 150
        and lines[0]["cp"] > -300
    )

    if is_opportunity:
        return {"kind": "opportunity", "from_square": best_from}
    if is_only_move:
        return {"kind": "only_move", "from_square": best_from}
    return None


def phase_remarks(
    board: chess.Board,
    player_color: str,
    already: list[str],
) -> list[str]:
    """Return phase-awareness codes not yet seen.

    Args:
        board: Current board position.
        player_color: "white" or "black".
        already: Codes already reported this game (not returned again).

    Returns:
        List of new code strings from:
          - "not_castled"
          - "queen_early"
          - "undeveloped"
    """
    color = chess.WHITE if player_color == "white" else chess.BLACK
    fullmove = board.fullmove_number
    codes: list[str] = []

    # not_castled: fullmove >= 10 and king still on starting square
    if "not_castled" not in already:
        king_sq = board.king(color)
        start_sq = _KING_START[color]
        if fullmove >= 10 and king_sq == start_sq:
            codes.append("not_castled")

    # queen_early: fullmove <= 6 and queen off its start square
    if "queen_early" not in already:
        queen_start = _QUEEN_START[color]
        queens = board.pieces(chess.QUEEN, color)
        if fullmove <= 6 and bool(queens) and queen_start not in queens:
            codes.append("queen_early")

    # undeveloped: fullmove >= 8 and >= 2 minor pieces on start squares
    if "undeveloped" not in already:
        if fullmove >= 8:
            count_on_start = sum(
                1
                for sq in _MINOR_START[color]
                if (p := board.piece_at(sq)) and p.color == color
                and p.piece_type in _MINOR_PIECES
            )
            if count_on_start >= 2:
                codes.append("undeveloped")

    return codes


def game_summary(
    annotations: list[dict],
    result: str,
    player_color: str,
) -> dict:
    """Summarise a completed game.

    Args:
        annotations: List of move-annotation dicts (each has "cp_loss", etc.).
        result: PGN result string ("1-0", "0-1", "1/2-1/2", "*").
        player_color: "white" or "black".

    Returns:
        dict with keys:
          outcome ("win"|"loss"|"draw"),
          key_moments (list[dict], up to 2, highest cp_loss >= 81),
          focus ("blunder_check"|"threats"|"keep_going").
    """
    # Outcome
    if result == "1/2-1/2":
        outcome = "draw"
    elif (result == "1-0" and player_color == "white") or (
        result == "0-1" and player_color == "black"
    ):
        outcome = "win"
    else:
        outcome = "loss"

    # Key moments: top 2 by cp_loss where cp_loss >= 81
    significant = sorted(
        (a for a in annotations if a.get("cp_loss", 0) >= 81),
        key=lambda a: a.get("cp_loss", 0),
        reverse=True,
    )
    key_moments = [
        {
            "ply": a["ply"],
            "move": a["move"],
            "best_move": a.get("best_move"),
            "cp_loss": a["cp_loss"],
        }
        for a in significant[:2]
    ]

    # Focus
    if any(a.get("cp_loss", 0) > 300 for a in annotations):
        focus = "blunder_check"
    elif any(151 <= a.get("cp_loss", 0) <= 300 for a in annotations):
        focus = "threats"
    else:
        focus = "keep_going"

    return {"outcome": outcome, "key_moments": key_moments, "focus": focus}
