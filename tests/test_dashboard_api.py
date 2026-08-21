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
