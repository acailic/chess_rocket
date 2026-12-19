"""Visualization trainer ("Zamisli liniju").

Reuses verified multi-move tactics from ``puzzles/``. The board shows the
puzzle's starting position; the first ``2 * level`` plies of the solution are
given as text only, and the player must name the next move of the solution
in the position they have to imagine. A move that gives mate is also
accepted.
"""

from __future__ import annotations

import json
import os
import random
from pathlib import Path

import chess

# Tactical sets with forcing lines (positional / rook-endgame sets are quiet
# and often have alternative good moves, so they are left out).
SOURCE_FILES = (
    "checkmate-patterns.json",
    "back-rank.json",
    "forks.json",
    "pins.json",
    "skewers.json",
    "advanced-tactics.json",
    "from-games.json",
    "beginner-endgames.json",
)
LEVELS = (1, 2)
_HISTORY = 20


def _load_items(puzzles_dir: Path) -> list[dict]:
    items: list[dict] = []
    for name in SOURCE_FILES:
        path = puzzles_dir / name
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict):
            data = data.get("puzzles", [])
        for idx, p in enumerate(data):
            if isinstance(p, dict) and p.get("fen") and p.get("solution_moves"):
                items.append({**p, "id": f"{path.stem}:{idx}"})
    return items


def _line_boards(item: dict) -> list[chess.Board] | None:
    """Boards before each solution ply; None if the line is not legal."""
    try:
        board = chess.Board(item["fen"])
        boards = [board.copy()]
        for uci in item["solution_moves"]:
            mv = chess.Move.from_uci(uci)
            if mv not in board.legal_moves:
                return None
            board.push(mv)
            boards.append(board.copy())
        return boards
    except (ValueError, KeyError):
        return None


def build_pool(puzzles_dir: str | Path, level: int) -> list[dict]:
    """Puzzles whose solution is long enough for ``level`` and legal."""
    need = 2 * level + 1
    pool = []
    for item in _load_items(Path(puzzles_dir)):
        if len(item["solution_moves"]) < need:
            continue
        if _line_boards(item) is None:
            continue
        pool.append(item)
    return pool


def find_item(puzzles_dir: str | Path, drill_id: str) -> dict | None:
    for item in _load_items(Path(puzzles_dir)):
        if item["id"] == drill_id:
            return item
    return None


def format_line(fen: str, uci_moves: list[str]) -> str:
    """Numbered SAN text, e.g. '1. Qxd8+ Qxd8' or '12... Kf8 13. Rc1'."""
    board = chess.Board(fen)
    parts: list[str] = []
    for i, uci in enumerate(uci_moves):
        mv = chess.Move.from_uci(uci)
        num = board.fullmove_number
        if board.turn == chess.WHITE:
            parts.append(f"{num}. {board.san(mv)}")
        elif i == 0:
            parts.append(f"{num}... {board.san(mv)}")
        else:
            parts.append(board.san(mv))
        board.push(mv)
    return " ".join(parts)


def make_drill(item: dict, level: int) -> dict:
    """Public drill view: start position and the given moves, no answer."""
    shown = item["solution_moves"][: 2 * level]
    board = chess.Board(item["fen"])
    return {
        "id": item["id"],
        "level": level,
        "fen": item["fen"],
        "side": "white" if board.turn == chess.WHITE else "black",
        "shown_text": format_line(item["fen"], shown),
        "shown_count": len(shown),
    }


def pick_drill(puzzles_dir: str | Path, level: int, exclude: set[str] | None = None,
               rng: random.Random | None = None) -> dict | None:
    pool = build_pool(puzzles_dir, level)
    if not pool:
        return None
    exclude = exclude or set()
    fresh = [p for p in pool if p["id"] not in exclude] or pool
    return make_drill((rng or random).choice(fresh), level)


def _parse_answer(board: chess.Board, answer: str) -> chess.Move | None:
    text = (answer or "").strip().replace("0-0-0", "O-O-O").replace("0-0", "O-O")
    if not text:
        return None
    candidates = [text]
    if text[0] in "nbrqk" and len(text) > 2:
        # 'nxc7' → 'Nxc7'. Pawn moves like 'bxc3' parse as typed first, so
        # only the fallback capitalises.
        candidates.append(text[0].upper() + text[1:])
    for cand in candidates:
        try:
            return board.parse_san(cand)
        except ValueError:
            pass
    try:
        mv = chess.Move.from_uci(text.lower())
        if mv in board.legal_moves:
            return mv
    except ValueError:
        pass
    return None


def check_answer(item: dict, level: int, answer: str) -> dict:
    """Grade the answer in the imagined position after the shown plies."""
    boards = _line_boards(item)
    if boards is None:
        raise ValueError("puzzle line is not legal")
    k = 2 * level
    if len(item["solution_moves"]) <= k:
        raise ValueError("puzzle too short for this level")
    hidden = boards[k]
    expected = chess.Move.from_uci(item["solution_moves"][k])
    move = _parse_answer(hidden, answer)
    result = {
        "legal": move is not None,
        "correct": False,
        "mate": False,
        "your_san": hidden.san(move) if move else None,
        "solution_san": hidden.san(expected),
        "line_text": format_line(item["fen"], item["solution_moves"]),
        "line_uci": list(item["solution_moves"]),
        "imagined_fen": hidden.fen(),
        "explanation": item.get("explanation", ""),
    }
    if move is not None:
        after = hidden.copy()
        after.push(move)
        result["mate"] = after.is_checkmate()
        result["correct"] = move == expected or result["mate"]
    return result


# ── Stats ───────────────────────────────────────────────────────────────

def load_stats(path: str | Path) -> dict:
    p = Path(path)
    base = {"levels": {}, "last": []}
    if not p.exists():
        return base
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return base
    if not isinstance(data, dict) or not isinstance(data.get("levels"), dict):
        return base
    data.setdefault("last", [])
    return data


def record_result(path: str | Path, level: int, correct: bool, drill_id: str) -> dict:
    stats = load_stats(path)
    lv: dict = stats["levels"].setdefault(
        str(level), {"attempts": 0, "correct": 0, "streak": 0, "best": 0}
    )
    lv["attempts"] += 1
    if correct:
        lv["correct"] += 1
        lv["streak"] += 1
        lv["best"] = max(lv["best"], lv["streak"])
    else:
        lv["streak"] = 0
    stats["last"] = (stats["last"] + [{"id": drill_id, "level": level, "correct": correct}])[-_HISTORY:]
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return stats
