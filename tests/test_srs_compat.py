"""Tests for SRS next_review date-format compatibility (plan Phase 0).

SRSManager writes next_review as an ISO 8601 string, but historical cards may
carry numeric epoch timestamps (old writes) and corrupt cards may carry junk.
All readers must parse ISO, legacy numeric and numeric-string values, and use
a defined procedure (treat as due) for unparseable ones.

Regression: dashboard_server._serve_srs_cards compared the ISO string against
numeric time.time() -> TypeError -> HTTP 500 for real cards.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

from scripts.srs import SRSManager, is_card_due, parse_next_review

_SAMPLE_FEN = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"


def _card(next_review) -> dict:
    return {
        "id": "c1",
        "fen": _SAMPLE_FEN,
        "next_review": next_review,
        "interval_hours": 4,
        "ease_factor": 2.5,
        "repetitions": 0,
        "quality_history": [],
        "classification": "mistake",
    }


def _write_cards(tmp_path, cards) -> str:
    path = tmp_path / "srs_cards.json"
    path.write_text(json.dumps(cards), encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------------------
# parse_next_review
# ---------------------------------------------------------------------------


def test_parse_iso_with_timezone():
    dt = datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert parse_next_review(dt.isoformat()) == dt


def test_parse_iso_naive_assumes_utc():
    parsed = parse_next_review("2024-01-01T12:00:00")
    assert parsed is not None
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    assert parsed.hour == 12


def test_parse_legacy_numeric_epoch():
    epoch = 1700000000.0
    parsed = parse_next_review(epoch)
    assert parsed == datetime.fromtimestamp(epoch, tz=timezone.utc)


def test_parse_legacy_numeric_string():
    epoch = 1700000000
    parsed = parse_next_review(str(epoch))
    assert parsed == datetime.fromtimestamp(epoch, tz=timezone.utc)


def test_parse_invalid_returns_none():
    assert parse_next_review("not-a-date") is None
    assert parse_next_review(None) is None
    assert parse_next_review("") is None
    assert parse_next_review({"weird": 1}) is None


# ---------------------------------------------------------------------------
# is_card_due — shared selection used by SRS layer and the web flow
# ---------------------------------------------------------------------------


def test_iso_card_due_and_not_due():
    now = datetime.now(timezone.utc)
    assert is_card_due(_card((now - timedelta(minutes=1)).isoformat()), now)
    assert not is_card_due(_card((now + timedelta(hours=1)).isoformat()), now)


def test_legacy_numeric_card_due_and_not_due():
    now = datetime.now(timezone.utc)
    past = (now - timedelta(minutes=5)).timestamp()
    future = (now + timedelta(hours=2)).timestamp()
    assert is_card_due(_card(past), now)
    assert not is_card_due(_card(future), now)


def test_unparseable_card_treated_as_due():
    # Defined procedure: surface broken cards for review instead of crashing
    # or silently hiding them; a successful review rewrites a clean ISO value.
    assert is_card_due(_card("garbage"), datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# SRSManager with mixed-format cards
# ---------------------------------------------------------------------------


def test_manager_due_cards_with_legacy_numeric(tmp_path):
    past = time.time() - 3600
    future = time.time() + 3600
    path = _write_cards(
        tmp_path,
        [_card(past), _card(future), _card("2024-01-01T00:00:00+00:00")],
    )
    manager = SRSManager(cards_path=path)
    due = manager.get_due_cards()
    # Past numeric + old ISO are due; future numeric is not. All cards share
    # id "c1" here, so count instead.
    assert len(due) == 2


def test_manager_stats_with_mixed_formats_no_crash(tmp_path):
    path = _write_cards(
        tmp_path,
        [
            _card(time.time() - 10),
            _card("2024-01-01T00:00:00+00:00"),
            _card("junk"),
        ],
    )
    manager = SRSManager(cards_path=path)
    stats = manager.get_stats()
    assert stats["total"] == 3
    assert stats["due"] == 3  # junk counts as due (defined procedure)


def test_reviewing_unparseable_card_rewrites_iso(tmp_path):
    path = _write_cards(tmp_path, [_card("junk")])
    manager = SRSManager(cards_path=path)
    updated = manager.review_card("c1", quality=4)
    assert "T" in updated["next_review"]  # clean ISO rewrite
    # Re-read: the fixed card must now parse cleanly
    reloaded = SRSManager(cards_path=path)
    assert reloaded.get_stats()["total"] == 1


# ---------------------------------------------------------------------------
# Server-side due filtering (fixes the /api/srs 500 regression)
# ---------------------------------------------------------------------------


def test_due_cards_sorted_chronologically_mixed_formats(tmp_path):
    """Mixed ISO/epoch values must sort by parsed time, not lexically."""
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    older = (now - timedelta(hours=2)).isoformat()
    newest = (now - timedelta(minutes=1)).timestamp()  # epoch, due
    oldest = (now - timedelta(days=1)).isoformat()
    cards = [_card(newest), _card(older), _card(oldest)]
    manager = SRSManager(cards_path=_write_cards(tmp_path, cards))
    due = manager.get_due_cards()
    parsed = [parse_next_review(c["next_review"]) for c in due]
    assert parsed == sorted(parsed)


def test_server_filter_due_cards_iso_vs_epoch():
    from scripts.dashboard_server import _filter_due_srs_cards

    now = datetime.now(timezone.utc)
    cards = [
        _card((now - timedelta(minutes=1)).isoformat()),  # ISO, due
        _card((now + timedelta(days=1)).isoformat()),     # ISO, not due
        _card(time.time() - 60),                          # legacy numeric, due
        _card("corrupt"),                                 # unparseable -> due
    ]
    due = _filter_due_srs_cards(cards, now)
    assert len(due) == 3


def test_real_manager_card_round_trips_through_server_filter(tmp_path):
    """Acceptance: a card created through SRSManager is readable and due-
    countable through the web flow without a TypeError."""
    from scripts.dashboard_server import _filter_due_srs_cards

    manager = SRSManager(
        cards_path=str(tmp_path / "srs_cards.json")
    )
    card = manager.add_card(
        fen=_SAMPLE_FEN,
        player_move="e5",
        best_move="d5",
        cp_loss=45,
        classification="inaccuracy",
    )
    # Card was created 4h in the future: not due yet
    now = datetime.now(timezone.utc)
    assert len(_filter_due_srs_cards([card], now)) == 0
    # Simulate due time passing
    later = now + timedelta(hours=5)
    assert len(_filter_due_srs_cards([card], later)) == 1
