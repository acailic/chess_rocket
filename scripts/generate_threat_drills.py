"""Generate the "Spot the Threat" drill set (puzzles/threat-drills.json).

Each item is a position where the PLAYER is to move.  The question is:
"If you passed (null move), what would your opponent do to you?"

Sources:
  1. Existing tactic puzzles (puzzles/*.json).  A puzzle FEN has side S to
     move with a winning tactic; flipping the side to move makes the puzzle's
     first solution move the opponent's threat.
  2. Saved games (data/games/*.json): player-to-move positions where a
     null move would let the opponent win material or mate.
  3. Quiet positions (openings DB + game history) where the opponent has no
     real threat after a null move.

Every item is verified with Stockfish when available:
  * threat items: eval after the threat move (in the null-move position)
    swings >= 150cp against the player compared to the player-to-move eval,
    or is mate against the player;
  * quiet items: the opponent's best null-move gain is < 80cp.

Usage:
    uv run python scripts/generate_threat_drills.py [--depth 18] [--seed 7]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import chess
import chess.engine

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PUZZLE_DIR = ROOT / "puzzles"
GAMES_DIR = ROOT / "data" / "games"
OPENINGS_DB = ROOT / "data" / "openings.db"
OUTPUT = PUZZLE_DIR / "threat-drills.json"

# Puzzle files that make sense as "opponent threat" sources -> default motif.
PUZZLE_SOURCES = {
    "forks": "fork",
    "pins": "pin",
    "skewers": "skewer",
    "back-rank": "back-rank",
    "checkmate-patterns": "mate",
    "advanced-tactics": None,
    "opening-traps": None,
    "from-games": None,
}

THREAT_MIN_SWING = 150
QUIET_MAX_GAIN = 80
LOST_CP = -900
MATE_SCORE = 10000
PIECE_VALUES = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
    chess.KING: 100,
}

TARGET_THREATS = 100
QUIET_RATIO = 0.30


# ---------------------------------------------------------------------------
# Board helpers
# ---------------------------------------------------------------------------


def fen_key(fen: str) -> str:
    """Dedup key: placement, turn, castling (ignore ep and clocks)."""
    return " ".join(fen.split()[:3])


def item_id(fen: str) -> str:
    return "td_" + hashlib.sha1(fen_key(fen).encode()).hexdigest()[:12]


def flip_turn(fen: str) -> chess.Board | None:
    """Return the board with the side to move flipped, or None if invalid."""
    try:
        board = chess.Board(fen)
    except ValueError:
        return None
    board.turn = not board.turn
    board.ep_square = None
    board.halfmove_clock = 0
    if not board.is_valid():
        return None
    return board


def null_move_board(board: chess.Board) -> chess.Board | None:
    """Board after the player passes (opponent to move).

    None if the player is in check or has no legal move (stalemate/mate).
    """
    if board.is_check() or board.is_game_over():
        return None
    nb = board.copy(stack=False)
    nb.push(chess.Move.null())
    nb = chess.Board(nb.fen())  # drop null move from the stack
    if not nb.is_valid():
        return None
    return nb


def target_squares(null_board: chess.Board, move: chess.Move) -> list[str]:
    """Squares of the player's pieces lost / attacked by the threat move."""
    player = not null_board.turn
    after = null_board.copy(stack=False)
    is_capture = null_board.is_capture(move)
    after.push(move)

    king_sq = after.king(player)
    if after.is_checkmate() and king_sq is not None:
        return [chess.square_name(king_sq)]

    targets: list[int] = []
    if is_capture:
        if null_board.is_en_passant(move):
            targets.append(move.to_square + (8 if player == chess.BLACK else -8))
        else:
            targets.append(move.to_square)

    mover_value = PIECE_VALUES[after.piece_type_at(move.to_square)]
    for sq in after.attacks(move.to_square):
        piece = after.piece_at(sq)
        if piece is None or piece.color != player or sq in targets:
            continue
        value = PIECE_VALUES[piece.piece_type]
        undefended = not after.is_attacked_by(player, sq)
        if piece.piece_type == chess.KING or value > mover_value or (
            undefended and value >= 3
        ):
            targets.append(sq)
    return [chess.square_name(sq) for sq in targets]


def detect_motif(
    null_board: chess.Board, move: chess.Move, mate: bool, default: str | None
) -> str:
    """Detected specific motif first (mate/hanging/fork), then puzzle label."""
    if mate:
        if default == "back-rank":
            return "back-rank"
        return "mate"
    player = not null_board.turn
    if null_board.is_capture(move) and not null_board.is_attacked_by(
        player, move.to_square
    ):
        return "hanging"
    after = null_board.copy(stack=False)
    after.push(move)
    hits = [
        sq
        for sq in after.attacks(move.to_square)
        if (p := after.piece_at(sq)) is not None
        and p.color == player
        and PIECE_VALUES[p.piece_type] >= 3
    ]
    if len(hits) >= 2:
        return "fork"
    if default and default not in ("mate", "back-rank"):
        return default
    if null_board.is_capture(move):
        return "capture"
    return "tactic"


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class Evaluator:
    """Thin Stockfish wrapper with an eval cache. No-op if unavailable."""

    def __init__(self, depth: int) -> None:
        self.depth = depth
        self.engine: chess.engine.SimpleEngine | None = None
        try:
            from scripts.engine import _find_stockfish

            self.engine = chess.engine.SimpleEngine.popen_uci(_find_stockfish())
        except (FileNotFoundError, ImportError, OSError) as exc:
            print(f"[warn] Stockfish unavailable ({exc}); skipping engine checks")
        self._cache: dict[str, chess.engine.PovScore] = {}

    @property
    def available(self) -> bool:
        return self.engine is not None

    def analyse(self, board: chess.Board) -> tuple[chess.engine.PovScore, list]:
        assert self.engine is not None
        info = self.engine.analyse(board, chess.engine.Limit(depth=self.depth))
        return info["score"], info.get("pv", [])

    def score(self, board: chess.Board, pov: chess.Color) -> tuple[int, bool]:
        """Return (cp from pov, is_mate_against_pov)."""
        if board.is_checkmate():
            lost = board.turn == pov
            return (-MATE_SCORE if lost else MATE_SCORE), lost
        if board.is_game_over():
            return 0, False
        key = board.fen()
        if key not in self._cache:
            self._cache[key] = self.analyse(board)[0]
        s = self._cache[key].pov(pov)
        mate = s.mate()
        return s.score(mate_score=MATE_SCORE), bool(mate is not None and mate < 0)

    def close(self) -> None:
        if self.engine is not None:
            self.engine.quit()


def verify_threat(
    ev: Evaluator, board: chess.Board, move: chess.Move
) -> tuple[bool, bool]:
    """Return (ok, is_mate) for a threat move in the player-to-move board."""
    null_board = null_move_board(board)
    if null_board is None or move not in null_board.legal_moves:
        return False, False
    player = board.turn
    after = null_board.copy(stack=False)
    after.push(move)
    if after.is_checkmate():
        return True, True
    if not ev.available:
        return True, False
    base, _ = ev.score(board, player)
    if base <= LOST_CP:
        return False, False  # already lost: the threat changes nothing
    after_cp, mate = ev.score(after, player)
    if mate:
        return True, True
    return (base - after_cp) >= THREAT_MIN_SWING, False


def best_null_threat(
    ev: Evaluator, board: chess.Board
) -> tuple[chess.Move | None, int]:
    """Opponent's best move after a null move and the player's eval loss."""
    null_board = null_move_board(board)
    if null_board is None or not ev.available:
        return None, 0
    player = board.turn
    base, _ = ev.score(board, player)
    score, pv = ev.analyse(null_board)
    if not pv:
        return None, 0
    after = score.pov(player).score(mate_score=MATE_SCORE)
    return pv[0], base - after


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def make_item(
    board: chess.Board,
    move: chess.Move | None,
    source: str,
    motif: str,
) -> dict | None:
    fen = board.fen()
    if move is None:
        return {
            "id": item_id(fen),
            "fen": fen,
            "has_threat": False,
            "threat_san": None,
            "threat_uci": None,
            "target_squares": [],
            "source": source,
            "motif": "quiet",
        }
    null_board = null_move_board(board)
    assert null_board is not None
    targets = target_squares(null_board, move)
    if not targets:
        return None
    return {
        "id": item_id(fen),
        "fen": fen,
        "has_threat": True,
        "threat_san": null_board.san(move),
        "threat_uci": move.uci(),
        "target_squares": targets,
        "source": source,
        "motif": motif,
    }


def puzzle_threats(ev: Evaluator) -> list[dict]:
    items: list[dict] = []
    for name, default_motif in PUZZLE_SOURCES.items():
        path = PUZZLE_DIR / f"{name}.json"
        if not path.exists():
            continue
        try:
            puzzles = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        kept = 0
        for pz in puzzles:
            fen, sol = pz.get("fen"), pz.get("solution_moves") or []
            if not fen or not sol:
                continue
            board = flip_turn(fen)
            if board is None:
                continue
            try:
                move = chess.Move.from_uci(sol[0])
            except ValueError:
                continue
            ok, mate = verify_threat(ev, board, move)
            if not ok:
                continue
            null_board = null_move_board(board)
            motif = detect_motif(null_board, move, mate, default_motif)
            item = make_item(board, move, f"puzzle:{name}", motif)
            if item:
                items.append(item)
                kept += 1
        print(f"  puzzle:{name}: {kept}/{len(puzzles)} kept")
    return items


def load_games() -> list[dict]:
    games = []
    for path in sorted(GAMES_DIR.glob("*.json")):
        try:
            games.append(json.loads(path.read_text()))
        except json.JSONDecodeError:
            continue
    return games


def game_positions(games: list[dict]) -> list[tuple[str, chess.Board]]:
    """(game_id, board) for every player-to-move position past move 3."""
    out = []
    for g in games:
        color = chess.WHITE if g.get("player_color", "white") == "white" else chess.BLACK
        for fen in g.get("fen_history") or []:
            try:
                board = chess.Board(fen)
            except ValueError:
                continue
            if board.turn != color or board.fullmove_number < 4:
                continue
            if board.is_game_over() or board.is_check():
                continue
            out.append((str(g.get("game_id", "unknown")), board))
    return out


def game_items(ev: Evaluator, games: list[dict]) -> tuple[list[dict], list[dict]]:
    threats, quiet = [], []
    if not ev.available:
        return threats, quiet
    for gid, board in game_positions(games):
        move, gain = best_null_threat(ev, board)
        if move is None:
            continue
        if gain >= THREAT_MIN_SWING:
            ok, mate = verify_threat(ev, board, move)
            if ok:
                null_board = null_move_board(board)
                motif = detect_motif(null_board, move, mate, None)
                item = make_item(board, move, f"game:{gid}", motif)
                if item:
                    threats.append(item)
        elif gain < QUIET_MAX_GAIN:
            item = make_item(board, None, f"game:{gid}", "quiet")
            if item:
                quiet.append(item)
    print(f"  games: {len(threats)} threat, {len(quiet)} quiet candidates")
    return threats, quiet


def opening_quiet(ev: Evaluator, rng: random.Random, want: int) -> list[dict]:
    if not OPENINGS_DB.exists():
        return []
    con = sqlite3.connect(OPENINGS_DB)
    rows = con.execute(
        "SELECT eco, epd FROM openings WHERE num_moves BETWEEN 4 AND 14"
    ).fetchall()
    con.close()
    rng.shuffle(rows)
    out: list[dict] = []
    for eco, epd in rows:
        if len(out) >= want:
            break
        try:
            board = chess.Board(epd + " 0 1")
        except ValueError:
            continue
        if not board.is_valid() or board.is_check():
            continue
        if ev.available:
            base, _ = ev.score(board, board.turn)
            if abs(base) > 250:
                continue
            move, gain = best_null_threat(ev, board)
            if move is None or gain >= QUIET_MAX_GAIN:
                continue
        item = make_item(board, None, f"opening:{eco}", "quiet")
        if item:
            out.append(item)
    print(f"  openings: {len(out)} quiet")
    return out


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def dedup(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out = []
    for it in items:
        key = fen_key(it["fen"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def source_group(source: str) -> str:
    """'puzzle:forks' stays as is; 'game:<id>' / 'opening:<eco>' collapse."""
    return source if source.startswith("puzzle:") else source.split(":")[0]


def balanced_pick(items: list[dict], n: int, rng: random.Random) -> list[dict]:
    """Round-robin across source groups so no one source dominates."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        groups[source_group(it["source"])].append(it)
    for g in groups.values():
        rng.shuffle(g)
    picked: list[dict] = []
    while len(picked) < n and any(groups.values()):
        for key in sorted(groups):
            if groups[key] and len(picked) < n:
                picked.append(groups[key].pop())
    return picked


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate threat-drills.json")
    parser.add_argument("--depth", type=int, default=18)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    ev = Evaluator(args.depth)
    try:
        print("Threat candidates:")
        threats = puzzle_threats(ev)
        games = load_games()
        g_threats, g_quiet = game_items(ev, games)
        threats = dedup(threats + g_threats)
        threats = balanced_pick(threats, TARGET_THREATS, rng)

        n_quiet = round(len(threats) * QUIET_RATIO / (1 - QUIET_RATIO))
        g_quiet = dedup(g_quiet)
        rng.shuffle(g_quiet)
        quiet = g_quiet[: n_quiet // 3]
        quiet += opening_quiet(ev, rng, n_quiet - len(quiet) + 5)
        taken = {fen_key(t["fen"]) for t in threats}
        quiet = [q for q in dedup(quiet) if fen_key(q["fen"]) not in taken][:n_quiet]
    finally:
        ev.close()

    items = threats + quiet
    items.sort(key=lambda it: it["id"])
    args.output.write_text(json.dumps(items, indent=2) + "\n")

    src = defaultdict(int)
    for it in items:
        src[source_group(it["source"])] += 1
    print(
        f"\nWrote {len(items)} items to {args.output} "
        f"({len(threats)} threat / {len(quiet)} quiet)"
    )
    for k in sorted(src):
        print(f"  {k}: {src[k]}")


if __name__ == "__main__":
    main()
