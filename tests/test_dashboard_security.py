"""The local API must refuse requests that other websites can trigger."""

from __future__ import annotations

import http.client
import json
import threading
from datetime import date, timedelta

import pytest

import scripts.dashboard_server as ds

JSON = {"Content-Type": "application/json"}


@pytest.fixture()
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(ds, "_GAMES_DIR", tmp_path / "games")
    monkeypatch.setattr(ds, "_GAME_FILE", tmp_path / "current_game.json")
    monkeypatch.setattr(ds, "_ACTIVE_GAME_ID_FILE", tmp_path / "active_game_id.txt")
    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], tmp_path
    httpd.shutdown()
    httpd.server_close()


def _request(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    assert resp.getheader("Access-Control-Allow-Origin") is None
    conn.close()
    return resp.status, data


@pytest.mark.parametrize("extra", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Host": "evil.example"},
    {"Content-Type": "text/plain"},
])
def test_untrusted_post_rejected(server, extra):
    port, _ = server
    status, _ = _request(port, "POST", "/api/evaluate-move", {**JSON, **extra}, "{}")
    assert status == 403


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/games"), ("DELETE", "/api/game/x"), ("POST", "/api/training/start"),
])
def test_foreign_origin_rejected_everywhere(server, method, path):
    port, _ = server
    assert _request(port, method, path, {"Origin": "https://evil.example"})[0] == 403


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_own_page_allowed(server, host):
    port, _ = server
    own = {"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}"}
    assert _request(port, "GET", "/api/games", own)[0] == 200
    # Reaches the handler, which reports the missing field
    assert _request(port, "POST", "/api/evaluate-move", {**JSON, **own}, "{}")[0] == 400


def test_games_list_has_label(server):
    port, data = server
    (data / "games").mkdir()
    (data / "games" / "g1.json").write_text(json.dumps({"game_id": "g1", "label": "Board 1"}))
    games = json.loads(_request(port, "GET", "/api/games")[1])["games"]
    assert games[0]["label"] == "Board 1"


def test_missed_days_show_zero_streak(server):
    port, data = server
    old = (date.today() - timedelta(days=3)).isoformat()
    (data / "progress.json").write_text(json.dumps(
        {"current_streak": 7, "last_session_date": old}))
    assert json.loads(_request(port, "GET", "/api/progress")[1])["current_streak"] == 0
