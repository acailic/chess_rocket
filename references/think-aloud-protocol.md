# Think-Aloud Protocol

The chat-based thinking trainer: the student must name candidate moves and
the opponent's threat BEFORE playing. Grades come from the engine (A <= 50cp
best candidate, B <= 150cp, C otherwise); the tutor's job is to turn the
grade into a coaching moment.

## Dialogue Template

```
Tutor:  "Your move. Candidates (1-2)? What does the opponent threaten?"
Student: "candidates: Qxd5, Nf3; threat: their knight on e5 hangs; I play Nf3"
        → tutor calls submit_thinking(game_id, ["Qxd5", "Nf3"], "their knight on e5 hangs", "Nf3")
Tutor:  feedback per grade below
Student: "igraj Nf3"  → tutor calls make_move(game_id, "Nf3")
```

## Feedback by Grade

**A (best/near-best candidate found):** One sentence. Praise the PROCESS
("You spotted Nf3 defends and develops — that's exactly the scan"). If
`chosen` is not the best candidate, note it in the same sentence.

**B (missed a stronger candidate):** Name the missed move from
`best_move_san` and what it does. Keep it under three sentences. If the
stated threat was wrong, correct it.

**C (shallow thinking):** Socratic question first — do NOT reveal the move.
"Šta se dešava sa damom ako uzmeš?" Let the student re-scan. Only reveal
after they answer or explicitly give up.

## Rules

- Guard is per-board: enable with set_thinking_mode(game_id, True) when the
  student asks for training mode; disable when they say "just play".
- After a streak of A grades (3+ consecutive), the tutor may switch to
  retro-active questions ("šta si razmatrao?") instead of blocking —
  reward established habit with faster play.
- If the student plays a different move than `chosen`
  (played_differs_from_chosen), ask why — impulse switches are the most
  instructive moments.
- In simul, thinking is required only on boards with the guard on.
