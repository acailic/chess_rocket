"""Tests for scripts/coach_voice.py — Serbian coach message templates.

TDD step 1: written before implementation; must FAIL until coach_voice.py exists.
"""

from __future__ import annotations

import re

import chess
import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_FACTS_KNIGHT_DEVELOP = {
    "san": "Nf3",
    "piece": "knight",
    "color": "white",
    "is_capture": False,
    "captured": None,
    "is_check": False,
    "is_castle": False,
    "develops": True,
    "center": True,
    "attacks": [],
    "hangs": [],
    "allows_mate": False,
}

_FACTS_CAPTURE = {
    "san": "Bxf7+",
    "piece": "bishop",
    "color": "white",
    "is_capture": True,
    "captured": "pawn",
    "is_check": True,
    "is_castle": False,
    "develops": False,
    "center": False,
    "attacks": [],
    "hangs": [],
    "allows_mate": False,
}

_ANN_BLUNDER = {
    "classification": "blunder",
    "best_move": "O-O",
    "cp_loss": 350,
}

_ANN_BEST = {
    "classification": "best",
    "best_move": None,
    "cp_loss": 0,
}


# ---------------------------------------------------------------------------
# engine_move
# ---------------------------------------------------------------------------


def test_engine_move_threat_is_question_with_reveal():
    """engine_move with a threat → type=question, priority=high, reveal set."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=42)
    threat = {
        "has_threat": True,
        "explanation": "Your knight on e5 is hanging.",
        "threat_moves_san": ["Nxe5"],
        "target_squares": ["e5"],
    }
    msg = voice.engine_move(_FACTS_KNIGHT_DEVELOP, threat, ply=2)
    assert msg["moment"] == "engine_move"
    assert msg["type"] == "question"
    assert msg["priority"] == "high"
    assert msg["reveal"] is not None
    assert len(msg["reveal"]) > 0


def test_engine_move_quiet_describes():
    """engine_move with no threat → type=info, priority=normal, reveal=None."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=42)
    msg = voice.engine_move(_FACTS_KNIGHT_DEVELOP, None, ply=4)
    assert msg["moment"] == "engine_move"
    assert msg["type"] == "info"
    assert msg["priority"] == "normal"
    assert msg["reveal"] is None


def test_engine_move_no_threat_key_in_dict():
    """engine_move with threat dict where has_threat=False → behaves like no threat."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    threat = {
        "has_threat": False,
        "explanation": "No threat.",
        "threat_moves_san": [],
        "target_squares": [],
    }
    msg = voice.engine_move(_FACTS_KNIGHT_DEVELOP, threat, ply=4)
    assert msg["type"] == "info"


# ---------------------------------------------------------------------------
# before_move
# ---------------------------------------------------------------------------


def test_before_move_never_names_move():
    """before_move text must not contain any SAN of legal moves in the starting position."""
    from scripts.coach_voice import TemplateVoice

    board = chess.Board()
    voice = TemplateVoice(elo=800, seed=0)
    critical = {"kind": "only_move", "from_square": "e2"}
    msg = voice.before_move(critical, ply=4)
    assert msg is not None

    legal_sans = set(board.san(m) for m in board.legal_moves)
    for san in legal_sans:
        assert san not in msg["text"], f"Message names move {san!r}: {msg['text']!r}"


def test_before_move_only_move_shape():
    """only_move → type=warn, priority=high, actions contains hint."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    msg = voice.before_move({"kind": "only_move", "from_square": "e2"}, ply=4)
    assert msg["type"] == "warn"
    assert msg["priority"] == "high"
    assert "hint" in msg["actions"]


def test_before_move_opportunity_shape():
    """opportunity → type=question, priority=high, actions contains hint."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    msg = voice.before_move({"kind": "opportunity", "from_square": "d1"}, ply=6)
    assert msg["type"] == "question"
    assert msg["priority"] == "high"
    assert "hint" in msg["actions"]


def test_before_move_none_on_no_critical():
    """before_move(None, ...) → None."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    assert voice.before_move(None, ply=4) is None


# ---------------------------------------------------------------------------
# after_move
# ---------------------------------------------------------------------------


def test_after_move_blunder_offers_undo():
    """Blunder → type=teach, priority=high, actions=[undo]."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    facts = dict(_FACTS_KNIGHT_DEVELOP, hangs=[{"square": "g1", "piece": "knight"}])
    msg = voice.after_move(facts, _ANN_BLUNDER, ply=10, last_low_ply=None)
    assert msg is not None
    assert msg["type"] == "teach"
    assert msg["priority"] == "high"
    assert "undo" in msg["actions"]
    assert msg["moment"] == "after_move"


def test_after_move_low_cadence():
    """Good moves: at most one low-priority per 6-ply gap."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    # ply=10, last_low_ply=8 → gap=2 < 6 → None
    msg = voice.after_move(_FACTS_KNIGHT_DEVELOP, _ANN_BEST, ply=10, last_low_ply=8)
    assert msg is None

    # ply=10, last_low_ply=4 → gap=6 >= 6 → message
    msg2 = voice.after_move(_FACTS_KNIGHT_DEVELOP, _ANN_BEST, ply=10, last_low_ply=4)
    assert msg2 is not None
    assert msg2["priority"] == "low"


def test_after_move_low_cadence_first_time():
    """When last_low_ply is None, low-priority message is returned."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    msg = voice.after_move(_FACTS_KNIGHT_DEVELOP, _ANN_BEST, ply=4, last_low_ply=None)
    assert msg is not None


def test_after_move_inaccuracy_shape():
    """Inaccuracy → type=warn, priority=normal."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    ann = {"classification": "inaccuracy", "best_move": "Nf3", "cp_loss": 90}
    msg = voice.after_move(_FACTS_KNIGHT_DEVELOP, ann, ply=4, last_low_ply=None)
    assert msg is not None
    assert msg["type"] == "warn"
    assert msg["priority"] == "normal"


# ---------------------------------------------------------------------------
# phase
# ---------------------------------------------------------------------------


def test_phase_message_has_text():
    """phase() returns a message dict with non-empty text."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    for code in ("not_castled", "queen_early", "undeveloped"):
        msg = voice.phase(code, ply=20)
        assert msg["moment"] == "phase"
        assert msg["text"]
        assert msg["ply"] == 20


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------


def test_summary_message_shape():
    """summary() returns a message with moment=summary."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    s = {"outcome": "win", "key_moments": [], "focus": "keep_going"}
    msg = voice.summary(s, ply=40)
    assert msg["moment"] == "summary"
    assert msg["text"]


# ---------------------------------------------------------------------------
# General constraints
# ---------------------------------------------------------------------------


def test_messages_max_two_sentences():
    """All message texts have at most 2 sentence-ending punctuation marks."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    texts: list[str] = []

    texts.append(voice.engine_move(_FACTS_KNIGHT_DEVELOP, None, ply=2)["text"])

    before = voice.before_move({"kind": "only_move", "from_square": "e2"}, ply=4)
    if before:
        texts.append(before["text"])

    facts_bad = dict(_FACTS_KNIGHT_DEVELOP, hangs=[{"square": "g1", "piece": "knight"}])
    after = voice.after_move(facts_bad, _ANN_BLUNDER, ply=6, last_low_ply=None)
    if after:
        texts.append(after["text"])

    for code in ("not_castled", "queen_early", "undeveloped"):
        texts.append(voice.phase(code, ply=20)["text"])

    texts.append(voice.summary({"outcome": "win", "key_moments": [], "focus": "keep_going"}, ply=40)["text"])

    for text in texts:
        endings = len(re.findall(r"[.!?]+", text))
        assert endings <= 2, f"Too many sentence endings ({endings}) in: {text!r}"


def test_low_elo_wording_differs():
    """elo=400 and elo=1200 produce different engine_move text."""
    from scripts.coach_voice import TemplateVoice

    low = TemplateVoice(elo=400, seed=0)
    high = TemplateVoice(elo=1200, seed=0)
    facts = dict(_FACTS_KNIGHT_DEVELOP, develops=True)

    msg_low = low.engine_move(facts, None, ply=2)
    msg_high = high.engine_move(facts, None, ply=2)
    assert msg_low["text"] != msg_high["text"]


def test_ids_unique_per_moment_and_ply():
    """id is moment-ply; different plies produce different ids."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    m1 = voice.engine_move(_FACTS_KNIGHT_DEVELOP, None, ply=2)
    m2 = voice.engine_move(_FACTS_KNIGHT_DEVELOP, None, ply=4)
    assert m1["id"] == "engine_move-2"
    assert m2["id"] == "engine_move-4"
    assert m1["id"] != m2["id"]


def test_message_has_all_required_keys():
    """Every message dict contains the required keys."""
    from scripts.coach_voice import TemplateVoice

    required = {"id", "moment", "ply", "type", "priority", "text", "actions", "reveal"}
    voice = TemplateVoice(elo=800, seed=0)

    msgs = [
        voice.engine_move(_FACTS_KNIGHT_DEVELOP, None, ply=2),
        voice.before_move({"kind": "only_move", "from_square": "e2"}, ply=4),
        voice.after_move(_FACTS_KNIGHT_DEVELOP, _ANN_BLUNDER, ply=6, last_low_ply=None),
        voice.phase("not_castled", ply=20),
        voice.summary({"outcome": "win", "key_moments": [], "focus": "keep_going"}, ply=40),
    ]
    for msg in msgs:
        if msg is None:
            continue
        missing = required - set(msg.keys())
        assert not missing, f"Missing keys {missing} in {msg}"
