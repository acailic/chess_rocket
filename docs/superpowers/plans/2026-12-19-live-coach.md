# Live Coach Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A coach that talks to the player during the game in a chat-like feed next to the board.

**Architecture:** `scripts/coach.py` computes facts (pure python-chess, engine results passed in). `scripts/coach_voice.py` turns facts into Serbian messages. `process_move` in `scripts/dashboard_server.py` appends messages to game state. `scripts/dashboard.html` renders the feed and filters by mode on the client.

**Tech Stack:** Python 3, python-chess, Stockfish, pytest, vanilla JS dashboard.

**Spec:** `docs/superpowers/specs/2026-12-19-live-coach-design.md`

## Global Constraints

- Language: Serbian latin; each message ≤ 2 sentences.
- Never reveal the best move before the player moves; the hint shows only the from-square.
- Simpler wording when `data/progress.json` estimated_elo < 600.
- Modes: `on` (default), `quiet` (only `priority == "high"`), `off`. Stored in localStorage key `coachMode`. Filtering happens on the client; the server always generates the messages.
- Thresholds: only-move gap ≥ 150cp; opportunity ≥ 200cp gain; at most one `low`-priority message per 3 player moves.
- Extra engine time per move ≤ ~300ms (one `analyse` with `multipv=2` and `Limit(time=0.25)`).
- Existing `coaching_tip` and MCP `send_tip` keep working and also show in the feed.
- Do not commit, stash or reset unrelated work.

## Review Focus

- Game over after the player's move (mate or stalemate): no engine-move or before-move message, only the summary. Test in Task 3.
- Stockfish missing: messages from facts only, no crash, no critical-moment message. Test in Task 3.
- Undo: messages of undone plies must disappear (filter `coach_messages` by `ply` ≤ new ply count). Test in Task 3.
- Player plays black (engine moves first): the first engine-move message still appears. Test in Task 3.
- Long games: `coach_messages` capped at 60. Test in Task 3.

---

### Task 1: Facts — `scripts/coach.py`

**Files:** Create `scripts/coach.py`, `tests/test_coach.py`

**Interfaces — Produces:**
- `describe_move(board_before: chess.Board, move: chess.Move) -> dict` with keys `san, piece` ("pawn"|"knight"|…), `color` ("white"|"black"), `is_capture, captured` (piece name or None), `is_check, is_castle, develops` (minor piece leaves its back rank for the first time), `center` (to-square in d4/e4/d5/e5 or attacks ≥ 2 of them), `attacks` (list of `{square, piece}` enemy pieces worth ≥ 3 newly attacked by the moved piece), `hangs` (list of `{square, piece}` mover's pieces that are, after the move, attacked and undefended, or attacked by a lower-valued piece), `allows_mate` (opponent has mate in 1 after the move).
- `critical_moment(board: chess.Board, lines: list[dict], prev_cp: int | None) -> dict | None`. `lines` = `[{"move_uci": str, "cp": int}]`, best first, cp from the side to move (mate → ±10000). Returns `{"kind": "only_move" | "opportunity", "from_square": str}` or None. `only_move`: len ≥ 2 and lines[0].cp − lines[1].cp ≥ 150 and lines[0].cp > −300. `opportunity`: lines[0].cp ≥ 200 and (prev_cp is None or lines[0].cp − prev_cp ≥ 200). Opportunity wins if both apply.
- `phase_remarks(board: chess.Board, player_color: str, already: list[str]) -> list[str]`. Codes: `not_castled` (fullmove ≥ 10, player's king still on e1/e8, not castled), `queen_early` (fullmove ≤ 6, player's queen off its start square), `undeveloped` (fullmove ≥ 8, ≥ 2 player's minor pieces on start squares). Codes in `already` are not returned again.
- `game_summary(annotations: list[dict], result: str, player_color: str) -> dict`: `{"outcome": "win"|"loss"|"draw", "key_moments": [up to 2 annotations with the highest cp_loss ≥ 81, as {ply, move, best_move, cp_loss}], "focus": "blunder_check" | "threats" | "keep_going"}`. focus: any blunder (cp_loss > 300) → `blunder_check`; else any mistake (151–300) → `threats`; else `keep_going`.

- [ ] **Step 1: Write failing tests** in `tests/test_coach.py`, with FENs checked by python-chess:
  `test_describe_capture_and_check`, `test_describe_castle`, `test_describe_develops_knight` (1.e4 e5 2.Nf3 → develops True; attacks == [] because the e5 pawn is worth 1), `test_describe_hangs_piece` (a move that leaves a knight undefended and attacked → `hangs[0]["square"]` correct), `test_describe_allows_mate` (f3/g4 fool's-mate setup: 1.f3 e5 2.g4?? → allows_mate True), `test_critical_only_move`, `test_critical_opportunity`, `test_critical_none_when_close` (gap 40cp → None), `test_phase_not_castled_once` (code returned, then not returned again when passed in `already`), `test_phase_queen_early`, `test_summary_focus_blunder`, `test_summary_key_moments_top2`.
- [ ] **Step 2: Run** `uv run pytest tests/test_coach.py -q` → FAIL (module missing).
- [ ] **Step 3: Implement** the four functions. Reuse piece values and the hanging logic from `scripts/threats.py` where they fit.
- [ ] **Step 4: Run** `uv run pytest tests/test_coach.py -q` → all pass; `uv run ruff check scripts/coach.py` → clean.

### Task 2: Voice — `scripts/coach_voice.py`

**Files:** Create `scripts/coach_voice.py`, `tests/test_coach_voice.py`

**Interfaces:**
- Consumes: Task 1 dicts; `threats.find_threats` result dict (`has_threat, explanation, threat_moves_san, target_squares`).
- Produces: `class TemplateVoice(elo: int = 400, seed: int | None = None)` with methods returning a message dict or None:
  - `engine_move(facts: dict, threat: dict | None, ply: int) -> dict`
  - `before_move(critical: dict | None, ply: int) -> dict | None`
  - `after_move(facts: dict, annotation: dict | None, ply: int, last_low_ply: int | None) -> dict | None`
  - `phase(code: str, ply: int) -> dict`
  - `summary(summary: dict, ply: int) -> dict`
  - Message: `{"id": f"{moment}-{ply}", "moment": "engine_move"|"before_move"|"after_move"|"phase"|"summary", "ply": int, "type": "info"|"praise"|"warn"|"teach"|"question", "priority": "high"|"normal"|"low", "text": str, "actions": list[str], "reveal": str | None}`. `actions` values: `"undo"`, `"hint"`.
- Rules:
  - engine_move with a threat: type `question`, priority `high`, text asks what is threatened ("Šta ti sada preti?"), `reveal` = Serbian explanation of the threat (piece and square). Without a threat: type `info`, priority `normal`, text says what the move does (capture / check / develops / attacks X on Y / center).
  - before_move: `only_move` → warn/high "Pažljivo — ovde postoji samo jedan dobar potez." with actions `["hint"]`; `opportunity` → question/high "Imaš priliku! Pogledaj šahove, uzimanja i pretnje." with `["hint"]`. Never names a move.
  - after_move: classification blunder/mistake → teach/high, names what the move allowed (`hangs`, `allows_mate`) and the annotation's `best_move`, actions `["undo"]`; inaccuracy → warn/normal with best_move; best/great/good → praise or info/low with a concrete fact, returned only if `last_low_ply is None or ply − last_low_ply ≥ 6` (3 player moves), else None.
  - elo < 600: shorter sentences, no terms like "razvoj" without explanation (e.g. "izveo si skakača u igru").
  - Several template variants per case, chosen with `random.Random(seed)`.

- [ ] **Step 1: Write failing tests** `tests/test_coach_voice.py`: `test_engine_move_threat_is_question_with_reveal`, `test_engine_move_quiet_describes`, `test_before_move_never_names_move` (the text contains no SAN of any legal move in the test position), `test_after_move_blunder_offers_undo`, `test_after_move_low_cadence` (ply 10 with last_low_ply 8 → None; with 4 → message), `test_messages_max_two_sentences` (all methods, count `.!?` endings ≤ 2), `test_low_elo_wording_differs`, `test_ids_unique_per_moment_and_ply`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** `uv run pytest tests/test_coach_voice.py tests/test_coach.py -q` → pass; ruff clean.

### Task 3: Server integration

**Files:** Modify `scripts/dashboard_server.py` (`_annotate_player_move` ~535, `process_move` ~960–1045, `_handle_undo` ~1516, routes ~1110). Test: `tests/test_coach_server.py`.

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces: game state keys `coach_messages: list[msg]` (cap 60, newest last), `coach_flags: list[str]` (emitted phase codes), `coach_last_low_ply: int | None`. `GET /api/coach/hint` → `{"from_square": str}` for the current fen (engine `Limit(time=0.25)`), or 400 when no game, or `{"from_square": null}` without Stockfish. Legacy `coaching_tip` also appended as a message (moment `after_move`, priority from type) when there is no `after_move` message for that ply, so MCP `send_tip` shows in the feed.
- Flow in `process_move`: after the player's move → `after_move` message (+ phase remarks). If the game ended → `summary` message only. After the engine move → `describe_move` + `find_threats(board, engine=None)` → `engine_move` message; then one `analyse(multipv=2, Limit(time=0.25))` on the position → `critical_moment` (prev_cp = player's eval before) → optional `before_move` message. Engine failure or missing → skip the engine parts, no exception. For a black player, add the first engine-move message where the game's first engine move is made (find where; `new_game` path).
- Undo: drop messages with `ply` > new move count.
- Elo for the voice from `data/progress.json` estimated_elo (default 400).

- [ ] **Step 1: Write failing tests** `tests/test_coach_server.py` (call `process_move` directly with a temp state; monkeypatch `find_stockfish` to raise `FileNotFoundError` for engine-free tests; one Stockfish test skipped if missing): `test_after_move_message_added`, `test_game_over_only_summary` (fool's-mate final move), `test_no_stockfish_no_crash`, `test_messages_capped_at_60`, `test_undo_drops_messages`, `test_engine_reply_message_with_stockfish`, `test_hint_endpoint_returns_from_square_only`, `test_send_tip_legacy_appears_in_feed`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** `uv run pytest tests/test_coach_server.py tests/test_coach.py tests/test_coach_voice.py tests/test_threats_http.py tests/test_learning_http.py -q` → pass. Measure one `/api/move` round trip before/after; extra time ≤ ~300ms.

### Task 4: Dashboard feed

**Files:** Modify `scripts/dashboard.html` (Coach panel, settings, state polling loop ~7080, threat-check panel code ~4650–4950).

**Interfaces — Consumes:** `state.coach_messages`, `/api/coach/hint`, `/api/undo`, threat-check panel functions.

- [ ] **Step 1:** Replace the Coach panel's single tip line with a feed (speech bubbles, coach avatar, type colors from existing CSS variables, auto-scroll, history of the current game; keep the "How should I think here?" button). Render each message id once; clear on game switch or new game.
- [ ] **Step 2:** Mode selector in Settings: Uključen / Tiši / Isključen (`coachMode` in localStorage); `quiet` shows only `priority == "high"`.
- [ ] **Step 3:** `question` messages with `reveal`: if the in-game threat check is active for that position, show `reveal` after it is answered or skipped; otherwise show `reveal` behind a "Pokaži" button in the bubble.
- [ ] **Step 4:** Action buttons: `undo` → POST `/api/undo` (existing flow), `hint` → GET `/api/coach/hint` → highlight that square on the board (2D; 3D if the existing highlight helper supports it).
- [ ] **Step 5:** JS syntax check (extract the non-module scripts → `node --check`), then verify in a browser (Playwright) on a temp port: play 4–5 moves, see engine-move / after-move bubbles, a mistake shows Undo and it works, hint highlights a square, mode Tiši hides low messages, no console errors. Screenshots under `.playwright-mcp/`, removed afterwards; do not leave test data in `data/`.
