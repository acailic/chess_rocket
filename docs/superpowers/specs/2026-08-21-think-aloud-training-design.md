# Design: Think-Aloud Training Mode

Date: 2026-08-21
Status: Awaiting user review
User goal (agreed): teach the student to think better during games, delivered in
the chat conversation — think-aloud protocol enforced during play. Calculation
drills and thinking analytics explicitly out of scope for this iteration.

## Problem

The tutor evaluates a move only AFTER it is played (`evaluate_move` → cp loss →
teaching tier). Nothing trains the student to articulate candidates and opponent
threats BEFORE moving — the habit that actually prevents blunders. The
references already contain the raw method (Socratic dialogue in
`references/chess-pedagogy.md`, "checks, captures, threats" model thinking in
`references/learning-science.md`, candidate-move generation in
`references/curriculum.md` Phase 3) but no mechanism applies it during play.

## Chosen approach

Prompt protocol (CLAUDE.md) + server-side guard, so the habit cannot be skipped
and reasoning feedback is engine-grounded (same philosophy the user chose for
the weakness profile over prompt-only teaching). Alternatives rejected:
prompt-only (enforcement is "prompt magija" that drifts in long sessions);
guard + full analytics (premature until the guard proves useful).

## 1. Chat protocol (UX)

In a training-mode game, before each student move the tutor asks:

> "Tabla — tvoj potez. Šta su ti kandidati (1-2)? Šta protivnik pretilja?"

The student answers in chat, e.g.:
> "kandidati: Qxd5, Nf3; pretnja: skakač na e5 visi; igram Nf3"

The tutor relays this via `submit_thinking`, gives brief feedback on the
QUALITY OF REASONING (see rubric), then invites the move ("igraj Nf3").
`make_move` only accepts the move after thinking was accepted.

Rubric (computed by the server, verbalized by the tutor):
- **A** — candidate list contains a move within 50 cp of the engine's best.
  Tutor: one sentence of positive reinforcement; if the student's `chosen`
  differs from the best candidate, note it briefly.
- **B** — best candidate is 51-150 cp off the engine's best. Tutor: name the
  missed stronger candidate and what it does.
- **C** — every candidate is >150 cp off, or only one candidate given with no
  threat statement. Tutor: Socratic question ("Šta se dešava sa damom ako
  uzmeš?") before letting the move stand.

The tutor may relax blocking (ask retro instead of pre-move) after the student
produces a streak of A-grades — tutor's discretion per CLAUDE.md, no server
state for this.

## 2. MCP tools

### `set_thinking_mode(game_id, enabled: bool) -> dict`

Enables/disables the guard per game. Default off. In a simul, only boards with
the guard on require thinking. Returns `{game_id, thinking_mode: bool}`.
Unknown game → existing `{"error": "Game not found: ..."}`.

### `submit_thinking(game_id, candidates: list[str], threat: str, chosen: str) -> dict`

- Validates every candidate SAN on the current board (illegal → `{"error":
  "Illegal move: X. Legal moves: [...]"}`, nothing accepted).
- `chosen` must be one of `candidates` (else error `chosen_not_in_candidates`).
- Evaluates each candidate via the game engine's `engine.evaluate_move`
  (the analysis path — independent of the play difficulty setting).
- Computes the thinking grade: best candidate cp_loss vs engine best —
  A ≤ 50, B ≤ 150, C otherwise. Single-candidate submissions with an empty
  threat string force C.
- Stores `{thinking: {candidates: [{san, cp_loss}], threat, chosen, grade}}`
  on the pending move slot (consumed by the next `make_move`; cleared by
  `undo_move`).
- Returns `{grade, candidates: [{san, cp_loss, is_best}], best_move_san,
  chosen_is_best}` for the tutor to verbalize.

### `make_move` change

If the guard is on for the game and no thinking is pending for the current
ply → return `{"error": "thinking_required", "message": "Submit candidates via
submit_thinking before making a move in training mode."}`. After a successful
move, the pending thinking is written to `game["thinking_log"]` with the
played ply and flagged `played_differs_from_chosen` when the student played
something else; the slot clears (next move needs fresh thinking).

## 3. Data

- `game` dict gains `thinking_mode: bool` (default False),
  `pending_thinking: dict | None`, and `thinking_log: list[dict]`
  (per-move thinking records `{ply, thinking}` written by `make_move`).
- `move_evals` is NOT modified — its entries are created by the separate
  `evaluate_move` call, which the tutor may skip (simul brevity), so thinking
  would dangle. `thinking_log` is standalone, always complete, and visible to
  post-game analysis (the tutor reviews what the student considered on each
  move) and stored with the session. NOT added to `GameState`, minified
  responses, or the dashboard (display is chat-only; YAGNI).

## 4. Error handling

- Illegal candidate SAN → error, nothing accepted (existing convention).
- `chosen` not in candidates → `chosen_not_in_candidates` error.
- Guard on but engine fails to evaluate → grade falls back to C with
  `eval_available: false` (never blocks play on engine failure).
- `undo_move` pops the move AND trims `thinking_log` entries with ply >= the
  resulting stack length, plus clears `pending_thinking` (mirrors existing
  move_evals trimming by ply).
- Guard is per game_id — boards in a simul are isolated.
- Student may play a different move than `chosen` — allowed; the thinking
  still attaches and the response flags `played_differs_from_chosen: true`
  so the tutor can address the impulse switch.

## 5. Docs

- CLAUDE.md: "Think-Aloud Training Mode" section — protocol, rubric
  verbalization per grade, simul interaction (per-board guard), relaxing
  blocking after A-streaks, "just play" escape hatch (tutor turns the guard
  off via `set_thinking_mode` when the student explicitly asks).
- New `references/think-aloud-protocol.md`: dialogue template, rubric with
  worked examples (Socratic style, matching chess-pedagogy.md), linked from
  CLAUDE.md's reference table.
- SKILL.md: tool rows for the two new tools.

## 6. Testing

`tests/test_thinking_mode.py` (conftest mock engine style where engine
strength matters is NOT usable — grading depends on real cp_loss deltas, so
tests inject a stub engine with scripted evaluate_move results on the game
dict directly):
- guard off → `make_move` works without thinking (regression).
- guard on, no thinking → `thinking_required` error; after `submit_thinking`
  → move accepted.
- grade bands A/B/C from candidate cp_loss; single candidate + empty threat → C.
- illegal candidate → error, thinking not stored.
- `chosen` outside candidates → error.
- `undo_move` clears pending thinking and the attached entry.
- two games isolated (guard on one, off on the other).
- `set_thinking_mode` round-trip; unknown game error.

## Out of scope

- Calculation drills without a game (separate mode, later).
- Thinking-grade analytics / weakness-profile integration (after the guard
  proves useful).
- Dashboard display of thinking data.
