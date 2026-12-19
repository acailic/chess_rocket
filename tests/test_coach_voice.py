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


def test_srb_piece_helper():
    """srb_piece() returns correct Serbian forms for all cases."""
    from scripts.coach_voice import srb_piece

    # nominative
    assert srb_piece("knight", "nom") == "skakač"
    assert srb_piece("queen", "nom") == "dama"
    assert srb_piece("rook", "nom") == "top"
    assert srb_piece("bishop", "nom") == "lovac"
    assert srb_piece("pawn", "nom") == "pešak"
    assert srb_piece("king", "nom") == "kralj"

    # accusative
    assert srb_piece("pawn", "acc") == "pešaka"
    assert srb_piece("knight", "acc") == "skakača"
    assert srb_piece("bishop", "acc") == "lovca"
    assert srb_piece("rook", "acc") == "top"   # inanimate masc: acc = nom
    assert srb_piece("queen", "acc") == "damu"
    assert srb_piece("king", "acc") == "kralja"

    # possessive accusative
    assert srb_piece("knight", "poss_acc") == "tvog skakača"
    assert srb_piece("queen", "poss_acc") == "tvoju damu"
    assert srb_piece("rook", "poss_acc") == "tvoj top"

    # unknown falls back
    assert srb_piece("dragon", "nom") == "dragon"


def test_after_move_hangs_names_best_move():
    """Blunder with hangs must include best_move in text and no English piece names."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    facts = dict(_FACTS_KNIGHT_DEVELOP, hangs=[{"square": "g1", "piece": "knight"}])
    ann = {"classification": "blunder", "best_move": "O-O", "cp_loss": 350}
    msg = voice.after_move(facts, ann, ply=8, last_low_ply=None)
    assert msg is not None
    assert "O-O" in msg["text"], f"best_move missing: {msg['text']!r}"
    assert "knight" not in msg["text"].lower(), f"English piece name in: {msg['text']!r}"
    assert "/" not in msg["text"], f"Slash in: {msg['text']!r}"


def test_after_move_allows_mate_names_best_move():
    """Allows-mate blunder text must include best_move."""
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=800, seed=0)
    facts = dict(_FACTS_KNIGHT_DEVELOP, allows_mate=True)
    ann = {"classification": "blunder", "best_move": "Ke2", "cp_loss": 10000}
    msg = voice.after_move(facts, ann, ply=10, last_low_ply=None)
    assert msg is not None
    assert "Ke2" in msg["text"], f"best_move missing: {msg['text']!r}"


def test_no_english_piece_names_in_sequence():
    """Running through a 10-ply game produces no English piece names or '/' in messages."""
    import re

    import chess

    from scripts.coach import describe_move
    from scripts.coach_voice import TemplateVoice

    # 1.e4 e5 2.Nf3 Nc6 3.Bc4 Nd4 4.Nxe5 Qg5 5.Nxf7 Qxg2
    moves_san = ["e4", "e5", "Nf3", "Nc6", "Bc4", "Nd4", "Nxe5", "Qg5", "Nxf7", "Qxg2"]

    board = chess.Board()
    voice = TemplateVoice(elo=400, seed=1)
    ENGLISH = re.compile(r"\b(pawn|knight|bishop|rook|queen|king)\b", re.IGNORECASE)

    all_texts: list[str] = []
    for i, san in enumerate(moves_san):
        board_before = board.copy()
        move = board_before.parse_san(san)
        facts = describe_move(board_before, move)
        ply = i + 1

        if board_before.turn == chess.WHITE:
            msg = voice.after_move(facts, None, ply=ply, last_low_ply=None)
        else:
            msg = voice.engine_move(facts, None, ply=ply)

        if msg:
            all_texts.append(msg["text"])
        board.push(move)

    assert all_texts, "No messages generated for 10-ply sequence"
    for text in all_texts:
        assert "/" not in text, f"Found '/' in: {text!r}"
        m = ENGLISH.search(text)
        assert m is None, f"Found English piece name {m.group()!r} in: {text!r}"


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


def test_after_best_move_names_concrete_reason():
    """Praise for a best move says what the move did, not only "Sjajno!"."""
    from scripts.coach_voice import TemplateVoice

    for elo in (400, 1000):
        voice = TemplateVoice(elo=elo, seed=3)
        msg = voice.after_move(
            _FACTS_KNIGHT_DEVELOP, {"classification": "best"}, ply=2, last_low_ply=None
        )
        assert "skakač" in msg["text"]
        assert msg["text"].count(".") + msg["text"].count("!") <= 2

    castle = dict(_FACTS_KNIGHT_DEVELOP, piece="king", san="O-O", is_castle=True, develops=False)
    msg = TemplateVoice(elo=800, seed=3).after_move(
        castle, {"classification": "great"}, ply=10, last_low_ply=None
    )
    assert "rokir" in msg["text"].lower()


def test_engine_threat_question_names_move_and_capture_names_piece():
    from scripts.coach_voice import TemplateVoice

    voice = TemplateVoice(elo=400, seed=1)
    threat = {"has_threat": True, "threat_moves_san": ["dxe4"], "target_squares": ["e4"],
              "target_piece": "pawn", "mate_threat": False}
    msg = voice.engine_move(dict(_FACTS_KNIGHT_DEVELOP, san="d5"), threat, ply=3)
    assert msg["text"].startswith("Protivnik je igrao d5.")

    cap = dict(_FACTS_KNIGHT_DEVELOP, san="dxc4", piece="pawn", is_capture=True,
               captured="bishop", develops=False, center=False)
    msg = voice.engine_move(cap, None, ply=5)
    assert msg["text"] == "Protivnik je igrao dxc4 i uzeo tvog lovca na c4."


def test_after_move_already_hanging_wording():
    from scripts.coach_voice import TemplateVoice

    facts = dict(_FACTS_KNIGHT_DEVELOP, san="O-O", is_castle=True,
                 hangs=[{"square": "c4", "piece": "bishop", "new": False}])
    msg = TemplateVoice(elo=800, seed=1).after_move(
        facts, {"classification": "mistake", "best_move": "exd5"}, ply=6, last_low_ply=None)
    assert msg["text"] == "O-O ne rešava problem: lovac na c4 je i dalje bez zaštite. Bolje je bilo exd5."


def test_threat_question_does_not_blame_last_move():
    """Threat questions ask what is threatened, not "what is he planning"."""
    from scripts.coach_voice import _ENGINE_THREAT_QUESTION

    assert all("planira" not in q for q in _ENGINE_THREAT_QUESTION)
