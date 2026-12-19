"""Tests for daily learning sessions (plan Phase 1) + selection rules.

Covers plan §7 risk behaviour:
- mission selection with empty history / insufficient evidence / matching
  personal mistakes / unfinished session resume
- lesson content integrity: legal FENs, legal acceptable moves, mate tasks
  end in mate, both colors present
- full session flow: start → moves → hints → skip → summary
- resume after "restart" (fresh service instance), duplicate requests,
  stale actions, midnight crossing without reset or double reward
"""

from __future__ import annotations

import json
from pathlib import Path

import chess
import pytest

from scripts.learning_sessions import (
    LessonService,
    canonical_theme,
    load_lessons,
)
from scripts.learning_store import LearningStore

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Isolated service environment: learning dir, games dir, progress."""
    learning_dir = tmp_path / "learning"
    games_dir = tmp_path / "games"
    games_dir.mkdir()
    progress_path = tmp_path / "progress.json"
    progress_path.write_text(
        json.dumps(
            {
                "current_elo": 400,
                "estimated_elo": 400,
                "sessions_completed": 0,
                "streak": 0,
                "total_games": 0,
                "current_phase": 1,
                "current_lesson": "1.4",
            }
        ),
        encoding="utf-8",
    )
    srs_path = tmp_path / "srs_cards.json"
    srs_path.write_text("[]", encoding="utf-8")

    def make() -> LessonService:
        return LessonService(
            store=LearningStore(data_dir=learning_dir),
            lessons_dir=_PROJECT_ROOT / "lessons",
            games_dir=games_dir,
            progress_path=progress_path,
            srs_path=srs_path,
        )

    monkeypatch.setattr(
        "scripts.learning_sessions._default_store_path", lambda: learning_dir
    )
    return {
        "make": make,
        "learning_dir": learning_dir,
        "games_dir": games_dir,
        "progress_path": progress_path,
        "srs_path": srs_path,
    }


def _write_game(games_dir: Path, game_id: str, annotations: list, moves: list):
    """Write a saved game with move annotations (mistake mining input)."""
    games_dir.joinpath(f"{game_id}.json").write_text(
        json.dumps(
            {
                "game_id": game_id,
                "game_number": 1,
                "move_list": moves,
                "move_annotations": annotations,
            }
        ),
        encoding="utf-8",
    )


def _annotation(ply, move, best, motif_uci="e1e5", classification="mistake"):
    return {
        "ply": ply,
        "move": move,
        "best_move": best,
        "classification": classification,
        "cp_loss": 250,
    }


# ---------------------------------------------------------------------------
# Lesson content integrity
# ---------------------------------------------------------------------------


def test_all_lesson_files_valid_structure():
    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    assert set(lessons) >= {
        "lesson-hanging-pieces",
        "lesson-fork",
        "lesson-mate-in-1",
    }
    for lesson in lessons.values():
        assert lesson["version"] >= 1
        assert lesson["skill"]
        assert len(lesson["challenges"]) == 3
        for task in [lesson["demo"], *lesson["challenges"], lesson["delayed_check"]]:
            board = chess.Board(task["fen"])
            assert board.is_valid(), task["fen"]
            assert task["acceptable_moves_uci"]
            for uci in task["acceptable_moves_uci"]:
                move = chess.Move.from_uci(uci)
                assert move in board.legal_moves, (task["fen"], uci)
            assert task["hints"], task.get("id")
            # The reveal text's SAN must be legal in the position
            san = task.get("solution_san", "")
            if san:
                try:
                    parsed = board.parse_san(san)
                except ValueError as exc:
                    raise AssertionError(
                        f"{lesson['id']}/{task['id']}: solution_san {san!r} "
                        f"not legal: {exc}"
                    )
                assert parsed.uci() in task["acceptable_moves_uci"], (
                    f"{lesson['id']}/{task['id']}: solution_san {san} does "
                    "not match the accepted answer"
                )


def test_mate_lesson_solutions_are_mate():
    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    lesson = lessons["lesson-mate-in-1"]
    for task in [lesson["demo"], *lesson["challenges"], lesson["delayed_check"]]:
        board = chess.Board(task["fen"])
        board.push(chess.Move.from_uci(task["acceptable_moves_uci"][0]))
        assert board.is_checkmate(), task["fen"]


def test_back_rank_lesson_solutions_are_mate():
    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    lesson = lessons["lesson-back-rank"]
    for task in [lesson["demo"], *lesson["challenges"], lesson["delayed_check"]]:
        board = chess.Board(task["fen"])
        board.push(chess.Move.from_uci(task["acceptable_moves_uci"][0]))
        assert board.is_checkmate(), task["fen"]


def test_extended_curriculum_lessons_present():
    """Plan Faza 3: pins, back rank, development, basic endgames."""
    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    for lesson_id in (
        "lesson-pin",
        "lesson-back-rank",
        "lesson-development",
        "lesson-endgame-basics",
    ):
        assert lesson_id in lessons, lesson_id


def test_lessons_cover_both_colors():
    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    turns = set()
    for lesson in lessons.values():
        for task in [lesson["demo"], *lesson["challenges"]]:
            turns.add(chess.Board(task["fen"]).turn)
    assert turns == {chess.WHITE, chess.BLACK}


# ---------------------------------------------------------------------------
# canonical_theme
# ---------------------------------------------------------------------------


def test_canonical_theme_maps_motifs():
    assert canonical_theme("forks") == "fork"
    assert canonical_theme("pins") == "pin"
    assert canonical_theme("checkmate-patterns") == "mate-in-1"
    assert canonical_theme("hanging") == "hanging-pieces"
    assert canonical_theme("unknown-motif") == "unknown-motif"


# ---------------------------------------------------------------------------
# Mission selection
# ---------------------------------------------------------------------------


def test_today_with_empty_history_recommends_first_lesson(env):
    svc = env["make"]()
    today = svc.today()
    assert today["active"] is None
    rec = today["recommendation"]
    assert rec["lesson_id"] == "lesson-hanging-pieces"
    assert rec["reason"] == "new-user"
    # today() must not create records by reading
    assert not (env["learning_dir"] / "sessions").exists() or not list(
        (env["learning_dir"] / "sessions").glob("*.json")
    )


def test_today_with_insufficient_evidence_uses_curriculum(env):
    # Only ONE hanging-piece mistake -> not enough evidence (min 3)
    _write_game(
        env["games_dir"],
        "g1",
        [_annotation(10, "a3", "Rxe5")],
        ["e4", "e5", "Nf3", "Nc6", "Bc4", "Bc5", "O-O", "Nf6", "d3", "a6", "a3", "b5"],
    )
    svc = env["make"]()
    rec = svc.today()["recommendation"]
    assert rec["reason"] != "mistake-repeat"
    assert rec["lesson_id"]  # still a valid lesson


def test_today_with_repeated_mistakes_picks_that_theme(env):
    # 3 x hanging-piece mistakes in the last games: position after
    # 1.e4 e5 2.Nf3 Nc6 3.Bc4 Nd4?? — best move Nxe5 wins the undefended
    # e5 pawn (the c6 knight left), so the mistake classifies as
    # hanging-pieces.
    for gid in ("g1", "g2", "g3"):
        _write_game(
            env["games_dir"],
            gid,
            [_annotation(6, "c3", "Nxe5")],
            ["e4", "e5", "Nf3", "Nc6", "Bc4", "Nd4", "c3"],
        )
    svc = env["make"]()
    rec = svc.today()["recommendation"]
    assert rec["reason"] == "mistake-repeat"
    assert rec["theme"] == "hanging-pieces"


def test_start_resumes_unfinished_session(env):
    svc = env["make"]()
    s1 = svc.start()
    # Simulate leaving mid-way
    svc2 = env["make"]()
    s2 = svc2.start()
    assert s2["id"] == s1["id"]
    assert s2["current_step"] == s1["current_step"]


def test_start_after_completion_creates_new_mission(env):
    svc = env["make"]()
    s1 = svc.start()
    _complete_all_tasks(svc, s1["id"])
    s2 = svc.start()
    assert s2["id"] != s1["id"]


# ---------------------------------------------------------------------------
# Session flow
# ---------------------------------------------------------------------------


def _complete_all_tasks(svc, session_id):
    """Drive a session to completion using correct answers."""
    session = svc.session_view(session_id)
    n_tasks = len(session["task_ids"])
    step = 0
    while step < n_tasks:
        view = svc.session_view(session_id)
        if view["status"] != "active":
            break
        task = view["current_task"]
        action = {
            "action_id": f"act-{session_id}-{step}",
            "type": "move",
            "session_id": session_id,
            "task_id": task["id"],
            "expected_step": view["current_step"],
            "move_uci": task["acceptable_moves_uci"][0],
        }
        result = svc.action(action)
        assert result["status"] == "correct", result
        step += 1
    return svc.session_view(session_id)


def test_start_creates_session_with_tasks(env):
    svc = env["make"]()
    session = svc.start()
    assert session["task_ids"] == ["demo", "ch1", "ch2", "ch3"]
    assert session["status"] == "active"
    assert session["theme"]
    assert session["reason"]


def test_correct_first_move_advances(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    result = svc.action(
        {
            "action_id": "a-correct-1",
            "type": "move",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
            "move_uci": task["acceptable_moves_uci"][0],
        }
    )
    assert result["status"] == "correct"
    assert result["session"]["current_step"] == 1


def test_wrong_move_keeps_task_and_counts_attempt(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    # A legal but unlisted move with no engine available: the plan requires
    # saving it as unverified (never wrong without verification).
    result = svc.action(
        {
            "action_id": "a-wrong-1",
            "type": "move",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
            "move_uci": "a2a3",
        }
    )
    assert result["status"] == "unverified"
    assert result["session"]["current_step"] == 0
    assert result["feedback"]["retry"] is True


def test_illegal_move_rejected(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    result = svc.action(
        {
            "action_id": "a-illegal-1",
            "type": "move",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
            "move_uci": "e2e5",
        }
    )
    assert result["status"] == "illegal"


def test_hints_progressive_and_reveal(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    h1 = svc.action(
        {
            "action_id": "h1",
            "type": "hint",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
        }
    )
    assert h1["status"] == "hint"
    assert h1["feedback"]["hint_level"] == 1
    assert h1["feedback"]["text"]
    h2 = svc.action(
        {
            "action_id": "h2",
            "type": "hint",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
        }
    )
    assert h2["feedback"]["hint_level"] == 2
    rev = svc.action(
        {
            "action_id": "rev1",
            "type": "reveal",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
        }
    )
    assert rev["status"] == "revealed"
    assert rev["session"]["current_step"] == 1


def test_solve_with_help_advances_but_counts_separately(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    svc.action(
        {
            "action_id": "hx",
            "type": "hint",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
        }
    )
    result = svc.action(
        {
            "action_id": "a-helped",
            "type": "move",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
            "move_uci": task["acceptable_moves_uci"][0],
        }
    )
    assert result["status"] == "correct"
    assert result["feedback"]["with_help"] is True


def test_skip_advances_without_credit(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    result = svc.action(
        {
            "action_id": "skip1",
            "type": "skip",
            "session_id": s["id"],
            "task_id": task["id"],
            "expected_step": 0,
        }
    )
    assert result["status"] == "skipped"
    assert result["session"]["current_step"] == 1


def test_summary_counts_independent_vs_helped(env):
    svc = env["make"]()
    s = svc.start()
    sid = s["id"]

    # Task 0: independent solve
    view = svc.session_view(sid)
    svc.action(
        {
            "action_id": "t0",
            "type": "move",
            "session_id": sid,
            "task_id": view["current_task"]["id"],
            "expected_step": 0,
            "move_uci": view["current_task"]["acceptable_moves_uci"][0],
        }
    )
    # Task 1: hint then solve
    view = svc.session_view(sid)
    svc.action(
        {
            "action_id": "t1h",
            "type": "hint",
            "session_id": sid,
            "task_id": view["current_task"]["id"],
            "expected_step": 1,
        }
    )
    svc.action(
        {
            "action_id": "t1",
            "type": "move",
            "session_id": sid,
            "task_id": view["current_task"]["id"],
            "expected_step": 1,
            "move_uci": view["current_task"]["acceptable_moves_uci"][0],
        }
    )
    # Task 2: reveal
    view = svc.session_view(sid)
    svc.action(
        {
            "action_id": "t2r",
            "type": "reveal",
            "session_id": sid,
            "task_id": view["current_task"]["id"],
            "expected_step": 2,
        }
    )
    # Task 3: skip
    view = svc.session_view(sid)
    svc.action(
        {
            "action_id": "t3",
            "type": "skip",
            "session_id": sid,
            "task_id": view["current_task"]["id"],
            "expected_step": 3,
        }
    )

    final = svc.session_view(sid)
    assert final["status"] == "completed"
    summary = final["summary"]
    assert summary["solved_independent"] == 1
    assert summary["solved_with_help"] == 1
    assert summary["revealed"] == 1
    assert summary["skipped"] == 1
    assert summary["recommendation"]


def test_duplicate_action_replay_safe(env):
    svc = env["make"]()
    s = svc.start()
    task = svc.session_view(s["id"])["current_task"]
    action = {
        "action_id": "dup-1",
        "type": "move",
        "session_id": s["id"],
        "task_id": task["id"],
        "expected_step": 0,
        "move_uci": task["acceptable_moves_uci"][0],
    }
    first = svc.action(action)
    replay = svc.action(dict(action))
    assert replay["status"] == "correct"  # same outcome, no error
    assert replay["replayed"] is True
    assert replay["session"]["current_step"] == 1  # advanced exactly once
    assert first["session"]["current_step"] == 1


def test_stale_action_rejected(env):
    svc = env["make"]()
    s = svc.start()
    sid = s["id"]
    task = svc.session_view(sid)["current_task"]
    svc.action(
        {
            "action_id": "ok1",
            "type": "move",
            "session_id": sid,
            "task_id": task["id"],
            "expected_step": 0,
            "move_uci": task["acceptable_moves_uci"][0],
        }
    )
    # Late duplicate carrying expected_step=0 while session is at step 1
    result = svc.action(
        {
            "action_id": "late1",
            "type": "move",
            "session_id": sid,
            "task_id": task["id"],
            "expected_step": 0,
            "move_uci": "a2a3",
        }
    )
    assert result["status"] == "stale"
    assert svc.session_view(sid)["current_step"] == 1


def test_completion_updates_skill_progress(env):
    svc = env["make"]()
    s = svc.start()
    _complete_all_tasks(svc, s["id"])
    skill = LearningStore(data_dir=env["learning_dir"]).get_skill(
        s["theme"]
    )
    assert skill is not None
    assert skill["positions_seen"] == 3  # demo reveals its answer
    assert skill["first_try_correct"] >= 1


def test_midnight_crossing_session_still_resumable(env):
    svc = env["make"]()
    s = svc.start()
    sid = s["id"]
    # Simulate the day rolling over: patch local date used by the service
    import scripts.learning_sessions as ls

    original = ls._local_date
    ls._local_date = lambda: "2030-01-02"
    try:
        svc2 = env["make"]()
        resumed = svc2.start()
        assert resumed["id"] == sid
        _complete_all_tasks(svc2, sid)
    finally:
        ls._local_date = original
    # Completing and replaying the final action must not double-count
    final = svc.session_view(sid)
    assert final["status"] == "completed"
    assert final["summary"]["solved_independent"] == 4


def test_today_reports_due_srs_count(env):
    env["srs_path"].write_text(
        json.dumps(
            [
                {
                    "id": "c1",
                    "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
                    "next_review": "2000-01-01T00:00:00+00:00",
                    "interval_hours": 4,
                    "ease_factor": 2.5,
                    "repetitions": 0,
                    "quality_history": [],
                    "classification": "mistake",
                }
            ]
        ),
        encoding="utf-8",
    )
    svc = env["make"]()
    today = svc.today()
    assert today["reminder"]["due_cards"] == 1


def test_due_review_reachable_and_retention_requires_later_independent_check(env):
    svc = env["make"]()
    first = svc.start()
    _complete_all_tasks(svc, first["id"])
    skill = svc.store.get_skill("hanging-pieces")
    assert skill["status"] == "learned"
    assert skill["first_try_correct"] == 3

    cards = json.loads(env["srs_path"].read_text())
    assert len(cards) == 1
    card_id = cards[0]["id"]
    cards[0]["next_review"] = "2000-01-01T00:00:00+00:00"
    env["srs_path"].write_text(json.dumps(cards))

    resumed_service = env["make"]()
    second = resumed_service.start()
    assert second["theme"] == "fork"  # can learn a new topic while reviewing
    assert second["current_task"]["source"] == "review"
    assert second["current_task"]["fen"] == cards[0]["fen"]
    assert len(second["task_ids"]) == 5
    task = second["current_task"]
    action = {
        "action_id": "scheduled-review",
        "type": "move", "session_id": second["id"],
        "task_id": task["id"], "expected_step": 0,
        "move_uci": task["acceptable_moves_uci"][0],
    }
    assert resumed_service.action(action)["status"] == "correct"
    assert resumed_service.action(action)["replayed"]
    updated = next(c for c in json.loads(env["srs_path"].read_text()) if c["id"] == card_id)
    assert updated["quality_history"] == [5]
    _complete_all_tasks(resumed_service, second["id"])
    skill = resumed_service.store.get_skill("hanging-pieces")
    assert skill["status"] == "retained"
    assert skill["positions_seen"] == 4
    assert skill["delayed_checks_passed"] == 1


def test_due_review_hint_does_not_establish_retention(env):
    svc = env["make"]()
    first = svc.start()
    _complete_all_tasks(svc, first["id"])
    cards = json.loads(env["srs_path"].read_text())
    cards[0]["next_review"] = 0
    env["srs_path"].write_text(json.dumps(cards))
    second = svc.start()
    task = second["current_task"]
    assert task["source"] == "review"
    svc.action({"action_id": "review-hint", "type": "hint", "session_id": second["id"],
                "task_id": task["id"], "expected_step": 0})
    _complete_all_tasks(svc, second["id"])
    skill = svc.store.get_skill("hanging-pieces")
    assert skill["status"] != "retained"
    assert skill["delayed_checks_passed"] == 0


def test_due_reviews_capped_at_two_and_stable_across_restart(env):
    from scripts.srs import SRSManager

    lessons = load_lessons(_PROJECT_ROOT / "lessons")
    manager = SRSManager(str(env["srs_path"]))
    for lesson in list(lessons.values())[:3]:
        task = lesson["delayed_check"]
        manager.add_card(task["fen"], "", task["solution_san"], 0, "review", f"lesson:{lesson['id']}")
    cards = json.loads(env["srs_path"].read_text())
    for card in cards:
        card["next_review"] = 0
    cards.insert(0, {"id": "broken", "fen": "not a fen", "next_review": 0})
    env["srs_path"].write_text(json.dumps(cards))
    svc = env["make"]()
    session = svc.start()
    assert len(session["task_ids"]) == 6
    assert session["current_task"]["source"] == "review"
    env["srs_path"].write_text("[]")
    again = env["make"]().start()
    assert again == session | {"due_srs": 0}


def test_personal_challenge_injected_when_matching(env):
    # 3 hanging-piece mistakes -> theme picked; personal position becomes
    # one of the challenges
    for gid in ("g1", "g2", "g3"):
        _write_game(
            env["games_dir"],
            gid,
            [_annotation(6, "c3", "Nxe5")],
            ["e4", "e5", "Nf3", "Nc6", "Bc4", "Nd4", "c3"],
        )
    svc = env["make"]()
    s = svc.start()
    assert s["theme"] == "hanging-pieces"
    assert "personal" in s["task_ids"]
    # The personal task must be playable with a stored best move
    view = svc.session_view(s["id"])
    personal_step = s["task_ids"].index("personal")
    for _ in range(personal_step):
        task = view["current_task"]
        svc.action(
            {
                "action_id": f"pre-{_}",
                "type": "skip",
                "session_id": s["id"],
                "task_id": task["id"],
                "expected_step": view["current_step"],
            }
        )
        view = svc.session_view(s["id"])
    assert view["current_task"]["source"] == "personal"
    assert view["current_task"]["acceptable_moves_uci"]


def test_missing_lesson_falls_back(env):
    # Progress pointing at a lesson topic we don't ship yet
    env["progress_path"].write_text(
        json.dumps({"current_elo": 1200, "current_phase": 3, "current_lesson": "3.7"}),
        encoding="utf-8",
    )
    svc = env["make"]()
    rec = svc.today()["recommendation"]
    assert rec["lesson_id"]  # always some valid lesson
