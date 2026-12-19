# Opening Lines Trainer + Visualization Trainer — Design

Date: 2026-12-19 · Status: approved ("Oba, kreni")

## Intent

The player (~400 Elo, main weakness: missing threats) asked for more ways to
learn, specifically "lines": opening lines and calculation lines. Both are
added as dashboard drills, rule-based, no LLM, in Serbian like the live coach.

## Goals

1. **Opening lines (Chessable/Listudy style).** A small curated beginner
   repertoire (Italian as White; 1...e5 vs 1.e4 and 1...d5 vs 1.d4 as Black),
   each move with a one-line "why" and a few trap lines. Two modes:
   - *Uči* (learn): the move to play is shown with an arrow + reason; the
     player plays it. Used the first time a line is seen.
   - *Ponovi* (review): the player plays from memory; a wrong move shows the
     correct one + reason and counts as a mistake. Lines are scheduled with
     spaced repetition (boxes: 1d, 3d, 7d, 14d, 30d; any mistake → box 0,
     due again in 10 min).
2. **Visualization ("Zamisli liniju").** Take a multi-move tactic from the
   existing puzzle sets, show the starting position, list the first 2 (level
   1) or 4 (level 2) plies as text without moving the pieces, and ask for the
   next move. The player types the move (SAN). Correct if it equals the
   stored solution move or gives mate. Afterwards the line is played out on
   the board so the player sees what they had to imagine.

## Non-goals

Big repertoire, opening explorer, user-editable repertoire, engine grading of
alternative non-mating moves in the visualization drill.

## Approaches considered

- *Server-driven line state machine* vs *client-driven with server
  scheduling* — chosen: client drives the moves locally with chess.js (the
  line is static data); the server only serves lines and stores the schedule.
  Simpler, no per-move round trips.
- *Visualization from new generated positions* vs *reuse existing puzzles* —
  chosen: reuse puzzles with odd solution length ≥3 (tactical sets only),
  ground truth already verified.

## Shape

- `lessons/repertoire.json` — `{lines:[{id, name, color, group, moves:[san…],
  notes:{ply_index: "why"}, trap?: bool}]}`; ply index 0 = 1st half-move.
- `scripts/lines_trainer.py` — load/validate repertoire, schedule store
  (`data/learning/lines_progress.json`), `lines_overview`, `next_line`,
  `record_line_result`.
- `scripts/viz_trainer.py` — pool from puzzles, `make_drill`, `check_answer`,
  stats (`data/learning/viz_stats.json`).
- Endpoints: `GET /api/lines`, `GET /api/lines/next`, `POST /api/lines/result`,
  `GET /api/viz/drill?level=`, `POST /api/viz/check`, `GET /api/viz/stats`.
- Dashboard: header buttons "📚 Linije" and "🧠 Zamisli", panels prepended to
  the side panels like Spot Threat; a shared `activeTrainer` hook routes board
  moves and pauses the live-game poll/threat check.

## Left to the builder

Exact Serbian copy, styling, pool filtering details.
