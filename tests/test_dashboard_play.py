"""Dashboard play API tests: /api/new_game, /api/move (click/drag moves with
auto engine reply), and the whitelisted /api/tool bridge.

Run:
    uv run pytest tests/test_dashboard_play.py -v
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

from scripts import dashboard_server


@pytest.fixture()
def play_server(tmp_path, monkeypatch):
    """Dashboard HTTP server with the embedded chess module pointed at tmp data."""
    monkeypatch.setattr(dashboard_server, "_DATA_DIR", tmp_path)
    chess = dashboard_server.get_chess_module()
    monkeypatch.setattr(chess, "_DATA_DIR", tmp_path)
    chess._games.clear()
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), dashboard_server.DashboardHandler
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()
    chess._games.clear()


def _post_json(url: str, payload: dict) -> object:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read())


def _new_game(base: str, **overrides) -> dict:
    payload = {"target_elo": 400, "player_color": "white", "label": "Test"}
    payload.update(overrides)
    return _post_json(base + "/api/new_game", payload)


class TestApiNewGame:
    def test_creates_game_and_store_entry(self, play_server, tmp_path):
        state = _new_game(play_server)
        assert state.get("game_id")
        assert state.get("target_elo") == 400
        store = json.loads(
            (tmp_path / "current_games.json").read_text(encoding="utf-8")
        )
        assert state["game_id"] in store["games"]

    def test_rejects_bad_color(self, play_server):
        result = _new_game(play_server, player_color="purple")
        assert "error" in result


class TestApiMove:
    def test_legal_move_plays_and_engine_replies(self, play_server):
        game_id = _new_game(play_server)["game_id"]
        result = _post_json(play_server + "/api/move", {
            "game_id": game_id, "from": "e2", "to": "e4",
        })
        assert "error" not in result, result
        moves = result["state"]["move_list"].split()
        assert moves[0] == "1.e4"
        assert len(moves) == 2, "engine should auto-reply"
        # player is back on turn
        assert result["state"]["fen"].split(" ")[1] == "w"

    def test_illegal_move_rejected_and_board_unchanged(self, play_server, tmp_path):
        game_id = _new_game(play_server)["game_id"]
        result = _post_json(play_server + "/api/move", {
            "game_id": game_id, "from": "e2", "to": "e5",
        })
        assert "Illegal" in result.get("error", "")
        store = json.loads(
            (tmp_path / "current_games.json").read_text(encoding="utf-8")
        )
        assert store["games"][game_id]["move_list"] == []

    def test_unknown_game(self, play_server):
        result = _post_json(play_server + "/api/move", {
            "game_id": "nope", "from": "e2", "to": "e4",
        })
        assert "Game not found" in result.get("error", "")

    def test_castling_move_in_san(self, play_server):
        """King e1->g1 must convert to O-O SAN, not crash."""
        chess = dashboard_server.get_chess_module()
        state = chess.set_position(
            "r3k2r/pppppppp/8/8/8/8/PPPPPPPP/R3K2R w KQkq - 0 1"
        )
        game_id = state["game_id"]
        result = _post_json(play_server + "/api/move", {
            "game_id": game_id, "from": "e1", "to": "g1",
        })
        assert "error" not in result, result
        assert result["state"]["move_list"].split()[0] == "1.O-O"

    def test_thinking_guard_surfaces_through_api(self, play_server):
        game_id = _new_game(play_server)["game_id"]
        _post_json(play_server + "/api/tool", {
            "tool": "set_thinking_mode", "args": {"game_id": game_id, "enabled": True},
        })
        result = _post_json(play_server + "/api/move", {
            "game_id": game_id, "from": "e2", "to": "e4",
        })
        assert result.get("error") == "thinking_required"


def _status(url, *, method="GET", headers=None, body=None) -> int:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.headers.get("Access-Control-Allow-Origin") is None
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


class TestRequestOrigin:
    JSON = {"Content-Type": "application/json"}
    BODY = b'{"tool": "list_games"}'

    def test_same_origin_allowed(self, play_server):
        headers = {**self.JSON, "Origin": play_server}
        assert _status(play_server + "/api/tool", method="POST",
                       headers=headers, body=self.BODY) == 200

    @pytest.mark.parametrize("extra", [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Host": "evil.example"},
        {"Content-Type": "text/plain"},
    ])
    def test_untrusted_post_rejected(self, play_server, extra):
        assert _status(play_server + "/api/tool", method="POST",
                       headers={**self.JSON, **extra}, body=self.BODY) == 403

    def test_rebound_host_cannot_read(self, play_server):
        assert _status(play_server + "/api/games",
                       headers={"Host": "evil.example"}) == 403


class TestMoveFeedback:
    def test_browser_move_is_evaluated(self, play_server, tmp_path):
        game_id = _new_game(play_server)["game_id"]
        _post_json(play_server + "/api/move", {
            "game_id": game_id, "from": "e2", "to": "e4",
        })
        store = json.loads(
            (tmp_path / "current_games.json").read_text(encoding="utf-8")
        )
        state = store["games"][game_id]
        assert len(state["move_annotations"]) == 1
        note = state["move_annotations"][0]
        assert (note["move"], note["ply"], note["color"]) == ("e4", 0, "white")
        assert note["best_move"]
        assert isinstance(state["eval_score"], float)


class TestProgressEndpoint:
    def test_missed_days_show_zero_streak(self, play_server, tmp_path):
        (tmp_path / "progress.json").write_text(json.dumps({
            "streak": 7, "last_session": "2020-01-01T12:00:00+00:00",
        }), encoding="utf-8")
        with urllib.request.urlopen(play_server + "/api/progress", timeout=5) as resp:
            assert json.loads(resp.read())["streak"] == 0


class TestApiTool:
    def test_whitelisted_tool_runs(self, play_server):
        game_id = _new_game(play_server)["game_id"]
        result = _post_json(play_server + "/api/tool", {
            "tool": "get_board", "args": {"game_id": game_id},
        })
        assert result.get("fen", "").startswith("rnbqkbnr")

    def test_non_whitelisted_tool_rejected(self, play_server):
        result = _post_json(play_server + "/api/tool", {
            "tool": "os.system", "args": {"command": "echo hi"},
        })
        assert "error" in result

    def test_tool_error_contract_passes_through(self, play_server):
        result = _post_json(play_server + "/api/tool", {
            "tool": "get_board", "args": {"game_id": "missing"},
        })
        assert "Game not found" in result.get("error", "")
