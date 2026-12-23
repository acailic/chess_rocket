"""Guided daily training: threats → own mistakes → visualization → lines.

One plan per day, frozen when the player starts, so the goal does not move.
State lives in ``data/learning/daily_training.json``. Difficulty of the threat
and visualization steps follows recent results: up above 80% correct, down
below 50%.
"""

from __future__ import annotations

import json
import os
import random
import threading
from datetime import date, timedelta
from pathlib import Path

MAX_LEVEL = 2
# Answers at the current level needed before it may change.
LEVEL_WINDOW = {"threats": 10, "viz": 8}
MISTAKE_CARDS = 3
MISTAKE_INTERVALS = (3, 7, 14, 30)  # days, after a clean solve
TITLES = {
    "threats": "Uoči pretnju",
    "mistakes": "Tvoje greške",
    "viz": "Zamisli liniju",
    "lines": "Linije otvaranja",
}
HARD_MOTIFS = {"fork", "pin", "skewer", "tactic"}
_KEEP_DAYS = 90
_LOCK = threading.Lock()


# ── Storage ─────────────────────────────────────────────────────────────

def load_state(path: str | Path) -> dict:
    p = Path(path)
    data = None
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            os.replace(p, p.with_suffix(".corrupt"))  # keep it, start fresh
    if not isinstance(data, dict):
        data = {}
    for key in ("days", "levels", "recent", "mistakes"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _save(path: str | Path, state: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    for old in sorted(state["days"])[:-_KEEP_DAYS]:
        del state["days"][old]
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


# ── Plan ────────────────────────────────────────────────────────────────

def due_mistakes(state: dict, cards: list[dict], today: date) -> list[dict]:
    """Own blunders and mistakes that are new or due again, worst first."""
    out, seen = [], set()
    for card in cards:
        fen = card["fen"]
        if card.get("classification") not in ("blunder", "mistake") or fen in seen:
            continue
        seen.add(fen)
        entry = state["mistakes"].get(fen)
        if entry is None or entry["due"] <= today.isoformat():
            out.append(card)
    return out


def _new_plan(state: dict, cards: list[dict], lines_available: int, today: date) -> dict:
    mistakes = due_mistakes(state, cards, today)[:MISTAKE_CARDS]
    # Without enough own mistakes the time goes to threats, the main weakness.
    threats = 10 + 2 * (MISTAKE_CARDS - len(mistakes))
    targets = [("threats", threats), ("mistakes", len(mistakes)),
               ("viz", 4), ("lines", min(2, lines_available))]
    return {"steps": [
        {"id": sid, "target": n, "correct": 0, "keys": [], "skipped": False,
         **({"fens": [c["fen"] for c in mistakes]} if sid == "mistakes" else {})}
        for sid, n in targets if n > 0
    ]}


def _handled(step: dict) -> bool:
    return step["skipped"] or len(step["keys"]) >= step["target"]


def _finished(day: dict) -> bool:
    return all(map(_handled, day["steps"])) and not all(s["skipped"] for s in day["steps"])


def streak(state: dict, today: date) -> int:
    """Consecutive finished days; today does not break it while still open."""
    def ok(d: date) -> bool:
        day = state["days"].get(d.isoformat())
        return bool(day) and _finished(day)

    d = today if ok(today) else today - timedelta(days=1)
    n = 0
    while ok(d):
        n += 1
        d -= timedelta(days=1)
    return n


def _view(state: dict, day: dict, started: bool, cards: list[dict], today: date) -> dict:
    by_fen = {c["fen"]: c for c in cards}
    steps = []
    for s in day["steps"]:
        step = {
            "id": s["id"], "title": TITLES[s["id"]], "target": s["target"],
            "done": len(s["keys"]), "correct": s["correct"], "keys": s["keys"],
            "skipped": s["skipped"], "handled": _handled(s),
        }
        if s["id"] in LEVEL_WINDOW:
            step["level"] = state["levels"].get(s["id"], 1)
        if s["id"] == "mistakes":
            step["cards"] = [by_fen[f] for f in s["fens"] if f in by_fen and f not in s["keys"]]
        steps.append(step)
    return {"date": today.isoformat(), "started": started, "finished": _finished(day),
            "handled": all(map(_handled, day["steps"])),
            "streak": streak(state, today), "steps": steps}


def today_view(path: str | Path, cards: list[dict], lines_available: int,
               start: bool = False, today: date | None = None) -> dict:
    """Today's plan. Without ``start`` an unstarted day is only a preview."""
    today = today or date.today()
    with _LOCK:
        state = load_state(path)
        day = state["days"].get(today.isoformat())
        started = day is not None
        if day is None:
            day = _new_plan(state, cards, lines_available, today)
            if start:
                state["days"][today.isoformat()] = day
                _save(path, state)
                started = True
        return _view(state, day, started, cards, today)


# ── Results ─────────────────────────────────────────────────────────────

def _adapt(state: dict, step_id: str, correct: bool) -> int:
    """Log the answer at the current level; return +1/-1/0 level change."""
    window = LEVEL_WINDOW[step_id]
    recent = (state["recent"].get(step_id, []) + [bool(correct)])[-window:]
    level = state["levels"].get(step_id, 1)
    change = 0
    if len(recent) == window:
        share = sum(recent) / window
        if share > 0.8 and level < MAX_LEVEL:
            change = 1
        elif share < 0.5 and level > 1:
            change = -1
    state["recent"][step_id] = [] if change else recent
    state["levels"][step_id] = level + change
    return change


def _schedule_mistake(state: dict, fen: str, correct: bool, today: date) -> None:
    box = min(state["mistakes"].get(fen, {}).get("box", 0) + 1, len(MISTAKE_INTERVALS)) if correct else 0
    days = MISTAKE_INTERVALS[box - 1] if box else 1
    state["mistakes"][fen] = {"box": box, "due": (today + timedelta(days=days)).isoformat()}


def record(path: str | Path, step_id: str, key: str = "", correct: bool = False,
           skip: bool = False, cards: list[dict] | None = None,
           today: date | None = None) -> dict:
    """Record one answer (or skip the step). Raises ValueError if not possible.

    The same key counts once; answers past the target do not change the score.
    """
    today = today or date.today()
    with _LOCK:
        state = load_state(path)
        day = state["days"].get(today.isoformat())
        if day is None:
            raise ValueError("training not started today")
        step = next((s for s in day["steps"] if s["id"] == step_id), None)
        if step is None:
            raise ValueError("unknown step")
        if not skip and not key:
            raise ValueError("key required")
        change = 0
        if not _handled(step):
            if skip:
                step["skipped"] = True
            elif key not in step["keys"]:
                if step_id == "mistakes":
                    if key not in step["fens"]:
                        raise ValueError("unknown mistake card")
                    _schedule_mistake(state, key, correct, today)
                step["keys"].append(key)
                step["correct"] += bool(correct)
                if step_id in LEVEL_WINDOW:
                    change = _adapt(state, step_id, correct)
            _save(path, state)
        view = _view(state, day, True, cards or [], today)
        view["level_change"] = change
        return view


# ── Threat drill selection ──────────────────────────────────────────────

def pick_threat_drill(drills: list[dict], level: int | None = None,
                      exclude: set[str] | None = None,
                      rng: random.Random | None = None) -> dict | None:
    """Random drill; with a level, a fixed share of quiet and hard positions."""
    rng = rng or random.Random()
    exclude = exclude or set()
    fresh = [d for d in drills if d.get("id") not in exclude] or drills
    if not fresh:
        return None
    if level is None:
        return rng.choice(fresh)
    quiet = [d for d in fresh if d.get("motif") == "quiet"]
    hard = [d for d in fresh if d.get("motif") in HARD_MOTIFS]
    easy = [d for d in fresh if d.get("motif") != "quiet" and d.get("motif") not in HARD_MOTIFS]
    weights = (0.3, 0.7, 0.0) if level <= 1 else (0.3, 0.15, 0.55)
    pools = [(pool, w) for pool, w in zip((quiet, easy, hard), weights) if pool and w]
    if not pools:
        return rng.choice(fresh)
    pool = rng.choices([p for p, _ in pools], [w for _, w in pools])[0]
    return rng.choice(pool)
