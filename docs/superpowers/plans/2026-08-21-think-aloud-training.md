# Think-Aloud Training Mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enforce a think-aloud protocol during training games — the server blocks `make_move` until the student submits candidate moves + opponent threat + choice via `submit_thinking`, grades the reasoning with the engine, and feeds the tutor material for chat coaching.

**Architecture:** Two new MCP tools in `mcp-server/server.py` (`set_thinking_mode`, `submit_thinking`) plus a guard inside `make_move`; per-game state on the existing in-memory `game` dict (`thinking_mode`, `pending_thinking`, `thinking_log`); grading reuses `engine.evaluate_move` (analysis path). Docs: CLAUDE.md protocol + `references/think-aloud-protocol.md`.

**Tech Stack:** Python 3.10+ stdlib + python-chess, FastMCP, pytest (real Stockfish available; grading tests stub the engine object on the game dict).

**Spec:** `docs/superpowers/specs/2026-08-21-think-aloud-training-design.md`

**Branch:** continue on `feat/simul-and-weakness-profile` (same feature stream; user already approved commits there).

## Global Constraints

- Grade bands: **A ≤ 50 cp**, **B ≤ 150 cp**, **C otherwise** (best candidate cp_loss vs engine best; single candidate + empty `threat` forces C).
- Guard default OFF; `make_move` must behave identically when off (regression-tested).
- Unknown game → `{"error": f"Game not found: {game_id}"}`; illegal SAN → `{"error": f"Illegal move: {move}. Legal moves: [...]"}` (existing conventions).
- Engine failure during `submit_thinking` → grade C with `eval_available: false`; never blocks play.
- Thinking data NEVER enters `GameState`, minified responses, or the dashboard.
- Full suite green after every task: `uv run --extra dev python -m pytest tests/ -q` (270 tests as of this plan).

---

### Task 1: `set_thinking_mode` + `submit_thinking` with grading

**Files:**
- Modify: `mcp-server/server.py` (new game-dict fields in `new_game` ~line 434-447 and `set_position` game dict ~line 830; two new tools after `evaluate_move`, before `set_difficulty` ~line 639)
- Test: Create `tests/test_thinking_mode.py`

**Interfaces:**
- Consumes: `engine.evaluate_move(board, chess_move) -> MoveEvaluation` (existing), `_get_game`.
- Produces:
  - `set_thinking_mode(game_id: str, enabled: bool) -> dict` — `{"game_id", "thinking_mode"}` or `{"error", "message"}`.
  - `submit_thinking(game_id: str, candidates: list[str], threat: str, chosen: str) -> dict` — `{"grade", "candidates": [{"san", "cp_loss", "is_best"}], "best_move_san", "chosen_is_best", "eval_available"}` or errors (`thinking_disabled` NOT an error — submitting while guard off is accepted and stored, see Step 3 note).
  - Game dict fields: `thinking_mode: bool`, `pending_thinking: dict | None` — Task 2's guard reads them.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_thinking_mode.py`:

```python
"""Think-aloud training mode tests: grading, validation, mode toggle.

Run:
    uv run pytest tests/test_thinking_mode.py -v
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_server_path = _PROJECT_ROOT / "mcp-server" / "server.py"
_spec = importlib.util.spec_from_file_location("mcp_server_thinking_test", _server_path)
_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_server)

from scripts.models import MoveEvaluation

new_game = _server.new_game
set_thinking_mode = _server.set_thinking_mode
submit_thinking = _server.submit_thinking


def _eval(san: str, best: str, cp_loss: int) -> MoveEvaluation:
    return MoveEvaluation(
        move_san=san, best_move_san=best, cp_loss=cp_loss,
        eval_before=0.3, eval_after=0.3 - cp_loss / 1000,
        classification="best" if cp_loss == 0 else "blunder" if cp_loss >= 300 else "inaccuracy",
        is_best=cp_loss == 0, best_line=[best], tactical_motif=None,
    )


@pytest.fixture()
def stubbed_game():
    """A game whose engine returns scripted evaluations per SAN.

    Script (best move is always Nf3, cp_loss 0):
      Nf3 -> 0cp (A), e4 -> 40cp (A), d4 -> 120cp (B), Qh5 -> 400cp (C)
    """
    state = new_game(target_elo=600)
    game = _server._games[state["game_id"]]
    script = {
        "Nf3": _eval("Nf3", "Nf3", 0),
        "e4": _eval("e4", "Nf3", 40),
        "d4": _eval("d4", "Nf3", 120),
        "Qh5": _eval("Qh5", "Nf3", 400),
    }
    stub = MagicMock()
    stub.evaluate_move = lambda board, move: script[board.san(move)]
    game["engine"] = stub
    yield state["game_id"], game
    _server._games.clear()


class TestSetThinkingMode:
    def test_roundtrip(self, stubbed_game):
        game_id, game = stubbed_game
        result = set_thinking_mode(game_id, True)
        assert result == {"game_id": game_id, "thinking_mode": True}
        assert game["thinking_mode"] is True
        assert set_thinking_mode(game_id, False)["thinking_mode"] is False

    def test_unknown_game(self):
        assert "error" in set_thinking_mode("nonexistent", True)


class TestSubmitThinkingGrades:
    def test_grade_a(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["e4", "Nf3"], "knight threat", "Nf3")
        assert result["grade"] == "A"
        assert result["chosen_is_best"] is True
        assert result["best_move_san"] == "Nf3"

    def test_grade_b(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["d4", "e4"], "", "e4")
        assert result["grade"] == "B"

    def test_grade_c_all_bad_candidates(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["Qh5"], "nothing", "Qh5")
        assert result["grade"] == "C"

    def test_single_candidate_empty_threat_forces_c(self, stubbed_game):
        game_id, _ = stubbed_game
        # Nf3 would be grade A, but single candidate + no threat -> C
        result = submit_thinking(game_id, ["Nf3"], "", "Nf3")
        assert result["grade"] == "C"

    def test_candidates_detail(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["e4", "Qh5"], "threat", "e4")
        by_san = {c["san"]: c for c in result["candidates"]}
        assert by_san["Nf3" if "Nf3" in by_san else "e4"]["cp_loss"] in (0, 40)
        assert by_san["Qh5"]["is_best"] is False


class TestSubmitThinkingValidation:
    def test_illegal_candidate_rejected(self, stubbed_game):
        game_id, game = stubbed_game
        result = submit_thinking(game_id, ["Qxd8", "e4"], "threat", "e4")
        assert "error" in result and "Qxd8" in result["error"]
        assert game["pending_thinking"] is None

    def test_chosen_not_in_candidates(self, stubbed_game):
        game_id, _ = stubbed_game
        result = submit_thinking(game_id, ["e4"], "threat", "d4")
        assert result.get("error") == "chosen_not_in_candidates"

    def test_unknown_game(self):
        assert "error" in submit_thinking("nonexistent", ["e4"], "t", "e4")

    def test_engine_failure_falls_back_to_c(self, stubbed_game):
        game_id, game = stubbed_game
        game["engine"].evaluate_move = MagicMock(side_effect=RuntimeError("engine died"))
        result = submit_thinking(game_id, ["e4"], "threat", "e4")
        assert result["grade"] == "C"
        assert result["eval_available"] is False


class TestPendingStorage:
    def test_accepted_thinking_is_pending(self, stubbed_game):
        game_id, game = stubbed_game
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        pending = game["pending_thinking"]
        assert pending is not None
        assert pending["chosen"] == "e4"
        assert pending["grade"] == "A"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --extra dev python -m pytest tests/test_thinking_mode.py -q`
Expected: collection error — `AttributeError: module ... has no attribute 'set_thinking_mode'`.

- [ ] **Step 3: Implement**

In `mcp-server/server.py`, add two fields to BOTH game-dict literals (`new_game` ~line 446 and `set_position` game dict, after `"move_evals": [],`):

```python
        "move_evals": [],
        "thinking_mode": False,
        "pending_thinking": None,
        "thinking_log": [],
```

Add after the `evaluate_move` tool (before `set_difficulty`):

```python
# ---------------------------------------------------------------------------
# Think-aloud training mode
# ---------------------------------------------------------------------------

_THINKING_GRADE_A_CP = 50
_THINKING_GRADE_B_CP = 150


def _thinking_grade(candidate_losses: list[int], single_no_threat: bool) -> str:
    """Grade think-aloud quality: best candidate vs engine best.

    A <= 50cp, B <= 150cp, C otherwise. A single candidate with no stated
    threat forces C (no comparison happened in the student's head).
    """
    if single_no_threat or not candidate_losses:
        return "C"
    best = min(candidate_losses)
    if best <= _THINKING_GRADE_A_CP:
        return "A"
    if best <= _THINKING_GRADE_B_CP:
        return "B"
    return "C"


@mcp.tool()
def set_thinking_mode(game_id: str, enabled: bool) -> dict:
    """Enable/disable the think-aloud guard for a game.

    When enabled, make_move refuses moves until the student submits
    candidates + opponent threat + choice via submit_thinking. Per-game, so
    simul boards can mix training and normal play.

    Args:
        game_id: UUID of the game.
        enabled: True to require thinking before each move.

    Returns:
        {"game_id", "thinking_mode"} or {"error"}.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}
    game["thinking_mode"] = enabled
    if not enabled:
        game["pending_thinking"] = None
    return {"game_id": game_id, "thinking_mode": enabled}


@mcp.tool()
def submit_thinking(game_id: str, candidates: list[str], threat: str, chosen: str) -> dict:
    """Submit the student's think-aloud for the current move and grade it.

    Validates every candidate SAN, evaluates each with the game engine
    (analysis path — independent of play difficulty), grades the reasoning
    (A <= 50cp best candidate, B <= 150cp, C otherwise; single candidate
    with empty threat forces C), and stores it as pending for make_move.

    Args:
        game_id: UUID of the game.
        candidates: 1-3 candidate moves in SAN the student considered.
        threat: The opponent threat the student noticed (free text).
        chosen: The candidate the student intends to play (must be in list).

    Returns:
        {"grade", "candidates": [{"san", "cp_loss", "is_best"}],
         "best_move_san", "chosen_is_best", "eval_available"} or {"error"}.
    """
    game = _get_game(game_id)
    if game is None:
        return {"error": f"Game not found: {game_id}"}

    board: chess.Board = game["board"]
    if board.is_game_over():
        return {"error": f"Game is already over. Result: {board.result()}"}

    if chosen not in candidates:
        return {"error": "chosen_not_in_candidates"}

    parsed = []
    for san in candidates:
        try:
            parsed.append(board.parse_san(san))
        except (chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
            legal = [board.san(m) for m in board.legal_moves]
            return {"error": f"Illegal move: {san}. Legal moves: {legal}"}

    engine: ChessEngine = game["engine"]
    evaluated: list[dict] = []
    best_move_san = None
    try:
        for san, move in zip(candidates, parsed):
            evaluation = engine.evaluate_move(board, move)
            best_move_san = evaluation.best_move_san  # same position — any eval knows best
            evaluated.append({
                "san": san,
                "cp_loss": evaluation.cp_loss,
                "is_best": evaluation.is_best,
            })
        eval_available = True
    except (RuntimeError, OSError):
        evaluated = [{"san": san, "cp_loss": None, "is_best": False} for san in candidates]
        eval_available = False

    grade = _thinking_grade(
        [e["cp_loss"] for e in evaluated if e["cp_loss"] is not None],
        single_no_threat=(len(candidates) == 1 and not threat.strip()),
    )

    game["pending_thinking"] = {
        "candidates": evaluated,
        "threat": threat,
        "chosen": chosen,
        "grade": grade,
        "eval_available": eval_available,
    }

    chosen_eval = next((e for e in evaluated if e["san"] == chosen), None)
    return {
        "grade": grade,
        "candidates": evaluated,
        "best_move_san": best_move_san,
        "chosen_is_best": bool(chosen_eval and chosen_eval["is_best"]),
        "eval_available": eval_available,
    }
```

- [ ] **Step 4: Run tests**

Run: `uv run --extra dev python -m pytest tests/test_thinking_mode.py -q`
Expected: all pass.

- [ ] **Step 5: Run full suite**

Run: `uv run --extra dev python -m pytest tests/ -q`
Expected: 270 + 12 new = 282 passed.

- [ ] **Step 6: Commit**

```bash
git add mcp-server/server.py tests/test_thinking_mode.py
git commit -m "feat(thinking): submit_thinking grading and set_thinking_mode tools"
```

---

### Task 2: `make_move` guard + `thinking_log` + undo cleanup

**Files:**
- Modify: `mcp-server/server.py` (`make_move` lines ~472-509; `undo_move` ~line 750-760)
- Test: `tests/test_thinking_mode.py` (append classes)

**Interfaces:**
- Consumes: `game["thinking_mode"]`, `game["pending_thinking"]` from Task 1; existing `undo_move` move_evals trimming.
- Produces: `make_move` guard behavior; `game["thinking_log"]` entries `{"ply", "thinking", "played_differs_from_chosen"}`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_thinking_mode.py`:

```python
make_move = _server.make_move
undo_move = _server.undo_move


class TestMakeMoveGuard:
    def test_blocked_without_thinking(self, stubbed_game):
        game_id, _ = stubbed_game
        set_thinking_mode(game_id, True)
        result = make_move(game_id, "e4")
        assert result.get("error") == "thinking_required"
        assert "submit_thinking" in result.get("message", "")

    def test_move_after_thinking(self, stubbed_game):
        game_id, _ = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        result = make_move(game_id, "e4")
        assert "error" not in result
        assert "e4" in result["move_list"]

    def test_thinking_consumed_after_move(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        make_move(game_id, "e4")
        assert game["pending_thinking"] is None
        blocked = make_move(game_id, "e5")
        assert blocked.get("error") == "thinking_required"

    def test_guard_off_no_regression(self, stubbed_game):
        game_id, _ = stubbed_game
        result = make_move(game_id, "e4")  # no thinking mode, no thinking
        assert "error" not in result

    def test_played_differs_from_chosen_flagged(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "Nf3")
        make_move(game_id, "e4")  # student switches impulsively
        entry = game["thinking_log"][0]
        assert entry["played_differs_from_chosen"] is True
        assert entry["ply"] == 0

    def test_thinking_log_entry_shape(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "bishop threat", "e4")
        make_move(game_id, "e4")
        entry = game["thinking_log"][0]
        assert entry["ply"] == 0
        assert entry["thinking"]["grade"] == "A"
        assert entry["thinking"]["threat"] == "bishop threat"

    def test_games_isolated(self, stubbed_game):
        game_id, _ = stubbed_game
        other = new_game(target_elo=800)  # guard NOT enabled
        set_thinking_mode(game_id, True)
        assert "error" not in make_move(other["game_id"], "d4")


class TestUndoClearsThinking:
    def test_undo_trims_log_and_pending(self, stubbed_game):
        game_id, game = stubbed_game
        set_thinking_mode(game_id, True)
        submit_thinking(game_id, ["e4", "Nf3"], "threat", "e4")
        make_move(game_id, "e4")
        submit_thinking(game_id, ["e5", "c5"], "threat2", "e5")
        make_move(game_id, "e5")
        assert len(game["thinking_log"]) == 2
        undo_move(game_id)
        assert len(game["thinking_log"]) == 1
        assert game["pending_thinking"] is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --extra dev python -m pytest tests/test_thinking_mode.py::TestMakeMoveGuard -q`
Expected: FAIL — `KeyError`/no `thinking_required` (make_move accepts the move).

- [ ] **Step 3: Implement**

In `make_move`, after the legality checks and BEFORE `board.push(chess_move)` (line ~501), insert:

```python
    # Think-aloud guard: training mode requires reasoning before the move
    if game.get("thinking_mode") and game.get("pending_thinking") is None:
        return {
            "error": "thinking_required",
            "message": "Submit candidates via submit_thinking before making "
                       "a move in training mode.",
        }
```

After `board.push(chess_move)` (before the game-over check), insert:

```python
    # Consume pending think-aloud into the per-move log
    pending = game.pop("pending_thinking", None)
    if pending is not None:
        game.setdefault("thinking_log", []).append({
            "ply": len(board.move_stack) - 1,
            "thinking": pending,
            "played_differs_from_chosen": pending.get("chosen") != move,
        })
```

In `undo_move`, next to the existing move_evals trim (`game["move_evals"] = [ev for ev in move_evals if ev.get("ply", 0) < current_ply]`, ~line 753), add:

```python
    game["thinking_log"] = [
        entry for entry in game.get("thinking_log", [])
        if entry["ply"] < current_ply
    ]
    game["pending_thinking"] = None
```

- [ ] **Step 4: Run tests**

Run: `uv run --extra dev python -m pytest tests/test_thinking_mode.py -q`
Expected: all pass (Task 1 + Task 2 classes).

- [ ] **Step 5: Run full suite**

Run: `uv run --extra dev python -m pytest tests/ -q`
Expected: 282 + 8 = 290 passed.

- [ ] **Step 6: Commit**

```bash
git add mcp-server/server.py tests/test_thinking_mode.py
git commit -m "feat(thinking): make_move guard, thinking_log, undo cleanup"
```

---

### Task 3: Tutor docs — CLAUDE.md protocol + reference + SKILL.md

**Files:**
- Modify: `CLAUDE.md` (new section after "Simultaneous Exhibition Mode"; tools table row; reference table row)
- Create: `references/think-aloud-protocol.md`
- Modify: `SKILL.md` (System Files table + one protocol paragraph in section 4)

**Interfaces:**
- Consumes: Task 1-2 tool contracts.
- Produces: tutor behavior (the feature's user-facing half).

- [ ] **Step 1: Create `references/think-aloud-protocol.md`**

```markdown
# Think-Aloud Protocol

The chat-based thinking trainer: the student must name candidate moves and
the opponent's threat BEFORE playing. Grades come from the engine (A <= 50cp
best candidate, B <= 150cp, C otherwise); the tutor's job is to turn the
grade into a coaching moment.

## Dialogue Template

```
Tutor:  "Your move. Candidates (1-2)? What does the opponent threaten?"
Student: "candidates: Qxd5, Nf3; threat: their knight on e5 hangs; I play Nf3"
        → tutor calls submit_thinking(game_id, ["Qxd5", "Nf3"], "their knight on e5 hangs", "Nf3")
Tutor:  feedback per grade below
Student: "igraj Nf3"  → tutor calls make_move(game_id, "Nf3")
```

## Feedback by Grade

**A (best/near-best candidate found):** One sentence. Praise the PROCESS
("You spotted Nf3 defends and develops — that's exactly the scan"). If
`chosen` is not the best candidate, note it in the same sentence.

**B (missed a stronger candidate):** Name the missed move from
`best_move_san` and what it does. Keep it under three sentences. If the
stated threat was wrong, correct it.

**C (shallow thinking):** Socratic question first — do NOT reveal the move.
"Šta se dešava sa damom ako uzmeš?" Let the student re-scan. Only reveal
after they answer or explicitly give up.

## Rules

- Guard is per-board: enable with set_thinking_mode(game_id, True) when the
  student asks for training mode; disable when they say "just play".
- After a streak of A grades (3+ consecutive), the tutor may switch to
  retro-active questions ("šta si razmatrao?") instead of blocking —
  reward established habit with faster play.
- If the student plays a different move than `chosen`
  (played_differs_from_chosen), ask why — impulse switches are the most
  instructive moments.
- In simul, thinking is required only on boards with the guard on.
```

- [ ] **Step 2: CLAUDE.md — insert section + table rows**

After the "Simultaneous Exhibition Mode (Simul)" section, insert:

```markdown
## Think-Aloud Training Mode

When the student wants thinking training ("train my thinking", "teach me to
think"):

1. Enable per-board: `set_thinking_mode(game_id, True)`
2. Before each move, ask: "Candidates (1-2)? What does the opponent threaten?"
3. Relay the answer via `submit_thinking(game_id, candidates, threat, chosen)`
4. Give feedback per the grade rubric in `references/think-aloud-protocol.md`
   (A: one sentence; B: name the missed candidate; C: Socratic question first)
5. Only then invite the move — the server blocks `make_move` until thinking
   is submitted (thinking_required error)

Relax to retro-questions after 3+ consecutive A grades. Disable via
`set_thinking_mode(game_id, False)` when the student says "just play".
Post-game: review `thinking_log` moments where the grade was C or the
student played a different move than chosen — those are the teaching
positions.
```

In "### Utility" tools table add:

```markdown
| `set_thinking_mode(game_id, enabled)` | Require think-aloud before moves (per board) |
| `submit_thinking(game_id, candidates, threat, chosen)` | Submit + engine-grade the student's reasoning |
```

In the Reference Materials table add:

```markdown
| `references/think-aloud-protocol.md` | Think-aloud dialogue template + grading rubric |
```

- [ ] **Step 3: SKILL.md — mirror**

In section "### Weakness Profile" (added earlier this branch), append:

```markdown
### Think-Aloud Training
```
→ set_thinking_mode(game_id, True) per board when asked
→ Before each move: ask candidates + opponent threat
→ submit_thinking(...) → feedback by grade (A/B/C rubric)
→ make_move blocked until thinking submitted; relax after A-streaks
```
```

And in the System Files table add `| `references/think-aloud-protocol.md` | Think-aloud dialogue template + rubric |`.

- [ ] **Step 4: Run full suite + commit**

Run: `uv run --extra dev python -m pytest tests/ -q`
Expected: 290 passed (docs don't affect tests — this guards against accidental edits).

```bash
git add CLAUDE.md SKILL.md references/think-aloud-protocol.md
git commit -m "docs: think-aloud training protocol and rubric"
```
