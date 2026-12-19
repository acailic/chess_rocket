"""Serbian-language template messages for the live coach.

TemplateVoice converts fact dicts (from coach.py) into message dicts.
All text is in Serbian latin; each message is at most 2 sentences.
"""

from __future__ import annotations

import re

import random as _random_module

# ---------------------------------------------------------------------------
# Serbian piece-name helper (public — tested)
# ---------------------------------------------------------------------------

_SRB_NOM: dict[str, str] = {
    "pawn": "pešak",
    "knight": "skakač",
    "bishop": "lovac",
    "rook": "top",
    "queen": "dama",
    "king": "kralj",
}

_SRB_ACC: dict[str, str] = {
    "pawn": "pešaka",
    "knight": "skakača",
    "bishop": "lovca",
    "rook": "top",          # masculine inanimate: acc = nom
    "queen": "damu",
    "king": "kralja",
}

# "tvog/tvoj/tvoju X" in accusative — used in attack/threat descriptions
_SRB_POSS_ACC: dict[str, str] = {
    "pawn": "tvog pešaka",
    "knight": "tvog skakača",
    "bishop": "tvog lovca",
    "rook": "tvoj top",
    "queen": "tvoju damu",
    "king": "tvog kralja",
}

# nominative phrase + gender-agreement for "je napadnut/a"
_SRB_THREAT_PHRASE: dict[str, tuple[str, str]] = {
    "pawn":   ("tvoj pešak",  "je napadnut"),
    "knight": ("tvoj skakač", "je napadnut"),
    "bishop": ("tvoj lovac",  "je napadnut"),
    "rook":   ("tvoj top",    "je napadnut"),
    "queen":  ("tvoja dama",  "je napadnuta"),
    "king":   ("tvoj kralj",  "je napadnut"),
}


def srb_piece(eng_name: str, case: str) -> str:
    """Convert an English piece name to Serbian.

    Args:
        eng_name: English piece name ("pawn", "knight", "bishop", "rook",
                  "queen", "king").
        case: "nom" (nominative), "acc" (accusative), or "poss_acc"
              (possessive accusative, e.g. "tvog skakača").

    Returns:
        Serbian piece name string; falls back to *eng_name* if unknown.
    """
    if case == "nom":
        return _SRB_NOM.get(eng_name, eng_name)
    if case == "acc":
        return _SRB_ACC.get(eng_name, eng_name)
    if case == "poss_acc":
        return _SRB_POSS_ACC.get(eng_name, eng_name)
    return eng_name


# ---------------------------------------------------------------------------
# Template banks
# ---------------------------------------------------------------------------

# engine_move: no threat  (info/normal)
_ENGINE_MOVE_TEMPLATES: dict[str, list[str]] = {
    # regular wording
    "default": [
        "Protivnik je povukao {san}.",
        "Protivnik igra {san}.",
        "Potez protivnika: {san}.",
    ],
    "default_capture": [
        "Protivnik uzima {san}.",
        "Protivnik je uzeo figuru — {san}.",
    ],
    "default_check": [
        "Protivnik daje šah sa {san}! Zaštiti kralja.",
        "{san} — šah! Reaguj odmah.",
    ],
    "default_castle": [
        "Protivnik se rokirao ({san}) — kralj je na sigurnom.",
        "{san} — protivnik se rokirao.",
    ],
    "default_develops": [
        "Protivnik razvija figuru: {san}.",
        "{san} — protivnik uvodi figuru u igru.",
    ],
    # beginner (<600)
    "beginner": [
        "Protivnik je odigrao {san}.",
        "Protivnik je povukao {san}.",
    ],
    "beginner_capture": [
        "Protivnik uzima tvoju figuru ({san})!",
        "{san} — protivnik je uzeo figuru.",
    ],
    "beginner_check": [
        "Pazi — tvoj kralj je u šahu ({san})! Moraš ga zaštititi.",
        "Šah! ({san}) Pomeri kralja ili ga zakloni.",
    ],
    "beginner_castle": [
        "Protivnik je sklonio kralja ({san}).",
        "{san} — protivnik je stavio kralja na sigurno.",
    ],
    "beginner_develops": [
        "Protivnik je izveo figuru u igru: {san}.",
        "{san} — protivnik aktivira figuru.",
    ],
}

# engine_move: has threat  (question/high)
_ENGINE_THREAT_QUESTION = [
    "Šta ti sada preti?",
    "Pažljivo — da li ti nešto preti?",
    "Pre nego što potegneš, šta preti?",
]

# before_move messages — fixed per spec (never names a move)
_BEFORE_ONLY_MOVE = "Pažljivo — ovde postoji samo jedan dobar potez."
_BEFORE_OPPORTUNITY = "Imaš priliku! Pogledaj šahove, uzimanja i pretnje."

# after_move: blunder/mistake  (teach/high)
_AFTER_BLUNDER = [
    "Ovaj potez ({san}) je greška. {best_move} je bilo bolje.",
    "Ups — {san} nije dobro. Pokušaj {best_move} sledećeg puta.",
]
_AFTER_MISTAKE = [
    "Potez {san} gubi materijal. Bolje je bilo {best_move}.",
    "{san} je slabiji potez — {best_move} je preciznije.",
]
_AFTER_ALLOWS_MATE = [
    "Posle {san} protivnik ima mat! Bolje je bilo {best_move}.",
    "Pažnja — ovaj potez dozvoljava mat. Bolje je bilo {best_move}.",
]

# after_move: inaccuracy  (warn/normal)
_AFTER_INACCURACY = [
    "{san} je solidno, ali {best_move} je preciznije.",
    "Moglo je i bolje — {best_move} je bio jači potez.",
]

# after_move: best/great/good  (praise or info / low)
_AFTER_GOOD_REGULAR = [
    "Dobar potez! Nastavi ovako.",
    "Solidno — proveri šta protivnik planira.",
    "Dobra igra. Prati svaku figuru protivnika.",
]
_AFTER_GOOD_DEVELOPS = [
    "Dobro — razvoj figure je uvek koristan.",
    "Odličan razvoj! Teži ka rokadi.",
]
_AFTER_GOOD_CENTER = [
    "Kontrolišeš centar — to je ključ dobre partije.",
    "Centar je tvoj! Nastavi sa razvojem.",
]
_AFTER_BEST = [
    "Odličan potez!",
    "Bravo — to je bio pravi izbor.",
    "Savršeno odigrano.",
]

# beginner variants for after_move praise
_AFTER_GOOD_BEGINNER = [
    "Dobro! Uvek gledaj da li su tvoje figure bezbedne.",
    "Napred! Pre sledećeg poteza proveri ima li opasnosti.",
]
_AFTER_BEST_BEGINNER = [
    "Sjajno! To je bio pravi potez.",
    "Odlično — napravio si dobar izbor.",
]

# phase remarks
_PHASE_NOT_CASTLED = [
    "Nisi se rokirao — pokušaj zaštititi kralja dok ne bude kasno.",
    "Kralj ti je još uvek u centru. Rokada bi ga sklonila na sigurno.",
]
_PHASE_NOT_CASTLED_BEGINNER = [
    "Tvoj kralj je i dalje na sredini table. Pomeri kralja na sigurno mesto (rokada).",
    "Pazi — rokada štiti kralja. Pokušaj je izvesti što pre.",
]
_PHASE_QUEEN_EARLY = [
    "Dama ti je izašla prerano — protivnik je može napasti i dobiti tempo.",
    "Rana aktivacija dame može biti opasna. Razvij prvo lake figure.",
]
_PHASE_QUEEN_EARLY_BEGINNER = [
    "Tvoja dama je izašla rano. Protivnik je može goniti i jačati se.",
    "Pazi na damu — bolje je prvo izvesti skakače i lovce.",
]
_PHASE_UNDEVELOPED = [
    "Imaš nerazvijene figure — aktiviraj ih pre nego što počneš napad.",
    "Mnoge tvoje figure su još na početnim poljima. Razvij ih što pre.",
]
_PHASE_UNDEVELOPED_BEGINNER = [
    "Tvoje figure ne učestvuju u igri. Izvedi ih u centar table.",
    "Pomeri skakače i lovce — figure koje stoje ne pomažu.",
]

# summary
_SUMMARY_WIN = [
    "Čestitam na pobedi!",
    "Odlična partija — pobedio si.",
]
_SUMMARY_LOSS = [
    "Ovog puta nisi pobedio, ali svaka partija je lekcija.",
    "Poraz je deo procesa — analiziraj greške.",
]
_SUMMARY_DRAW = [
    "Remi — solidna partija.",
    "Remizovao si.",
]

_SUMMARY_FOCUS = {
    "blunder_check": " Obrati pažnju na grube greške.",
    "threats": " Radi na prepoznavanju pretnji.",
    "keep_going": " Nastavi ovako — igraš solidno.",
}


# ---------------------------------------------------------------------------
# TemplateVoice
# ---------------------------------------------------------------------------


class TemplateVoice:
    """Converts chess facts into Serbian-language coach messages.

    Args:
        elo: Player's estimated Elo (adjusts wording complexity).
        seed: Random seed for reproducible template choice (None = random).
    """

    def __init__(self, elo: int = 400, seed: int | None = None) -> None:
        self.elo = elo
        self._rng = _random_module.Random(seed)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _pick(self, templates: list[str]) -> str:
        return self._rng.choice(templates)

    def _is_beginner(self) -> bool:
        return self.elo < 600

    def _msg(
        self,
        moment: str,
        ply: int,
        type_: str,
        priority: str,
        text: str,
        actions: list[str] | None = None,
        reveal: str | None = None,
    ) -> dict:
        return {
            "id": f"{moment}-{ply}",
            "moment": moment,
            "ply": ply,
            "type": type_,
            "priority": priority,
            "text": text,
            "actions": actions or [],
            "reveal": reveal,
        }

    # ------------------------------------------------------------------
    # Public methods
    # ------------------------------------------------------------------

    def engine_move(
        self, facts: dict, threat: dict | None, ply: int
    ) -> dict:
        """Message about the engine's last move.

        Returns a question (high) when there is a threat, otherwise info
        (normal) describing what the move does.
        """
        has_threat = bool(threat and threat.get("has_threat"))

        if has_threat:
            san = facts.get("san", "")
            question = self._pick(_ENGINE_THREAT_QUESTION)
            text = f"Protivnik je igrao {san}. {question}" if san else question
            reveal = self._threat_reveal(threat)  # type: ignore[arg-type]
            return self._msg("engine_move", ply, "question", "high", text, reveal=reveal)

        # No threat: describe what the engine did
        text = self._describe_engine_move(facts)
        return self._msg("engine_move", ply, "info", "normal", text)

    def before_move(self, critical: dict | None, ply: int) -> dict | None:
        """Optional warning/question before the player moves.

        Returns None when there is no critical moment.
        Never names the best move.
        """
        if critical is None:
            return None
        kind = critical.get("kind")
        if kind == "only_move":
            return self._msg(
                "before_move", ply, "warn", "high",
                _BEFORE_ONLY_MOVE,
                actions=["hint"],
            )
        if kind == "opportunity":
            return self._msg(
                "before_move", ply, "question", "high",
                _BEFORE_OPPORTUNITY,
                actions=["hint"],
            )
        return None

    def after_move(
        self,
        facts: dict,
        annotation: dict | None,
        ply: int,
        last_low_ply: int | None,
    ) -> dict | None:
        """Message after the player's move.

        For good moves, enforces cadence: at most one low-priority message
        every 6 plies (3 player moves).
        """
        classification = (annotation or {}).get("classification", "best")
        best_move = (annotation or {}).get("best_move")

        if classification in ("blunder", "mistake"):
            text = self._after_bad_move_text(facts, classification, best_move)
            return self._msg(
                "after_move", ply, "teach", "high", text, actions=["undo"]
            )

        if classification == "inaccuracy":
            text = self._after_inaccuracy_text(facts, best_move)
            return self._msg("after_move", ply, "warn", "normal", text)

        # best / great / good — low priority, cadence gate
        if last_low_ply is not None and ply - last_low_ply < 6:
            return None

        text = self._after_good_text(facts, classification)
        type_ = "praise" if classification in ("best", "great") else "info"
        return self._msg("after_move", ply, type_, "low", text)

    def phase(self, code: str, ply: int) -> dict:
        """Game-phase remark message."""
        text = self._phase_text(code)
        return self._msg("phase", ply, "teach", "normal", text)

    def summary(self, summary: dict, ply: int) -> dict:
        """End-of-game summary message."""
        text = self._summary_text(summary)
        return self._msg("summary", ply, "info", "normal", text)

    # ------------------------------------------------------------------
    # Text generators
    # ------------------------------------------------------------------

    def _describe_engine_move(self, facts: dict) -> str:
        san = facts.get("san", "?")
        beginner = self._is_beginner()

        # Highest priority: check and castle always get specific text
        if facts.get("is_check"):
            pool = _ENGINE_MOVE_TEMPLATES["beginner_check" if beginner else "default_check"]
            return self._pick(pool).format(san=san)

        if facts.get("is_castle"):
            pool = _ENGINE_MOVE_TEMPLATES["beginner_castle" if beginner else "default_castle"]
            return self._pick(pool).format(san=san)

        if facts.get("is_capture") and facts.get("captured"):
            sq = re.sub(r"[+#]|=[QRBN]", "", san)[-2:]
            return (
                f"Protivnik je igrao {san} i uzeo "
                f"{srb_piece(facts['captured'], 'poss_acc')} na {sq}."
            )

        if facts.get("is_capture"):
            pool = _ENGINE_MOVE_TEMPLATES["beginner_capture" if beginner else "default_capture"]
            return self._pick(pool).format(san=san)

        # Attack on player's piece: name it specifically
        attacks = facts.get("attacks") or []
        if attacks:
            a = attacks[0]
            poss_acc = srb_piece(a["piece"], "poss_acc")
            return f"Protivnik je igrao {san} i napada {poss_acc} na {a['square']}."

        if facts.get("develops"):
            pool = _ENGINE_MOVE_TEMPLATES["beginner_develops" if beginner else "default_develops"]
            return self._pick(pool).format(san=san)

        # Generic fallback
        pool = _ENGINE_MOVE_TEMPLATES["beginner" if beginner else "default"]
        return self._pick(pool).format(san=san)

    def _threat_reveal(self, threat: dict) -> str:
        """Serbian explanation of the threat."""
        is_mate = threat.get("mate_threat", False)
        targets = threat.get("target_squares", [])
        sans = threat.get("threat_moves_san", [])
        # target_piece is enriched externally (e.g. in dashboard_server.py)
        target_piece = threat.get("target_piece")

        san = sans[0] if sans else "?"

        if is_mate:
            return f"Preti mat: {san}."

        if target_piece and targets:
            phrase, napadnut = _SRB_THREAT_PHRASE.get(
                target_piece, ("tvoja figura", "je napadnuta")
            )
            return f"Preti {san} — {phrase} na {targets[0]} {napadnut}."

        if targets and sans:
            sq = targets[0]
            return f"Preti {san} — figura na {sq} je napadnuta."

        expl = threat.get("explanation", "")
        return expl if expl else "Pazi na pretnju protivnika."

    def _after_bad_move_text(
        self, facts: dict, classification: str, best_move: str | None
    ) -> str:
        san = facts.get("san", "?")
        bm = best_move or "jači potez"

        # Specific reasons — always append best_move
        if facts.get("allows_mate"):
            return self._pick(_AFTER_ALLOWS_MATE).format(san=san, best_move=bm)

        if facts.get("hangs"):
            hang = facts["hangs"][0]
            sq = hang["square"]
            if hang.get("new", True):
                piece_srb = srb_piece(hang["piece"], "acc")
                text = f"{san} ostavlja {piece_srb} na {sq} bez zaštite."
            else:
                piece_srb = srb_piece(hang["piece"], "nom")
                text = f"{san} ne rešava problem: {piece_srb} na {sq} je i dalje bez zaštite."
            text += f" Bolje je bilo {bm}."
            return text

        # Generic bad move text
        pool = _AFTER_BLUNDER if classification == "blunder" else _AFTER_MISTAKE
        return self._pick(pool).format(san=san, best_move=bm)

    def _after_inaccuracy_text(self, facts: dict, best_move: str | None) -> str:
        san = facts.get("san", "?")
        bm = best_move or "jači potez"
        return self._pick(_AFTER_INACCURACY).format(san=san, best_move=bm)

    def _after_good_text(self, facts: dict, classification: str) -> str:
        beginner = self._is_beginner()

        if classification in ("best", "great"):
            reason = self._good_move_reason(facts)
            if reason:
                return f"{self._pick(['Odlično!', 'Sjajno!', 'Tačno tako!'])} {reason}"
            pool = _AFTER_BEST_BEGINNER if beginner else _AFTER_BEST
            return self._pick(pool)

        if facts.get("develops"):
            pool = _AFTER_GOOD_DEVELOPS
        elif facts.get("center"):
            pool = _AFTER_GOOD_CENTER
        else:
            pool = _AFTER_GOOD_BEGINNER if beginner else _AFTER_GOOD_REGULAR

        return self._pick(pool)

    def _good_move_reason(self, facts: dict) -> str | None:
        """One concrete sentence saying what a good move did, or None."""
        if facts.get("is_castle"):
            return "Rokirao si — kralj je na sigurnom."
        if facts.get("is_capture") and facts.get("captured"):
            return f"Uzeo si {srb_piece(facts['captured'], 'acc')}."
        attacks = facts.get("attacks") or []
        if attacks:
            a = attacks[0]
            return f"Napadaš {srb_piece(a['piece'], 'acc')} na {a['square']}."
        if facts.get("develops"):
            return f"Izveo si {srb_piece(facts.get('piece', ''), 'acc')} u igru."
        if facts.get("center"):
            return "Kontrolišeš centar."
        return None

    def _phase_text(self, code: str) -> str:
        beginner = self._is_beginner()
        mapping: dict[str, tuple[list[str], list[str]]] = {
            "not_castled": (_PHASE_NOT_CASTLED_BEGINNER, _PHASE_NOT_CASTLED),
            "queen_early": (_PHASE_QUEEN_EARLY_BEGINNER, _PHASE_QUEEN_EARLY),
            "undeveloped": (_PHASE_UNDEVELOPED_BEGINNER, _PHASE_UNDEVELOPED),
        }
        pools = mapping.get(code, (["Obrati pažnju na razvoj."], ["Obrati pažnju na razvoj."]))
        pool = pools[0] if beginner else pools[1]
        return self._pick(pool)

    def _summary_text(self, summary: dict) -> str:
        outcome = summary.get("outcome", "draw")
        if outcome == "win":
            base = self._pick(_SUMMARY_WIN)
        elif outcome == "loss":
            base = self._pick(_SUMMARY_LOSS)
        else:
            base = self._pick(_SUMMARY_DRAW)

        focus = summary.get("focus", "keep_going")
        suffix = _SUMMARY_FOCUS.get(focus, "")
        return base + suffix
