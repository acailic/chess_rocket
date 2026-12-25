# Simul + Weakness Profile Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the student play 2-4 simultaneous games against Stockfish at different Elo levels (dashboard tabs), and add a persistent weakness profile that ranks mistake patterns across games and drives targeted drills.

**Architecture:** The MCP server already holds multiple games in memory (`_games` dict); the single blocker is that every move overwrites one `data/current_game.json`. We replace that file with a multi-game store `data/current_games.json` (upsert + focused pointer + finished-game pruning), add a `list_games` tool, and extend the dashboard (new `/api/games` endpoint + tab bar). Separately, a new pure-logic module `scripts/weakness_profile.py` aggregates SRS cards + mined game mistakes into ranked weakness categories, exposed via `get_weakness_profile` / `recommend_drills` MCP tools and refreshed by `save_session`.

**Tech Stack:** Python 3.10+ (stdlib only — no new deps), FastMCP, python-chess, vanilla JS dashboard (jQuery + chessboardjs), pytest.

**Spec:** `docs/superpowers/specs/2026-08-21-simul-and-weakness-profile-design.md`

## Global Constraints

- Python 3.10+; **no new dependencies** (stdlib + existing `pyproject.toml` only).
- All JSON writes atomic: temp file + `os.replace()` (existing pattern in `mcp-server/server.py`).
- Wall-clock only via `datetime.now(timezone.utc)` at the MCP boundary; pure modules stay clock-free (existing `scripts/srs.py` convention).
- Corrupt/missing JSON → tolerate and start fresh; never raise to the caller.
- Unknown `game_id` → `{"error": f"Game not found: {game_id}"}` (existing convention).
- MCP responses minified via `mcp-server/response_schemas.py` helpers.
- Existing suite must pass after every task: `uv run python -m pytest tests/ -v` (real Stockfish is available on this machine; existing tests run unmocked).
- Conventional commits: `type(scope): subject`. Work on a feature branch — never commit to `main`.
- Tests in this codebase run against the real `data/` directory except where a test monkeypatches `_server._DATA_DIR` (new tests do).

---

### Task 1: Feature branch + `label` field on GameState

**Files:**
- Create: nothing
- Modify: `scripts/models.py:24` (add field)
- Modify: `mcp-server/server.py` (`new_game` ~line 318, `_build_game_state` ~line 163, game dict ~line 347)
- Modify: `mcp-server/response_schemas.py:35-40` (minify keys) and `:219` (`GAME_STATE_SCHEMA`)
- Test: `tests/test_mcp_tools.py` (append class at end)

**Interfaces:**
- Consumes: existing `GameState` dataclass, `minify_game_state`.
- Produces: `GameState.label: str | None = None`; `new_game(target_elo, player_color, starting_fen, label=None)` returns minified state including `"label"`; `data.current_games.json` entries (Task 2) carry `label` because `_build_game_state` reads `game["label"]`.

- [ ] **Step 1: Create the feature branch**

```bash
git checkout -b feat/simul-and-weakness-profile main
```

- [ ] **Step 2: Write the failing test**

Append to `tests/test_mcp_tools.py` (after the last test class):

```python
# ---------------------------------------------------------------------------
# TestGameLabel
# ---------------------------------------------------------------------------


class TestGameLabel:
    """Verify label passthrough from new_game to state and TUI JSON."""

    def test_label_in_response(self):
        response = new_game(target_elo=800, label="Board 1 - 600")
        assert response["label"] == "Board 1 - 600"

    def test_label_defaults_to_none(self):
        response = new_game(target_elo=800)
        assert response["label"] is None

    def test_label_in_full_state(self):
        response = new_game(target_elo=800, label="Izazov")
        tui = _read_current_game_json()
        assert tui["label"] == "Izazov"
        assert tui["game_id"] == response["game_id"]
```

- [ ] **Step 3: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_mcp_tools.py::TestGameLabel -v`
Expected: FAIL — `new_game() got an unexpected keyword argument 'label'` (TypeError).

- [ ] **Step 4: Implement**

`scripts/models.py` — add the field right after `target_elo: int = 800` (line 24):

```python
    target_elo: int = 800
    label: str | None = None
```

`mcp-server/server.py` — in `_build_game_state` (inside the `GameState(...)` call, after `target_elo=game["target_elo"],` around line 172), add:

```python
        label=game.get("label"),
```

`mcp-server/server.py` — `new_game` signature (line ~319) and game dict (line ~347):

```python
def new_game(
    target_elo: int = 800,
    player_color: str = "white",
    starting_fen: str | None = None,
    label: str | None = None,
) -> dict:
```

Add `"label": label,` to the `game = {...}` dict literal (after `"target_elo": target_elo,`).

`mcp-server/response_schemas.py` — in `minify_game_state`'s kept-keys tuple (lines 35-40) add `"label"`:

```python
    for key in (
        "game_id", "fen", "last_move", "last_move_san", "eval_score",
        "player_color", "target_elo", "label", "is_game_over", "result",
    ):
```

And add to `GAME_STATE_SCHEMA` (line ~219):

```python
GAME_STATE_SCHEMA = {
    "game_id": str,
    "fen": str,
    "label": (str, type(None)),
    "last_move": (str, type(None)),
    # ... rest unchanged
```

- [ ] **Step 5: Run test to verify it passes**

Run: `uv run python -m pytest tests/test_mcp_tools.py::TestGameLabel -v`
Expected: 3 passed.

- [ ] **Step 6: Run full suite**

Run: `uv run python -m pytest tests/ -v`
Expected: all pass (the extra `label` key does not break `_assert_minified` or size assertions).

- [ ] **Step 7: Commit**

```bash
git add scripts/models.py mcp-server/server.py mcp-server/response_schemas.py tests/test_mcp_tools.py
git commit -m "feat(game): add display label to GameState and new_game"
```

---

### Task 2: Multi-game store `current_games.json`

**Files:**
- Modify: `mcp-server/server.py` (replace `_sync_game_json` ~lines 191-206; switch 6 call sites at ~363, ~420, ~451, ~546, ~691, ~737; module docstring lines 4-5)
- Modify: `mcp-server/response_schemas.py:4` (docstring mention)
- Modify: `tests/test_mcp_tools.py:92-94` (`_read_current_game_json`) and `:217-222` (mtime test)
- Modify: `tests/test_mcp_flows.py:78-79` (`_read_tui_json`)
- Test: Create `tests/test_multigame.py`

**Interfaces:**
- Consumes: `GameState` dict from `_build_game_state` (now with `label`).
- Produces:
  - `_load_games_state() -> dict` — `{"games": {id: state}, "focused": id|None, "updated_at": iso|None}`
  - `_prune_finished_games(state: dict, keep: int = 3) -> dict`
  - `_sync_games_json(game_id: str, game_state: dict) -> None` — replaces `_sync_game_json`
  - File `data/current_games.json` (Task 3's `list_games`, Task 4's endpoints, Task 5's dashboard consume it).

- [ ] **Step 1: Write the failing tests**

Create `tests/test_multigame.py`:

```python
"""Multi-game state store tests: current_games.json upsert, focus, pruning,
and migration from the legacy current_game.json file.

Run:
    uv run pytest tests/test_multigame.py -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

# Add project root so imports resolve
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

# Import server module from hyphenated directory via importlib
_server_path = _PROJECT_ROOT / "mcp-server" / "server.py"
_spec = importlib.util.spec_from_file_location("mcp_server_multigame_test", _server_path)
_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_server)

new_game = _server.new_game
make_move = _server.make_move
_load_games_state = _server._load_games_state
_prune_finished_games = _server._prune_finished_games


@pytest.fixture()
def isolated_data_dir(tmp_path, monkeypatch):
    """Point the server's data dir at a temp dir; clear in-memory games."""
    monkeypatch.setattr(_server, "_DATA_DIR", tmp_path)
    _server._games.clear()
    yield tmp_path
    _server._games.clear()


def _read_store(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "current_games.json").read_text(encoding="utf-8"))


class TestUpsertAndFocus:
    def test_two_games_both_in_file(self, isolated_data_dir):
        g1 = new_game(target_elo=600, label="Board 1")
        g2 = new_game(target_elo=1000, label="Board 2")
        store = _read_store(isolated_data_dir)
        assert set(store["games"]) == {g1["game_id"], g2["game_id"]}
        assert store["games"][g2["game_id"]]["label"] == "Board 2"

    def test_focus_follows_last_move_not_last_created(self, isolated_data_dir):
        g1 = new_game(target_elo=600, label="Board 1")
        g2 = new_game(target_elo=1000, label="Board 2")
        assert _read_store(isolated_data_dir)["focused"] == g2["game_id"]
        make_move(g1["game_id"], "e4")
        store = _read_store(isolated_data_dir)
        assert store["focused"] == g1["game_id"]
        assert "e4" in store["games"][g1["game_id"]]["move_list"]

    def test_second_game_does_not_erase_first(self, isolated_data_dir):
        g1 = new_game(target_elo=600)
        make_move(g1["game_id"], "e4")
        new_game(target_elo=1000)
        store = _read_store(isolated_data_dir)
        g1_state = store["games"][g1["game_id"]]
        assert g1_state["move_list"] == ["e4"]

    def test_missing_file_yields_empty_store(self, isolated_data_dir):
        state = _load_games_state()
        assert state == {"games": {}, "focused": None, "updated_at": None}

    def test_corrupt_file_yields_empty_store(self, isolated_data_dir):
        (isolated_data_dir / "current_games.json").write_text("{not json", encoding="utf-8")
        state = _load_games_state()
        assert state["games"] == {}


class TestMigration:
    def test_legacy_current_game_json_imported(self, isolated_data_dir):
        legacy = {
            "game_id": "legacy-1",
            "fen": "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
            "move_list": ["e4"],
            "is_game_over": False,
        }
        (isolated_data_dir / "current_game.json").write_text(
            json.dumps(legacy), encoding="utf-8"
        )
        state = _load_games_state()
        assert state["games"]["legacy-1"] == legacy
        assert state["focused"] == "legacy-1"

    def test_new_file_wins_over_legacy(self, isolated_data_dir):
        (isolated_data_dir / "current_games.json").write_text(
            json.dumps({"games": {"a": {"fen": "x"}}, "focused": "a"}), encoding="utf-8"
        )
        (isolated_data_dir / "current_game.json").write_text("{}", encoding="utf-8")
        state = _load_games_state()
        assert set(state["games"]) == {"a"}


class TestPruning:
    def test_keeps_last_three_finished_by_creation_order(self):
        state = {
            "games": {
                "a": {"is_game_over": True},
                "b": {"is_game_over": True},
                "c": {"is_game_over": True},
                "d": {"is_game_over": True},
                "e": {"is_game_over": False},
            },
            "focused": "d",
        }
        result = _prune_finished_games(state)
        assert set(result["games"]) == {"c", "d", "e"}  # a, b dropped (oldest finished)
        assert result["focused"] == "d"

    def test_never_prunes_active(self):
        state = {
            "games": {f"g{i}": {"is_game_over": True} for i in range(6)}
            | {"active": {"is_game_over": False}},
            "focused": "active",
        }
        result = _prune_finished_games(state)
        assert result["games"]["active"] == {"is_game_over": False}
        assert len([g for g in result["games"].values() if g["is_game_over"]]) == 3

    def test_focused_pruned_falls_back_to_latest_remaining(self):
        state = {
            "games": {
                "a": {"is_game_over": True},
                "b": {"is_game_over": True},
                "c": {"is_game_over": True},
                "d": {"is_game_over": True},
            },
            "focused": "a",
        }
        result = _prune_finished_games(state)
        assert result["focused"] == "d"

    def test_no_pruning_under_limit(self):
        state = {"games": {"a": {"is_game_over": True}}, "focused": "a"}
        result = _prune_finished_games(state)
        assert set(result["games"]) == {"a"}
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run python -m pytest tests/test_multigame.py -v`
Expected: FAIL — `AttributeError: module ... has no attribute '_load_games_state'`.

- [ ] **Step 3: Implement in `mcp-server/server.py`**

Replace `_sync_game_json` (lines ~191-206) entirely with:

```python
_GAMES_STATE_FILE = "current_games.json"
_LEGACY_STATE_FILE = "current_game.json"
_FINISHED_KEEP = 3


def _load_games_state() -> dict:
    """Load data/current_games.json, migrating from legacy current_game.json.

    Missing or corrupt file yields an empty store. One-time migration: when
    only the legacy single-game file exists, its game is imported as the sole
    entry so an upgrade mid-session keeps the dashboard populated.

    Returns:
        {"games": {game_id: GameState dict}, "focused": game_id | None,
         "updated_at": ISO timestamp | None}
    """
    target = _DATA_DIR / _GAMES_STATE_FILE
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("games"), dict):
                data.setdefault("focused", None)
                data.setdefault("updated_at", None)
                return data
        except (json.JSONDecodeError, OSError):
            pass
        return {"games": {}, "focused": None, "updated_at": None}

    legacy = _DATA_DIR / _LEGACY_STATE_FILE
    if legacy.exists():
        try:
            old = json.loads(legacy.read_text(encoding="utf-8"))
            gid = old.get("game_id")
            if gid:
                return {"games": {gid: old}, "focused": gid, "updated_at": None}
        except (json.JSONDecodeError, OSError):
            pass
    return {"games": {}, "focused": None, "updated_at": None}


def _prune_finished_games(state: dict, keep: int = _FINISHED_KEEP) -> dict:
    """Keep at most `keep` finished games, dropping oldest-created first.

    The games dict preserves insertion (creation) order, so finished games are
    dropped from the front. Active games are never pruned. If the focused game
    is pruned, focus falls back to the most recently created remaining game.
    """
    finished_ids = [gid for gid, g in state["games"].items() if g.get("is_game_over")]
    excess = len(finished_ids) - keep
    if excess > 0:
        for gid in finished_ids[:excess]:
            del state["games"][gid]
    if state["focused"] not in state["games"]:
        remaining = list(state["games"])
        state["focused"] = remaining[-1] if remaining else None
    return state


def _sync_games_json(game_id: str, game_state: dict) -> None:
    """Upsert one game into data/current_games.json atomically.

    Sets focused to the game that just moved, prunes finished games beyond
    _FINISHED_KEEP, and writes via temp file + os.replace().
    """
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    state = _load_games_state()
    state["games"][game_id] = game_state
    state["focused"] = game_id
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    _prune_finished_games(state)
    target = _DATA_DIR / _GAMES_STATE_FILE
    tmp = _DATA_DIR / "current_games.tmp"
    tmp.write_text(
        json.dumps(state, indent=2, default=str, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, target)
```

Switch the 6 call sites (`new_game` ~363, `make_move` ~420, `engine_move` ~451, `evaluate_move` ~546, `undo_move` ~691, `set_position` ~737). In each, replace:

```python
    _sync_game_json(state)
```

with:

```python
    _sync_games_json(game_id, state)
```

(`game_id` is already a parameter at every site.)

Update the module docstring (lines 4-5) to:

```python
Games are stored in memory keyed by UUID. Board states for ALL games are synced
to data/current_games.json after every move for dashboard consumption.
```

Update `mcp-server/response_schemas.py` line 4 docstring mention: `data/current_game.json (dashboard sync)` → `data/current_games.json (dashboard sync)`.

- [ ] **Step 4: Update existing test helpers that read the old file**

`tests/test_mcp_tools.py` lines 92-94 — replace:

```python
def _read_current_game_json() -> dict:
    """Read and return data/current_game.json."""
    path = _DATA_DIR / "current_game.json"
    return json.loads(path.read_text(encoding="utf-8"))
```

with:

```python
def _read_current_game_json() -> dict:
    """Read the focused game from data/current_games.json."""
    data = json.loads((_DATA_DIR / "current_games.json").read_text(encoding="utf-8"))
    return data["games"][data["focused"]]
```

`tests/test_mcp_tools.py` `test_does_not_write_tui_json` (lines ~215-222) — change both `tui_path` assignments:

```python
        tui_path = _DATA_DIR / "current_games.json"
```

(the message stays valid: get_board must not write the store).

`tests/test_mcp_flows.py` lines 78-79 — replace:

```python
def _read_tui_json() -> dict:
    """Read data/current_game.json."""
    return json.loads((_DATA_DIR / "current_game.json").read_text(encoding="utf-8"))
```

with:

```python
def _read_tui_json() -> dict:
    """Read the focused game from data/current_games.json."""
    data = json.loads((_DATA_DIR / "current_games.json").read_text(encoding="utf-8"))
    return data["games"][data["focused"]]
```

- [ ] **Step 5: Run the new tests**

Run: `uv run python -m pytest tests/test_multigame.py -v`
Expected: all pass.

- [ ] **Step 6: Run full suite**

Run: `uv run python -m pytest tests/ -v`
Expected: all pass. If a flows test asserts on `current_game.json` directly, re-run `grep -n "current_game\b" tests/` and update the remaining reference the same way (focused-game read).

- [ ] **Step 7: Commit**

```bash
git add mcp-server/server.py mcp-server/response_schemas.py tests/test_mcp_tools.py tests/test_mcp_flows.py tests/test_multigame.py
git commit -m "feat(simul): multi-game store current_games.json with focus and pruning"
```

---

### Task 3: `list_games` MCP tool

**Files:**
- Modify: `mcp-server/server.py` (add tool after `undo_move`, before `set_position` ~line 693)
- Test: `tests/test_multigame.py` (append class)

**Interfaces:**
- Consumes: `_load_games_state()` from Task 2.
- Produces: MCP tool `list_games() -> {"focused": str|None, "games": [{game_id, label, target_elo, player_color, moves_played, turn, is_game_over, result}]}`. Task 9 documents it; the tutor uses it to map board names to game_ids.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_multigame.py`:

```python
list_games = _server.list_games


class TestListGames:
    def test_lists_all_games_with_labels(self, isolated_data_dir):
        g1 = new_game(target_elo=600, label="Board 1")
        g2 = new_game(target_elo=1000, label="Board 2")
        result = list_games()
        assert result["focused"] == g2["game_id"]
        by_id = {g["game_id"]: g for g in result["games"]}
        assert by_id[g1["game_id"]]["label"] == "Board 1"
        assert by_id[g1["game_id"]]["target_elo"] == 600
        assert by_id[g2["game_id"]]["target_elo"] == 1000
        assert by_id[g1["game_id"]]["turn"] == "white"
        assert by_id[g1["game_id"]]["is_game_over"] is False
        assert by_id[g1["game_id"]]["moves_played"] == 0

    def test_moves_played_counts_after_move(self, isolated_data_dir):
        g1 = new_game(target_elo=600)
        make_move(g1["game_id"], "e4")
        result = list_games()
        entry = next(g for g in result["games"] if g["game_id"] == g1["game_id"])
        assert entry["moves_played"] == 1
        assert entry["turn"] == "black"

    def test_empty_store(self, isolated_data_dir):
        result = list_games()
        assert result == {"focused": None, "games": []}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_multigame.py::TestListGames -v`
Expected: FAIL — `AttributeError: ... has no attribute 'list_games'`.

- [ ] **Step 3: Implement**

Add to `mcp-server/server.py` after the `undo_move` tool definition (before `set_position`):

```python
@mcp.tool()
def list_games() -> dict:
    """List every game in the dashboard store (active and recently finished).

    Use this to recover the board-to-game_id mapping in simultaneous
    exhibitions, e.g. after context compaction.

    Returns:
        Dict with focused game_id and a games list: game_id, label,
        target_elo, player_color, moves_played, turn, is_game_over, result.
    """
    state = _load_games_state()
    games = []
    for gid, g in state["games"].items():
        turn = "white"
        fen_parts = g.get("fen", "").split()
        if len(fen_parts) > 1 and fen_parts[1] == "b":
            turn = "black"
        games.append({
            "game_id": gid,
            "label": g.get("label"),
            "target_elo": g.get("target_elo"),
            "player_color": g.get("player_color"),
            "moves_played": len(g.get("move_list", [])),
            "turn": turn,
            "is_game_over": g.get("is_game_over", False),
            "result": g.get("result"),
        })
    return {"focused": state["focused"], "games": games}
```

- [ ] **Step 4: Run tests**

Run: `uv run python -m pytest tests/test_multigame.py -v && uv run python -m pytest tests/ -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add mcp-server/server.py tests/test_multigame.py
git commit -m "feat(simul): list_games MCP tool"
```

---

### Task 4: Dashboard server `/api/games` + focused `/api/game`

**Files:**
- Modify: `scripts/dashboard_server.py` (full rewrite below — the file is 81 lines)
- Test: Create `tests/test_dashboard_api.py`

**Interfaces:**
- Consumes: `data/current_games.json` written by Task 2.
- Produces: `GET /api/games` → raw `current_games.json`; `GET /api/game` → focused game's state (or last game, or `null`). Task 5's dashboard polls `/api/games`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_dashboard_api.py`:

```python
"""Dashboard HTTP API tests: /api/games and focused /api/game.

Run:
    uv run pytest tests/test_dashboard_api.py -v
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.request
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

from scripts import dashboard_server


@pytest.fixture()
def server_with_data(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard_server, "_DATA_DIR", tmp_path)
    (tmp_path / "current_games.json").write_text(json.dumps({
        "games": {
            "g1": {"game_id": "g1", "fen": "fen-one", "target_elo": 600},
            "g2": {"game_id": "g2", "fen": "fen-two", "target_elo": 1000},
        },
        "focused": "g1",
        "updated_at": "2026-08-21T00:00:00+00:00",
    }), encoding="utf-8")
    server = http.server.HTTPServer(("127.0.0.1", 0), dashboard_server.DashboardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


def _get_json(url: str) -> object:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read())


class TestApiGames:
    def test_serves_whole_store(self, server_with_data):
        data = _get_json(server_with_data + "/api/games")
        assert set(data["games"]) == {"g1", "g2"}
        assert data["focused"] == "g1"


class TestApiGameFocused:
    def test_serves_focused_game(self, server_with_data):
        state = _get_json(server_with_data + "/api/game")
        assert state["fen"] == "fen-one"

    def test_null_when_no_store(self, server_with_data, tmp_path):
        (tmp_path / "current_games.json").unlink()
        assert _get_json(server_with_data + "/api/game") is None

    def test_falls_back_to_latest_when_no_focused(self, server_with_data, tmp_path):
        (tmp_path / "current_games.json").write_text(json.dumps({
            "games": {"g1": {"fen": "fen-one"}, "g2": {"fen": "fen-two"}},
            "focused": None,
        }), encoding="utf-8")
        state = _get_json(server_with_data + "/api/game")
        assert state["fen"] == "fen-two"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run python -m pytest tests/test_dashboard_api.py -v`
Expected: FAIL — `/api/games` returns 404 (`urllib.error.HTTPError: HTTP Error 404`).

- [ ] **Step 3: Implement — full new `scripts/dashboard_server.py`**

```python
"""Minimal HTTP server for the Chess Rocket web dashboard.

Serves dashboard.html and JSON API endpoints for live game data.
Launch: uv run python scripts/dashboard_server.py [--port 8088]
"""

from __future__ import annotations

import argparse
import http.server
import json
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DATA_DIR = _PROJECT_ROOT / "data"
_DASHBOARD_HTML = Path(__file__).resolve().parent / "dashboard.html"


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    """Serves dashboard HTML and JSON API endpoints."""

    def do_GET(self) -> None:
        if self.path == "/" or self.path == "/index.html":
            self._serve_file(_DASHBOARD_HTML, "text/html; charset=utf-8")
        elif self.path == "/api/games":
            self._serve_json(_DATA_DIR / "current_games.json")
        elif self.path == "/api/game":
            self._serve_focused_game()
        elif self.path == "/api/progress":
            self._serve_json(_DATA_DIR / "progress.json")
        else:
            self.send_error(404)

    def _serve_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self.send_error(404, f"File not found: {path.name}")
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _serve_json(self, path: Path) -> None:
        if not path.exists():
            payload = b"null"
        else:
            payload = path.read_bytes()
        self._serve_payload(payload, "application/json; charset=utf-8")

    def _serve_focused_game(self) -> None:
        """Serve the focused game from current_games.json (single-game compat)."""
        payload = b"null"
        path = _DATA_DIR / "current_games.json"
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                games = data.get("games") or {}
                focused = data.get("focused")
                state = games.get(focused)
                if state is None and games:
                    state = list(games.values())[-1]
                if state is not None:
                    payload = json.dumps(
                        state, ensure_ascii=False, default=str
                    ).encode("utf-8")
        except (json.JSONDecodeError, OSError):
            payload = b"null"
        self._serve_payload(payload, "application/json; charset=utf-8")

    def _serve_payload(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")

    def log_message(self, format: str, *args: object) -> None:
        # Silence per-request logs; only show startup message
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Chess Rocket Dashboard Server")
    parser.add_argument("--port", type=int, default=8088, help="Port (default: 8088)")
    args = parser.parse_args()

    server = http.server.HTTPServer(("127.0.0.1", args.port), DashboardHandler)
    print(f"Chess Rocket Dashboard: http://localhost:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
```

(The original file carried an unused `import sys`; it is dropped above.)

- [ ] **Step 4: Run tests**

Run: `uv run python -m pytest tests/test_dashboard_api.py -v && uv run python -m pytest tests/ -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add scripts/dashboard_server.py tests/test_dashboard_api.py
git commit -m "feat(dashboard): /api/games endpoint and focused /api/game"
```

---

### Task 5: Dashboard tab UI

**Files:**
- Modify: `scripts/dashboard.html` (CSS block ~lines 8-143, body markup ~line 151, JS poll ~lines 421-451)
- Test: manual verification (repo has no JS test infra)

**Interfaces:**
- Consumes: `GET /api/games` from Task 4; per-game state fields `label`, `target_elo`, `fen`, `player_color`, `is_game_over`, `move_list`.
- Produces: visible tab bar; one board rendered for the locally selected game.

- [ ] **Step 1: Add tab bar HTML**

In `scripts/dashboard.html`, right after the `</header>` tag (before `<div class="main" ...>`), insert:

```html
<div class="tabs" id="game-tabs"></div>
```

- [ ] **Step 2: Add tab CSS**

Append inside the `<style>` block (after the `.game-over-banner.visible` rule):

```css
  /* Game tabs (simul) */
  .tabs {
    display: flex; gap: 8px; padding: 10px 24px;
    background: var(--surface);
    border-bottom: 1px solid var(--surface2);
    flex-wrap: wrap;
  }
  .tabs:empty { display: none; }
  .tab {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 6px 14px; border-radius: 6px;
    background: transparent; color: var(--text-dim);
    border: 1px solid transparent; cursor: pointer;
    font-size: 0.9rem; font-family: inherit;
  }
  .tab.active { background: var(--surface2); color: var(--text); border-color: var(--accent); }
  .tab .dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .dot.your-move { background: var(--green); }
  .dot.engine { background: var(--text-dim); }
  .dot.over { background: var(--red); }
```

- [ ] **Step 3: Replace the polling JS**

Replace the block from `// Polling loop` through `setInterval(poll, 500); poll();` with:

```javascript
  // Polling loop + simul tabs
  let selectedGameId = null;
  let renderedGameId = null;

  function tabStatus(g) {
    if (g.is_game_over) return { cls: 'over', title: 'finished' };
    const turn = (g.fen || '').split(' ')[1] === 'b' ? 'black' : 'white';
    return turn === (g.player_color || 'white')
      ? { cls: 'your-move', title: 'your move' }
      : { cls: 'engine', title: 'engine to move' };
  }

  function renderTabs(payload, activeId) {
    const bar = document.getElementById('game-tabs');
    bar.innerHTML = '';
    Object.values(payload.games || {}).forEach(g => {
      const btn = document.createElement('button');
      btn.className = 'tab' + (g.game_id === activeId ? ' active' : '');
      const st = tabStatus(g);
      const name = g.label || ('Game ' + String(g.game_id).slice(0, 8));
      btn.innerHTML = '<span class="dot ' + st.cls + '" title="' + st.title + '"></span>' +
        esc(name) + ' \u00b7 ' + (g.target_elo || 800);
      btn.onclick = () => { selectedGameId = g.game_id; poll(); };
      bar.appendChild(btn);
    });
  }

  async function poll() {
    try {
      const resp = await fetch('/api/games');
      if (!resp.ok) return;
      const payload = await resp.json();
      const games = (payload && payload.games) || {};
      const ids = Object.keys(games);
      if (!ids.length) return; // no game yet — keep waiting screen

      if (!selectedGameId || !games[selectedGameId]) {
        selectedGameId = (payload.focused && games[payload.focused])
          ? payload.focused
          : ids[ids.length - 1];
      }
      const state = games[selectedGameId];
      renderTabs(payload, selectedGameId);
      if (!state || !state.fen) return;

      if (renderedGameId !== selectedGameId) {
        // Switching boards (or first render): rebuild panels cleanly.
        initBoard(state.player_color || 'white');
        renderedGameId = selectedGameId;
        lastFen = null;
      } else if (!gameActive) {
        initBoard(state.player_color || 'white');
        renderedGameId = selectedGameId;
      }

      if (state.fen !== lastFen) {
        board.position(state.fen, true);
        lastFen = state.fen;
      }

      const expectedOrientation = state.player_color === 'black' ? 'black' : 'white';
      if (board.orientation() !== expectedOrientation) {
        board.orientation(expectedOrientation);
      }

      updatePanels(state);
    } catch (e) {
      // Server might be down, just retry
    }
  }

  setInterval(poll, 500);
  poll();
```

- [ ] **Step 4: Manual verification**

```bash
# Terminal 1
uv run python scripts/dashboard_server.py
# Terminal 2 — create two games so two tabs appear
uv run python - <<'EOF'
import importlib.util, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
spec = importlib.util.spec_from_file_location("srv", "mcp-server/server.py")
srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
g1 = srv.new_game(target_elo=600, label="Board 1 - 600")
g2 = srv.new_game(target_elo=1000, label="Board 2 - 1000")
srv.make_move(g2["game_id"], "e4")
print("dashboard: http://localhost:8088")
EOF
```

Open `http://localhost:8088`. Verify: two tabs ("Board 1 - 600", "Board 2 - 1000"); Board 2 is active (focused, board shows 1...e4); clicking Board 1 switches the board; status dot is green on the board where it's the player's move. Then Ctrl-C both processes and delete `data/current_games.json` (`rm data/current_games.json`).

- [ ] **Step 5: Run full suite**

Run: `uv run python -m pytest tests/ -v`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add scripts/dashboard.html
git commit -m "feat(dashboard): simul tab bar with per-board status"
```

---

### Task 6: `weakness_profile.py` — classification + scoring

**Files:**
- Create: `scripts/weakness_profile.py`
- Test: Create `tests/test_weakness_profile.py`

**Interfaces:**
- Consumes: nothing (pure stdlib).
- Produces (used by Tasks 7-8):
  - `classify_severity(cp_loss: int) -> str | None`
  - `classify_phase(move_number: int | None) -> str` (returns `"opening"|"middlegame"|"endgame"|"unknown"`)
  - `classify_entry(entry: dict) -> list[str]` — categories for one normalized mistake
  - `build_profile(srs_cards: list[dict], game_mistakes: list[dict], generated_at: str | None = None) -> dict`
  - Normalized entry shape consumed: `{"cp_loss": int, "motif": str|None, "move_number": int|None, "fen": str, "source": str}`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_weakness_profile.py`:

```python
"""Weakness profile unit tests: classification axes, scoring, ranking.

Run:
    uv run pytest tests/test_weakness_profile.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from scripts.weakness_profile import (
    build_profile,
    classify_entry,
    classify_phase,
    classify_severity,
)

FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


class TestSeverity:
    def test_bands(self):
        assert classify_severity(500) == "blunder"
        assert classify_severity(300) == "blunder"
        assert classify_severity(299) == "mistake"
        assert classify_severity(151) == "mistake"
        assert classify_severity(150) == "inaccuracy"
        assert classify_severity(81) == "inaccuracy"

    def test_below_threshold_is_none(self):
        assert classify_severity(80) is None
        assert classify_severity(0) is None


class TestPhase:
    def test_bands(self):
        assert classify_phase(1) == "opening"
        assert classify_phase(12) == "opening"
        assert classify_phase(13) == "middlegame"
        assert classify_phase(30) == "middlegame"
        assert classify_phase(31) == "endgame"

    def test_unknown(self):
        assert classify_phase(None) == "unknown"


class TestClassifyEntry:
    def test_full_axes(self):
        entry = {"cp_loss": 400, "motif": "fork", "move_number": 5, "fen": FEN, "source": "game:x.pgn"}
        assert set(classify_entry(entry)) == {
            "severity:blunder", "tactic:fork", "phase:opening"
        }

    def test_no_motif_no_phase(self):
        entry = {"cp_loss": 200, "motif": None, "move_number": None, "fen": FEN, "source": "srs"}
        assert set(classify_entry(entry)) == {"severity:mistake"}

    def test_unknown_motif_ignored(self):
        # from-games entries sometimes carry the generic motif "tactics"
        entry = {"cp_loss": 400, "motif": "tactics", "move_number": None, "fen": FEN, "source": "srs"}
        assert classify_entry(entry) == ["severity:blunder"]

    def test_below_threshold_no_categories(self):
        entry = {"cp_loss": 30, "motif": "fork", "move_number": 5, "fen": FEN, "source": "srs"}
        assert classify_entry(entry) == []


class TestBuildProfile:
    def test_counts_and_ranking(self):
        cards = [
            {"fen": FEN, "cp_loss": 400, "motif": "fork"},
            {"fen": FEN, "cp_loss": 350, "motif": "fork"},
            {"fen": FEN, "cp_loss": 100, "motif": None},
        ]
        mistakes = [
            {"fen": FEN, "cp_loss": 200, "motif": "pin", "move_number": 5},
            {"fen": FEN, "cp_loss": 90, "motif": None, "move_number": 40},
        ]
        profile = build_profile(cards, mistakes, generated_at="2026-08-21T00:00:00+00:00")
        by_cat = {w["category"]: w for w in profile["weaknesses"]}
        fork = by_cat["tactic:fork"]
        assert fork["count"] == 2
        assert fork["avg_cp_loss"] == 375.0
        assert fork["score"] == pytest.approx(2 * 375.0 / 100)
        # fork (7.5) outranks pin (2.0)
        assert profile["weaknesses"][0]["category"] == "tactic:fork"

    def test_cp_clamp(self):
        cards = [{"fen": FEN, "cp_loss": 900, "motif": None}]
        profile = build_profile(cards, [])
        blunder = next(w for w in profile["weaknesses"] if w["category"] == "severity:blunder")
        assert blunder["avg_cp_loss"] == 900.0
        assert blunder["score"] == pytest.approx(1 * 600 / 100)  # clamped to 600

    def test_malformed_rows_skipped(self):
        cards = [
            {"fen": FEN, "cp_loss": 400, "motif": None},
            {"cp_loss": 100, "motif": None},           # no fen
            {"fen": FEN, "motif": "fork"},             # no cp_loss
            {"fen": FEN, "cp_loss": "lots", "motif": None},  # non-int cp_loss
        ]
        profile = build_profile(cards, [])
        assert profile["stats"]["skipped_entries"] == 3
        assert profile["stats"]["srs_cards_used"] == 1

    def test_phase_unknown_not_ranked_but_counted(self):
        cards = [{"fen": FEN, "cp_loss": 400, "motif": None}]  # SRS card: no move_number
        profile = build_profile(cards, [])
        assert all(w["category"] != "phase:unknown" for w in profile["weaknesses"])
        assert profile["stats"]["phase_unknown_count"] >= 1

    def test_examples_capped_at_three(self):
        cards = [
            {"fen": FEN, "cp_loss": 400, "motif": "fork"},
            {"fen": FEN, "cp_loss": 380, "motif": "fork"},
            {"fen": FEN, "cp_loss": 360, "motif": "fork"},
            {"fen": FEN, "cp_loss": 340, "motif": "fork"},
        ]
        profile = build_profile(cards, [])
        fork = next(w for w in profile["weaknesses"] if w["category"] == "tactic:fork")
        assert len(fork["examples"]) == 3

    def test_empty_inputs(self):
        profile = build_profile([], [])
        assert profile["weaknesses"] == []
        assert profile["stats"]["skipped_entries"] == 0

    def test_max_ranked_entries(self):
        cards = [
            {"fen": FEN, "cp_loss": 300 + 10 * i, "motif": m}
            for i, m in enumerate(
                ["fork", "pin", "skewer", "back_rank_mate",
                 "discovered_attack", "double_check", "promotion", "checkmate"]
            )
        ]
        profile = build_profile(cards, [])
        assert len(profile["weaknesses"]) <= 8
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run python -m pytest tests/test_weakness_profile.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'scripts.weakness_profile'`.

- [ ] **Step 3: Implement `scripts/weakness_profile.py`**

```python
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


def _normalize(card: dict, source: str, default_move_number: int | None) -> dict | None:
    """Normalize a raw SRS card / mined-mistake row; None if malformed."""
    cp_loss = card.get("cp_loss")
    fen = card.get("fen")
    if not isinstance(cp_loss, (int, float)) or not isinstance(fen, str) or not fen:
        return None
    move_number = card.get("move_number", default_move_number)
    if not isinstance(move_number, int):
        move_number = None
    return {
        "cp_loss": int(cp_loss),
        "motif": card.get("motif") if isinstance(card.get("motif"), str) else None,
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
        normalized = _normalize(card, source="srs", default_move_number=None)
        if normalized is None:
            stats["skipped_entries"] += 1
        else:
            stats["srs_cards_used"] += 1
            _consume(normalized)

    for mistake in game_mistakes:
        source = f"game:{mistake.get('source_file', 'unknown')}"
        normalized = _normalize(mistake, source=source, default_move_number=None)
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
```

Note: `game_mistakes` rows carry their own `move_number` when present — `_normalize(mistake, default_move_number=None)` keeps it because the row's own key wins (`card.get("move_number", default_move_number)`).

- [ ] **Step 4: Run tests**

Run: `uv run python -m pytest tests/test_weakness_profile.py -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add scripts/weakness_profile.py tests/test_weakness_profile.py
git commit -m "feat(profile): weakness classification and scoring module"
```

---

### Task 7: Drill mapping + trend + recommendations

**Files:**
- Modify: `scripts/weakness_profile.py` (append)
- Test: `tests/test_weakness_profile.py` (append classes)

**Interfaces:**
- Consumes: `build_profile` output shape from Task 6.
- Produces:
  - `DRILL_MAP: dict[str, dict]`
  - `recommend_drills(profile: dict, n: int = 3) -> list[dict]` — each: `{category, reason, action, puzzle_file?}`
  - `accuracy_trend(session_logs: list[dict], limit: int = 10) -> list[float]`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_weakness_profile.py`:

```python
from scripts.weakness_profile import accuracy_trend, recommend_drills


def _profile_with(categories: list[tuple[str, int, float]]) -> dict:
    return {
        "generated_at": None,
        "stats": {"srs_cards_used": 0, "game_mistakes_used": 0,
                  "skipped_entries": 0, "phase_unknown_count": 0},
        "weaknesses": [
            {"category": c, "count": n, "avg_cp_loss": avg,
             "score": n * min(avg, 600) / 100, "examples": []}
            for c, n, avg in categories
        ],
    }


class TestRecommendDrills:
    def test_maps_tactic_to_puzzle_file(self):
        drills = recommend_drills(_profile_with([("tactic:fork", 4, 250.0)]))
        assert drills[0]["puzzle_file"] == "puzzles/forks.json"
        assert "4" in drills[0]["reason"]

    def test_phase_opening_includes_suggest_opening_hint(self):
        drills = recommend_drills(_profile_with([("phase:opening", 3, 180.0)]))
        assert drills[0]["puzzle_file"] == "puzzles/opening-moves.json"
        assert "suggest_opening" in drills[0]["action"]

    def test_severity_blunder_reviews_srs(self):
        drills = recommend_drills(_profile_with([("severity:blunder", 2, 500.0)]))
        assert drills[0].get("srs_review") is True
        assert "puzzle_file" not in drills[0]

    def test_unknown_category_falls_back_to_srs(self):
        drills = recommend_drills(_profile_with([("phase:unknown", 9, 200.0)]))
        assert drills[0].get("srs_review") is True

    def test_respects_n_and_empty_profile(self):
        assert recommend_drills(_profile_with([])) == []
        assert recommend_drills(_profile_with([]), n=3) == []

    def test_default_drills_when_profile_empty(self):
        drills = recommend_drills(_profile_with([]), n=3)
        # empty profile yields [] — the MCP layer substitutes defaults
        assert drills == []


class TestAccuracyTrend:
    def test_extracts_ordered_accuracies(self):
        logs = [
            {"session_id": "session_002", "accuracy_pct": 71.0},
            {"session_id": "session_001", "accuracy_pct": 65.0},
        ]
        assert accuracy_trend(logs) == [65.0, 71.0]

    def test_skips_missing_accuracy(self):
        logs = [{"session_id": "s1"}, {"session_id": "s2", "accuracy_pct": 80.0}]
        assert accuracy_trend(logs) == [80.0]

    def test_limit(self):
        logs = [{"session_id": f"s{i:03d}", "accuracy_pct": float(i)} for i in range(20)]
        assert accuracy_trend(logs, limit=5) == [15.0, 16.0, 17.0, 18.0, 19.0]

    def test_empty(self):
        assert accuracy_trend([]) == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run python -m pytest tests/test_weakness_profile.py::TestRecommendDrills -v`
Expected: FAIL — `ImportError: cannot import name 'recommend_drills'`.

- [ ] **Step 3: Implement — append to `scripts/weakness_profile.py`**

```python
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
        if isinstance(accuracy, (int, float)):
            values.append((str(log.get("session_id", "")), float(accuracy)))
    values.sort(key=lambda pair: pair[0])
    return [accuracy for _, accuracy in values[-limit:]]
```

- [ ] **Step 4: Run tests**

Run: `uv run python -m pytest tests/test_weakness_profile.py -v`
Expected: all pass (both new classes and Task 6 classes).

- [ ] **Step 5: Commit**

```bash
git add scripts/weakness_profile.py tests/test_weakness_profile.py
git commit -m "feat(profile): drill mapping, recommendations, accuracy trend"
```

---

### Task 8: MCP wiring — `get_weakness_profile`, `recommend_drills`, `save_session` refresh

**Files:**
- Modify: `mcp-server/server.py` (imports line ~28; helpers + 2 tools after `create_srs_cards_from_game` / before `generate_puzzles_from_game` or at the end of the tools section; `save_session` return ~line 909)
- Test: Create `tests/test_mcp_weakness.py`

**Interfaces:**
- Consumes: `build_profile`, `recommend_drills`, `accuracy_trend` from `scripts.weakness_profile`; `_DATA_DIR`, `_PROJECT_ROOT`, atomic-write pattern.
- Produces:
  - MCP tool `get_weakness_profile(refresh: bool = False) -> dict` (profile dict: generated_at, stats, weaknesses, trend)
  - MCP tool `recommend_drills(n: int = 3) -> {"top_weaknesses": [...], "drills": [...]}` (drills empty → default beginner plan)
  - `save_session` side effect: profile refreshed after session write.
  - File `data/weakness_profile.json`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_mcp_weakness.py`:

```python
"""MCP wiring tests for weakness profile tools.

Run:
    uv run pytest tests/test_mcp_weakness.py -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_server_path = _PROJECT_ROOT / "mcp-server" / "server.py"
_spec = importlib.util.spec_from_file_location("mcp_server_weakness_test", _server_path)
_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_server)

get_weakness_profile = _server.get_weakness_profile
recommend_drills = _server.recommend_drills

FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


@pytest.fixture()
def profile_data(tmp_path, monkeypatch):
    """Isolated data dir pre-seeded with SRS cards and a session log."""
    monkeypatch.setattr(_server, "_DATA_DIR", tmp_path)
    (tmp_path / "srs_cards.json").write_text(json.dumps([
        {"fen": FEN, "cp_loss": 400, "motif": "fork", "classification": "blunder"},
        {"fen": FEN, "cp_loss": 200, "motif": None, "classification": "mistake"},
    ]), encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "session_001.json").write_text(json.dumps(
        {"session_id": "session_001", "accuracy_pct": 65.0}), encoding="utf-8")
    yield tmp_path


class TestGetWeaknessProfile:
    def test_builds_and_persists(self, profile_data):
        profile = get_weakness_profile()
        categories = [w["category"] for w in profile["weaknesses"]]
        assert "tactic:fork" in categories
        assert "severity:blunder" in categories
        assert profile["trend"] == [65.0]
        stored = json.loads(
            (profile_data / "weakness_profile.json").read_text(encoding="utf-8"))
        assert stored["weaknesses"] == profile["weaknesses"]

    def test_cached_read(self, profile_data):
        get_weakness_profile()  # build + persist
        (profile_data / "weakness_profile.json").write_text(
            json.dumps({"generated_at": "cached", "stats": {}, "weaknesses": []}),
            encoding="utf-8")
        assert get_weakness_profile()["generated_at"] == "cached"
        assert get_weakness_profile(refresh=True)["generated_at"] != "cached"

    def test_corrupt_cache_rebuilds(self, profile_data):
        (profile_data / "weakness_profile.json").write_text("{bad", encoding="utf-8")
        profile = get_weakness_profile()
        assert profile["stats"]["srs_cards_used"] == 2


class TestRecommendDrillsTool:
    def test_drills_reference_puzzle_files(self, profile_data):
        result = recommend_drills(n=3)
        assert result["top_weaknesses"]
        fork_drill = next(
            d for d in result["drills"] if d["category"] == "tactic:fork")
        assert fork_drill["puzzle_file"] == "puzzles/forks.json"

    def test_empty_profile_yields_default_plan(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_server, "_DATA_DIR", tmp_path)
        result = recommend_drills(n=3)
        assert result["top_weaknesses"] == []
        assert result["drills"], "default beginner plan must be non-empty"
        assert all(d.get("action") for d in result["drills"])
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run python -m pytest tests/test_mcp_weakness.py -v`
Expected: FAIL — `AttributeError: module ... has no attribute 'get_weakness_profile'`.

- [ ] **Step 3: Implement in `mcp-server/server.py`**

Add to the imports block (line ~29):

```python
from scripts.weakness_profile import (
    accuracy_trend,
    build_profile as _build_weakness_profile,
    recommend_drills as _recommend_drills_for,
)
```

Add after `create_srs_cards_from_game` (before `generate_puzzles_from_game`):

```python
# ---------------------------------------------------------------------------
# Weakness profile tools
# ---------------------------------------------------------------------------

_DEFAULT_DRILLS = [
    {
        "category": "default:tactics",
        "reason": "No mistake history yet — start with the fundamentals",
        "action": "Solve 5 puzzles from puzzles/forks.json (forks are the most common beginner tactic).",
        "puzzle_file": "puzzles/forks.json",
    },
    {
        "category": "default:openings",
        "reason": "Build a book baseline",
        "action": "Drill 5 next-book-move puzzles, then call suggest_opening for a repertoire.",
        "puzzle_file": "puzzles/opening-moves.json",
    },
    {
        "category": "default:safety",
        "reason": "Beginner games are decided by hanging pieces",
        "action": "In your next game, check every move: 'what does this piece no longer defend?'",
        "srs_review": True,
    },
]


def _read_weakness_inputs() -> tuple[list[dict], list[dict], list[dict]]:
    """Read SRS cards, mined game mistakes, and session logs from disk.

    Tolerates missing/corrupt files (empty lists) per project convention.
    """
    srs_cards: list[dict] = []
    srs_path = _DATA_DIR / "srs_cards.json"
    try:
        if srs_path.exists():
            loaded = json.loads(srs_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                srs_cards = loaded
    except (json.JSONDecodeError, OSError):
        pass

    game_mistakes: list[dict] = []
    from_games = _PROJECT_ROOT / "puzzles" / "from-games.json"
    try:
        if from_games.exists():
            loaded = json.loads(from_games.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                game_mistakes = loaded
    except (json.JSONDecodeError, OSError):
        pass

    session_logs: list[dict] = []
    sessions_dir = _DATA_DIR / "sessions"
    try:
        for log_path in sorted(sessions_dir.glob("*.json")):
            loaded = json.loads(log_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                session_logs.append(loaded)
    except (json.JSONDecodeError, OSError):
        pass

    return srs_cards, game_mistakes, session_logs


def _refresh_weakness_profile() -> dict:
    """Recompute the weakness profile from disk inputs and persist it."""
    srs_cards, game_mistakes, session_logs = _read_weakness_inputs()
    profile = _build_weakness_profile(
        srs_cards,
        game_mistakes,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
    profile["trend"] = accuracy_trend(session_logs)
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    target = _DATA_DIR / "weakness_profile.json"
    tmp = _DATA_DIR / "weakness_profile.tmp"
    tmp.write_text(
        json.dumps(profile, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, target)
    return profile


@mcp.tool()
def get_weakness_profile(refresh: bool = False) -> dict:
    """Get the player's weakness profile (ranked mistake categories).

    Reads the cached data/weakness_profile.json; recomputes when refresh=True
    or when no cache exists.

    Args:
        refresh: Force recomputation from SRS cards + mined game mistakes.

    Returns:
        Profile dict: generated_at, stats, weaknesses (ranked), trend
        (recent accuracy percentages).
    """
    path = _DATA_DIR / "weakness_profile.json"
    if refresh or not path.exists():
        return _refresh_weakness_profile()
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(cached, dict):
            return cached
    except (json.JSONDecodeError, OSError):
        pass
    return _refresh_weakness_profile()


@mcp.tool()
def recommend_drills(n: int = 3) -> dict:
    """Get a concrete drill plan for the player's top weaknesses.

    Maps each top weakness to puzzle files / SRS review / opening study.
    With no mistake history, returns a default beginner plan.

    Args:
        n: How many weaknesses to address (default 3).

    Returns:
        Dict with top_weaknesses (category strings) and drills
        ({category, reason, action, puzzle_file? | srs_review}).
    """
    profile = get_weakness_profile()
    drills = _recommend_drills_for(profile, n=n)
    if not drills:
        drills = list(_DEFAULT_DRILLS)
    top = [w["category"] for w in profile.get("weaknesses", [])[:n]]
    return {"top_weaknesses": top, "drills": drills}
```

In `save_session`, just before the final `return minify_save_session({...})` (line ~909), add:

```python
    # Refresh the weakness profile so it reflects this session's mistakes
    try:
        _refresh_weakness_profile()
    except OSError:
        pass  # profile refresh must never fail the session save
```

- [ ] **Step 4: Run tests**

Run: `uv run python -m pytest tests/test_mcp_weakness.py -v && uv run python -m pytest tests/ -v`
Expected: all pass. (Full suite unaffected: `save_session` refresh is best-effort.)

- [ ] **Step 5: Commit**

```bash
git add mcp-server/server.py tests/test_mcp_weakness.py
git commit -m "feat(profile): get_weakness_profile and recommend_drills MCP tools"
```

---

### Task 9: Tutor docs — CLAUDE.md, SKILL.md, README.md

**Files:**
- Modify: `CLAUDE.md` (simul section after "Core Loop"; session start order; tools tables; data files table line ~299)
- Modify: `SKILL.md` (tools list)
- Modify: `README.md` (features + MCP tools reference)

**Interfaces:**
- Consumes: everything above.
- Produces: tutor behavior (the point of the whole feature).

- [ ] **Step 1: CLAUDE.md — add Simul section**

After the "Core Loop" section's "### Plan (Session End)" (before "## Move Evaluation Thresholds"), insert:

```markdown
## Simultaneous Exhibition Mode (Simul)

When the student wants multiple boards at once:

### Starting
1. Propose a ladder of 2-3 boards around their level, e.g.:
   comfort (−100 Elo), main (their level), challenge (+150 Elo)
2. Create each with `new_game(target_elo, player_color, label="Board N - <elo>")`
3. Confirm the mapping: "Board 1 = 600, Board 2 = 1000 — play any board any order."

### During Play
- The student references a board by number or label ("board 2: e4"). Map to
  game_id; when unsure, call `list_games()`.
- The engine replies immediately on the board that was moved on.
- Teaching density is LOWER in simul: brief acknowledgment for good moves;
  full teaching (Socratic question + explanation + principle) only for
  ≥150 cp loss; blunders on ANY board still get undo offer + SRS card.
- Full analysis of any single board is available on request.

### Ending
- Each finished board gets a mini-summary (result, accuracy).
- Run the full post-game flow (teaching positions, `create_srs_cards_from_game`)
  when ALL boards are done or when the student asks.
```

- [ ] **Step 2: CLAUDE.md — update Session Start and add profile step**

In "## Session Start", step 4 becomes step 5; insert a new step 4:

```markdown
4. **Read weakness profile** — call `get_weakness_profile()`; the top weakness
   becomes the session's warm-up drill (`recommend_drills()` for the plan)
```

And in "## Session End Flow", append a bullet to step 2 (3-perspective plan):

```markdown
   - State which weaknesses were trained today (from the profile) and the
     accuracy trend
```

- [ ] **Step 3: CLAUDE.md — tools + data tables**

In "### Game Flow" table add:

```markdown
| `list_games()` | List all games (id, label, Elo, turn, result) — recover board mapping |
```

In "### Utility" table add:

```markdown
| `get_weakness_profile(refresh)` | Ranked mistake categories + accuracy trend |
| `recommend_drills(n)` | Drill plan targeting top weaknesses |
```

Update "Data Files" table row:

```markdown
| `data/current_games.json` | Live state of ALL games (MCP → Dashboard) |
| `data/weakness_profile.json` | Ranked weakness categories + drills |
```

Update "### Play" bullet 1 to mention the label param:

```markdown
- Start game: `new_game(target_elo, player_color, label)` (label names the board in simul)
```

- [ ] **Step 4: SKILL.md — add the three tools to its tools list**

Find the tools listing in `SKILL.md` (same structure as CLAUDE.md's tables) and add the same three rows (`list_games`, `get_weakness_profile`, `recommend_drills`) and the `new_game` label param.

- [ ] **Step 5: README.md**

- "Game Management (17+ MCP Tools)" bullet: add `list_games` to the enumeration.
- "Analysis (3 tools)" section stays; add a new subsection after "Progress & Learning":

```markdown
### Weakness Profile
- `get_weakness_profile` — ranked mistake categories (severity × phase × tactic) built from SRS cards and mined game mistakes
- `recommend_drills` — targeted drill plan mapped to puzzle sets
- Auto-refreshed after every saved session
```

- "Web Dashboard" feature list: add "Simul tab bar: multiple boards with live status (your move / engine / finished)".
- "Project Structure": add `scripts/weakness_profile.py  # Weakness profile (classification + drills)` under scripts.

- [ ] **Step 6: Run full suite + manual smoke**

Run: `uv run python -m pytest tests/ -v`
Expected: all pass.

- [ ] **Step 7: Commit**

```bash
git add CLAUDE.md SKILL.md README.md
git commit -m "docs: simul mode and weakness profile tutor flows"
```

---

## Verification (whole feature)

After Task 9, end-to-end smoke test:

```bash
uv run python scripts/dashboard_server.py &
uv run python - <<'EOF'
import importlib.util, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
spec = importlib.util.spec_from_file_location("srv", "mcp-server/server.py")
srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
g1 = srv.new_game(target_elo=600, label="Board 1 - 600")
g2 = srv.new_game(target_elo=1000, label="Board 2 - 1000")
srv.make_move(g1["game_id"], "e4")
print(srv.list_games())
EOF
```

Expected: `list_games()` shows both games, focused = Board 1; dashboard at
http://localhost:8088 shows two tabs; `make_move` on either board updates only
that board.
