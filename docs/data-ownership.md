# Vlasništvo nad podacima — Chess Rocket

Deo Faze 0 plana [`plan-zanimljivijeg-ucenja.md`](plan-zanimljivijeg-ucenja.md).
Dokumentuje ko šta čuva pre bilo kakve izmene toka učenja. Ažurirati uz svaku
promenu vlasničkih granica.

## Pregled po vlasniku

| Vlasnik | Podatak | Lokacija / ključ | Napomena |
|---|---|---|---|
| **HTTP server** (`scripts/dashboard_server.py`) | Aktivna partija | `data/current_game.json` | Backward-compat kopija aktivne partije |
| | Sve partije | `data/games/<game_id>.json` | Više partija; aktivna se prati kroz `data/active_game_id.txt` |
| | Sve MCP partije | `data/current_games.json` | Pisac: MCP server; čita ga `list_games()` |
| | Znak za engine | `data/pending_move.json` | Backward-compat |
| | SRS kartice (čitanje) | `data/srs_cards.json` | Vlasništvo sloja `SRSManager`; server samo čita kroz zajednički filter |
| **MCP server** (`mcp-server/server.py`) | Napredak igrača | `data/progress.json` | Elo, sesije, nizovi — jedini pisac je `save_session()` |
| | SRS kartice (pisanje) | `data/srs_cards.json` | `SRSManager.add_card()/review_card()` iz `scripts/srs.py` |
| | Logovi sesija | `data/sessions/` | Pisac: `save_session()` |
| | Sačuvane partije | `data/games/`, `data/sessions/`, `data/lesson_plans/` | |
| **Servisni sloj učenja** (novo, Faza 0+) | Sessions / akcije / veštine | `data/learning/` (`sessions/`, `actions.json`, `skills.json`) | Vlasnik: `scripts/learning_store.py`; pristup pod `flock` zaključavanjem iz HTTP i MCP procesa |
| **Browser (localStorage)** | Vizuelne postavke | `chess_board_view`, `chess_board_theme`, `chess_sound_enabled`, `chess_focus_mode` | Samo prikaz; nikad dokaz naučenog |
| | Lokalna statistika zadataka | `chess_puzzle_stats`, `chess_puzzle_streak_best`, `chess_puzzle_rush_best` | Nepotpuni lokalni statistici — ne tretirati kao dokaz savladanog gradiva |
| | Odbacivanje fokusa | `chess_focus_dismissed_date` | |

## Pravila

1. **Jedan pisac po fajlu.** `progress.json` pišu `save_session()` i
   `sync_progress()`, a niz dana oba računaju kroz `record_practice_day()`;
   MCP server upisuje svoje partije u `current_game.json` i, za partije sa
   oznakom (simultanka), u `data/games/<id>.json`;
   `srs_cards.json` piše samo `SRSManager`; `data/learning/*` piše samo
   `LearningStore`. Serveri čitaju tuđe fajlove, ne pišu u njih direktno.
2. **Čitanje–izmena–upis uvek pod lockom.** `LearningStore` koristi `flock`
   na `data/learning/.lock` — atomicni `os.replace` sam nije dovoljan između
   HTTP i MCP procesa.
3. **Browser zapisi su prikaz.** Nikad se ne preslikavaju u serverske zapise
   napretka niti se koriste kao dokaz o savladanosti.
4. **Trening ≠ partija.** Završena misija nema `game_id`; ne ubrajati je u
   `progress.json` statistiku partija ni u Elo. Napredak veština ide u
   `data/learning/skills.json` (`SkillProgress`), odvojeno od Elo procene.
5. **Očuvanje pri migraciji.** Postojeći `progress.json`, `srs_cards.json` i
   partije se ne briu niti preformatiraju; novi sloj samo dodaje svoje
   fajlove u `data/learning/`.
6. **Runtime podaci van Gita.** Ceo `data/` je u `.gitignore`-u (uključujući
   `data/learning/`); sadržaj lekcija je verzionisan u `lessons/` unutar
   repozitorijuma.

## Identifikatori (stabilni)

| Objekat | Format | Primer |
|---|---|---|
| Lekcija | `lesson-<veština>` (verzionisan u `lessons/<id>.json`, polje `version`) | `lesson-fork` |
| Zadatak u lekciji | `<lesson_id>:<task_id>` gde je `task_id` iz JSON-a | `lesson-fork:demo` |
| Sesija | UUID4 hex | `f47ac10b58cc…` |
| Akcija | UUID4 hex (`action_id` klijeta, idempotentni ključ) | |
| SRS kartica | UUID4 (postojeće iz `SRSManager`) | |

## Oznake tema (kanonske)

Kanonske oznake veština: `hanging-pieces`, `fork`, `mate-in-1`, `pin`,
`skewer`, `back-rank`, `development`, `endgame-basics`.

Preslikavanje postojećih `motif` vrednosti iz zadataka i SRS kartica:
`forks→fork`, `pins→pin`, `skewers→skewer`, `back-rank→back-rank`,
`checkmate-patterns→mate-in-1`, `hanging→hanging-pieces`,
`development→development`, `endgame→endgame-basics`. Preslikavanje je
definisano u `scripts/learning_sessions.py` (`canonical_theme()`).
