# Napredak implementacije — plan „zanimljivijeg učenja"

Ovaj dokument prati implementaciju plana [`plan-zanimljivijeg-ucenja.md`](plan-zanimljivijeg-ucenja.md).
Datum početka: 23. novembar 2026.

## Status pregled

| Faza | Status | Napomena |
|---|---|---|
| Faza 0 — Pouzdana osnova | Završena | SRS datumi ✓, store ✓, ownership doc ✓, pragovi ✓, kanonske teme ✓ |
| Faza 1 — Današnja misija (MVP) | Završena (UI ručna provera ostaje) | 3 lekcije, tok, nastavak, 2D/3D ruta |
| Faza 2 — Objašnjenja i ponavljanje | Završena | Nagoveštaji, „Pokaži zašto", alternativni potezi, SRS integracija |
| Faza 3 — Primena i putanja veština | Završena | Mini-partije (mate/safe/material), izolacija, retry+analiza, 4 nove lekcije, progress |
| Faza 4 — Protivnici sa stilom | Završena | 3 stila sa granicama kvaliteta, pedagoški cilj, nedeljni pregled, MCP wraperi |

## Dnevnik

### 23.11.2026 — Faza 4 završena

- `scripts/opponents.py` (novo): stilovi `queen-rush` (rana dama, samo
  otvaranje), `attacker` (šahovi/osvajanja među skoro-najboljima),
  `careless` (povremeno ostavlja figuru bez odbrane). Izbor među legalnim
  engine kandidatima (top 5) uz centipegran granicu kvaliteta
  (120/150/250); određenost po seed-u; fallback na običan engine potez.
- `scripts/weekly_review.py` (novo): šta je usvojeno / u vežbanju / koliko
  kartica čeka + tačno jedna preporuka — samo iz sačuvanih podataka.
- `GET /api/learning/weekly`; linija napretka u sažetku misije prikazuje i
  nedeljni pregled.
- `scripts/mini_games.py`: mini-partije nose `opponent_style` +
  `pedagogical_goal`; primena stila kroz `pick_styled_move` (seed iz
  id-ja partije i broja polupoteza — ponovljivo), sa fallback-om.
- `lessons/*.json` (tri primene): `careless` (nezaštićene figure, viljuška),
  `attacker` (mat), svaka sa pedagoškim ciljem.
- `mcp-server/server.py`: tanki alati `learning_today`, `learning_start`,
  `learning_action` preko istog servisnog sloja (isti `LearningStore` lock
  za HTTP i MCP procese).

Testovi: `tests/test_opponents.py` (9), `tests/test_mini_games.py` (+1),
`tests/test_learning_http.py` (+2: weekly, MCP wraperi) — zeleni.
Ceo ne-engine skup: **183 passed** (`uv run pytest tests/ --ignore=` 6
sporih engine fajlova).

Live smoke test sa stvarnim Stockfishom (izolovan privremeni profil):
today → start → engine-proveren „incorrect" za loš potez → „why" refutacija
(odgovor `Qa5`, −2.3) → rešavanje do sažetka → apply mini-partija (mate,
`attacker` stil) pobeda → weekly — sve radi.

### 23.11.2026 — nezavisni pregled celog grana + popravke

Sveže-kontekstni pregled (nezavisni revizor) potvrdio je fokuse 1–8 iz plana
§7 (idempotentnost, nastavak sesije, SRS kompatibilnost, izolacija
mini-partija, integritet lekcija, bez ruptura postojećih funkcija) i našao:
1 kritičnu + 3 važne + 12 manjih stavki. Sve kritične i važne su popravljene
(test-prvo), većina manjih takođe:

- KRITIČNO curenje rešenja: `GET /api/learning/today` sa aktivnom sesijom —
  `active.current_task.acceptable_moves_uci` nije sanitanizovan (sanitizer
  nije rekurzivao). Popravljeno + regresioni test
  (`test_today_with_active_session_hides_solutions`).
- `_analysis()` u mini-igrama koristio pogrešan spelling → analiza uvek
  `null` kod stvarnog engine-a; prebačeno na `analysis_lines()`, test sa
  US-spelling botom.
- SRS upisi iz toka učenja sada kroz `LearningStore.claim_and_run()` —
  claim i `review_card`/`add_card` pod istim bravarom (HTTP+MCP
  serijalizovani); log-prvo semantics (kraš može da izgubi jedan pregled,
  nikada duplirati). Poznato ograničenje: direktni `SRSManager` pozivi iz
  starijih MCP alata ostaju bez bravarа (postojeće ponašanje, izvan ovog
  opsega).
- `lesson-pin` ch1 SAN „e4" → „Qxe4"; `lesson-fork` ch3 „Nxf7" → „Nf7";
  duplirani FEN demo/apply (fork) i demo/ch1 (development) zamenjeni novim
  proverenim pozicijama. Novi test integriteta: `solution_san` mora biti
  legalan i poklopiti se sa prihvaćenim odgovorom.
- Manje popravke: mešano sortiranje dospeлиh kartica po parsiranom vremenu;
  nedostaje Stockfish u mini-igrama → čist `ValueError` (400, jasna poruka)
  umesto 500; start iz dva taba gubitnik vraća aktivnu sesiju umesto greške;
  nestale/stale akcije se ne loguju (tranzijentni neuspeh se može ponoviti);
  replay analiza mini-igre vraća sačuvanu liniju; `_FileLock` dokumentacija
  ispravljena (nije reentrantan); UI čuvar: misija se ne startuje iz
  puzzle/trainer režima.
- Karakter stilova: ograničeni su pragom kvaliteta — queen-rush igra damu
  samo kad je to unutar ~250cp od najboljeg (u ravnopravnim otvaranjima to
  retko važi; u pozicijama gde dama ima smisla — prikazuje se). Potvrđeno
  uživo sa pravim Stockfishom (STYLE_OK).

Stanje testova nakon popravki (konačno):

- Ceo suite: **339 passed, 0 failed** (`uv run pytest -v` — svi testovi
  završeni; povremeno se proces ne gasi čisto na kraju na ovom deljenom
  mašinom — zabeleženo i PRE ovih izmena, prvi put u trenutku kada još
  nijedan serverski test nije postojao; svi fajlovi prolaze i pojedinačno
  i u kombinacijama).
- Ne-engine fajlovi: **189 passed**; learning+SRS podskup: **119 passed**;
  `tests/test_engine.py` 22, `tests/test_mcp_tools.py` 52,
  `tests/test_mcp_flows.py` 26, `tests/test_mistakes_and_undo.py` +
  `tests/test_post_game.py` + `tests/test_puzzle_generation.py` 50 —
  svi zeleni.
- Napomena (postojeće, izvan ovog opsega): `tests/test_openings.py::
  TestMCPOpeningQuiz::test_quiz_updates_openings_studied` povremeno pada
  sam od sebe („Opening too short for quiz", zavisi od stanja openings
  baze) — ne dira ga ovaj rad.

Odgložene manje stavke (svesno, uz zapis): promocija/en-passant granica
`_check_safe_goal` (trenutne lekcije koriste skakača kao cilj — nedostižno),
MCP pogledi nesanitanizovani (zapisana odluka: trener treba odgovore),
reveal/why sadrže rešenje nakon eksplicitnog zahteva (plan dozvoljava).

### 23.11.2026 — Faza 2 i 3 završene

Faza 2:
- `scripts/training_feedback.py` (novo): `check_move` (provereni odgovori iz
  lekcije; alternativni potezi preko engine-a cp_loss ≤ 60; bez engine-a
  pokušaj se čuva kao „unverified", nikad „incorrect"), `explain_wrong_move`
  („Pokaži zašto": engine-om proverena varijanta protivničkog odgovora +
  vraćanje početne pozicije), `srs_quality` (5/3/2/1; preskočeno i
  neprovereno = bez promene rasporeda).
- `scripts/learning_sessions.py`: akcija `why`; ishod `unverified`; SRS
  pregled tačno jednom po kartici po sesiji (rezervacija kroz log akcija);
  odložena pozicija lekcije se zakazuje kao SRS kartica (`motif:
  lesson:<id>`) pri završetku; skill napredak idempotentan (max/unija).
- `scripts/dashboard_server.py`: deljeni keširani `ChessEngine` za provere
  (`_learning_engine_factory`); HTTP odgovori i dalje bez rešenja.
- Dashboard: „Why not?" dugme (samo posle pogrešnog poteza), prikaz
  protivničkog odgovora na tabli uz strelicu pa povratak pozicije,
  tretman „unverified".

Faza 3:
- `scripts/mini_games.py` (novo): mini-partije sa ciljem (mate / safe —
  sačuvaj figuru / win_material), ograničenje poteza, engine protivnik,
  neuspeh vraća engine liniju + retry; stanje u `data/learning/minigames.json`
  potpuno izolovano od `data/current_game.json` (bez `game_id`).
- `scripts/learning_store.py`: `run_action` generalizovan (loader/persist),
  registracija i čuvanje mini-partija pod istim bravarem.
- HTTP: `POST /api/learning/apply/start|move|retry`, `GET /api/learning/progress`.
- Dashboard: „Apply it in a mini-game" posle sažetka, mini-game modal, retry,
  linija napretka (veštine + osvojene mini-partije).
- Kurikulum proširen: `lessons/lesson-pin.json`, `lesson-back-rank.json`,
  `lesson-development.json`, `lesson-endgame-basics.json` (demo + 3 izazova +
  odložena provera; pozicije iz proverene biblioteke ili mašinski proverene).
- `_LESSON_ORDER` obuhvata svih 7 tema.

Testovi novi u ovom delu: `tests/test_training_feedback.py` (16),
`tests/test_mini_games.py` (11), proširenja `tests/test_learning_sessions.py`
(+3) i `tests/test_learning_http.py` (+2). Svi zeleni.

Naučene lekcije o mrtvim blokadama: (1) `post_commit` nikad unutar bravarа —
`threading.Lock` nije reentrantan; (2) `persist` kuke pozvane iz
`run_action` moraju biti bez bravarа.

### 23.11.2026 — Faza 0 završena; Faza 1: servis + HTTP

Faza 0:
- `scripts/srs.py`: novo `parse_next_review()` (ISO ±tz, numerički epoch,
  numerički string; neispravno → None) i `is_card_due()` (neispravno dospeće
  odmah — definisan postupak oporavka). `get_due_cards`/`get_stats` koriste
  zajedničko parsiranje.
- `scripts/dashboard_server.py`: `_filter_due_srs_cards()` zamenjuje
  poređenje ISO stringa sa `time.time()` (regresija: TypeError → 500 na
  `/api/srs`).
- `scripts/learning_store.py` (novo): verzionisan store u `data/learning/`
  (sessions/actions/skills), `flock` + atomarni upis, idempotentni log
  akcija (`run_action`: provera→primena→zapis pod jednim bravarom),
  `StaleActionError`, oporavak oštećenih fajlova, najviše jedna aktivna
  sesija.
- `docs/data-ownership.md` (novo): vlasništvo po fajlovima, pravila,
  stabilni identifikatori, kanonske teme.
- `CLAUDE.md` + `SKILL.md`: pragovi podučavanja usklađeni sa kodom
  (teach 81–150, full teach 151–300, intervene 300+).

Faza 1 (servisni sloj + HTTP):
- `lessons/lesson-hanging-pieces.json`, `lesson-fork.json`,
  `lesson-mate-in-1.json` (novo): demo + 3 izazova + odložena provera;
  svi FEN/potezi mašinski provereni (legalnost, mat završava matom, obe
  boje). Izazovi 2/3 iz proverene biblioteke zadataka (`puzzles/*.json`).
- `scripts/learning_sessions.py` (novo): `canonical_theme()`, izbor misije
  (nastavak → ponovljena greška ≥3 u 10 partija → slaba veština →
  kurikulum/novi korisnik), lični primer kao četvrti izazov, tok koraka,
  sažetak (samostalno / uz pomoć / otkriveno / preskočeno), SkillProgress
  bez mešanja sa Elo.
- `scripts/dashboard_server.py`: `GET /api/learning/today` (bez pisanja),
  `POST /api/learning/start`, `POST /api/learning/action` (idempotentno),
  `GET /api/learning/session?id=`; odgovori ne otkrivaju rešenja
  (`_sanitize_learning_view`).

Testovi novi: `tests/test_srs_compat.py` (13), `tests/test_learning_store.py`
(18), `tests/test_learning_sessions.py` (24), `tests/test_learning_http.py`
(5, pravi HTTP server na efemernom portu) — svi zeleni.

### 23.11.2026 — početak

- Pregledan plan i postojeći kod: `scripts/srs.py`, `scripts/dashboard_server.py`,
  `scripts/dashboard.html` (ruta poteza `handleBoardMove`, 2D/3D zajedničko
  usmeravanje, mehanizmi `puzzleMode`/`trainerMode`), `scripts/engine.py`,
  `mcp-server/server.py`, testovi (`tests/conftest.py`).
- Potvrđen nesaglasan format SRS vremena: `_serve_srs_cards()` poredi ISO
  string sa numeričkim `time.time()` → `TypeError` (500) umesto liste kartica.
- Utvrđeno: `data/` je već u `.gitignore`-u, pa runtime podaci `data/learning/`
  ne zahtevaju nova pravila ignorisanja.
- Ograničenje okruženja: `git` naredbe (status/log/commit) su blokirane
  ovlašćenjima u ovoj sesiji — promene ostaju u radnom direktorijumu, bez
  pušanja na daljinu. Plan dokument (nepraćen u gitu) se čuva.

## Preostali posao / blokade

- Ručna UI provera po planu §7: cela misija u 2D i 3D prikazu, uski ekran,
  tastatura, isključene animacije (serverski tok je pokriven HTTP testovima
  i smoke testom; UI JS je sintaksno proveren i povezan na iste endpointove,
  ali pregled u pregledaču nije izvršen u ovoj sesiji).
- Engine-teški test fajlovi (6) sa stvarnim Stockfishom — pokrenuti u
  pozadini; trajanje >13 min je postojeće ponašanje (dubina 15 po potezu),
  rezultat dopisati po završetku.
- Blokada: git commit-ovanje nemoguće u ovoj sesiji (ovlašćenja). Promene
  su u radnom direktorijumu; plan dokument i svi postojeći podaci očuvani.
- Odložene manje stavke navedene u dnevniku (revizorski pregled).
