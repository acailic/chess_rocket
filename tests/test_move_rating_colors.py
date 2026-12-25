"""Move ratings must treat White and Black the same."""

from __future__ import annotations

import chess
import pytest

import scripts.dashboard_server as ds


def _rate(moves: list[str], move: str, color: str) -> dict:
    board = chess.Board()
    for san in moves:
        board.push_san(san)
    ply = len(moves)
    annotations, _ = ds._annotate_player_move(
        board, board.parse_san(move), move, [], ply, color
    )
    if not annotations:
        pytest.skip("Stockfish not available")
    return annotations[0]


@pytest.mark.parametrize("moves,move,color", [
    (["e4", "e5", "a3", "Nf6"], "Qg4", "white"),
    (["e4", "e5", "Nf3"], "Qg5", "black"),
])
def test_hanging_the_queen_is_a_blunder(moves, move, color):
    rating = _rate(moves, move, color)
    assert rating["classification"] == "blunder"
    assert rating["cp_loss"] > 500


@pytest.mark.parametrize("moves,move,color", [
    ([], "a4", "white"),
    (["e4"], "a5", "black"),
])
def test_quiet_move_is_not_a_blunder(moves, move, color):
    assert _rate(moves, move, color)["cp_loss"] < 200
