"""Tests for the versioned learning store (plan Phase 0).

learning_store.py owns all runtime training records under data/learning/:
- sessions/<id>.json   — one LearningSession per file
- actions.json         — idempotent action log keyed by action_id
- skills.json          — SkillProgress per skill tag

Requirements from the plan:
- versioned records (schema_version) and validated identifiers
- cross-process safe read-modify-write (HTTP + MCP share the data)
- replaying the same action must not advance anything twice
- a stale action for a previous step must not move the session
- at most one active session per local profile
- corrupt files are recovered, never crash the flow
"""

from __future__ import annotations

import threading

import pytest

from scripts.learning_store import (
    LEARNING_SCHEMA_VERSION,
    LearningStore,
    StaleActionError,
)


def _sample_session(session_id="s1", **overrides) -> dict:
    session = {
        "id": session_id,
        "schema_version": LEARNING_SCHEMA_VERSION,
        "local_date": "2026-11-23",
        "timezone": "Europe/Belgrade",
        "theme": "fork",
        "selection_reason": "curriculum-next",
        "lesson_id": "lesson-fork",
        "lesson_version": 1,
        "task_ids": ["demo", "ch1", "ch2", "ch3"],
        "current_step": 0,
        "status": "active",
        "created_at": "2026-11-23T10:00:00+01:00",
        "updated_at": "2026-11-23T10:00:00+01:00",
        "attempts": [],
    }
    session.update(overrides)
    return session


def _sample_action(action_id="a1", session_id="s1", **overrides) -> dict:
    action = {
        "action_id": action_id,
        "type": "move",
        "session_id": session_id,
        "task_id": "ch1",
        "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        "move_uci": "e2e4",
        "expected_step": 0,
        "outcome": "correct",
        "hints_used": 0,
        "solution_revealed": False,
        "recorded_at": "2026-11-23T10:01:00+01:00",
    }
    action.update(overrides)
    return action


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------


def test_create_and_get_session_roundtrip(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    loaded = store.get_session("s1")
    assert loaded is not None
    assert loaded["theme"] == "fork"
    assert loaded["schema_version"] == LEARNING_SCHEMA_VERSION


def test_create_session_validates_required_fields(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    bad = _sample_session()
    del bad["lesson_id"]
    with pytest.raises(ValueError):
        store.create_session(bad)


def test_create_session_rejects_wrong_schema_version(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    with pytest.raises(ValueError):
        store.create_session(_sample_session(schema_version=999))


def test_at_most_one_active_session(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session("s1"))
    with pytest.raises(ValueError, match="active"):
        store.create_session(_sample_session("s2"))


def test_creating_same_active_session_twice_is_idempotent(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session("s1"))
    # Replay (e.g. double click on "Start") returns the existing session
    result = store.create_session(_sample_session("s1"))
    assert result["id"] == "s1"
    assert store.get_active_session()["id"] == "s1"


def test_new_session_allowed_after_previous_completes(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session("s1"))
    store.update_session(
        "s1",
        expected_step=None,
        mutator=lambda s: s.update(status="completed", current_step=3),
    )
    store.create_session(_sample_session("s2"))
    assert store.get_active_session()["id"] == "s2"


# ---------------------------------------------------------------------------
# Locked read-modify-write + stale action protection
# ---------------------------------------------------------------------------


def test_update_session_advances_step(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    updated = store.update_session(
        "s1", expected_step=0, mutator=lambda s: s.update(current_step=1)
    )
    assert updated["current_step"] == 1


def test_stale_step_update_rejected(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    store.update_session(
        "s1", expected_step=0, mutator=lambda s: s.update(current_step=1)
    )
    # Late duplicate from the previous step must not rewind the session
    with pytest.raises(StaleActionError):
        store.update_session(
            "s1", expected_step=0, mutator=lambda s: s.update(current_step=1)
        )
    assert store.get_session("s1")["current_step"] == 1


def test_concurrent_updates_all_land(tmp_path):
    """Two tabs / two processes: every distinct action survives."""
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())

    errors = []

    def worker(i: int) -> None:
        local = LearningStore(data_dir=str(tmp_path))
        try:
            # Each worker appends a distinct attempt; steps move forward only
            local.update_session(
                "s1",
                expected_step=None,
                mutator=lambda s, n=i: s.setdefault("attempts", []).append(
                    {"n": n}
                ),
            )
        except Exception as exc:  # pragma: no cover - failure reporting
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    attempts = store.get_session("s1")["attempts"]
    assert len(attempts) == 8
    assert len({a["n"] for a in attempts}) == 8


# ---------------------------------------------------------------------------
# Idempotent action log
# ---------------------------------------------------------------------------


def test_record_action_returns_created_true_first_time(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    result, created = store.record_action(_sample_action("a1"))
    assert created is True
    assert result["action_id"] == "a1"


def test_record_action_replay_returns_stored_result(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    store.record_action(_sample_action("a1"))
    result, created = store.record_action(_sample_action("a1"))
    assert created is False
    assert result["action_id"] == "a1"


def test_replayed_action_does_not_double_apply_to_session(tmp_path):
    """Acceptance: resending the same action must not move the schedule
    twice. The action log dedupes, and the session only counts each
    action_id once."""
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())

    def apply(action: dict) -> None:
        result, _created = store.record_action(action)
        store.update_session(
            "s1",
            expected_step=None,
            mutator=lambda s: _append_attempt_once(s, result),
        )

    def _append_attempt_once(session: dict, action_result: dict) -> None:
        attempts = session.setdefault("attempts", [])
        if not any(a.get("action_id") == action_result["action_id"] for a in attempts):
            attempts.append({"action_id": action_result["action_id"]})

    apply(_sample_action("a1"))
    apply(_sample_action("a1"))  # network retry / double click
    assert len(store.get_session("s1")["attempts"]) == 1


def test_action_with_unknown_session_id_rejected(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    with pytest.raises(ValueError):
        store.record_action(_sample_action("a1", session_id="nope"))


# ---------------------------------------------------------------------------
# Skill progress
# ---------------------------------------------------------------------------


def test_skill_progress_upsert(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.update_skill(
        "fork",
        positions_seen=3,
        first_try_correct=2,
        distinct_tasks=["t1", "t2", "t3"],
    )
    store.update_skill(
        "fork",
        positions_seen=4,
        first_try_correct=3,
        distinct_tasks=["t1", "t2", "t3", "t4"],
    )
    skill = store.get_skill("fork")
    assert skill["positions_seen"] == 4
    assert skill["first_try_correct"] == 3
    assert skill["distinct_tasks"] == ["t1", "t2", "t3", "t4"]


def test_skill_progress_derived_status(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.update_skill("fork", positions_seen=0, first_try_correct=0, distinct_tasks=[])
    fresh = store.get_skill("fork")
    assert fresh["status"] == "new"
    store.update_skill(
        "fork", positions_seen=5, first_try_correct=5, distinct_tasks=["a"] * 5
    )
    strong = store.get_skill("fork")
    assert strong["status"] == "learned"


def test_skill_evidence_merges_distinct_positions_and_requires_delayed_check(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    observations = {p: {"independent": True} for p in ("pos-a", "pos-b", "pos-c")}
    first = store.record_skill_evidence("fork", observations)
    assert first["status"] == "learned"
    assert first["positions_seen"] == 3
    duplicate = store.record_skill_evidence("fork", observations)
    assert duplicate["positions_seen"] == 3
    retained = store.record_skill_evidence("fork", {
        "pos-new-delayed": {"independent": True, "delayed_passed": True},
    })
    assert retained["status"] == "retained"
    assert retained["positions_seen"] == 4
    assert retained["first_try_correct"] == 4
    assert retained["delayed_checks_passed"] == 1


# ---------------------------------------------------------------------------
# Corruption recovery
# ---------------------------------------------------------------------------


def test_corrupt_actions_file_recovered(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    store.record_action(_sample_action("a1"))
    # Simulate a crash mid-save: truncated JSON
    (tmp_path / "actions.json").write_text('{"a1": {"acti', encoding="utf-8")
    store2 = LearningStore(data_dir=str(tmp_path))
    result, created = store2.record_action(_sample_action("a2"))
    assert created is True
    # Re-recording a1 after recovery still works (log was reset)
    result, created = store2.record_action(_sample_action("a1"))
    assert created is True


def test_corrupt_session_file_returns_none(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    (tmp_path / "sessions" / "s1.json").write_text("{oops", encoding="utf-8")
    store2 = LearningStore(data_dir=str(tmp_path))
    assert store2.get_session("s1") is None
    # The corrupted file is backed up, not silently deleted
    assert list((tmp_path / "sessions").glob("s1.json.bak*"))


def test_claim_and_run_serializes_external_side_effects(tmp_path):
    """SRS writes go through claim_and_run: the claim log entry and the
    external write happen under one lock, exactly once per action_id."""
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    runs = []

    def side_effect(n):
        runs.append(n)

    done = store.claim_and_run(
        {
            "action_id": "claim-1",
            "type": "srs_review",
            "session_id": "s1",
            "task_id": "ch1",
        },
        lambda: side_effect(1),
    )
    assert done is True
    assert runs == [1]

    # Replay: claim exists -> side effect never runs again
    done2 = store.claim_and_run(
        {
            "action_id": "claim-1",
            "type": "srs_review",
            "session_id": "s1",
            "task_id": "ch1",
        },
        lambda: side_effect(2),
    )
    assert done2 is False
    assert runs == [1]

    # A distinct claim runs its own side effect
    done3 = store.claim_and_run(
        {
            "action_id": "claim-2",
            "type": "srs_review",
            "session_id": "s1",
            "task_id": "ch2",
        },
        lambda: side_effect(3),
    )
    assert done3 is True
    assert runs == [1, 3]


def test_persisted_state_survives_store_restart(tmp_path):
    store = LearningStore(data_dir=str(tmp_path))
    store.create_session(_sample_session())
    store.record_action(_sample_action("a1"))
    store.update_skill("fork", positions_seen=2, first_try_correct=1, distinct_tasks=["x", "y"])

    reopened = LearningStore(data_dir=str(tmp_path))
    assert reopened.get_active_session()["id"] == "s1"
    _, created = reopened.record_action(_sample_action("a1"))
    assert created is False  # action log persisted
    assert reopened.get_skill("fork")["positions_seen"] == 2
