"""Minimal HTTP server for the Chess Rocket web dashboard.

Serves dashboard.html and JSON API endpoints for live game data,
interactive moves (POST /api/move with auto engine reply), game creation,
and a whitelisted tutor-tool bridge (POST /api/tool).
Launch: uv run python scripts/dashboard_server.py [--port 8088]
"""

from __future__ import annotations

import argparse
import datetime
import http.server
import importlib.util
import json
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts.engine import close_all_engines  # noqa: E402
from scripts.progress import current_streak  # noqa: E402

_DATA_DIR = _PROJECT_ROOT / "data"
_DASHBOARD_HTML = Path(__file__).resolve().parent / "dashboard.html"
_CHESS_SERVER_PATH = _PROJECT_ROOT / "mcp-server" / "server.py"

# The dashboard process owns the live games (engines + boards), so the UI
# and any tutor client share one state. The TCP MCP daemon is NOT used.
_chess_module = None
_chess_lock = threading.Lock()

_ALLOWED_TOOLS = {
    "new_game", "list_games", "get_board", "get_legal_moves",
    "make_move", "engine_move", "evaluate_move", "analyze_position",
    "undo_move", "set_difficulty", "set_thinking_mode", "submit_thinking",
    "get_weakness_profile", "recommend_drills", "get_game_pgn",
    "save_session", "create_srs_cards_from_game", "generate_puzzles_from_game",
    "set_position", "srs_to_puzzles", "get_due_cards", "review_card",
}


def get_chess_module():
    """Import mcp-server/server.py once; its _games dict lives in this process."""
    global _chess_module
    if _chess_module is None:
        spec = importlib.util.spec_from_file_location(
            "chess_server_embedded", _CHESS_SERVER_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _chess_module = module
    return _chess_module


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    """Serves dashboard HTML and JSON API endpoints."""

    def _is_local_request(self) -> bool:
        """Reject other sites' pages: DNS rebinding (Host) and CSRF (Origin)."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if (self.headers.get("Host") or "").lower() not in hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in {f"http://{h}" for h in hosts}

    def do_GET(self) -> None:
        if not self._is_local_request():
            self.send_error(403)
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._serve_file(_DASHBOARD_HTML, "text/html; charset=utf-8")
        elif path == "/api/games":
            self._serve_json(_DATA_DIR / "current_games.json")
        elif path == "/api/game":
            self._serve_focused_game()
        elif path == "/api/progress":
            self._serve_progress()
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        # Requiring JSON forces a CORS preflight, which this server never grants
        if (
            not self._is_local_request()
            or self.headers.get_content_type() != "application/json"
        ):
            self.send_error(403)
            return
        path = urlparse(self.path).path
        if path == "/api/new_game":
            self._handle_new_game()
        elif path == "/api/move":
            self._handle_move()
        elif path == "/api/tool":
            self._handle_tool()
        else:
            self.send_error(404)

    # -- POST handlers -----------------------------------------------------

    def _read_body_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return body if isinstance(body, dict) else {}

    def _respond_json_obj(self, obj: object) -> None:
        payload = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._serve_payload(payload, "application/json; charset=utf-8")

    def _handle_new_game(self) -> None:
        body = self._read_body_json()
        color = body.get("player_color", "white")
        if color not in ("white", "black"):
            self._respond_json_obj({"error": f"Invalid player_color: {color}"})
            return
        try:
            elo = int(body.get("target_elo", 800))
        except (TypeError, ValueError):
            elo = 800
        with _chess_lock:
            result = get_chess_module().new_game(
                target_elo=elo,
                player_color=color,
                starting_fen=body.get("starting_fen"),
                label=body.get("label"),
            )
        self._respond_json_obj(result)

    def _handle_move(self) -> None:
        import chess

        chess_server = get_chess_module()
        body = self._read_body_json()
        game_id = str(body.get("game_id") or "")
        src_sq, dst_sq = body.get("from"), body.get("to")

        with _chess_lock:
            game = chess_server._get_game(game_id)
            if game is None:
                self._respond_json_obj({"error": f"Game not found: {game_id}"})
                return
            board = game["board"]
            try:
                src = chess.parse_square(src_sq)
                dst = chess.parse_square(dst_sq)
            except (TypeError, ValueError):
                self._respond_json_obj(
                    {"error": f"Invalid squares: {src_sq}{dst_sq}"}
                )
                return

            # Pawn reaching the last rank promotes (auto-queen)
            move = None
            piece = board.piece_at(src)
            if (
                piece is not None
                and piece.piece_type == chess.PAWN
                and chess.square_rank(dst) in (0, 7)
            ):
                candidate = chess.Move(src, dst, promotion=chess.QUEEN)
                if board.is_legal(candidate):
                    move = candidate
            if move is None:
                move = chess.Move(src, dst)

            if move not in board.legal_moves:
                self._respond_json_obj(
                    {"error": f"Illegal move: {src_sq}-{dst_sq}"}
                )
                return

            # Evaluate first so the move gets a badge, feedback, and accuracy
            san = board.san(move)
            if not board.is_game_over() and not chess_server._thinking_blocked(game):
                chess_server.evaluate_move(game_id, san)

            result = chess_server.make_move(game_id, san)
            if "error" in result:
                self._respond_json_obj(result)
                return

            # Auto engine reply while it is the engine's turn
            if not result.get("is_game_over"):
                player = chess.WHITE if game["player_color"] == "white" else chess.BLACK
                if game["board"].turn != player:
                    reply = chess_server.engine_move(game_id)
                    if "error" not in reply:
                        result = reply

        self._respond_json_obj({"state": result})

    def _handle_tool(self) -> None:
        body = self._read_body_json()
        name = str(body.get("tool") or "")
        if name not in _ALLOWED_TOOLS:
            self._respond_json_obj({"error": f"Tool not allowed: {name}"})
            return
        fn = getattr(get_chess_module(), name, None)
        if not callable(fn):
            self._respond_json_obj({"error": f"Unknown tool: {name}"})
            return
        args = body.get("args") or {}
        if not isinstance(args, dict):
            self._respond_json_obj({"error": "args must be an object"})
            return
        with _chess_lock:
            result = fn(**args)
        self._respond_json_obj(result)

    def _serve_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self.send_error(404, f"File not found: {path.name}")
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_json(self, path: Path) -> None:
        if not path.exists():
            payload = b"null"
        else:
            payload = path.read_bytes()
        self._serve_payload(payload, "application/json; charset=utf-8")

    def _serve_progress(self) -> None:
        """Serve progress.json with the streak zeroed once a day is missed."""
        progress = None
        try:
            progress = json.loads(
                (_DATA_DIR / "progress.json").read_text(encoding="utf-8")
            )
        except (json.JSONDecodeError, OSError):
            pass
        if isinstance(progress, dict):
            progress["streak"] = current_streak(
                progress.get("streak", 0),
                progress.get("last_session"),
                datetime.date.today(),
            )
        self._respond_json_obj(progress)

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
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        # Silence per-request logs; only show startup message
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Chess Rocket Dashboard Server")
    parser.add_argument("--port", type=int, default=8088, help="Port (default: 8088)")
    args = parser.parse_args()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), DashboardHandler)
    print(f"Chess Rocket Dashboard: http://localhost:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()
        close_all_engines()


if __name__ == "__main__":
    main()
