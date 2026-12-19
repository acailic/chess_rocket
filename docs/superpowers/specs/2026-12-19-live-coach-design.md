# Live coach ("trener pored mene") — design

Date: 2026-12-19

## Why
The player wants a coach that talks to them *during* the game, like a
trainer sitting next to the board. Today the Coach panel shows one random
template sentence after the player's move and nothing else.

## Goals
- A chat-like **coach feed** next to the board (speech bubbles, history of
  the current game, newest at the bottom, auto-scroll).
- The coach speaks at three moments:
  1. **After the engine's move** — what that move wants: attacks / threatens
     (reuse `threats.find_threats` on the player-to-move position), captures,
     develops, castles, checks, opens a line. If the in-game threat check is
     on and there is a threat, the coach *asks* instead of telling and the
     existing threat-check panel handles the answer; the coach reveals after.
  2. **Before the player's move, only at critical moments** — engine multipv:
     - only one good move (best − second ≥ 150cp): "Pažljivo — ovde postoji
       samo jedan dobar potez."
     - the player has a tactic (best move wins ≥ 200cp vs. current eval):
       "Imaš priliku! Pogledaj šahove, uzimanja i pretnje."
     Never gives the move; a "Nagoveštaj" button can show the piece to move.
  3. **After the player's move** — classification from the existing annotation
     plus a concrete reason: what the move does (develops / castles / captures /
     controls center) and, for mistakes, what it allows (`find_threats` on the
     resulting position from the opponent's side: piece left hanging, mate)
     and the better move. Mistake/blunder: "Vrati potez" button (existing
     `/api/undo`).
  Plus light game-phase remarks (not castled by move ~10, queen out early,
  undeveloped pieces) and a short end-of-game summary (result, 1–2 key
  moments, one thing to work on).
- Language: Serbian (latin), short (≤ 2 sentences), Socratic where possible.
  Wording simpler below ~600 Elo (`data/progress.json` estimated_elo).
- Settings: Trener **Uključen** (default) / **Tiši** (only mistakes and
  critical moments) / **Isključen**, localStorage.

## Non-goals / anti-goals
- No LLM now; no API key; works offline.
- Must not talk on every move in a way that becomes noise: in "Uključen"
  quiet good moves get at most a short line every ~3 moves.
- Must never reveal the best move before the player moves (only after).
- Must not slow moves noticeably: critical-moment analysis reuses the
  engine call the server already makes where possible; budget ≤ ~300ms extra.
- Existing `coaching_tip` / MCP `send_tip` keep working and appear in the feed.

## Approaches considered
1. Claude in chat as the coach (exists via MCP) — rich, but moves typed in
   chat, slow, token cost, not usable when playing with the mouse.
2. **Rule/engine-based coach in the dashboard** (chosen) — instant, free,
   offline; scripted wording.
3. 2 + "Pitaj trenera" via Claude API — free-form questions; needs key, costs.
   Kept possible later: message generation goes through one `CoachVoice`
   interface (templates now), so an LLM voice can replace it.

## Design
- `scripts/coach.py`: pure functions producing *facts* —
  `describe_move(board_before, move) -> dict` (captures, check, develops,
  castles, center, threats created, pieces left hanging),
  `critical_moment(board, engine) -> dict | None`,
  `phase_remarks(board, move_history) -> list`, `game_summary(state) -> dict`.
- `scripts/coach_voice.py`: `TemplateVoice` turning facts into Serbian
  messages `{id, moment: engine_move|before_move|after_move|phase|summary,
  type: info|praise|warn|teach|question, text, actions?: [undo|hint]}`.
- Server: `/api/move` appends coach messages to game state
  (`coach_messages`, capped list) for the player's move and the engine's reply;
  `GET /api/coach/hint` for the hint button.
- Dashboard: coach feed panel near the board (replacing the current Coach tip
  line, keeping "How should I think here?"), mode toggle, buttons wired to
  undo / hint.

## Left to the builder
Exact templates and variety, panel styling, thresholds tuning.
