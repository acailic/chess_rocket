"""Versioned, idempotent storage for guided learning sessions.

Owns every runtime training record under ``data/learning/``:

- ``sessions/<session_id>.json`` — one LearningSession per file
- ``actions.json``               — idempotent action log keyed by action_id
- ``skills.json``                — SkillProgress per skill tag

Guarantees (plan §6 "Podaci"):

- All read-modify-write cycles run under an exclusive ``flock`` on a lock
  file, so concurrent HTTP and MCP processes cannot lose each other's
  writes. Atomic rename alone is not sufficient.
- Replaying an action returns the stored result and never applies twice.
- Stale actions for a previous step raise StaleActionError instead of
  rewinding the session.
- At most one active session per local profile.
- Corrupt JSON files are backed up (``.bak*``) and recovered as empty —
  a crash mid-save must not brick the learning flow.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LEARNING_SCHEMA_VERSION = 1

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

_REQUIRED_SESSION_FIELDS = (
    "id",
    "schema_version",
    "local_date",
    "theme",
    "lesson_id",
    "lesson_version",
    "task_ids",
    "current_step",
    "status",
)

_REQUIRED_ACTION_FIELDS = (
    "action_id",
    "type",
    "session_id",
    "task_id",
)


class StaleActionError(ValueError):
    """An action arrived for a step the session has already left."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID_PATTERN.match(value))


class _FileLock:
    """Cross-process exclusive lock via flock, with a non-reentrant
    in-process threading.Lock fallback for platforms without fcntl.

    NOTE: NOT reentrant — nested acquire() in one thread self-deadlocks.
    Store methods therefore never call other locking methods while holding
    the lock (persist hooks passed into run_action must be lock-free)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._local = threading.Lock()
        self._use_flock = True
        try:
            import fcntl  # noqa: F401
        except ImportError:  # pragma: no cover - non-POSIX
            self._use_flock = False

    @contextmanager
    def acquire(self):
        with self._local:
            if not self._use_flock:
                yield
                return
            import fcntl

            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), suffix=".tmp", prefix=".learning_"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_json(path: Path, default, recover: bool = True):
    """Load JSON; on corruption, back up the file and return default."""
    if not path.exists():
        return default
    try:
        text = path.read_text(encoding="utf-8")
        return json.loads(text)
    except (json.JSONDecodeError, OSError, ValueError):
        if not recover:
            raise
        backup = path.with_name(path.name + ".bak")
        try:
            backup.write_text(path.read_text(errors="replace"), encoding="utf-8")
        except OSError:
            pass
        return default


class LearningStore:
    """Persistence for learning sessions, the action log, and skill progress."""

    def __init__(self, data_dir: str | Path = "data/learning") -> None:
        self._dir = Path(data_dir)
        self._sessions_dir = self._dir / "sessions"
        self._actions_path = self._dir / "actions.json"
        self._skills_path = self._dir / "skills.json"
        self._lock = _FileLock(self._dir / ".lock")

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def _session_path(self, session_id: str) -> Path:
        return self._sessions_dir / f"{session_id}.json"

    def _validate_session(self, session: dict) -> None:
        if not isinstance(session, dict):
            raise ValueError("session must be a dict")
        missing = [
            f for f in _REQUIRED_SESSION_FIELDS if f not in session
        ]
        if missing:
            raise ValueError(f"session missing required fields: {missing}")
        if session["schema_version"] != LEARNING_SCHEMA_VERSION:
            raise ValueError(
                "unsupported schema_version "
                f"{session['schema_version']} (expected {LEARNING_SCHEMA_VERSION})"
            )
        if not _valid_id(session["id"]):
            raise ValueError(f"invalid session id: {session['id']!r}")
        if not _valid_id(session["lesson_id"]):
            raise ValueError(f"invalid lesson id: {session['lesson_id']!r}")
        if session["status"] not in ("active", "paused", "completed", "abandoned"):
            raise ValueError(f"invalid session status: {session['status']!r}")

    def create_session(self, session: dict) -> dict:
        """Persist a new session; return existing record on idempotent replay."""
        self._validate_session(session)
        session_id = session["id"]

        with self._lock.acquire():
            if self._session_path(session_id).exists():
                existing = _load_json(self._session_path(session_id), None)
                if existing is not None:
                    return existing
            active = self._find_active_session_unlocked()
            if active is not None and active["id"] != session_id:
                raise ValueError(
                    f"an active session already exists ({active['id']}); "
                    "only one active session per profile is allowed"
                )
            record = {
                **session,
                "created_at": session.get("created_at") or _now_iso(),
                "updated_at": _now_iso(),
            }
            _atomic_write_json(self._session_path(session_id), record)
            return record

    def get_session(self, session_id: str) -> dict | None:
        if not _valid_id(session_id):
            return None
        path = self._session_path(session_id)
        if not path.exists():
            return None
        session = _load_json(path, None)
        if session is None:
            # The load already backed the corrupt file up.
            return None
        if not isinstance(session, dict) or "id" not in session:
            return None
        return session

    def _find_active_session_unlocked(self) -> dict | None:
        if not self._sessions_dir.exists():
            return None
        for path in sorted(self._sessions_dir.glob("*.json")):
            if path.name.endswith(".bak"):
                continue
            session = _load_json(path, None)
            if (
                isinstance(session, dict)
                and session.get("status") == "active"
            ):
                return session
        return None

    def get_active_session(self) -> dict | None:
        with self._lock.acquire():
            return self._find_active_session_unlocked()

    def update_session(
        self,
        session_id: str,
        expected_step: int | None,
        mutator,
    ) -> dict:
        """Read-modify-write a session under the cross-process lock.

        Args:
            session_id: Session to update.
            expected_step: If not None, the session's current_step must
                equal this value or StaleActionError is raised. This is how
                late duplicates from a previous step are rejected.
            mutator: Callable mutating the session dict in place.

        Returns:
            The updated session record.
        """
        if not _valid_id(session_id):
            raise ValueError(f"invalid session id: {session_id!r}")

        with self._lock.acquire():
            session = self.get_session(session_id)
            if session is None:
                raise ValueError(f"session not found: {session_id}")
            if (
                expected_step is not None
                and session.get("current_step") != expected_step
            ):
                raise StaleActionError(
                    f"stale action: session is at step "
                    f"{session.get('current_step')}, action expected {expected_step}"
                )
            mutator(session)
            self._validate_session(session)
            session["updated_at"] = _now_iso()
            _atomic_write_json(self._session_path(session_id), session)
            return session

    # ------------------------------------------------------------------
    # Idempotent action log
    # ------------------------------------------------------------------

    def _load_actions(self) -> dict:
        actions = _load_json(self._actions_path, {})
        if not isinstance(actions, dict):
            return {}
        return actions

    def record_action(self, action: dict) -> tuple[dict, bool]:
        """Append an action to the log, deduplicated by action_id.

        Returns:
            (stored_action, created) — created is False on replay, and the
            stored action is returned unchanged so callers never re-apply.
        """
        if not isinstance(action, dict):
            raise ValueError("action must be a dict")
        missing = [f for f in _REQUIRED_ACTION_FIELDS if f not in action]
        if missing:
            raise ValueError(f"action missing required fields: {missing}")
        if not _valid_id(action["action_id"]):
            raise ValueError(f"invalid action id: {action['action_id']!r}")
        if not _valid_id(action["session_id"]):
            raise ValueError(f"invalid session id: {action['session_id']!r}")
        if self.get_session(action["session_id"]) is None:
            raise ValueError(f"unknown session: {action['session_id']}")

        with self._lock.acquire():
            actions = self._load_actions()
            existing = actions.get(action["action_id"])
            if existing is not None:
                return existing, False
            record = {**action, "recorded_at": action.get("recorded_at") or _now_iso()}
            actions[action["action_id"]] = record
            _atomic_write_json(self._actions_path, actions)
            return record, True

    def get_action(self, action_id: str) -> dict | None:
        if not _valid_id(action_id):
            return None
        return self._load_actions().get(action_id)

    def run_action(
        self,
        action: dict,
        apply_fn,
        post_commit=None,
        loader=None,
        persist=None,
    ) -> tuple[dict, bool, dict]:
        """Atomically check-and-apply an action.

        Under a single lock acquisition:
        1. if action_id already exists, return (stored, False, {}) — replay;
        2. otherwise run ``apply_fn(record)`` which returns
           ``(outcome, changed)`` — mutating the record dict in place when
           ``changed`` is True;
        3. persist the mutated record and the action record (with its
           outcome) together;
        4. after releasing the lock, run ``post_commit()`` for side effects
           that need their own lock cycle.

        ``loader``/``persist`` generalize this beyond learning sessions
        (mini-games use the same log and lock); defaults target sessions.
        Raises ValueError for unknown records or invalid action fields.
        """
        if not isinstance(action, dict):
            raise ValueError("action must be a dict")
        missing = [f for f in _REQUIRED_ACTION_FIELDS if f not in action]
        if missing:
            raise ValueError(f"action missing required fields: {missing}")
        if not _valid_id(action["action_id"]):
            raise ValueError(f"invalid action id: {action['action_id']!r}")
        if not _valid_id(action["session_id"]):
            raise ValueError(f"invalid session id: {action['session_id']!r}")

        load_record = loader or self.get_session

        def persist_session(record: dict) -> None:
            self._validate_session(record)
            record["updated_at"] = _now_iso()
            _atomic_write_json(self._session_path(record["id"]), record)

        persist_record = persist or persist_session

        with self._lock.acquire():
            actions = self._load_actions()
            existing = actions.get(action["action_id"])
            if existing is not None:
                stored = existing
                created = False
                outcome = {}
            else:
                record = load_record(action["session_id"])
                if record is None:
                    raise ValueError(f"unknown record: {action['session_id']}")

                outcome, changed = apply_fn(record)
                if changed:
                    persist_record(record)
                    action_record = {
                        **action,
                        "outcome": outcome.get("status", "ok"),
                        "feedback": outcome.get("feedback", {}),
                        "recorded_at": action.get("recorded_at") or _now_iso(),
                    }
                    actions[action["action_id"]] = action_record
                    _atomic_write_json(self._actions_path, actions)
                    stored = action_record
                    created = True
                else:
                    # Uncommitted (stale/error/illegal): do NOT persist to
                    # the log — a transient failure retried under the same
                    # action_id must be able to succeed later.
                    stored = None
                    created = False

        # Side effects always run OUTSIDE the lock: they take their own
        # lock cycles (e.g. record_action claims) and must not deadlock.
        if post_commit is not None:
            post_commit()
        if not created:
            return stored, False, outcome
        return stored, True, outcome

    # ------------------------------------------------------------------
    # Mini-games (apply-a-skill records; same lock, same action log)
    # ------------------------------------------------------------------

    def _minigames_path(self) -> Path:
        return self._dir / "minigames.json"

    def _load_minigames(self) -> dict:
        data = _load_json(self._minigames_path(), {})
        return data if isinstance(data, dict) else {}

    def register_minigame(self, record: dict) -> dict:
        """Create a mini-game record (idempotent by id)."""
        if not isinstance(record, dict) or not _valid_id(record.get("id")):
            raise ValueError("mini-game record needs a valid id")
        with self._lock.acquire():
            games = self._load_minigames()
            if record["id"] in games:
                return games[record["id"]]
            games[record["id"]] = record
            _atomic_write_json(self._minigames_path(), games)
            return record

    def get_minigame(self, minigame_id: str) -> dict | None:
        if not _valid_id(minigame_id):
            return None
        return self._load_minigames().get(minigame_id)

    def persist_minigame(self, record: dict) -> None:
        """Lock-free save of a mini-game record.

        Safe as a run_action ``persist`` hook (the caller already holds the
        store lock); external callers must go through run_action/retry which
        manage locking themselves.
        """
        games = self._load_minigames()
        games[record["id"]] = record
        _atomic_write_json(self._minigames_path(), games)

    def persist_minigame_locked(self, record: dict) -> None:
        """Public locked save for direct record updates (retry)."""
        with self._lock.acquire():
            self.persist_minigame(record)

    def all_minigames(self) -> list[dict]:
        return list(self._load_minigames().values())

    def claim_and_run(self, action: dict, run_fn) -> bool:
        """Claim an action slot and run an external side effect under the lock.

        Under one lock acquisition: if the action_id is unseen, append the
        claim to the log FIRST (so a crash can lose a side effect but never
        double it), then run ``run_fn()`` — serializing external
        read-modify-write cycles (e.g. SRS schedule updates) between HTTP
        and MCP learning flows. Returns True when this call ran the effect.
        """
        if not isinstance(action, dict):
            raise ValueError("action must be a dict")
        if not _valid_id(action.get("action_id", "")):
            raise ValueError(f"invalid action id: {action.get('action_id')!r}")

        with self._lock.acquire():
            actions = self._load_actions()
            if action["action_id"] in actions:
                return False
            actions[action["action_id"]] = {
                **action,
                "outcome": action.get("outcome", "claimed"),
                "recorded_at": _now_iso(),
            }
            _atomic_write_json(self._actions_path, actions)
            run_fn()
            return True

    # ------------------------------------------------------------------
    # Skill progress
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_skill_status(skill: dict) -> str:
        seen = skill.get("positions_seen", 0)
        correct = skill.get("first_try_correct", 0)
        if seen < 3:
            return "new"
        if correct / seen >= 0.8:
            return "retained" if skill.get("delayed_checks_passed", 0) else "learned"
        return "learning"

    def record_skill_evidence(self, skill: str, observations: dict[str, dict]) -> dict:
        """Merge distinct-position evidence atomically and idempotently.

        Position IDs derive from FEN, not per-lesson names such as 'ch1'.
        'Retained' additionally requires an independent scheduled delayed
        check; completing the introductory lesson only establishes 'learned'.
        """
        if not isinstance(skill, str) or not skill:
            raise ValueError("skill tag must be a non-empty string")
        with self._lock.acquire():
            skills = _load_json(self._skills_path, {})
            if not isinstance(skills, dict):
                skills = {}
            existing = skills.get(skill, {})
            evidence = dict(existing.get("position_results", {}))
            for position, observation in observations.items():
                previous = evidence.get(position, {})
                evidence[position] = {
                    "independent": bool(previous.get("independent") or observation.get("independent")),
                    "delayed_passed": bool(previous.get("delayed_passed") or observation.get("delayed_passed")),
                }
            record = {
                "skill": skill,
                "positions_seen": len(evidence),
                "first_try_correct": sum(bool(e.get("independent")) for e in evidence.values()),
                "delayed_checks_passed": sum(bool(e.get("delayed_passed")) for e in evidence.values()),
                "distinct_tasks": sorted(evidence),
                "position_results": evidence,
                "last_checked": _now_iso(),
            }
            record["status"] = self._derive_skill_status(record)
            skills[skill] = record
            _atomic_write_json(self._skills_path, skills)
            return record

    def update_skill(
        self,
        skill: str,
        positions_seen: int,
        first_try_correct: int,
        distinct_tasks: list[str],
    ) -> dict:
        """Upsert SkillProgress for a skill tag (never mixed with Elo)."""
        if not skill or not isinstance(skill, str):
            raise ValueError("skill tag must be a non-empty string")

        with self._lock.acquire():
            skills = _load_json(self._skills_path, {})
            if not isinstance(skills, dict):
                skills = {}
            record = {
                "skill": skill,
                "positions_seen": positions_seen,
                "first_try_correct": first_try_correct,
                "distinct_tasks": list(distinct_tasks),
                "last_checked": _now_iso(),
            }
            record["status"] = self._derive_skill_status(record)
            skills[skill] = record
            _atomic_write_json(self._skills_path, skills)
            return record

    def get_skill(self, skill: str) -> dict | None:
        skills = _load_json(self._skills_path, {})
        if not isinstance(skills, dict):
            return None
        return skills.get(skill)

    def all_skills(self) -> dict:
        skills = _load_json(self._skills_path, {})
        return skills if isinstance(skills, dict) else {}
