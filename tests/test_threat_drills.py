"""Sanity tests for puzzles/threat-drills.json (no Stockfish needed)."""

from __future__ import annotations

import json
from pathlib import Path

import chess
import pytest

DRILLS = Path(__file__).resolve().parent.parent / "puzzles" / "threat-drills.json"
FIELDS = {
    "id",
    "fen",
    "has_threat",
    "threat_san",
    "threat_uci",
    "target_squares",
    "source",
    "motif",
}


@pytest.fixture(scope="module")
def drills() -> list[dict]:
    data = json.loads(DRILLS.read_text())
    assert isinstance(data, list)
    return data


def test_file_loads_with_reasonable_size(drills):
    assert 80 <= len(drills) <= 150


def test_schema_fields_present(drills):
    for item in drills:
        assert set(item) >= FIELDS, item.get("id")
        assert isinstance(item["has_threat"], bool)
        assert isinstance(item["target_squares"], list)
        assert isinstance(item["source"], str) and ":" in item["source"]
        assert isinstance(item["motif"], str) and item["motif"]


def test_every_fen_valid(drills):
    for item in drills:
        board = chess.Board(item["fen"])
        assert board.is_valid(), item["id"]
        assert not board.is_game_over(), item["id"]
        assert not board.is_check(), item["id"]  # null move must be legal


def test_ids_unique(drills):
    ids = [item["id"] for item in drills]
    assert len(ids) == len(set(ids))
    fens = [" ".join(item["fen"].split()[:3]) for item in drills]
    assert len(fens) == len(set(fens))


def test_threat_move_legal_after_null_move(drills):
    for item in drills:
        if not item["has_threat"]:
            continue
        board = chess.Board(item["fen"])
        board.push(chess.Move.null())
        move = chess.Move.from_uci(item["threat_uci"])
        assert move in board.legal_moves, item["id"]
        assert board.san(move) == item["threat_san"], item["id"]


def test_threat_items_have_valid_targets(drills):
    for item in drills:
        if not item["has_threat"]:
            continue
        assert item["target_squares"], item["id"]
        board = chess.Board(item["fen"])
        for sq_name in item["target_squares"]:
            piece = board.piece_at(chess.parse_square(sq_name))
            assert piece is not None and piece.color == board.turn, (
                item["id"],
                sq_name,
            )


def test_quiet_items_have_empty_threat_fields(drills):
    for item in drills:
        if item["has_threat"]:
            continue
        assert item["threat_san"] is None
        assert item["threat_uci"] is None
        assert item["target_squares"] == []
        assert item["motif"] == "quiet"


def test_quiet_ratio(drills):
    quiet = sum(1 for item in drills if not item["has_threat"])
    ratio = quiet / len(drills)
    assert 0.20 <= ratio <= 0.45, ratio
