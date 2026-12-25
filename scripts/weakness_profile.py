"""Weakness profile — aggregates mistakes across games into ranked weakness
categories that drive targeted training.

Pure logic module: no MCP/server imports, no wall clock, no engine. Callers
(see the MCP wiring in mcp-server/server.py) read the raw data files and pass
plain lists.

Every mistake is classified along up to three axes:
  severity — from cp_loss: blunder >= 300, mistake 151-299, inaccuracy 81-150
  tactic   — the motif present on the mistake (fork, pin, skewer, back_rank_mate,
             discovered_attack, double_check, promotion, checkmate — the set
             scripts/motif_detector.py emits). Unknown/generic motif values
             (e.g. "tactics") are ignored for this axis.
  phase    — from fullmove number: opening <= 12, middlegame 13-30, endgame > 30.
             Entries without move_number count toward phase:unknown in stats
             but are never ranked (not actionable).

Category score: count x min(avg_cp_loss, 600) / 100. The clamp keeps one
extreme 900-cp blunder from outweighing ten 200-cp mistakes.
"""

from __future__ import annotations

# (min cp_loss inclusive, name), checked high band first
SEVERITY_BANDS: tuple[tuple[int, str], ...] = (
    (300, "blunder"),
    (151, "mistake"),
    (81, "inaccuracy"),
)

# (max fullmove inclusive, name); above the last band is endgame
PHASE_BANDS: tuple[tuple[int, str], ...] = (
    (12, "opening"),
    (30, "middlegame"),
)

# Motif names emitted by scripts/motif_detector.py detect_all_motifs()
KNOWN_MOTIFS = frozenset({
    "fork", "pin", "skewer", "back_rank_mate",
    "discovered_attack", "double_check", "promotion", "checkmate",
})

MAX_RANKED = 8
MAX_EXAMPLES = 3
CP_CLAMP = 600


def classify_severity(cp_loss: int) -> str | None:
    """Map cp_loss to its severity band, or None below the inaccuracy band."""
    for threshold, name in SEVERITY_BANDS:
        if cp_loss >= threshold:
            return name
    return None


def classify_phase(move_number: int | None) -> str:
    """Map a fullmove number to its game phase; None -> 'unknown'."""
    if move_number is None:
        return "unknown"
    for upper, name in PHASE_BANDS:
        if move_number <= upper:
            return name
    return "endgame"


def classify_entry(entry: dict) -> list[str]:
    """Classify one normalized mistake into its category strings.

    Args:
        entry: {"cp_loss": int, "motif": str|None, "move_number": int|None,
                "fen": str, "source": str}

    Returns:
        Category list, e.g. ["severity:blunder", "tactic:fork", "phase:opening"].
        Entries below the inaccuracy band yield [].
    """
    categories: list[str] = []
    severity = classify_severity(entry["cp_loss"])
    if severity is None:
        return []
    categories.append(f"severity:{severity}")
    motif = entry.get("motif")
    if motif in KNOWN_MOTIFS:
        categories.append(f"tactic:{motif}")
    phase = classify_phase(entry.get("move_number"))
    if phase != "unknown":
        categories.append(f"phase:{phase}")
    return categories


def _normalize(card: dict, source: str) -> dict | None:
    """Normalize a raw SRS card / mined-mistake row; None if malformed.

    The row's own move_number (from-games mistakes carry it) is kept when
    present and int-convertible; otherwise it stays None (phase unknown).
    """
    cp_loss = card.get("cp_loss")
    fen = card.get("fen")
    if not isinstance(cp_loss, (int, float)) or not isinstance(fen, str) or not fen:
        return None
    move_number = card.get("move_number")
    if not isinstance(move_number, int) or isinstance(move_number, bool):
        move_number = None
    motif = card.get("motif")
    if not isinstance(motif, str):
        motif = None
    return {
        "cp_loss": int(cp_loss),
        "motif": motif,
        "move_number": move_number,
        "fen": fen,
        "source": source,
    }


def build_profile(
    srs_cards: list[dict],
    game_mistakes: list[dict],
    generated_at: str | None = None,
) -> dict:
    """Build a ranked weakness profile from SRS cards and mined game mistakes.

    Args:
        srs_cards: Rows from data/srs_cards.json (fen, cp_loss, motif; no move
            numbers — their phase counts as unknown).
        game_mistakes: Rows from puzzles/from-games.json (additionally carry
            move_number and source_file).
        generated_at: ISO timestamp supplied by the caller (module is clock-free).

    Returns:
        {"generated_at", "stats": {...}, "weaknesses": [ranked entries]}.
        Each weakness: category, count, avg_cp_loss, score, examples
        (max 3: {fen, source, cp_loss}). phase:unknown never ranks.
    """
    stats: dict[str, int] = {
        "srs_cards_used": 0,
        "game_mistakes_used": 0,
        "skipped_entries": 0,
        "phase_unknown_count": 0,
    }
    buckets: dict[str, dict] = {}

    def _consume(entry: dict) -> None:
        categories = classify_entry(entry)
        if not categories:
            return
        for category in categories:
            bucket = buckets.setdefault(
                category,
                {"cp_losses": [], "examples": []},
            )
            bucket["cp_losses"].append(entry["cp_loss"])
            if len(bucket["examples"]) < MAX_EXAMPLES:
                bucket["examples"].append(
                    {"fen": entry["fen"], "source": entry["source"], "cp_loss": entry["cp_loss"]}
                )
        if classify_phase(entry.get("move_number")) == "unknown":
            stats["phase_unknown_count"] += 1

    for card in srs_cards:
        normalized = _normalize(card, source="srs")
        if normalized is None:
            stats["skipped_entries"] += 1
        else:
            stats["srs_cards_used"] += 1
            _consume(normalized)

    for mistake in game_mistakes:
        normalized = _normalize(mistake, source=f"game:{mistake.get('source_file', 'unknown')}")
        if normalized is None:
            stats["skipped_entries"] += 1
        else:
            stats["game_mistakes_used"] += 1
            _consume(normalized)

    weaknesses = []
    for category, bucket in buckets.items():
        if category == "phase:unknown":
            continue
        count = len(bucket["cp_losses"])
        avg_cp_loss = sum(bucket["cp_losses"]) / count
        score = count * min(avg_cp_loss, CP_CLAMP) / 100
        weaknesses.append({
            "category": category,
            "count": count,
            "avg_cp_loss": round(avg_cp_loss, 1),
            "score": round(score, 2),
            "examples": bucket["examples"],
        })
    weaknesses.sort(key=lambda w: (-w["score"], -w["count"], w["category"]))
    weaknesses = weaknesses[:MAX_RANKED]

    return {
        "generated_at": generated_at,
        "stats": stats,
        "weaknesses": weaknesses,
    }


# Static mapping: weakness category -> training material. Categories not
# listed (and phase:unknown) fall back to SRS review — the due cards ARE the
# examples of that weakness.
DRILL_MAP: dict[str, dict] = {
    "tactic:fork": {"puzzle_file": "puzzles/forks.json",
                    "action": "Solve fork puzzles until 3 in a row feel obvious."},
    "tactic:pin": {"puzzle_file": "puzzles/pins.json",
                   "action": "Solve pin puzzles; say the pinned piece out loud."},
    "tactic:skewer": {"puzzle_file": "puzzles/skewers.json",
                      "action": "Solve skewer puzzles; check both ray directions."},
    "tactic:back_rank_mate": {"puzzle_file": "puzzles/back-rank.json",
                              "action": "Solve back-rank puzzles; scan the 8th/1st rank first."},
    "tactic:checkmate": {"puzzle_file": "puzzles/checkmate-patterns.json",
                         "action": "Solve checkmate-pattern puzzles."},
    "tactic:promotion": {"puzzle_file": "puzzles/beginner-endgames.json",
                         "action": "Practice pawn-promotion endgames."},
    "tactic:discovered_attack": {"puzzle_file": "puzzles/forks.json",
                                 "action": "Practice discovered attacks via tactical sets."},
    "tactic:double_check": {"puzzle_file": "puzzles/checkmate-patterns.json",
                            "action": "Practice double-check combinations."},
    "phase:opening": {"puzzle_file": "puzzles/opening-moves.json",
                      "action": "Drill next-book-move, then call suggest_opening "
                                "to pick a level-appropriate repertoire line."},
    "phase:endgame": {"puzzle_file": "puzzles/beginner-endgames.json",
                      "action": "Work through beginner endgames with full focus."},
}


def recommend_drills(profile: dict, n: int = 3) -> list[dict]:
    """Turn the top-n ranked weaknesses into a concrete drill plan.

    Args:
        profile: Output of build_profile.
        n: How many weaknesses to address.

    Returns:
        List of {category, reason, action, puzzle_file? | srs_review:True},
        in ranked order. Empty profile -> empty list (caller decides defaults).
    """
    drills: list[dict] = []
    for weakness in profile.get("weaknesses", [])[:n]:
        category = weakness["category"]
        reason = (
            f"{weakness['count']} occurrences, avg {weakness['avg_cp_loss']}cp lost"
        )
        mapping = DRILL_MAP.get(category)
        if mapping is None:
            drills.append({
                "category": category,
                "reason": reason,
                "action": "Review due SRS cards — they are your own examples of this weakness.",
                "srs_review": True,
            })
        else:
            drills.append({
                "category": category,
                "reason": reason,
                "action": mapping["action"],
                "puzzle_file": mapping["puzzle_file"],
            })
    return drills


def accuracy_trend(session_logs: list[dict], limit: int = 10) -> list[float]:
    """Extract the most recent accuracy percentages from session logs.

    Args:
        session_logs: Session log dicts (data/sessions/*.json), any order.
        limit: Keep only the last `limit` values.

    Returns:
        Accuracy percentages ordered by session_id ascending (which encodes
        session order, session_001 < session_002 ...). Missing accuracy_pct
        entries are skipped.
    """
    values: list[tuple[str, float]] = []
    for log in session_logs:
        accuracy = log.get("accuracy_pct")
        if isinstance(accuracy, (int, float)) and not isinstance(accuracy, bool):
            values.append((str(log.get("session_id", "")), float(accuracy)))
    values.sort(key=lambda pair: pair[0])
    return [accuracy for _, accuracy in values[-limit:]]
