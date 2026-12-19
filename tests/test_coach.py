"""Tests for scripts/coach.py — chess move fact extractor.

TDD step 1: these tests are written before the implementation and must FAIL
when scripts/coach.py does not exist, then PASS once implemented.
"""

from __future__ import annotations

import chess
import pytest


# ---------------------------------------------------------------------------
# describe_move
# ---------------------------------------------------------------------------


def test_describe_capture_and_check():
    """Bxf7+ captures on f7 and gives check."""
    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/2B1P3/8/PPPP1PPP/RNBQK1NR w KQkq e6 0 3")
    # Verify FEN is legal
    assert board.is_valid()
    move = board.parse_san("Bxf7+")
    from scripts.coach import describe_move

    facts = describe_move(board, move)
    assert facts["is_capture"] is True
    assert facts["is_check"] is True
    assert facts["color"] == "white"
    assert facts["captured"] == "pawn"


def test_describe_castle():
    """O-O is detected as castling, not a capture."""
    # White can castle kingside; all intervening squares clear
    board = chess.Board("rnbqkb1r/pppp1ppp/4pn2/8/2B1P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 0 4")
    assert board.is_valid()
    move = board.parse_san("O-O")
    from scripts.coach import describe_move

    facts = describe_move(board, move)
    assert facts["is_castle"] is True
    assert facts["is_capture"] is False


def test_describe_develops_knight():
    """1.e4 e5 2.Nf3: knight develops (back-rank leave) and attacks == [] (pawn < 300)."""
    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq e6 0 2")
    assert board.is_valid()
    move = board.parse_san("Nf3")
    from scripts.coach import describe_move

    facts = describe_move(board, move)
    assert facts["develops"] is True
    assert facts["attacks"] == []  # e5 pawn is worth 100 < 300


def test_describe_hangs_piece():
    """Re5 moves into a square attacked by a black pawn — rook hangs."""
    # Black pawn on d6 attacks e5; white rook moves there undefended
    board = chess.Board("7k/8/3p4/8/4R3/8/8/7K w - - 0 1")
    assert board.is_valid()
    move = board.parse_san("Re5")
    from scripts.coach import describe_move

    facts = describe_move(board, move)
    assert len(facts["hangs"]) > 0
    assert facts["hangs"][0]["square"] == "e5"
    assert facts["hangs"][0]["piece"] == "rook"


def test_describe_allows_mate():
    """After 1.f3 e5 2.g4?? Black has Qh4# — allows_mate True."""
    # Board before white's g4: after 1.f3 e5
    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/8/5P2/PPPPP1PP/RNBQKBNR w KQkq e6 0 2")
    assert board.is_valid()
    move = board.parse_san("g4")
    from scripts.coach import describe_move

    facts = describe_move(board, move)
    assert facts["allows_mate"] is True


# ---------------------------------------------------------------------------
# critical_moment
# ---------------------------------------------------------------------------


def test_critical_only_move():
    """Gap >= 150cp and best > -300 → only_move with correct from_square."""
    from scripts.coach import critical_moment

    board = chess.Board()
    lines = [{"move_uci": "e2e4", "cp": 50}, {"move_uci": "d2d4", "cp": -150}]
    result = critical_moment(board, lines, None)
    assert result is not None
    assert result["kind"] == "only_move"
    assert result["from_square"] == "e2"


def test_critical_opportunity():
    """When both conditions apply, opportunity wins."""
    from scripts.coach import critical_moment

    board = chess.Board()
    # lines[0].cp=300 >= 200, diff=250 >= 200 → opportunity
    # Also gap 300-100=200 >= 150 → only_move condition, but opportunity wins
    lines = [{"move_uci": "e2e4", "cp": 300}, {"move_uci": "d2d4", "cp": 100}]
    result = critical_moment(board, lines, 50)
    assert result is not None
    assert result["kind"] == "opportunity"
    assert result["from_square"] == "e2"


def test_critical_none_when_close():
    """Gap 40cp — neither condition met → None."""
    from scripts.coach import critical_moment

    board = chess.Board()
    lines = [{"move_uci": "e2e4", "cp": 50}, {"move_uci": "d2d4", "cp": 10}]
    result = critical_moment(board, lines, None)
    assert result is None


def test_critical_only_move_needs_two_lines():
    """only_move requires at least 2 lines; with 1 line and cp < 200 → None."""
    from scripts.coach import critical_moment

    board = chess.Board()
    lines = [{"move_uci": "e2e4", "cp": 50}]  # cp < 200 so no opportunity either
    result = critical_moment(board, lines, None)
    assert result is None


def test_critical_only_move_suppressed_when_losing():
    """only_move not returned when lines[0].cp <= -300."""
    from scripts.coach import critical_moment

    board = chess.Board()
    lines = [{"move_uci": "e2e4", "cp": -300}, {"move_uci": "d2d4", "cp": -600}]
    result = critical_moment(board, lines, None)
    assert result is None


# ---------------------------------------------------------------------------
# phase_remarks
# ---------------------------------------------------------------------------


def test_phase_not_castled_once():
    """not_castled returned once; not returned again when in already."""
    from scripts.coach import phase_remarks

    # White king on e1 at fullmove 10 — has not castled
    board = chess.Board("rnbq1rk1/pppp1ppp/4pn2/2b5/2B1P3/5N2/PPPP1PPP/RNBQK2R w KQ - 0 10")
    assert board.is_valid()

    codes = phase_remarks(board, "white", [])
    assert "not_castled" in codes

    # Second call with not_castled in already — not returned again
    codes2 = phase_remarks(board, "white", ["not_castled"])
    assert "not_castled" not in codes2


def test_phase_queen_early():
    """queen_early: white queen off d1 at fullmove <= 6."""
    from scripts.coach import phase_remarks

    # White queen on e3, fullmove 3
    board = chess.Board("rnbqkbnr/pppp1ppp/4p3/8/4P3/4Q3/PPPP1PPP/RNB1KBNR w KQkq - 0 3")
    assert board.is_valid()

    codes = phase_remarks(board, "white", [])
    assert "queen_early" in codes


def test_phase_undeveloped():
    """undeveloped: >= 2 minor pieces on start squares at fullmove >= 8."""
    from scripts.coach import phase_remarks

    # Both white knights and bishops still on starting squares at move 8
    board = chess.Board("rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 8")
    assert board.is_valid()

    codes = phase_remarks(board, "white", [])
    assert "undeveloped" in codes


# ---------------------------------------------------------------------------
# game_summary
# ---------------------------------------------------------------------------


def test_summary_focus_blunder():
    """Any cp_loss > 300 → focus = blunder_check."""
    from scripts.coach import game_summary

    annotations = [
        {"ply": 10, "move": "Qxh7", "best_move": "Nf3", "cp_loss": 350},
        {"ply": 12, "move": "Ke2", "best_move": "O-O", "cp_loss": 100},
    ]
    result = game_summary(annotations, "1-0", "white")
    assert result["outcome"] == "win"
    assert result["focus"] == "blunder_check"


def test_summary_focus_threats():
    """Any cp_loss 151-300 (and no blunder) → focus = threats."""
    from scripts.coach import game_summary

    annotations = [
        {"ply": 4, "move": "Ke2", "best_move": "O-O", "cp_loss": 200},
    ]
    result = game_summary(annotations, "0-1", "white")
    assert result["outcome"] == "loss"
    assert result["focus"] == "threats"


def test_summary_key_moments_top2():
    """key_moments contains the top 2 by cp_loss with cp_loss >= 81."""
    from scripts.coach import game_summary

    annotations = [
        {"ply": 2, "move": "Nc3", "best_move": "Nf3", "cp_loss": 90},
        {"ply": 4, "move": "Ke2", "best_move": "O-O", "cp_loss": 200},
        {"ply": 6, "move": "Qxh7", "best_move": "Nf3", "cp_loss": 320},
        {"ply": 8, "move": "h3", "best_move": "Nf3", "cp_loss": 30},  # excluded (< 81)
    ]
    result = game_summary(annotations, "1/2-1/2", "white")
    assert result["outcome"] == "draw"
    # Top 2 of {90, 200, 320} = 320 and 200
    assert len(result["key_moments"]) == 2
    losses = [m["cp_loss"] for m in result["key_moments"]]
    assert 320 in losses
    assert 200 in losses


def test_summary_draw_outcome():
    """result 1/2-1/2 → outcome draw regardless of player_color."""
    from scripts.coach import game_summary

    result = game_summary([], "1/2-1/2", "black")
    assert result["outcome"] == "draw"


def test_summary_win_for_black():
    """result 0-1 and player_color black → outcome win."""
    from scripts.coach import game_summary

    result = game_summary([], "0-1", "black")
    assert result["outcome"] == "win"


def test_hangs_marks_already_hanging_piece_as_not_new():
    """A piece that was already en prise before the move is flagged new=False."""
    from scripts.coach import describe_move

    board = chess.Board()
    for san in ["e4", "c6", "Nf3", "d5", "Bc4", "a5"]:
        board.push_san(san)
    facts = describe_move(board, board.parse_san("O-O"))
    c4 = [h for h in facts["hangs"] if h["square"] == "c4"]
    assert c4 and c4[0]["new"] is False


def test_hangs_new_piece_first():
    from scripts.coach import describe_move

    board = chess.Board()
    for san in ["e4", "c6", "Nf3", "d5"]:
        board.push_san(san)
    facts = describe_move(board, board.parse_san("Bc4"))
    assert facts["hangs"][0]["square"] == "c4"
    assert facts["hangs"][0]["new"] is True
