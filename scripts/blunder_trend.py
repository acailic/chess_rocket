"""Blunder trend: how many blunders/mistakes the player makes per game, over time.

Reads saved game states from ``data/games/*.json`` (written by the dashboard
server) and counts the player's move annotations by classification. Games are
ordered by file modification time (the last time the game was touched).

The headline number for a ~400 Elo player is *blunders per game*: when that
falls, the player is playing better regardless of short-term Elo noise.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

# Games with fewer annotated player moves than this are noise (aborted games,
# test positions) and would drag the average toward zero.
MIN_PLAYER_MOVES = 5
# How many games to compare in the "recent vs previous" window.
WINDOW = 5
# Relative change in average blunders that counts as a real trend.
TREND_THRESHOLD = 0.2


def _game_entry(path: Path, min_moves: int) -> dict | None:
    try:
        state = json.loads(path.read_text())
        mtime = path.stat().st_mtime
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(state, dict):
        return None
    annotations = [a for a in state.get("move_annotations") or [] if isinstance(a, dict)]
    if len(annotations) < min_moves:
        return None

    counts = {"blunder": 0, "mistake": 0, "inaccuracy": 0}
    for ann in annotations:
        cls = ann.get("classification")
        if cls in counts:
            counts[cls] += 1

    player_moves = len(annotations)
    return {
        "game_id": state.get("game_id", path.stem),
        "date": time.strftime("%Y-%m-%d", time.localtime(mtime)),
        "timestamp": mtime,
        "result": state.get("result"),
        "finished": bool(state.get("is_game_over")),
        "player_color": state.get("player_color"),
        "player_moves": player_moves,
        "blunders": counts["blunder"],
        "mistakes": counts["mistake"],
        "inaccuracies": counts["inaccuracy"],
        "blunders_per_10": round(counts["blunder"] * 10 / player_moves, 2),
    }


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def summarize(games: list[dict], window: int = WINDOW) -> dict:
    """Compare average blunders/game of the last ``window`` games to the ones before."""
    recent = games[-window:]
    previous = games[-2 * window : -window] if len(games) > window else []
    avg_recent = _avg([g["blunders"] for g in recent])
    avg_previous = _avg([g["blunders"] for g in previous])

    if avg_recent is None or avg_previous is None:
        trend = "not_enough"
    elif avg_previous == 0:
        trend = "flat" if avg_recent == 0 else "worse"
    else:
        change = (avg_recent - avg_previous) / avg_previous
        if change <= -TREND_THRESHOLD:
            trend = "better"
        elif change >= TREND_THRESHOLD:
            trend = "worse"
        else:
            trend = "flat"

    return {
        "games": len(games),
        "avg_blunders": _avg([g["blunders"] for g in games]),
        "avg_recent": avg_recent,
        "avg_previous": avg_previous,
        "window": window,
        "trend": trend,
        "clean_games": sum(1 for g in games if g["blunders"] == 0),
    }


def blunder_trend(games_dir: Path, limit: int = 30, min_moves: int = MIN_PLAYER_MOVES) -> dict:
    """Return per-game blunder counts (oldest first, last ``limit`` games) plus a summary.

    The summary is computed over all qualifying games, not only the returned slice.
    """
    games: list[dict] = []
    if games_dir.exists():
        for path in [*games_dir.glob("*.json"), *games_dir.glob("closed/*.json")]:
            entry = _game_entry(path, min_moves)
            if entry is not None:
                games.append(entry)
    games.sort(key=lambda g: g["timestamp"])
    for i, g in enumerate(games, start=1):
        g["index"] = i
    return {
        "games": games[-limit:] if limit > 0 else games,
        "summary": summarize(games),
        "min_moves": min_moves,
    }
