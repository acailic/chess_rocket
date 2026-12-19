"""Tests for the visualization trainer."""

import json
import random
from pathlib import Path

from scripts.viz_trainer import (
    build_pool,
    check_answer,
    find_item,
    format_line,
    load_stats,
    make_drill,
    pick_drill,
    record_result,
)

PUZZLES = Path(__file__).resolve().parent.parent / "puzzles"

# Back-rank mate in 2: 1.Qxd8+ Qxd8 2.Rxd8#
MATE_ITEM = {
    "id": "t:0",
    "fen": "3r2k1/4nppp/pq3b2/1p2p3/2r2P2/2P1NR2/PP1Q2BP/3R2K1 w - - 0 25",
    "solution_moves": ["d2d8", "b6d8", "d1d8"],
    "explanation": "Back rank.",
}
# Fork: 14.Nxc7+ Kf8 15.Rc1
FORK_ITEM = {
    "id": "t:1",
    "fen": "r2qk2r/pQp1ppbp/6p1/1N3P2/2p2B2/8/PPn2P1P/R4K1R w kq - 2 14",
    "solution_moves": ["b5c7", "e8f8", "a1c1"],
}


def test_shipped_pools_are_big_enough():
    assert len(build_pool(PUZZLES, 1)) >= 50
    assert len(build_pool(PUZZLES, 2)) >= 20
    assert all(len(p["solution_moves"]) >= 5 for p in build_pool(PUZZLES, 2))


def test_format_line_numbers_moves():
    assert format_line(MATE_ITEM["fen"], MATE_ITEM["solution_moves"][:2]) == "25. Qxd8+ Qxd8"
    black_fen = "4k3/8/8/8/8/8/4P3/4K3 b - - 0 7"
    assert format_line(black_fen, ["e8d7", "e2e4"]) == "7... Kd7 8. e4"


def test_make_drill_hides_answer():
    d = make_drill(MATE_ITEM, 1)
    assert d == {
        "id": "t:0", "level": 1, "fen": MATE_ITEM["fen"], "side": "white",
        "shown_text": "25. Qxd8+ Qxd8", "shown_count": 2,
    }
    assert "Rxd8" not in json.dumps(d)


def test_correct_answer_san():
    r = check_answer(MATE_ITEM, 1, "Rxd8#")
    assert r["correct"] and r["mate"] and r["solution_san"] == "Rxd8#"


def test_answer_without_check_suffix_and_lowercase_piece():
    assert check_answer(MATE_ITEM, 1, "rxd8")["correct"]
    assert check_answer(FORK_ITEM, 1, "rc1")["correct"]


def test_answer_in_uci():
    assert check_answer(FORK_ITEM, 1, "a1c1")["correct"]


def test_wrong_but_legal_answer():
    r = check_answer(FORK_ITEM, 1, "Rd1")
    assert r["legal"] and not r["correct"]
    assert r["your_san"] == "Rd1" and r["solution_san"] == "Rc1"
    assert r["line_text"] == "14. Nxc7+ Kf8 15. Rc1"


def test_illegal_answer_in_imagined_position():
    # Qd2 no longer exists after Qxd8+ Qxd8, so Qd7 is illegal there
    r = check_answer(MATE_ITEM, 1, "Qd7")
    assert not r["legal"] and not r["correct"] and r["your_san"] is None


def test_garbage_answer():
    assert not check_answer(MATE_ITEM, 1, "")["legal"]
    assert not check_answer(MATE_ITEM, 1, "hello")["legal"]


def test_find_item_and_pick_drill_respects_exclude():
    pool = build_pool(PUZZLES, 1)
    keep = pool[0]["id"]
    exclude = {p["id"] for p in pool[1:]}
    d = pick_drill(PUZZLES, 1, exclude, random.Random(1))
    assert d["id"] == keep
    assert find_item(PUZZLES, keep)["fen"] == d["fen"]
    assert find_item(PUZZLES, "nope:1") is None


def test_every_pool_item_grades_its_own_solution():
    for level in (1, 2):
        for item in build_pool(PUZZLES, level):
            sol = check_answer(item, level, item["solution_moves"][2 * level])
            assert sol["correct"], item["id"]


def test_stats_streaks(tmp_path):
    p = tmp_path / "viz.json"
    record_result(p, 1, True, "a")
    record_result(p, 1, True, "b")
    s = record_result(p, 1, False, "c")
    assert s["levels"]["1"] == {"attempts": 3, "correct": 2, "streak": 0, "best": 2}
    assert load_stats(p)["last"][-1] == {"id": "c", "level": 1, "correct": False}
