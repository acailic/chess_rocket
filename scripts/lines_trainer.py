"""Opening lines trainer: curated repertoire + spaced-repetition schedule.

The repertoire (``lessons/repertoire.json``) is static data: each line is a
list of SAN moves from the start position, the side the player trains, and
one-line Serbian notes keyed by ply index. The client drives the moves; this
module validates lines and keeps a per-line Leitner schedule in
``data/learning/lines_progress.json``.

Schedule: a line that is played without a mistake moves up one box
(due after 1, 3, 7, 14, 30 days). Any mistake resets it to box 0, due again
after 10 minutes. A line never played is "new" and is offered in learn mode.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import chess

BOX_INTERVALS = [timedelta(days=d) for d in (1, 3, 7, 14, 30)]
RETRY_INTERVAL = timedelta(minutes=10)
VALID_COLORS = ("white", "black")


# ── Repertoire ──────────────────────────────────────────────────────────

def validate_line(line: dict) -> list[str]:
    """Return a list of problems with a repertoire line (empty = valid)."""
    problems: list[str] = []
    lid = line.get("id") or "?"
    if not line.get("id"):
        problems.append("missing id")
    if line.get("color") not in VALID_COLORS:
        problems.append(f"{lid}: color must be white or black")
    moves = line.get("moves")
    if not isinstance(moves, list) or not moves:
        problems.append(f"{lid}: moves must be a non-empty list")
        return problems
    board = chess.Board()
    for i, san in enumerate(moves):
        try:
            board.push_san(san)
        except ValueError:
            problems.append(f"{lid}: illegal move {san!r} at ply {i}")
            return problems
    for key in (line.get("notes") or {}):
        if not str(key).isdigit() or int(key) >= len(moves):
            problems.append(f"{lid}: note key {key!r} out of range")
    color = line.get("color")
    first_own = 0 if color == "white" else 1
    if len(moves) <= first_own:
        problems.append(f"{lid}: no move for the training side")
    return problems


def load_repertoire(path: str | Path) -> list[dict]:
    """Load and validate repertoire lines. Raises ValueError on bad data."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    lines = data.get("lines") if isinstance(data, dict) else None
    if not isinstance(lines, list):
        raise ValueError("repertoire must have a 'lines' list")
    problems: list[str] = []
    seen: set[str] = set()
    for line in lines:
        problems += validate_line(line)
        if line.get("id") in seen:
            problems.append(f"duplicate id {line.get('id')!r}")
        seen.add(line.get("id"))
    if problems:
        raise ValueError("; ".join(problems))
    return lines


def own_ply_count(line: dict) -> int:
    """Number of moves the training side plays in the line."""
    n = len(line["moves"])
    return (n + 1) // 2 if line["color"] == "white" else n // 2


# ── Progress store ──────────────────────────────────────────────────────

def load_progress(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {"lines": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"lines": {}}
    if not isinstance(data, dict) or not isinstance(data.get("lines"), dict):
        return {"lines": {}}
    return data


def _save_progress(path: str | Path, data: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def line_status(entry: dict | None, now: datetime) -> str:
    """'new' (never played), 'due' (review now) or 'later' (scheduled)."""
    if not entry or not entry.get("reps"):
        return "new"
    due = _parse(entry.get("due"))
    if due is None or due <= now:
        return "due"
    return "later"


def lines_overview(lines: list[dict], progress: dict, now: datetime | None = None) -> dict:
    """Summarise every line with its schedule state (no moves exposed twice)."""
    now = now or datetime.now()
    out = []
    counts = {"new": 0, "due": 0, "later": 0}
    for line in lines:
        entry = progress["lines"].get(line["id"])
        status = line_status(entry, now)
        counts[status] += 1
        out.append({
            "id": line["id"],
            "name": line["name"],
            "color": line["color"],
            "group": line.get("group", ""),
            "trap": bool(line.get("trap")),
            "status": status,
            "box": (entry or {}).get("box", 0),
            "due": (entry or {}).get("due"),
            "reps": (entry or {}).get("reps", 0),
            "mistakes_total": (entry or {}).get("mistakes_total", 0),
            "own_moves": own_ply_count(line),
        })
    return {"lines": out, "counts": counts}


def next_line(lines: list[dict], progress: dict, now: datetime | None = None,
              color: str | None = None) -> tuple[dict, str] | None:
    """Pick the next line to train: most overdue first, then the first new one.

    Returns (line, mode) with mode 'review' or 'learn', or None when nothing
    is due and no new line is left.
    """
    now = now or datetime.now()
    pool = [ln for ln in lines if color in (None, ln["color"])]
    due = []
    for ln in pool:
        entry = progress["lines"].get(ln["id"])
        if line_status(entry, now) == "due":
            due.append((_parse(entry.get("due")) or now, ln))
    if due:
        due.sort(key=lambda t: t[0])
        return due[0][1], "review"
    for ln in pool:
        if line_status(progress["lines"].get(ln["id"]), now) == "new":
            return ln, "learn"
    return None


def record_line_result(path: str | Path, line_id: str, mistakes: int,
                       now: datetime | None = None) -> dict:
    """Update the schedule after a full run of a line; return its entry."""
    now = now or datetime.now()
    data = load_progress(path)
    entry: dict = data["lines"].get(line_id) or {"box": 0, "reps": 0, "mistakes_total": 0}
    mistakes = max(0, int(mistakes))
    entry["reps"] = entry.get("reps", 0) + 1
    entry["mistakes_total"] = entry.get("mistakes_total", 0) + mistakes
    entry["last_mistakes"] = mistakes
    entry["last"] = now.isoformat(timespec="seconds")
    if mistakes == 0:
        # First clean run lands in box 1 (due tomorrow); later runs climb.
        box = min(entry.get("box", 0) + 1, len(BOX_INTERVALS))
        entry["box"] = box
        entry["due"] = (now + BOX_INTERVALS[box - 1]).isoformat(timespec="seconds")
    else:
        entry["box"] = 0
        entry["due"] = (now + RETRY_INTERVAL).isoformat(timespec="seconds")
    data["lines"][line_id] = entry
    _save_progress(path, data)
    return entry
