# Plan zanimljivijeg učenja u Chess Rocket-u

Datum: 23. novembar 2026.  
Status: predlog implementacije; ovaj dokument ne označava funkcije kao završene.  
Osnova: pregled postojećeg koda i razgovor o Chess.com, Chessable, Aimchess i Chess King pristupima.

## 1. Cilj i prvi rezultat

Napraviti vođenu dnevnu sesiju od približno 10–15 minuta: jedan jasan cilj, kratko objašnjenje, nekoliko poteza koje učenik sam pronalazi, primena i sačuvan rezultat. Po završetku korisnik treba da razume šta je naučio i šta ga čeka sledeći put.

Prva isporuka povezuje **„Današnju misiju”** i **„Pokaži zašto moj potez ne radi”** sa postojećim zadacima, analizom i ponavljanjem grešaka. Početna publika su igrači koji znaju kako se figure kreću, približno 0–1000 Elo. Za potpuno nove igrače prikazati uvod u pravila iz postojećeg kurikuluma pre taktičke misije.

Uspeh se meri samostalnim rešavanjem novih pozicija i ponovljenih grešaka, uz praćenje toga da li su sesije prijatne i dovoljno kratke. Pragovi u ovom dokumentu su početne produktne pretpostavke za proveru, a ne obećanje rasta rejtinga.

## 2. Šta već postoji

| Oblast | Osnova u repozitorijumu | Posao koji ostaje |
|---|---|---|
| Dnevna preporuka | `renderFocusWidget()` u `scripts/dashboard.html`: slabe teme i podsetnik na SRS | Pretvoriti preporuku u konkretnu sesiju sa početkom, koracima i nastavkom |
| Zadaci | Practice, Rush i Streak u dashboard-u; `GET /api/puzzles` | Stabilan izbor zadataka, beleženje pokušaja i povezivanje sa ciljem lekcije |
| Sopstvene greške | `startMistakeTraining()`, `checkTrainerAnswer()` i `GET /api/mistakes` | Ugraditi u dnevni tok, proveriti više dobrih odgovora i objasniti posledice pogrešnog |
| Ponavljanje | `SRSManager` u `scripts/srs.py` i `GET /api/srs` | Ujednačiti format datuma i dodati pouzdano beleženje pregleda iz web sesije |
| Lekcije | `references/curriculum.md`, pedagoške reference i Learn panel | Pretvoriti početne teme u kratke strukturisane interaktivne lekcije |
| Analiza i trener | `scripts/engine.py`, `/api/evaluate-move`, `/api/thinking-coach`, Game Review | Izložiti proverenu varijantu posle pogrešnog poteza i omogućiti ponovno pokušavanje |
| Napredak | `data/progress.json`, MCP `save_session`, lokalni pokazatelji u browser-u | Definisati jedinstven zapis treninga bez dvostrukog brojanja partija |
| Prikaz table | 2D i 3D prikaz, zajedničko usmeravanje poteza | Omogućiti iste korake misije i nagoveštaje u oba prikaza |

Važno otkriveno neslaganje: `SRSManager` zapisuje `next_review` kao ISO datum, dok `_serve_srs_cards()` poredi tu vrednost sa numeričkim `time.time()`. To može izazvati grešku za kartice koje je napravio postojeći SRS. Pre integracije web treninga koristiti zajedničko parsiranje i selekciju dospelih kartica.

Pregledani izvori: [dashboard](../scripts/dashboard.html), [HTTP server](../scripts/dashboard_server.py), [SRS](../scripts/srs.py), [MCP server](../mcp-server/server.py), [kurikulum](../references/curriculum.md), [ranije istraživanje konkurencije](../research/competitor-analysis.md).

## 3. Iskustvo jedne sesije

Primer teme: **„Pronađi nezaštićenu figuru”**. Tekstovi ispod su ilustracije toka; stvarne pozicije i potezi moraju biti provereni.

| Korak | Vreme | Šta korisnik radi |
|---|---|---|
| Današnja misija | Do 30 s | Vidi temu, razlog izbora i približno trajanje; bira „Kreni” ili „Nastavi” |
| Podsetnik | 1–2 min | Rešava najviše dve dospele kartice; bez kartica dobija lak uvodni primer |
| Jedna ideja | 1–2 min | Vidi tablu, najviše nekoliko rečenica i sam odigrava potez |
| Tri izazova | 4–5 min | Rešava osnovni primer, novu sličnu poziciju i sopstvenu grešku kada postoji odgovarajuća |
| Primena | 2–4 min | U proširenoj verziji igra kratku poziciju protiv bota do unapred definisanog cilja |
| Završetak | Do 1 min | Vidi broj samostalnih rešenja, šta treba ponoviti i sledeću preporuku |

Minimalna verzija završava posle tri izazova i sažetka, za približno 8–10 minuta. Mini-partija dolazi u narednoj fazi. Vreme je procena; sesija se ne prekida istekom tajmera.

Svaki korak ima jasan sledeći potez korisnika i mogućnost pauze. Napredak se čuva posle svake potvrđene akcije. Slobodna partija i postojeći režimi zadataka ostaju dostupni izvan dnevne misije.

## 4. Pravila podučavanja

### Nagoveštaji i objašnjenje greške

1. Prikazati poziciju pre objašnjenja i sačekati pokušaj.
2. Prva pomoć postavlja pitanje, npr. „Koja protivnička figura nema odbranu?”
3. Druga pomoć označava relevantnu figuru ili liniju napada.
4. Na zahtev prikazati potez i kratko objašnjenje.
5. Za pogrešan potez omogućiti „Pokaži zašto”: odigrati provereni protivnički odgovor, prikazati posledicu, pa vratiti početnu poziciju za novi pokušaj.

Pratiti prvi pokušaj, broj pomoći i da li je rešenje otkriveno. Rešenje uz pomoć priznaje se kao završena vežba, ali se odvojeno prikazuje od samostalnog uspeha.

Ne odbacivati legalan i jednako dobar potez samo zato što se razlikuje od zapisane SAN sekvence. Za početne lekcije pripremiti proverene prihvatljive odgovore i cilj zadatka; nepredviđene alternative proveravati engine-om. Ako provera nije dostupna, sačuvati pokušaj kao neproveren umesto označavanja kao pogrešnog. U mat-zadacima proveriti i zahtevani broj poteza.

Objašnjenje mora da odgovara legalnoj varijanti i perspektivi igrača. Za MVP koristiti proverene tekstove i šablone. Slobodno AI objašnjenje je kasnije proširenje; sesija mora da radi i bez povezanog jezičkog modela.

### Izbor teme i težine

- Nastaviti nedovršenu misiju pre generisanja nove, osim ako korisnik izabere drugu aktivnost.
- Za novog korisnika ponuditi kratak izbor iskustva i tri nenagrađivana dijagnostička zadatka. Rezultat služi izboru lekcije, bez predstavljanja kao stvarni Elo.
- Kod korisnika sa istorijom prvo razmotriti ponavljajuću grešku u poslednjih deset analiziranih partija, zatim slabiju temu iz vežbi, pa sledeću lekciju kurikuluma.
- Ne proglašavati temu slabom na osnovu jednog pokušaja: početni minimum je pet različitih zadataka ili tri pojave istog problema u partijama. Ako nema dovoljno dokaza, koristiti kurikulum.
- Prednost dati ličnom primeru samo kada odgovara temi i nivou; inače uzeti provereni zadatak iz biblioteke.
- Za ovu sesiju zadržati istu temu. Posle dve uzastopne greške ponuditi lakši primer i dodatno objašnjenje; težinu naredne sesije prilagođavati na osnovu više pokušaja.
- Kao početni signal razmotriti povećanje težine posle najmanje 8 samostalnih uspeha u poslednjih 10 različitih zadataka iste teme. Ne menjati engine Elo na osnovu tog signala.

### Motivacija i napredak

- Prikazivati konkretnu veštinu: „Danas si sam rešio 3 od 4 nove pozicije.”
- Razdvojiti naučenu lekciju, uvežbavanje i zadržano znanje; za poslednje tražiti kasnije samostalno rešavanje i novu sličnu poziciju.
- Postojeće značke, nizove i rekorde koristiti kao dodatak. Propušten dan ne briše naučeno niti sprečava nastavak.
- Rush i Streak ponuditi kao opcioni završni izazov, van osnovne mere savladanosti teme.
- Omogućiti isključivanje zvuka i animacija, čitljive tekstove, tastaturnu navigaciju i objašnjenja koja ne zavise samo od boje.

## 5. Faze implementacije

### Faza 0 — Pouzdana osnova

- [ ] Ujednačiti čitanje `next_review` preko SRS sloja; podržati postojeće ISO vrednosti i eventualne stare numeričke zapise, uz definisan postupak za neispravne kartice.
- [ ] Definisati stabilne identifikatore zadataka, lekcija i pokušaja. Ujednačiti oznake tema između `motif`, kurikuluma i kartica.
- [ ] Utvrditi koje podatke čuvaju browser, HTTP server i MCP; dokumentovati vlasništvo nad svakim zapisom pre izmene.
- [ ] Uvesti verzionisan zapis treninga i zaštitu od ponovljenog beleženja iste akcije.
- [ ] Usaglasiti pragove ocenjivanja poteza sa kodom: postojeći `CLAUDE.md` sadrži različite pragove u tabeli i odeljku o dubini podučavanja.

**Prihvatanje:** stvarna kartica napravljena kroz `SRSManager` može se pročitati i pregledati kroz web tok; ponovno slanje iste akcije ne pomera raspored drugi put. Postojeći podaci i partije se očuvaju.

### Faza 1 — Današnja misija: MVP

- [ ] U postojeći dnevni fokus ugraditi temu, razlog izbora, trajanje i „Kreni/Nastavi”.
- [ ] Napraviti tri kratke lekcije: nezaštićene figure, viljuška i mat u jednom potezu. Svaka ima demonstraciju, tri izazova i odvojenu poziciju za kasniju proveru.
- [ ] Implementirati osnovni tok: podsetnik → objašnjenje → izazovi → sažetak.
- [ ] Uključiti jedan lični primer kada je dostupan i odgovara temi.
- [ ] Sačuvati korak, pokušaje i završetak na serveru; omogućiti nastavak posle osvežavanja stranice ili restarta aplikacije.
- [ ] Sažetak prikazuje samostalna rešenja, pomoć, preporuku i šta je zakazano za ponavljanje.

**Prihvatanje:** nov korisnik bez istorije može završiti misiju, a postojeći dobija smislen izbor iz svojih podataka. Osvežavanje ne menja zadatke niti gubi rezultat. Radi u 2D i 3D prikazu.

### Faza 2 — Objašnjenje posledica i pouzdano ponavljanje

- [ ] Dodati postepene nagoveštaje i „Pokaži zašto moj potez ne radi”.
- [ ] Proveravati alternativne dobre poteze i prikazivati engine varijantu korak po korak.
- [ ] Povezati ishod pokušaja sa postojećim `SRSManager.review_card()`; isti pregled se obrađuje jednom.
- [ ] Početno mapiranje SRS kvaliteta: samostalno tačno = 5; tačno uz malu pomoć = 3; greška pre rešenja = 2; otkriveno rešenje = 1. Preskočen ili neproveren zadatak ne menja raspored. Sve pragove dokumentovati i testirati.
- [ ] Za više odgovora na istoj kartici u jednoj sesiji odvojiti vežbanje od jednog zakazanog SRS pregleda.

**Prihvatanje:** učenik može da vidi konkretnu posledicu greške, vrati poziciju i pokuša ponovo. Pregled uz otkriven odgovor ne računa se kao samostalno usvojeno znanje.

### Faza 3 — Primena i putanja veština

- [ ] Dodati mini-partije iz pozicije sa jasnim ciljem: sačuvaj figuru, iskoristi viljušku ili ostvari zadati mat.
- [ ] Izolovati stanje mini-partije od aktivne slobodne partije; izlazak vraća korisnika bez prepisivanja prethodne igre.
- [ ] Definisati uslov uspeha i ograničenje trajanja po vežbi; kada cilj nije postignut ponuditi analizu i ponovni pokušaj.
- [ ] Povezati postojeću mapu napretka sa rezultatima lekcija i kasnijim proverama.
- [ ] Proširiti kurikulum na vezivanje, mat na poslednjem redu, razvoj figura i osnovne završnice.

**Prihvatanje:** korisnik primenjuje ideju u novoj poziciji i vidi napredak koji potiče iz sačuvanih rezultata. Mini-partije se ne računaju kao pune partije ili stvarni rejting.

### Faza 4 — Protivnici sa stilom i dodatni izazovi

- [ ] Dodati protivnike koji često rano izvode damu, agresivno napadaju ili zanemaruju odbranu figura.
- [ ] Stil realizovati izborom među legalnim engine kandidatima i kontrolisanim scenarijima; definisati granice kvaliteta i uslove u kojima se stil primenjuje.
- [ ] Dati svakom izazovu pedagoški cilj, npr. „Razvij figure dok napadaš prerano izvedenu damu”.
- [ ] Dodati opcioni nedeljni pregled: šta je usvojeno, šta se ponavlja i jedna preporuka.

**Prihvatanje:** stil je prepoznatljiv u skupu probnih pozicija, a savladavanje izazova zahteva primenu veštine. Ovu fazu započeti nakon provere upotrebljivosti prve tri.

## 6. Predložena tehnička organizacija

Ovo su novi predloženi moduli i ugovori, ne opis trenutno dostupnih API-ja.

| Deo | Odgovornost |
|---|---|
| `scripts/learning_sessions.py` | Izbor dnevne misije, prelazi koraka, nastavak i sažetak |
| `scripts/learning_store.py` | Verzionisano čuvanje, validacija identifikatora, zaključavanje i idempotentne akcije |
| `scripts/training_feedback.py` | Provera odgovora, nagoveštaji i varijante koje objašnjavaju grešku |
| `lessons/*.json` | Strukturisani sadržaj početnih lekcija sa proverljivim pozicijama |
| `scripts/dashboard.html` | Prikaz sesije, kontrole i povezivanje sa postojećim prikazima table |
| `scripts/dashboard_server.py` | Tanki HTTP handler-i za zajednički servisni sloj |
| `mcp-server/server.py` | Pozivi istog servisnog sloja ako trener pokreće ili nastavlja misiju kroz MCP |

Za početak zadržati postojeći Python/vanilla JS pristup i JSON skladištenje. Novi JavaScript organizovati kao izdvojen modul unutar postojeće strukture; izdvajanje u poseban fajl zahteva i eksplicitnu rutu za njegovo serviranje. Veliki redizajn frontenda nije zavisnost plana.

### Podaci

- `Lesson`: `id`, `version`, `skill`, preduslovi, cilj, tekst, proverene pozicije, prihvatljivi potezi i nagoveštaji.
- `LearningSession`: `id`, `schema_version`, lokalni datum i vremenska zona, tema, razlog izbora, izabrani zadaci, verzija lekcije, trenutni korak, status i vremenske oznake.
- `Attempt`: jedinstveni `action_id`, sesija/zadatak, početni FEN, potez u UCI formatu, ishod, broj pomoći, broj pokušaja i da li je rešenje otkriveno.
- `SkillProgress`: broj različitih viđenih pozicija, samostalna tačnost, poslednja provera i izvedeni status veštine. Ne mešati ga sa Elo procenom.
- Novi runtime podaci u `data/learning/`; sadržaj lekcija u verzionisanom `lessons/`. Runtime podatke dodati u ignore pravila i ne slati u Git.

Operacije čitanje–izmena–upis zaštititi i između HTTP i MCP procesa. Sam atomarni rename nije dovoljan za sprečavanje izgubljenih paralelnih izmena. Ponovljena akcija vraća postojeći rezultat; stara akcija za prethodni korak ne pomera sesiju. Za prvi obim definisati najviše jednu aktivnu sesiju po lokalnom profilu, uz bezbedno ponašanje u dva taba.

Prilikom migracije sačuvati postojeće `progress.json`, `srs_cards.json` i partije. Browser zapise koristiti za vizuelne postavke; postojeće nepotpune lokalne statistike ne tretirati kao dokaz savladanog gradiva. Trening može biti završen bez `game_id`, pa postojeći MCP `save_session()` ne koristiti direktno za brojanje takvih sesija.

### Predloženi HTTP ugovor

| Operacija | Namena |
|---|---|
| `GET /api/learning/today` | Čita postojeću dnevnu sesiju ili preporuku; ne kreira zapise samim čitanjem |
| `POST /api/learning/start` | Kreira ili vraća postojeću aktivnu sesiju |
| `POST /api/learning/action` | Obrađuje potez, zahtev za pomoć, nastavak, preskakanje ili pauzu uz `action_id` i očekivani korak |
| `GET /api/learning/session?id=…` | Vraća sačuvano stanje i sažetak kada je sesija završena |

Server određuje ishod, napredak i SRS promenu; browser ih prikazuje. Koristiti postojeću validaciju poteza i engine sloj. Za nedostupan Stockfish vratiti jasnu mogućnost ponovnog pokušaja ili nastaviti proverenu lekciju koja ne zahteva novu analizu. Ne prikazivati neizračunate procene kao rezultat.

## 7. Provera i kriterijumi završetka

Automatske provere usmeriti na ponašanje koje nosi rizik:

- Izbor misije sa praznom istorijom, nedovoljno dokaza, odgovarajućom ličnom greškom i nedovršenom sesijom.
- Legalnost svih FEN pozicija i nastavaka; provera cilja zadatka i alternativnih ispravnih odgovora za obe boje.
- ISO i stare numeričke SRS oznake vremena, dospevanje, neispravan zapis i tačno jedno ažuriranje po pregledu.
- Nastavak sesije posle restarta, dupliran zahtev, dva taba, zastarela akcija i prekid tokom čuvanja.
- Lokalni datum i prelazak ponoći: aktivna misija može da se dovrši bez resetovanja i dvostruke nagrade.
- Razdvajanje lične partije od treninga i očuvanje prethodnih podataka pri migraciji.
- Nedostupan engine, nepostojeći zadatak i nedovoljan broj zadataka u izabranoj temi.

Pokrenuti odgovarajuće nove testove i postojeći `uv run pytest -q` za implementacione faze. Ručno proći celu misiju u 2D i 3D, na uskom ekranu i tastaturom, sa isključenim animacijama. Proveriti da tabla, tekst i kontrole ostaju sinhronizovani pri grešci, pomoći i nastavku.

MVP je završen kada korisnik može samostalno da započne i završi jednu od tri lekcije, sačuva rezultat i nastavi prekinutu sesiju, bez gubitka stare partije. Šira verzija je završena kada pouzdano radi i povratak sopstvenoj grešci, odloženo ponavljanje i primena u novoj poziciji.

## 8. Kako proveriti da je zanimljivije

Tokom prvih deset stvarnih sesija lokalno beležiti trajanje, započete/završene sesije, korak prekida, traženu pomoć i samostalna rešenja. Posle sesije ponuditi opcionu ocenu: „Prelako / Taman / Preteško” i „Da li bi sutra ponovio ovakav trening?”.

Pratiti posebno:

- Završene u odnosu na započete sesije i stvarno trajanje.
- Tačnost prvog pokušaja na novim pozicijama iste teme.
- Tačnost kasnijeg ponavljanja sopstvenih grešaka bez pomoći.
- Učestalost istog problema u kasnijim partijama, tek kada postoji dovoljno uporedivih situacija.
- Povratak korisnika kroz nedelju dana, uz subjektivnu ocenu korisnosti.

Deset sesija služi za otkrivanje problema u toku, ne za dokaz statističkog poboljšanja. Ako korisnik najčešće prekida objašnjenja, skratiti ih; ako završava sve, a ne rešava nove primere, promeniti vežbe i proveru razumevanja. Početno bez eksternog servisa za analitiku.

## 9. Redosled isporuke i odložene ideje

Preporučeni mali koraci za pregled: (1) SRS kompatibilnost i podaci, (2) servis sesije i jedna kompletna lekcija kroz UI, (3) još dve lekcije i lični primeri, (4) nagoveštaji i prikaz posledice, (5) veza sa SRS pregledima, (6) mini-partije i napredak, (7) protivnici sa stilom.

Svaki korak treba da ostavi upotrebljivu aplikaciju. Faze 0–1 čine prvu isporuku; faza 2 je sledeći prioritet. Detaljne vremenske procene dati posle usaglašavanja modela podataka u fazi 0.

Za kasnije ostaviti multiplayer takmičenja, globalne rang-liste, avatar prodavnicu, glasovnog trenera, naloge i cloud sinhronizaciju, velike biblioteke otvaranja i generisanje celog kurikuluma pomoću AI-ja. Prednost imaju jasno podučavanje i pouzdano čuvanje napretka.

## 10. Izvori i inspiracija

Izvori su pregledani u razgovoru 23. novembra 2026. Preuzimamo obrasce iskustva; sadržaj lekcija, pozicije i tekstove treba samostalno pripremiti ili koristiti uz odgovarajuću licencu.

- [Chess.com — interaktivne lekcije i putanja učenja](https://support.chess.com/en/articles/8609703-how-do-lessons-work-on-chess-com): osnova za jasan sledeći korak i vežbu posle objašnjenja.
- [Chess.com — režimi zadataka](https://support.chess.com/en/articles/8608686-how-do-puzzles-work-on-chess-com): inspiracija za opcione kratke izazove.
- [Chessable MoveTrainer — raspored ponavljanja](https://support.chess.com/en/articles/10319322-how-does-the-spaced-repetition-scheduling-work): ponavljanje prilagođeno uspehu i greškama.
- [Aimchess](https://aimchess.com/): vežbe iz sopstvenih partija, Retry Mistakes i personalizovan plan.
- [Chess King](https://www.chessking.app/): postepena pomoć, prikaz odgovora koji pobija pogrešan potez i igranje iz zadate pozicije.

Predloženi dnevni tok, pragovi prilagođavanja, faze i tehnički ugovori su odluke za Chess Rocket; nisu tvrdnje da konkurenti koriste identičnu implementaciju.
