"""Optional weekly review (plan §5 Faza 4).

Summarizes what is retained, what is still in practice, how many spaced-
repetition cards are due, and gives exactly one concrete recommendation —
all derived from saved learning data (skills.json, srs_cards.json).
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.learning_store import LearningStore
from scripts.srs import is_card_due


def _due_count(srs_path: Path) -> int:
    try:
        cards = json.loads(srs_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    if not isinstance(cards, list):
        return 0
    return sum(1 for c in cards if isinstance(c, dict) and is_card_due(c))


def build_weekly_review(
    store: LearningStore,
    srs_path: str | Path = "data/srs_cards.json",
) -> dict:
    """Build the weekly summary from persisted data (no side effects)."""
    skills = store.all_skills()
    retained = sorted(
        s for s, rec in skills.items() if rec.get("status") == "retained"
    )
    learning = sorted(
        s for s, rec in skills.items() if rec.get("status") == "learning"
    )
    learned = sorted(
        s for s, rec in skills.items() if rec.get("status") == "learned"
    )
    due = _due_count(Path(srs_path))

    if learning:
        skill = learning[0]
        rec = skills[skill]
        seen = rec.get("positions_seen", 0)
        correct = rec.get("first_try_correct", 0)
        need = max(1, int(seen * 0.8) - correct)
        recommendation = (
            f"Focus next on '{skill}': about {need} more own solves to make it stick."
        )
    elif due > 0:
        recommendation = (
            f"Clear your {due} due review card{'s' if due > 1 else ''} to lock in what you learned."
        )
    elif learned:
        recommendation = "The lessons are learned; return for their scheduled reviews to check retention."
    elif retained:
        recommendation = (
            "All practiced skills look retained — start the next curriculum mission."
        )
    else:
        recommendation = "Start your first daily mission to begin the learning path."

    return {
        "retained": retained,
        "learning": learning,
        "learned": learned,
        "due_reviews": due,
        "recommendation": recommendation,
    }
