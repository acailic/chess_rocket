"""HTTP contract tests for /api/lines/* and /api/viz/* (isolated temp data)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def server(tmp_path, monkeypatch):
    import scripts.dashboard_server as ds

    data_dir = tmp_path / "data"
    (data_dir / "learning").mkdir(parents=True)
    monkeypatch.setattr(ds, "_DATA_DIR", data_dir)
    monkeypatch.setattr(ds, "_PUZZLES_DIR", ROOT / "puzzles")
    monkeypatch.setattr(ds, "_REPERTOIRE_FILE", ROOT / "lessons" / "repertoire.json")

    httpd = ds.ThreadedHTTPServer(("127.0.0.1", 0), ds.DashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", data_dir
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _post(url, body):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_lines_overview_all_new(server):
    base, _ = server
    code, data = _get(base + "/api/lines")
    assert code == 200
    assert data["counts"]["new"] == len(data["lines"]) >= 10
    assert "moves" not in data["lines"][0]


def test_lines_next_learn_then_schedule(server):
    base, data_dir = server
    code, data = _get(base + "/api/lines/next?color=black")
    assert code == 200 and data["mode"] == "learn"
    line = data["line"]
    assert line["color"] == "black" and line["moves"]

    code, entry = _post(base + "/api/lines/result", {"line_id": line["id"], "mistakes": 0})
    assert code == 200 and entry["box"] == 1
    assert (data_dir / "learning" / "lines_progress.json").exists()

    # Same line by id is now a review; scheduler moves on to another new line
    _, again = _get(base + f"/api/lines/next?id={line['id']}")
    assert again["mode"] == "review"
    _, nxt = _get(base + "/api/lines/next?color=black")
    assert nxt["line"]["id"] != line["id"]


def test_lines_result_validation(server):
    base, _ = server
    assert _post(base + "/api/lines/result", {"line_id": "nope"})[0] == 400
    code, _ = _post(base + "/api/lines/result", {"line_id": "w-italian-giuoco", "mistakes": "x"})
    assert code == 400
    assert _get(base + "/api/lines/next?id=nope")[0] == 404


def test_viz_drill_hides_answer_and_checks(server):
    base, data_dir = server
    code, drill = _get(base + "/api/viz/drill?level=2")
    assert code == 200
    assert set(drill) == {"id", "level", "fen", "side", "shown_text", "shown_count"}
    assert drill["shown_count"] == 4

    code, res = _post(base + "/api/viz/check", {"id": drill["id"], "level": 2, "answer": "zzz"})
    assert code == 200 and res["legal"] is False and "stats" not in res

    sol = res["solution_san"]
    code, res = _post(base + "/api/viz/check", {"id": drill["id"], "level": 2, "answer": sol})
    assert res["correct"] is True
    assert res["stats"]["levels"]["2"]["correct"] == 1
    assert (data_dir / "learning" / "viz_stats.json").exists()

    _, stats = _get(base + "/api/viz/stats")
    assert stats["levels"]["2"]["attempts"] == 1


def test_viz_bad_requests(server):
    base, _ = server
    assert _get(base + "/api/viz/drill?level=9")[0] == 400
    assert _post(base + "/api/viz/check", {"id": "x:1", "level": 1, "answer": "e4"})[0] == 404
    assert _post(base + "/api/viz/check", {"id": "x:1", "level": "a", "answer": "e4"})[0] == 400


def test_viz_give_up_counts_as_miss(server):
    base, _ = server
    _, drill = _get(base + "/api/viz/drill?level=1")
    code, res = _post(base + "/api/viz/check", {"id": drill["id"], "level": 1, "give_up": True})
    assert code == 200 and res["correct"] is False and res["solution_san"]
    assert res["stats"]["levels"]["1"] == {"attempts": 1, "correct": 0, "streak": 0, "best": 0}
