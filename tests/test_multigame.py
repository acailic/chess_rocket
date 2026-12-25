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


class TestConcurrentWrites:
    def test_parallel_syncs_do_not_race_on_tmp_file(self, isolated_data_dir):
        """Fixed tmp names made concurrent writers os.replace() each other's
        temp file (seen live: dashboard + test suite writing at once)."""
        from concurrent.futures import ThreadPoolExecutor

        def sync_one(i: int) -> None:
            gid = f"race-game-{i}"
            _server._games[gid] = {"engine": None, "board": None}
            _server._sync_games_json(gid, {"game_id": gid, "is_game_over": False})

        errors: list[Exception] = []

        def safe_sync(i: int) -> None:
            try:
                sync_one(i)
            except Exception as exc:  # noqa: BLE001 — collect for assertion
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(safe_sync, range(32)))

        assert not errors, errors[:3]
        store = _read_store(isolated_data_dir)
        assert len(store["games"]) == 32
        # No .tmp litter left behind
        assert not list(isolated_data_dir.glob("*.tmp"))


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
        assert set(result["games"]) == {"b", "c", "d", "e"}  # only 'a' dropped (oldest finished); keep last 3 finished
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


class TestStaleSessionPruning:
    def test_write_drops_games_not_in_memory_nor_finished(self, isolated_data_dir):
        # Simulate a dead previous session: file has stale active + finished games.
        stale = {
            "games": {
                "stale-active": {"is_game_over": False},
                "stale-finished": {"is_game_over": True, "result": "1-0"},
            },
            "focused": "stale-active",
            "updated_at": None,
        }
        (isolated_data_dir / "current_games.json").write_text(
            json.dumps(stale), encoding="utf-8"
        )
        g1 = new_game(target_elo=600, label="Fresh")
        store = _read_store(isolated_data_dir)
        assert set(store["games"]) == {g1["game_id"], "stale-finished"}

    def test_live_in_memory_games_survive(self, isolated_data_dir):
        g1 = new_game(target_elo=600, label="Board 1")
        g2 = new_game(target_elo=1000, label="Board 2")
        make_move(g1["game_id"], "e4")
        store = _read_store(isolated_data_dir)
        assert set(store["games"]) == {g1["game_id"], g2["game_id"]}
