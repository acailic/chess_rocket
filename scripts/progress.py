"""Record finished dashboard games in data/progress.json.

Finished games are counted once each (tracked by ``recorded_games``), so the
sync can run any number of times. Days with at least one finished game make up
``session_count`` and the day streak. Elo is never changed here.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

# One-move "finished" games are test positions, not real games.
MIN_PLAYER_MOVES = 2


def _load_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _player_accuracy(state: dict) -> float | None:
    if not state.get("move_annotations"):
        return None
    accuracy = state.get("accuracy")
    value = accuracy.get(state.get("player_color")) if isinstance(accuracy, dict) else None
    return float(value) if isinstance(value, (int, float)) else None


def _finished_games(games_dir: Path) -> list[tuple[datetime, str, dict]]:
    games = []
    for path in [*games_dir.glob("*.json"), *games_dir.glob("closed/*.json")]:
        state = _load_json(path)
        if not isinstance(state, dict) or not state.get("is_game_over"):
            continue
        offset = 0 if state.get("player_color") != "black" else 1
        if len((state.get("move_list") or [])[offset::2]) < MIN_PLAYER_MOVES:
            continue
        played = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        games.append((played, state.get("game_id") or path.stem, state))
    return sorted(games, key=lambda g: g[0])


def _seed_recorded(sessions_dir: Path) -> list[str]:
    """Games already counted by the MCP save_session tool."""
    logs = (_load_json(p) for p in sorted(sessions_dir.glob("*.json")))
    return [log["game_id"] for log in logs if isinstance(log, dict) and log.get("game_id")]


def _parse_day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def record_practice_day(progress: dict, day: date) -> None:
    """Count ``day`` toward the streak; repeat or earlier days change nothing."""
    last = _parse_day(progress.get("last_session_date"))
    if last is not None and day <= last:
        return
    consecutive = last is not None and day - last == timedelta(days=1)
    streak = progress.get("current_streak", 0) + 1 if consecutive else 1
    progress["session_count"] = progress.get("session_count", 0) + 1
    progress["current_streak"] = streak
    progress["best_streak"] = max(progress.get("best_streak", 0), streak)
    progress["last_session_date"] = day.isoformat()


def shown_streak(progress: dict, today: date) -> int:
    """Streak to display: 0 once a full day has been missed."""
    last = _parse_day(progress.get("last_session_date"))
    if last is None or (today - last).days > 1:
        return 0
    return progress.get("current_streak", 0)


def sync_progress(data_dir: Path) -> int:
    """Record finished games not counted yet; return how many were added."""
    path = data_dir / "progress.json"
    progress = _load_json(path)
    if progress is None and path.exists():
        return 0  # unreadable: never overwrite the player's data
    if not isinstance(progress, dict):
        progress = {"estimated_elo": 400, "current_phase": 1, "current_lesson": "1.1"}

    recorded = progress.get("recorded_games")
    if not isinstance(recorded, list):
        recorded = _seed_recorded(data_dir / "sessions")
    new = [g for g in _finished_games(data_dir / "games") if g[1] not in recorded]
    if not new:
        return 0

    for played, game_id, state in new:
        recorded.append(game_id)
        progress["total_games"] = progress.get("total_games", 0) + 1
        accuracy = _player_accuracy(state)
        if accuracy is not None:
            progress.setdefault("accuracy_history", []).append(accuracy)

        record_practice_day(progress, played.date())

    progress["recorded_games"] = recorded
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(progress, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return len(new)
