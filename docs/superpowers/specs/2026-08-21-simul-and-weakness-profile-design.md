# Design: Simultaneous Exhibitions + Weakness Profile

Date: 2026-08-21
Status: Awaiting user review
Scope agreed with user: play 2-4 parallel games against the engine (simul style, same
session) + a persistent weakness profile that tracks mistake patterns across games and
drives targeted training. Cross-session game persistence explicitly out of scope.

## Problem

1. **One visible game at a time.** The MCP server already stores multiple games in
   memory (`_games: dict[game_id -> game]` in `mcp-server/server.py`), but every move
   writes the whole state to a single `data/current_game.json`
   (`_sync_game_json`, 7 call sites). Last writer wins: starting a second game erases
   the first from the dashboard, and `scripts/dashboard_server.py` `/api/game` serves
   only that one file. The dashboard (`scripts/dashboard.html`) renders one board.
2. **No cross-game learning signal.** Mistake data accumulates — SRS cards carry
   `cp_loss`, `motif`, `fen`; `puzzles/from-games.json` entries carry `cp_loss`,
   `move_number`, `motif` — but nothing aggregates it. Teaching quality depends on
   what the tutor infers within a single session.

## Feature 1: Multi-Game State + Dashboard Tabs

### State file

Replace `data/current_game.json` with `data/current_games.json`:

```json
{
  "games": {
    "<game_id>": { "label": "Board 2", "...": "full GameState as built today" }
  },
  "focused": "<game_id of the game with the most recent move>",
  "updated_at": "2026-08-21T12:00:00+00:00"
}
```

- `_sync_game_json(state)` becomes `_sync_games_json(game_id, state)`:
  read current file (missing/corrupt JSON → start from `{"games": {}, "focused": null}`),
  upsert `games[game_id]`, set `focused = game_id`, write atomically
  (temp file + `os.replace`, same pattern as today). All 7 call sites switch over.
- `GameState` gains a `label: str | None` field (models.py + `_build_game_state`);
  `new_game` gains optional `label` param. Labels are display-only; `game_id` is the
  source of truth. Duplicate labels allowed.
- **Finished-game pruning:** on every write, keep at most 3 finished games
  (`is_checkmate`/`is_stalemate`/other game-over flags already in GameState);
  drop older finished ones. Deterministic rule: the `games` dict preserves
  insertion (creation) order, so among finished games keep the last 3 by
  creation order and drop the rest. Active games are never pruned.
  Finished games remain visible in the dashboard with their result banner (the
  game-over banner already exists in the dashboard template).
- Backward compatibility: if `data/current_game.json` exists and
  `current_games.json` does not, first write migrates the old state in as one game
  (no label). After that only the new file is written.

### MCP tools

- `new_game(target_elo, player_color, starting_fen, label=None)` — unchanged behavior
  plus label passthrough.
- `list_games()` (new) — returns every game in `current_games.json`:
  `game_id`, `label`, `target_elo`, `player_color`, move count, side to move,
  `is_game_over`, and result when finished. Lets the tutor re-derive the
  board→game_id mapping after context compaction.

### Dashboard

- `dashboard_server.py`: add `GET /api/games` serving `current_games.json` raw.
  `/api/game` keeps working: returns the focused game's state (or `null`).
- `dashboard.html`:
  - Tab bar above the board area, one tab per game, ordered by creation time.
    Tab text: `label (or "Game N") + target_elo Elo` + status dot
    (● your move / ○ engine to move / ▲ finished).
  - Poll `/api/games` on the existing interval. Render the locally selected tab
    through the existing `game-template` + `initBoard` path — one board rendered
    at a time; switching tabs is a frontend-only action (viewing a board does not
    change backend `focused`).
  - Default selected tab on load: `focused` from the API; after that the frontend
    keeps the user's selection across polls.
  - Empty state (`games` empty): existing "waiting for a game" screen.

### Simul tutor flow (CLAUDE.md + SKILL.md updates)

New "Simultaneous Exhibition Mode" section in CLAUDE.md:

- **Start:** tutor proposes a ladder of 2-3 boards — e.g. comfort (−100 Elo),
  main (student's level), challenge (+150) — assigns labels via the `label` param
  ("Board 1 — 600", ...), then calls `new_game` once per board.
- **During play:** the student references a board by number/label ("board 2: e4");
  the tutor maps to `game_id` (using `list_games()` when unsure) and plays there.
  The engine replies immediately on the board that was moved on; the student may
  play any board in any order.
- **Teaching density in simul is lower:** brief acknowledgment for good moves;
  full teaching (Socratic question + explanation + principle) only for mistakes
  ≥150 cp loss; blunders on any board still offer undo + SRS card, as today.
  A full analysis of any board is available on request.
- **Per-board end:** mini-summary (result, accuracy). Full post-game flow
  (teaching positions, `create_srs_cards_from_game`) when all boards are done or
  on request.

## Feature 2: Weakness Profile

### Module: `scripts/weakness_profile.py`

Pure logic, no MCP/server imports (mirrors `scripts/srs.py`: wall-clock-free,
caller-supplies-context, plain functions over plain data). Testable standalone.

Inputs (all read by the MCP layer, passed in as plain lists):
- SRS cards from `data/srs_cards.json` — fields used: `fen`, `cp_loss`, `motif`,
  `explanation`, creation date.
- `puzzles/from-games.json` entries — fields used: `fen`, `move_number`, `cp_loss`,
  `motif`, `explanation`, `source_file`.
- Session logs from `data/sessions/*.json` — accuracy history (trend line only).

Classification of each mistake along three axes:
1. **Severity** from cp_loss: blunder (≥300), mistake (151-299), inaccuracy (81-150).
2. **Phase** from `move_number` (from-games puzzles only; SRS cards without
   move numbers are counted as "unknown phase"): opening ≤12, middlegame 13-30,
   endgame >30.
3. **Motif** when present: fork, pin, skewer, back_rank, discovered, promotion,
   checkmate (the set `motif_detector.py` already detects). Missing motif +
   blunder → "uncategorized blunder" bucket (honest about what we can't classify).

Profile output `data/weakness_profile.json`:
- `generated_at`, input counts (how many SRS cards / mined puzzles were used).
- `weaknesses`: ranked list; each entry: category
  (e.g. `tactic:fork`, `phase:opening`, `severity:blunder`), occurrence count,
  average cp_loss, weighted severity score, up to 3 example FENs with source refs.
  Score formula: `score = count × min(avg_cp_loss, 600) / 100` (the min-clamp keeps
  one extreme 900-cp blunder from outweighing ten 200-cp mistakes).
- `trend`: accuracy over last N sessions (from session logs), if available.
- Recommended max 8 entries; top 3 are what the tutor surfaces.

Drill mapping (static table in the module):
- `tactic:fork` → `puzzles/forks.json`; `tactic:pin` → `pins.json`;
  `tactic:skewer` → `skewers.json`; `tactic:back_rank` → `back-rank.json`;
  `phase:opening` → `puzzles/opening-moves.json` + `suggest_opening` MCP tool;
  `phase:endgame` → `puzzles/beginner-endgames.json`;
  `severity:blunder` (uncategorized) → due SRS cards first (they are the examples).

### MCP tools

- `get_weakness_profile(refresh: bool = False)` — returns the stored profile, or
  recomputes first when `refresh=True` or no profile exists. Minified response
  (same minify convention as other tools).
- `recommend_drills(n: int = 3)` — top-n weaknesses resolved to a concrete drill
  plan: puzzle file + number of positions to attempt, linked due SRS cards,
  and (when opening-related) an `suggest_opening` call hint.
- `save_session` gains a side effect: after persisting the session, recompute the
  weakness profile (cheap: file reads + counting, no engine calls).

### Tutor flow (CLAUDE.md update)

Session-start order becomes: read progress → check SRS → **read weakness profile**.
The top weakness becomes the session's warm-up drill block; the simul ladder Elo
is chosen with the profile in mind (e.g. weak `phase:opening` → one board starts
from an opening quiz position). Session-end summary explicitly states which
weaknesses were trained and the observed accuracy trend.

## Error Handling

- Corrupt or missing `current_games.json` → treated as empty; next write starts
  fresh. Same tolerance the code has today for `progress.json`.
- Unknown `game_id` → existing `{"error": "Game not found: ..."}` convention.
- Weakness profile with empty inputs → profile with zero weaknesses;
  `recommend_drills` returns a default beginner plan instead of an error.
- Malformed rows (missing `cp_loss`/`fen`) → skipped, counted in
  `skipped_entries` in the profile so data quality is visible.

## Testing

- `tests/test_weakness_profile.py`: axis classification (severity/phase/motif),
  weighted scoring + ranking, drill mapping, empty inputs, malformed rows skipped,
  trend computation, cap on example FENs.
- Multi-game tests in `tests/test_mcp_tools.py` style (new file
  `tests/test_multigame.py`): upsert of two games, focused switching on move,
  finished-game pruning at 3, label passthrough, `list_games` output,
  `/api/games` + `/api/game` focused behavior, migration from `current_game.json`.
- Full existing suite (`uv run python -m pytest tests/ -v`) must pass.

## Out of Scope (explicit)

- Games surviving MCP server restarts (in-memory `_games` stays authoritative).
- WebSocket dashboard; polling remains.
- Hint-before-move coaching, deeper post-game analysis, interactive game review
  (user considered and did not select these).
- Any Elo auto-adjustment changes.
