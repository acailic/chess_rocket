"""Daily guided learning mission service (plan §5 Faza 1).

Chooses today's mission, runs the step flow (demo → challenges → summary),
and keeps everything durable through scripts.learning_store.LearningStore so
a page refresh or app restart resumes the same mission with the same tasks.

Selection priority (plan §4 "Izbor teme i težine"):
1. an unfinished session is always resumed first;
2. a personal mistake pattern repeated >= 3 times in the last 10 analyzed
   games (and a matching lesson) — the personal position joins the mission
   as its own challenge;
3. a weak skill from saved exercise history (>= 5 distinct positions,
   < 50% first-try accuracy);
4. otherwise the curriculum order (first lesson not yet retained).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import chess

from scripts.learning_store import (
    LEARNING_SCHEMA_VERSION,
    LearningStore,
)
from scripts.motif_detector import detect_motif
from scripts import training_feedback

# ---------------------------------------------------------------------------
# Theme tags — canonical mapping between puzzle motifs, SRS motifs and
# lesson skills (plan Faza 0: unified theme tags).
# ---------------------------------------------------------------------------

_THEME_ALIASES = {
    "forks": "fork",
    "fork": "fork",
    "pins": "pin",
    "pin": "pin",
    "skewers": "skewer",
    "skewer": "skewer",
    "back-rank": "back-rank",
    "back rank": "back-rank",
    "checkmate-patterns": "mate-in-1",
    "checkmate": "mate-in-1",
    "mate-in-1": "mate-in-1",
    "hanging": "hanging-pieces",
    "hanging-pieces": "hanging-pieces",
    "loose-pieces": "hanging-pieces",
    "development": "development",
    "endgame": "endgame-basics",
    "endgames": "endgame-basics",
    "endgame-basics": "endgame-basics",
    "promotion": "endgame-basics",
    "tactics": "tactics",
}


def canonical_theme(raw: object) -> str:
    """Map a motif/curriculum tag to its canonical theme slug."""
    if not isinstance(raw, str) or not raw.strip():
        return "unknown"
    key = raw.strip().lower()
    return _THEME_ALIASES.get(key, key)


# Curriculum lesson number -> canonical theme (references/curriculum.md)
_CURRICULUM_THEMES = {
    "1.1": "hanging-pieces",
    "1.2": "mate-in-1",
    "1.3": "hanging-pieces",
    "1.4": "hanging-pieces",
    "1.5": "mate-in-1",
    "1.6": "development",
    "2.1": "fork",
    "2.2": "fork",
    "2.3": "pin",
    "2.4": "skewer",
    "2.5": "development",
    "2.6": "development",
    "2.7": "endgame-basics",
    "3.1": "development",
    "3.2": "development",
    "3.3": "fork",
    "3.4": "endgame-basics",
    "3.5": "development",
    "3.6": "endgame-basics",
    "3.7": "development",
}

# Fallback order for players whose curriculum lesson has no shipped lesson
_LESSON_ORDER = [
    "hanging-pieces",
    "fork",
    "mate-in-1",
    "pin",
    "back-rank",
    "development",
    "endgame-basics",
]

_MISTAKE_GAMES_WINDOW = 10
_MISTAKE_REPEAT_MIN = 3
_WEAK_SKILL_MIN_POSITIONS = 5
_WEAK_SKILL_MAX_ACCURACY = 0.5

_PERSONAL_GENERIC_HINTS = [
    "Which enemy piece has no defender, or which tactic did you miss here?",
    "Look at the engine's best move square — what does it attack?",
]


def _default_store_path() -> Path:
    """Default learning data dir (patchable in tests)."""
    return Path(__file__).resolve().parent.parent / "data" / "learning"


def _local_date(now: datetime | None = None) -> str:
    """Local calendar date as YYYY-MM-DD (sessions must survive midnight)."""
    if now is None:
        now = datetime.now(timezone.utc).astimezone()
    return now.strftime("%Y-%m-%d")


def _local_tz() -> str:
    return datetime.now(timezone.utc).astimezone().tzname() or "UTC"


# ---------------------------------------------------------------------------
# Lesson loading
# ---------------------------------------------------------------------------


def load_lessons(lessons_dir: str | Path) -> dict[str, dict]:
    """Load every lesson JSON from the (versioned) lessons directory."""
    lessons: dict[str, dict] = {}
    directory = Path(lessons_dir)
    if not directory.exists():
        return lessons
    for path in sorted(directory.glob("lesson-*.json")):
        try:
            lesson = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(lesson, dict) and lesson.get("id"):
            lessons[lesson["id"]] = lesson
    return lessons


def _lesson_for_theme(lessons: dict[str, dict], theme: str) -> dict | None:
    for lesson in lessons.values():
        if canonical_theme(lesson.get("skill")) == theme:
            return lesson
    return None


# ---------------------------------------------------------------------------
# Mistake mining (personal evidence)
# ---------------------------------------------------------------------------


def _iter_recent_games(games_dir: Path, limit: int = _MISTAKE_GAMES_WINDOW):
    if not games_dir.exists():
        return
    files = sorted(games_dir.glob("*.json"), key=lambda f: f.stat().st_mtime)
    for path in reversed(files[-limit:]):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(state, dict):
            yield state


def _mistake_theme(board_before: chess.Board, best_san: str) -> str | None:
    """Classify one mistake by what the missed best move would have done."""
    try:
        best_move = board_before.parse_san(best_san)
    except (ValueError, chess.InvalidMoveError):
        return None

    # Best move wins an undefended piece -> hanging pieces theme.
    captured = board_before.piece_at(best_move.to_square)
    if captured is not None:
        defenders = board_before.attackers(
            not board_before.turn, best_move.to_square
        )
        if not defenders:
            return "hanging-pieces"

    motif = detect_motif(board_before, best_move)
    if motif:
        return canonical_theme(motif)
    return None


def _mine_mistake_themes(games_dir: Path) -> dict[str, list[dict]]:
    """Count mistake themes + keep one playable example per theme.

    Returns {theme: [ {fen, best_move, ...}, ... ]} from the last games.
    """
    themes: dict[str, list[dict]] = {}
    for state in _iter_recent_games(games_dir):
        move_list = state.get("move_list", [])
        annotations = state.get("move_annotations", [])
        if not isinstance(move_list, list) or not isinstance(annotations, list):
            continue

        # Rebuild position-before-ply by replay (same convention as the
        # mistakes endpoint: fen_history is not ply-indexed).
        board = chess.Board()
        fen_before: dict[int, str] = {}
        ok = True
        for i, san in enumerate(move_list):
            fen_before[i] = board.fen()
            try:
                board.push_san(san)
            except ValueError:
                ok = False
                break
        if not ok:
            continue

        for ann in annotations:
            if not isinstance(ann, dict):
                continue
            if ann.get("classification") not in ("mistake", "blunder"):
                continue
            ply = ann.get("ply")
            best_san = ann.get("best_move")
            fen = fen_before.get(ply) if isinstance(ply, int) else None
            if not fen or not best_san:
                continue
            try:
                b = chess.Board(fen)
            except ValueError:
                continue
            theme = _mistake_theme(b, best_san)
            if not theme:
                continue
            themes.setdefault(theme, []).append(
                {
                    "fen": fen,
                    "best_move": best_san,
                    "game_id": state.get("game_id"),
                    "ply": ply,
                    "cp_loss": ann.get("cp_loss", 0),
                }
            )
    return themes


# ---------------------------------------------------------------------------
# LessonService
# ---------------------------------------------------------------------------


class LessonService:
    """Daily mission selection + step transitions + summary."""

    def __init__(
        self,
        store: LearningStore | None = None,
        lessons_dir: str | Path | None = None,
        games_dir: str | Path | None = None,
        progress_path: str | Path | None = None,
        srs_path: str | Path | None = None,
        engine_factory=None,
    ) -> None:
        root = Path(__file__).resolve().parent.parent
        self.store = store or LearningStore(data_dir=_default_store_path())
        self.lessons_dir = Path(lessons_dir) if lessons_dir else root / "lessons"
        self.games_dir = Path(games_dir) if games_dir else root / "data" / "games"
        self.progress_path = (
            Path(progress_path) if progress_path else root / "data" / "progress.json"
        )
        self.srs_path = (
            Path(srs_path) if srs_path else root / "data" / "srs_cards.json"
        )
        # None (the default) means engine checks are off: lessons work fully
        # without Stockfish; unlisted moves then stay 'unverified'.
        self.engine_factory = engine_factory

    # -- helpers ----------------------------------------------------------

    def _load_lessons(self) -> dict[str, dict]:
        return load_lessons(self.lessons_dir)

    def _read_progress(self) -> dict:
        try:
            data = json.loads(self.progress_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _due_srs_count(self) -> int:
        from scripts.srs import is_card_due

        try:
            cards = json.loads(self.srs_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return 0
        if not isinstance(cards, list):
            return 0
        return sum(1 for c in cards if isinstance(c, dict) and is_card_due(c))

    def _recommendation(self, lessons: dict[str, dict]) -> dict | None:
        """Pick today's lesson using the plan's evidence ladder."""
        # 2) repeated personal mistakes
        themes = _mine_mistake_themes(self.games_dir)
        for theme, examples in sorted(
            themes.items(), key=lambda kv: -len(kv[1])
        ):
            if len(examples) >= _MISTAKE_REPEAT_MIN:
                lesson = _lesson_for_theme(lessons, theme)
                if lesson:
                    return {
                        "lesson_id": lesson["id"],
                        "theme": theme,
                        "title": lesson.get("title", theme),
                        "reason": "mistake-repeat",
                        "estimated_minutes": lesson.get("estimated_minutes", 10),
                    }

        # 3) weak skill from saved exercise history
        for skill, record in self.store.all_skills().items():
            seen = record.get("positions_seen", 0)
            correct = record.get("first_try_correct", 0)
            if (
                seen >= _WEAK_SKILL_MIN_POSITIONS
                and correct / seen < _WEAK_SKILL_MAX_ACCURACY
            ):
                lesson = _lesson_for_theme(lessons, skill)
                if lesson:
                    return {
                        "lesson_id": lesson["id"],
                        "theme": skill,
                        "title": lesson.get("title", skill),
                        "reason": "weak-skill",
                        "estimated_minutes": lesson.get("estimated_minutes", 10),
                    }

        # 4) curriculum order / new user
        progress = self._read_progress()
        total_games = progress.get("total_games", 0)
        skills = self.store.all_skills()
        theme = canonical_theme(
            _CURRICULUM_THEMES.get(progress.get("current_lesson", ""))
        )
        candidates = [theme] if theme != "unknown" else list(_LESSON_ORDER)
        candidates += [t for t in _LESSON_ORDER if t not in candidates]
        for cand in candidates:
            lesson = _lesson_for_theme(lessons, cand)
            if not lesson:
                continue
            skill_state = skills.get(cand, {})
            if skill_state.get("status") in ("learned", "retained"):
                continue
            reason = "new-user" if not total_games else "curriculum-next"
            return {
                "lesson_id": lesson["id"],
                "theme": cand,
                "title": lesson.get("title", cand),
                "reason": reason,
                "estimated_minutes": lesson.get("estimated_minutes", 10),
            }
        # Once all lessons have been introduced, keep practice available;
        # due reviews are still prepended to the mission below.
        for cand in candidates:
            lesson = _lesson_for_theme(lessons, cand)
            if lesson:
                return {
                    "lesson_id": lesson["id"], "theme": cand,
                    "title": lesson.get("title", cand),
                    "reason": "curriculum-next",
                    "estimated_minutes": lesson.get("estimated_minutes", 10),
                }
        return None

    # -- tasks ------------------------------------------------------------

    def _task_data(self, session: dict) -> dict[str, dict]:
        """Resolve task_id -> task content for a session (lesson + personal)."""
        lessons = self._load_lessons()
        lesson = lessons.get(session["lesson_id"], {})
        tasks: dict[str, dict] = {}
        for task in [lesson.get("demo"), *(lesson.get("challenges") or [])]:
            if isinstance(task, dict) and task.get("id"):
                tasks[task["id"]] = task
        for extra in session.get("personal_tasks", []):
            tasks[extra["id"]] = extra
        for extra in session.get("review_tasks", []):
            tasks[extra["id"]] = extra
        return tasks

    def _review_tasks(self, lessons: dict[str, dict]) -> list[dict]:
        """Snapshot at most two due, playable cards for the warm-up.

        Keep the card identity and content with the session so a refresh or
        another process changing its schedule does not replace the task.
        """
        from scripts.srs import is_card_due, parse_next_review

        cards = [c for c in self._srs_cards() if isinstance(c, dict) and is_card_due(c)]
        cards.sort(key=lambda c: parse_next_review(c.get("next_review"))
                   or datetime.min.replace(tzinfo=timezone.utc))
        tasks = []
        seen_ids = set()
        for card in cards:
            card_id = card.get("id")
            if not isinstance(card_id, str) or not card_id or card_id in seen_ids:
                continue
            try:
                board = chess.Board(card["fen"])
                move = board.parse_san(card["best_move"])
                if not board.is_valid():
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            motif = card.get("motif") or ""
            review_lesson = lessons.get(motif.removeprefix("lesson:")) if isinstance(motif, str) and motif.startswith("lesson:") else None
            delayed = review_lesson.get("delayed_check", {}) if review_lesson else {}
            is_delayed = bool(delayed.get("fen") == card["fen"])
            theme = canonical_theme(review_lesson.get("skill") if review_lesson else motif)
            token = hashlib.sha256(card_id.encode()).hexdigest()[:24]
            tasks.append({
                "id": f"review-{token}", "source": "review", "card_id": card_id,
                "review_theme": theme, "delayed_check": is_delayed,
                "fen": card["fen"], "goal": delayed.get("goal", "Review: find the best move in this position."),
                "acceptable_moves_uci": [move.uci()], "solution_san": board.san(move),
                "hints": delayed.get("hints") or ["Check threats, captures and undefended pieces."],
                "explanation": card.get("explanation", "") or "You found the move to remember.",
            })
            seen_ids.add(card_id)
            if len(tasks) == 2:
                break
        return tasks

    def _build_session(self, recommendation: dict) -> dict:
        lessons = self._load_lessons()
        lesson = lessons[recommendation["lesson_id"]]
        theme = recommendation["theme"]
        task_ids = ["demo"]
        personal_tasks: list[dict] = []

        # Personal example replaces the last challenge when it matches the
        # theme and level (plan Faza 1: "uključiti jedan lični primer").
        examples = []
        if recommendation["reason"] == "mistake-repeat":
            examples = [
                e
                for e in _mine_mistake_themes(self.games_dir).get(theme, [])
                if self._personal_example_is_playable(e, lesson)
            ][:1]
        if examples:
            example = examples[0]
            board = chess.Board(example["fen"])
            best_uci = board.parse_san(example["best_move"]).uci()
            personal_tasks.append(
                {
                    "id": "personal",
                    "fen": example["fen"],
                    "goal": "Your own game: find the move the engine wanted here.",
                    "acceptable_moves_uci": [best_uci],
                    "solution_san": example["best_move"],
                    "hints": list(_PERSONAL_GENERIC_HINTS),
                    "explanation": (
                        f"In game {example.get('game_id')}, the engine preferred "
                        f"{example['best_move']} — it addresses the {theme} problem."
                    ),
                    "source": "personal",
                }
            )
            task_ids = ["demo", "ch1", "ch2", "personal"]
        else:
            task_ids = ["demo", "ch1", "ch2", "ch3"]

        review_tasks = self._review_tasks(lessons)
        task_ids = [t["id"] for t in review_tasks] + task_ids

        now = datetime.now(timezone.utc)
        return {
            "id": uuid.uuid4().hex,
            "schema_version": LEARNING_SCHEMA_VERSION,
            "local_date": _local_date(),
            "timezone": _local_tz(),
            "theme": theme,
            "reason": recommendation["reason"],
            "lesson_id": lesson["id"],
            "lesson_version": lesson.get("version", 1),
            "task_ids": task_ids,
            "personal_tasks": personal_tasks,
            "review_tasks": review_tasks,
            "current_step": 0,
            "status": "active",
            "task_results": {},
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "attempts": [],
        }

    @staticmethod
    def _personal_example_is_playable(example: dict, lesson: dict) -> bool:
        """A personal example must parse and not duplicate a lesson FEN."""
        try:
            board = chess.Board(example["fen"])
            board.parse_san(example["best_move"])
        except (ValueError, chess.InvalidMoveError):
            return False
        lesson_fens = {
            t.get("fen")
            for t in [
                lesson.get("demo"),
                *(lesson.get("challenges") or []),
                lesson.get("delayed_check"),
            ]
            if isinstance(t, dict)
        }
        return example["fen"] not in lesson_fens

    # -- public API ---------------------------------------------------------

    def today(self) -> dict:
        """Read-only view: active session or recommendation + SRS reminder."""
        active = self.store.get_active_session()
        return {
            "active": self.session_view(active["id"]) if active else None,
            "recommendation": (
                self._recommendation(self._load_lessons())
                if not active
                else None
            ),
            "reminder": {"due_cards": self._due_srs_count()},
        }

    def start(self) -> dict:
        """Create today's mission, or resume the unfinished one.

        A concurrent second start (two tabs racing) loses the create race;
        it then returns the winner's active session instead of an error.
        """
        active = self.store.get_active_session()
        if active:
            return self.session_view(active["id"])
        lessons = self._load_lessons()
        recommendation = self._recommendation(lessons)
        if recommendation is None:
            raise ValueError("no lesson available")
        session = self._build_session(recommendation)
        try:
            stored = self.store.create_session(session)
        except ValueError:
            resumed = self.store.get_active_session()
            if resumed is None:
                raise
            return self.session_view(resumed["id"])
        return self.session_view(stored["id"])

    def session_view(self, session_id: str) -> dict | None:
        session = self.store.get_session(session_id)
        if session is None:
            return None
        lessons = self._load_lessons()
        lesson = lessons.get(session.get("lesson_id"), {})
        step = session.get("current_step", 0)
        task_ids = session.get("task_ids", [])
        current = None
        if session["status"] == "active" and step < len(task_ids):
            task = self._task_data(session).get(task_ids[step])
            if task:
                current = {
                    "id": task["id"],
                    "fen": task["fen"],
                    "goal": task.get("goal", ""),
                    "text": task.get("text", ""),
                    "acceptable_moves_uci": list(
                        task.get("acceptable_moves_uci", [])
                    ),
                    "hint_count": len(task.get("hints", [])),
                    "source": task.get("source", "lesson"),
                    "lesson_task": task["id"] != "personal",
                }
        view = {
            "id": session["id"],
            "theme": session["theme"],
            "reason": session.get("reason", ""),
            "lesson_id": session.get("lesson_id"),
            "lesson_version": session.get("lesson_version", 1),
            "title": lesson.get("title", session["theme"]),
            "local_date": session.get("local_date"),
            "status": session["status"],
            "current_step": step,
            "task_ids": task_ids,
            "current_task": current,
            "progress": {"step": step, "total": len(task_ids)},
            "due_srs": self._due_srs_count(),
        }
        if session["status"] == "completed":
            view["summary"] = self._summary(session, lesson)
        return view

    # -- actions -------------------------------------------------------------

    _ACTION_TYPES = {"move", "hint", "reveal", "skip", "continue", "why"}

    def action(self, action: dict) -> dict:
        """Process one student action (move / hint / reveal / skip)."""
        if not isinstance(action, dict):
            return {"status": "error", "error": "action must be a dict"}
        action_type = action.get("type")
        if action_type not in self._ACTION_TYPES:
            return {"status": "error", "error": f"unknown action type: {action_type!r}"}
        if not action.get("action_id"):
            action = {**action, "action_id": uuid.uuid4().hex}
        session_id = action.get("session_id", "")
        session = self.store.get_session(session_id)
        if session is None:
            return {"status": "error", "error": f"unknown session: {session_id}"}

        # The store applies + logs atomically; a replayed action_id returns
        # the stored outcome without applying anything again.
        try:
            stored, created, outcome = self.store.run_action(
                action,
                apply_fn=lambda s: self._apply_in_memory(s, action),
                post_commit=lambda: self._post_commit(session_id),
            )
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        view = self.session_view(session_id)
        if not created:
            if stored is None:
                # Uncommitted outcome (stale/error/illegal): not logged,
                # return the freshly computed result.
                return {**outcome, "session": view}
            return {
                "status": stored.get("outcome", "ok"),
                "replayed": True,
                "session": view,
                "feedback": stored.get("feedback", {}),
            }
        return {**outcome, "session": view}

    def _post_commit(self, session_id: str) -> None:
        """Side effects after a committed action.

        All idempotent: skill counts use max()/unions; SRS reviews and the
        delayed-check scheduling claim their once-only slot through the
        action log (record_action dedupes by action_id), so a replay or a
        second tab can never move a schedule twice.
        """
        session = self.store.get_session(session_id)
        if not session:
            return

        self._srs_review_finished_tasks(session)
        if session.get("status") == "completed":
            self._schedule_delayed_check(session)
            self._record_skill_progress(session)

    # -- SRS integration ---------------------------------------------------

    def _srs_cards(self) -> list[dict]:
        try:
            cards = json.loads(self.srs_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        return cards if isinstance(cards, list) else []

    def _srs_review_finished_tasks(self, session: dict) -> None:
        """One scheduled SRS review per card per session (plan Faza 2)."""
        cards_by_fen: dict[str, dict] = {}
        cards_by_id: dict[str, dict] = {}
        for card in self._srs_cards():
            if isinstance(card, dict) and card.get("fen"):
                cards_by_fen.setdefault(card["fen"], card)
                cards_by_id[card.get("id")] = card

        tasks = self._task_data(session)
        for task_id, result in (session.get("task_results") or {}).items():
            terminal = result.get("solved") or result.get("revealed")
            if not terminal:
                continue
            task = tasks.get(task_id)
            if not task:
                continue
            card = (cards_by_id.get(task["card_id"]) if task.get("card_id")
                    else cards_by_fen.get(task.get("fen", "")))
            if not card:
                continue

            quality = training_feedback.srs_quality(
                independent=bool(result.get("first_try")),
                hints_used=result.get("hints_used", 0),
                wrong_before_solve=bool(result.get("wrong_before_solve")),
                revealed=bool(result.get("revealed")),
            )
            if quality is None:
                continue

            from scripts.srs import SRSManager

            def _review(card_id=card["id"], q=quality) -> None:
                # Runs under the store lock: the claim and the SRS
                # read-modify-write are serialized between HTTP and MCP
                # learning flows (plan §6).
                SRSManager(cards_path=str(self.srs_path)).review_card(card_id, q)

            self.store.claim_and_run(
                {
                    "action_id": f"srs-review-{session['id']}-{card['id']}",
                    "type": "srs_review",
                    "session_id": session["id"],
                    "task_id": task_id,
                },
                _review,
            )

    def _schedule_delayed_check(self, session: dict) -> None:
        """Schedule the lesson's delayed check position as an SRS card."""
        lessons = self._load_lessons()
        lesson = lessons.get(session.get("lesson_id"), {})
        delayed = lesson.get("delayed_check")
        if not isinstance(delayed, dict) or not delayed.get("fen"):
            return

        motif = f"lesson:{session['lesson_id']}"
        existing = [
            c
            for c in self._srs_cards()
            if isinstance(c, dict)
            and c.get("motif") == motif
            and c.get("fen") == delayed["fen"]
        ]
        if existing:
            return

        from scripts.srs import SRSManager

        def _add_card() -> None:
            # Runs under the store lock (serialized SRS write).
            SRSManager(cards_path=str(self.srs_path)).add_card(
                fen=delayed["fen"],
                player_move="",
                best_move=delayed.get("solution_san", ""),
                cp_loss=0,
                classification="review",
                motif=motif,
                explanation=delayed.get("explanation", ""),
            )

        self.store.claim_and_run(
            {
                "action_id": f"srs-delayed-{session['id']}",
                "type": "srs_schedule",
                "session_id": session["id"],
                "task_id": "delayed",
            },
            _add_card,
        )

    def _record_skill_progress(self, session: dict) -> None:
        tasks = self._task_data(session)
        observations: dict[str, dict] = {}
        for task_id, result in session.get("task_results", {}).items():
            task = tasks.get(task_id)
            # The demo tells the learner the answer; it is not evidence of
            # independent knowledge. Unverified attempts are not evidence either.
            if not task or task_id == "demo" or not any(result.get(k) for k in ("solved", "revealed", "skipped")):
                continue
            theme = task.get("review_theme") or session["theme"]
            if theme == "unknown":
                continue
            # Ignore halfmove/fullmove counters when identifying a position.
            position = " ".join(chess.Board(task["fen"]).fen().split()[:4])
            key = hashlib.sha256(position.encode()).hexdigest()
            independent = bool(result.get("solved") and result.get("first_try"))
            observations.setdefault(theme, {})[key] = {
                "independent": independent,
                "delayed_passed": bool(task.get("delayed_check") and independent),
            }
        for theme, evidence in observations.items():
            self.store.record_skill_evidence(theme, evidence)

    # The core step machine. Runs inside the store lock via run_action.
    def _apply_in_memory(self, session: dict, action: dict) -> tuple[dict, bool]:
        step = session["current_step"]
        task_ids = session["task_ids"]
        task_id = action.get("task_id")

        # Stale action for a previous step must not move the session.
        if (
            action.get("expected_step") is not None
            and action["expected_step"] != step
        ):
            return {"status": "stale"}, False
        if not task_ids or step >= len(task_ids) or task_ids[step] != task_id:
            return (
                {"status": "error", "error": f"task {task_id!r} is not the current task"},
                False,
            )

        task = self._task_data(session).get(task_id)
        if task is None:
            return {"status": "error", "error": f"unknown task: {task_id}"}, False

        results = session.setdefault("task_results", {})
        record = results.setdefault(
            task_id,
            {
                "attempts": 0,
                "hints_used": 0,
                "solved": False,
                "with_help": False,
                "revealed": False,
                "skipped": False,
                "first_try": False,
                "wrong_before_solve": False,
            },
        )
        outcome: dict = {}
        advanced = False

        if action["type"] == "move":
            record["attempts"] += 1
            move_uci = (action.get("move_uci") or "").strip()
            verdict = training_feedback.check_move(
                task, move_uci, self.engine_factory
            )
            if verdict["status"] == "correct":
                solved_first_try = (
                    record["attempts"] == 1 and not record["hints_used"]
                )
                record["solved"] = True
                record["first_try"] = solved_first_try
                record["with_help"] = not solved_first_try
                outcome = {
                    "status": "correct",
                    "feedback": {
                        "message": task.get("explanation", "Correct!"),
                        "with_help": record["with_help"],
                        "verified_by": verdict.get("verified_by"),
                    },
                }
                advanced = True
            elif verdict["status"] == "illegal":
                outcome = {
                    "status": "illegal",
                    "feedback": {
                        "message": "That move is not legal in this position."
                    },
                }
            elif verdict["status"] == "unverified":
                outcome = {
                    "status": "unverified",
                    "feedback": {
                        "message": (
                            "Can't verify that move without the engine — it "
                            "is saved as unverified. Try the move the goal "
                            "asks for."
                        ),
                        "retry": True,
                    },
                }
            else:
                record["wrong_before_solve"] = True
                outcome = {
                    "status": "incorrect",
                    "feedback": {
                        "message": "Not the move here — look again and retry.",
                        "retry": True,
                        "cp_loss": verdict.get("cp_loss"),
                    },
                }

        elif action["type"] == "why":
            engine = None
            if self.engine_factory is not None:
                try:
                    engine = self.engine_factory()
                except Exception:
                    engine = None
            explanation = training_feedback.explain_wrong_move(
                task["fen"], action.get("move_uci") or "", engine=engine
            )
            if explanation is None:
                outcome = {
                    "status": "unavailable",
                    "feedback": {
                        "message": (
                            "No engine available to verify the refutation — "
                            "use a hint instead."
                        )
                    },
                }
            else:
                outcome = {"status": "why", "feedback": explanation}

        elif action["type"] == "hint":
            hints = task.get("hints", [])
            record["hints_used"] += 1
            level = min(record["hints_used"], max(len(hints), 1))
            text = (
                hints[level - 1]
                if hints
                else "Think: checks, captures, undefended pieces."
            )
            outcome = {
                "status": "hint",
                "feedback": {"hint_level": level, "text": text},
            }

        elif action["type"] == "reveal":
            record["revealed"] = True
            record["solved"] = False
            outcome = {
                "status": "revealed",
                "feedback": {
                    "message": f"The move was {task.get('solution_san', '?')}.",
                    "solution_san": task.get("solution_san"),
                    "explanation": task.get("explanation", ""),
                },
            }
            advanced = True

        elif action["type"] == "skip":
            record["skipped"] = True
            outcome = {
                "status": "skipped",
                "feedback": {"message": "Skipped — saved for later review."},
            }
            advanced = True

        elif action["type"] == "continue":
            advanced = True

        if advanced:
            self._advance(session)
            if session["current_step"] >= len(session["task_ids"]):
                session["status"] = "completed"
                session["completed_at"] = datetime.now(timezone.utc).isoformat()

        session.setdefault("attempts", []).append(
            {
                "action_id": action["action_id"],
                "task_id": task_id,
                "type": action["type"],
                "outcome": outcome.get("status"),
                "move_uci": action.get("move_uci"),
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        return outcome or {"status": "ok"}, True

    def _advance(self, session: dict) -> None:
        session["current_step"] += 1

    def _summary(self, session: dict, lesson: dict) -> dict:
        results = session.get("task_results", {})
        solved_independent = sum(
            1 for r in results.values() if r.get("solved") and r.get("first_try")
        )
        solved_help = sum(
            1 for r in results.values() if r.get("solved") and r.get("with_help")
        )
        revealed = sum(1 for r in results.values() if r.get("revealed"))
        skipped = sum(1 for r in results.values() if r.get("skipped"))
        total = len(session.get("task_ids", []))

        parts = [f"{solved_independent} of {total} solved on your own"]
        if solved_help:
            parts.append(f"{solved_help} with help")
        recommendation = (
            f"Review of '{session['theme']}' is scheduled — you'll see a "
            "similar position in a future session."
        )
        return {
            "solved_independent": solved_independent,
            "solved_with_help": solved_help,
            "revealed": revealed,
            "skipped": skipped,
            "text": ". ".join(parts) + ".",
            "recommendation": recommendation,
        }
