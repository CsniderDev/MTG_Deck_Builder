"""What each card does for the deck, and the deck-shape targets built on it.

Roles come from rules text, so every card counts - including the EDHREC and theme
cards that no role search found - and a card that does two jobs counts for both:
Solemn Simulacrum is ramp *and* card draw, which frees a slot for the deck's theme.

Targets follow common Commander guidance (MTG Agents' deck-building guide, EDHREC's
"The Art of Balance"): 36-38 lands, ~10 ramp, 8-10 draw, 8-10 interaction (targeted
removal, 2-3 board wipes, a little protection), a handful of finishers and 25-35
cards for the strategy. Land count follows 28 + 2 x colors + average mana value, with
the average kept around 2.5-3.5 (under 3 at High-Power and up). The commander's own
abilities and the bracket shift the numbers.

No imports from the other service modules: ``card_pool`` and ``deck_builder`` use it.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from ..constants import takes_extra_turn

# The jobs a deck has slot targets for, in fill priority order.
JOB_ROLES = ("ramp", "draw", "removal", "wipe", "protection", "finisher")
JOB_LABELS = {
    "ramp": "ramp",
    "draw": "card draw",
    "removal": "removal",
    "wipe": "board wipes",
    "protection": "protection",
    "finisher": "finishers",
}

MIN_LANDS = 35  # the app's land floor (see land_base._MIN_LANDS)
MAX_LANDS = 40
# Cards left for the theme after the role targets, at minimum.
MIN_THEME_SLOTS = 20

_REMINDER_RE = re.compile(r"\([^)]*\)")
_NUM = r"(?:a|an|one|two|three|four|five|six|seven|x|\d+|that many|any number of)"

_RAMP_RES = [
    re.compile(r"\badd (?:\{[^}]+\}|one|two|three|x|that much|an amount of|mana)", re.I),
    re.compile(r"search your library for [^.]*\bland cards?\b[^.]*onto the battlefield", re.I),
    re.compile(
        r"search your library for [^.]*\b(?:forest|plains|island|swamp|mountain)\b[^.]*onto the battlefield",
        re.I,
    ),
    re.compile(r"put (?:a|an|up to \w+) (?:basic )?land cards? from your hand onto the battlefield", re.I),
    re.compile(r"create[^.]*\btreasure tokens?\b", re.I),
    re.compile(r"you may play (?:an|two) additional lands?", re.I),
]
_DRAW_RE = re.compile(rf"\bdraws? (?:{_NUM}|cards equal to) (?:additional )?cards?\b|\bdraw cards equal to\b", re.I)
_DRAW_OTHER_RES = [
    re.compile(r"exile the top [^.]*\.\s*(?:until [^.]*,\s*)?you may (?:play|cast)", re.I),  # impulse draw
    re.compile(r"\binvestigate\b|create[^.]*\bclue tokens?\b", re.I),
    re.compile(r"look at the top \w+ cards[^.]*put (?:one|two|three|\w+|any number) of them into your hand", re.I),
]
_PERMANENT = r"(?:creature|artifact|enchantment|planeswalker|permanent|battle)s?"
_REMOVAL_RES = [
    re.compile(
        rf"\b(?:destroy|exile) (?:up to (?:one|two|three|\w+) )?(?:other )?(?:another )?target (?:[\w-]+,? ){{0,4}}?{_PERMANENT}\b",
        re.I,
    ),
    re.compile(
        rf"return (?:up to \w+ )?(?:another )?target (?:[\w-]+ ){{0,3}}?{_PERMANENT}[^.]*to (?:its|their) owners?'? hands?",
        re.I,
    ),
    re.compile(r"\bowner of target (?:[\w-]+ ){0,3}?permanent shuffles", re.I),  # Chaos Warp
    re.compile(rf"put (?:up to \w+ )?target (?:[\w-]+ ){{0,3}}?{_PERMANENT}[^.]*owner's library", re.I),
    re.compile(r"\bcounter target (?:[\w-]+ ){0,2}?spell", re.I),
    re.compile(
        r"deals? [^.]*?damage[^.]*? to (?:any (?:other )?target|(?:up to \w+ )?(?:another )?target "
        r"(?:[\w-]+ ){0,2}?(?:creature|planeswalker|permanent|battle))",
        re.I,
    ),
    re.compile(r"target[^.]*\bgets -(?:\d+|x)/-(?:\d+|x)", re.I),
    re.compile(r"\bfights? (?:up to one )?(?:another )?target", re.I),
    re.compile(
        rf"(?:each opponent|target (?:player|opponent)) sacrifices (?:a|an|one|two|\w+) (?:[\w-]+ )?{_PERMANENT}",
        re.I,
    ),
    re.compile(r"\bgain control of target", re.I),
]
_WIPE_RES = [
    re.compile(
        r"\b(?:destroy|exile) all (?:other )?(?:[\w-]+,? ){0,4}?(?:creatures|permanents|artifacts|enchantments|planeswalkers)\b",
        re.I,
    ),
    re.compile(r"\ball (?:other )?(?:[\w-]+ )?creatures get -(?:\d+|x)/-(?:\d+|x)", re.I),
    re.compile(r"deals? (?:\d+|x) damage to each (?:other )?(?:[\w-]+ )?creature", re.I),
    re.compile(
        r"\b(?:return|put|shuffle) all (?:other )?(?:[\w-]+ ){0,3}?(?:creatures|permanents)\b[^.]*\bowners?'? (?:hands?|librar)",
        re.I,
    ),
    re.compile(r"\bsacrifices? all (?:[\w-]+ )?(?:creatures|permanents)\b", re.I),
]
_ONE_SIDED_RE = re.compile(
    r"you don't control|your opponents control|an opponent controls|each opponent sacrifices", re.I
)
_PROTECT_KEYWORDS = r"(?:hexproof|indestructible|shroud|protection|ward)"
_PROTECTION_RES = [
    re.compile(
        rf"(?:creatures|permanents|artifacts|planeswalkers) you control (?:gain|have|get [^.]*? and gain) [\w ,]*?{_PROTECT_KEYWORDS}",
        re.I,
    ),
    re.compile(
        rf"target (?:[\w-]+ )?(?:creature|permanent|artifact|commander)s? you (?:control|own) (?:gains?|has|gets [^.]*? and gains?) [\w ,]*?{_PROTECT_KEYWORDS}",
        re.I,
    ),
    re.compile(rf"equipped creature (?:has|gets [^.]*? and has) [\w ,]*?{_PROTECT_KEYWORDS}", re.I),
    re.compile(r"\bphases? out\b", re.I),
]
# What a finisher does. Damage and life loss only count when they can end a 40-life,
# multiplayer game (see ``_ability_finishes``): Boltwave's 3 damage once does not.
_OVERRUN_RE = re.compile(
    r"creatures you control (?:gain [\w ]+ and )?get \+(\d+|x)/\+(?:\d+|x)[^.]*until end of turn"
    r"|until end of turn, creatures you control (?:gain [\w ]+ and )?get \+(\d+|x)",
    re.I,
)
_ALWAYS_FINISHES_RES = [
    re.compile(r"creatures you control (?:gain|have) double strike", re.I),
    re.compile(r"\badditional combat phase\b", re.I),
    re.compile(r"\byou win the game\b|\beach opponent loses the game\b", re.I),
]
_BURN_RE = re.compile(
    r"\beach opponent loses (\d+|x|that much|life equal)|deals? ([^.]*?)damage to each opponent", re.I
)
# Amounts that grow with the game: X, "equal to the number of...", "that much", "for each".
_SCALES_RE = re.compile(r"\bx\b|\bequal to\b|\bthat much\b|\bfor each\b|\bthe number of\b|\btwice\b|\bdouble\b", re.I)
# One hit this big matters at 40 life.
BIG_FIXED_HIT = 10
# Smallest fixed +N/+N team pump that counts as an overrun.
MIN_OVERRUN = 2
_TRIGGER_RE = re.compile(r"\bwhenever ([^,]+),", re.I)
# Triggers on the card itself ("whenever you tap this creature", "whenever enchanted
# creature attacks") fire about once a turn.
_SELF_TRIGGER_RE = re.compile(r"\b(?:this|enchanted|equipped)\b", re.I)
# Triggers on events a deck repeats many times a turn: creatures dying or entering,
# tokens, spells cast.
_MANY_EVENTS_RE = re.compile(
    r"\b(?:a|an|another|one or more|each)\b|\byou (?:cast|sacrifice|create|gain|draw|discard|attack)\b",
    re.I,
)
_DIGITS_RE = re.compile(r"\d+")


def _ability_finishes(ability: str) -> Optional[re.Match]:
    """The part of one ability that can end a game, or None.

    Damage or life loss to each opponent counts when the amount scales (X, "equal
    to", "for each", "that much"), is at least ``BIG_FIXED_HIT``, or is a trigger
    on events the deck repeats (a creature dying, a token entering, a spell cast) -
    not a fixed one-shot (Boltwave, Grab the Prize) or a once-a-turn ping (Zhur-Taa
    Druid tapping itself, Klothys' upkeep trigger).
    """
    for regex in _ALWAYS_FINISHES_RES:
        match = regex.search(ability)
        if match:
            return match
    overrun = _OVERRUN_RE.search(ability)
    if overrun:
        amount = (overrun.group(1) or overrun.group(2) or "").lower()
        if amount == "x" or _SCALES_RE.search(ability) or (amount.isdigit() and int(amount) >= MIN_OVERRUN):
            return overrun
    burn = _BURN_RE.search(ability)
    if not burn:
        return None
    # The amount is set in the damage sentence or before it ("Repeat the following X
    # times. Each opponent loses 3 life"), never after ("You gain life equal to the
    # damage dealt this way" doesn't make Creeping Bloodsucker's 1 damage scale).
    sentence_end = ability.find(".", burn.end())
    if _SCALES_RE.search(ability[: sentence_end if sentence_end >= 0 else len(ability)]):
        return burn
    amounts = [int(n) for n in _DIGITS_RE.findall(burn.group(0))]
    if amounts and max(amounts) >= BIG_FIXED_HIT:
        return burn
    trigger = _TRIGGER_RE.search(ability[: burn.start()])
    if trigger and not _SELF_TRIGGER_RE.search(trigger.group(1)) and _MANY_EVENTS_RE.search(trigger.group(1)):
        return burn
    return None


def _abilities(oracle_text: Optional[str]) -> list[str]:
    """Rules text split into abilities (lines; both faces of a double-faced card)."""
    raw = _REMINDER_RE.sub("", oracle_text or "")
    return [" ".join(part.split()) for line in raw.split("\n") for part in line.split(" // ") if part.strip()]


def chip_damage_only(oracle_text: Optional[str]) -> bool:
    """Damage or life loss to each opponent that can't end a game (Boltwave, Zhur-Taa Druid)."""
    return not finishes_games(oracle_text) and any(_BURN_RE.search(a) for a in _abilities(oracle_text))


def finishes_games(oracle_text: Optional[str]) -> bool:
    """Whether any ability can end the game (see ``_ability_finishes``); extra turns count."""
    return any(_ability_finishes(ability) for ability in _abilities(oracle_text)) or takes_extra_turn(
        _clean(oracle_text or "")
    )


def _clean(text: str) -> str:
    return " ".join(_REMINDER_RE.sub("", text or "").split())


def _draws(text: str) -> bool:
    for match in _DRAW_RE.finditer(text):
        before = text[max(0, match.start() - 30):match.start()].lower()
        # "whenever an opponent draws", "each player draws", "if you would draw"
        if any(word in before for word in ("opponent", "player", "would ")):
            continue
        return True
    return any(regex.search(text) for regex in _DRAW_OTHER_RES)


def card_jobs(oracle_text: Optional[str], type_line: Optional[str] = "") -> set[str]:
    """The jobs a card does, read from its rules text (lands do none)."""
    front_type = (type_line or "").split("//")[0]
    if "Land" in front_type:
        return set()
    text = _clean(oracle_text or "")
    if not text:
        return set()
    jobs: set[str] = set()
    if any(regex.search(text) for regex in _RAMP_RES):
        jobs.add("ramp")
    if _draws(text):
        jobs.add("draw")
    if any(regex.search(text) for regex in _WIPE_RES):
        jobs.add("wipe")
    if any(regex.search(text) for regex in _REMOVAL_RES):
        jobs.add("removal")
    if any(regex.search(text) for regex in _PROTECTION_RES):
        jobs.add("protection")
    if finishes_games(oracle_text):
        jobs.add("finisher")
    return jobs


# What a finisher runs on, and how much of it the rest of the deck must supply. A
# finisher without its fuel is a famous card doing nothing (Craterhoof Behemoth in a
# 20-creature Saga deck, Simic Ascendancy with three +1/+1 counter cards).
WIDE_BOARD = 25
_TOKEN_MAKER_RE = re.compile(r"\bcreate\b[^.]*?(?:\d+/\d+|creature tok)", re.I)
# "Sacrifice a creature: ..." (Viscera Seer, Ashnod's Altar).
_SAC_OUTLET_RE = re.compile(
    r"\bsacrifice (?:a|an|another|one or more|any number of) (?:other )?(?:nontoken )?"
    r"(?:creature|token|artifact or creature|creature or artifact)s?(?: you control)?[^.:]{0,20}:",
    re.I,
)
_COUNTER_SOURCE_RE = re.compile(r"\+1/\+1 counter", re.I)
_LIFEGAIN_RE = re.compile(r"\byou gain (?:\d+|x|that much|life)|\bgain (?:\d+|x) life|\blifelink\b", re.I)


@dataclass(frozen=True)
class Fuel:
    """Something a finisher needs from the rest of the deck."""

    need: str  # shown as a pool tag: "needs Sagas"
    what: str  # what is counted: "Sagas"
    minimum: int = 0
    supplies: Optional[Callable[[str, str], bool]] = None  # (rules text, type line)
    max_colors: Optional[int] = None  # devotion: a deck of few colors


def _front(type_line: str) -> str:
    return (type_line or "").split("//")[0]


def _is_board(text: str, type_line: str) -> bool:
    return "Creature" in _front(type_line) or bool(_TOKEN_MAKER_RE.search(text))


def _of_type(*types: str) -> Callable[[str, str], bool]:
    return lambda text, type_line: any(t in _front(type_line) for t in types)


WIDE = Fuel("needs a wide board", "creatures and creature-token makers", WIDE_BOARD, _is_board)
SAC_OUTLETS = Fuel(
    "needs a sacrifice engine", "sacrifice outlets", 2, lambda text, _t: bool(_SAC_OUTLET_RE.search(text))
)
DEVOTION = Fuel("needs heavy devotion", "colors", max_colors=2)
SAGAS = Fuel("needs Sagas", "Sagas", 10, _of_type("Saga"))
COUNTERS = Fuel(
    "needs +1/+1 counters", "cards that put +1/+1 counters", 12,
    lambda text, _t: bool(_COUNTER_SOURCE_RE.search(text)),
)
LIFEGAIN = Fuel("needs life gain", "life-gain cards", 10, lambda text, _t: bool(_LIFEGAIN_RE.search(text)))
SPELLS = Fuel("needs instants and sorceries", "instants and sorceries", 20, _of_type("Instant", "Sorcery"))
ENCHANTMENTS = Fuel("needs enchantments", "enchantments", 15, _of_type("Enchantment"))
ARTIFACTS = Fuel("needs artifacts", "artifacts", 15, _of_type("Artifact"))
CREATURES = Fuel("needs creatures", "creatures", WIDE_BOARD, _of_type("Creature"))

# (pattern in the finisher's rules text, the fuels it implies), first match per fuel.
_FUEL_RULES: tuple[tuple[re.Pattern[str], tuple[Fuel, ...]], ...] = (
    (
        re.compile(
            r"creatures you control (?:gain [\w ]+ and )?get \+"
            r"|until end of turn, creatures you control (?:gain [\w ]+ and )?get \+"
            r"|creatures you control (?:gain|have) double strike"
            r"|for each creature you control|number of creatures you control"
            r"|sacrifice (?:ten|seven|five|\d+) nonland permanents"
            r"|whenever (?:a|another|one or more)(?: other)?(?: nontoken)? creatures? (?:you control )?enters?",
            re.I,
        ),
        (WIDE,),
    ),
    (
        re.compile(
            r"whenever [^.]*?\b(?:a|another|one or more)(?: other)?(?: nontoken)? creatures?"
            r"(?: or artifacts?)?(?: you control)? (?:dies|die|(?:is|are) put into a graveyard)"
            r"|whenever you (?:create or )?sacrifice (?:a |another )?(?:creature|token)",
            re.I,
        ),
        (SAC_OUTLETS, WIDE),
    ),
    # Devotion as the size of a drain (Gray Merchant), not Thassa's Oracle's combo check.
    (re.compile(r"(?:loses?|damage)[^.]*\bdevotion to\b|\bdevotion to\b[^.]*(?:loses?|damage)", re.I), (DEVOTION,)),
    (re.compile(r"\bsagas?\b|\bfinal chapter\b|\blore counters?\b", re.I), (SAGAS,)),
    (re.compile(r"\+1/\+1 counters? (?:is|are) put on|whenever [^.]*\+1/\+1 counters?", re.I), (COUNTERS,)),
    (re.compile(r"whenever you gain life", re.I), (LIFEGAIN,)),
    (re.compile(r"whenever you cast [^.]*?\b(?:instant|sorcery)\b", re.I), (SPELLS,)),
    (
        re.compile(
            r"whenever you cast [^.]*?\benchantment spell|whenever (?:an?|another) enchantment"
            r"(?: you control)? enters|\bconstellation\b",
            re.I,
        ),
        (ENCHANTMENTS,),
    ),
    (
        re.compile(
            r"whenever you cast [^.]*?\bartifact spell|whenever (?:an?|another|one or more)(?: other)?"
            r"(?: nontoken)? artifacts?(?: you control)? enters?",
            re.I,
        ),
        (ARTIFACTS,),
    ),
    (re.compile(r"whenever you cast [^.]*?\bcreature spell", re.I), (CREATURES,)),
)


def finisher_fuels(oracle_text: Optional[str]) -> list[Fuel]:
    """What a finisher runs on (Sagas, a wide board...); empty if it wins on its own."""
    text = _clean(oracle_text or "")
    fuels: list[Fuel] = []
    for regex, implied in _FUEL_RULES:
        if regex.search(text):
            fuels.extend(f for f in implied if f not in fuels)
    return fuels


def finisher_needs(oracle_text: Optional[str]) -> Optional[str]:
    """The main thing a finisher depends on ("needs a wide board"...), or None."""
    fuels = finisher_fuels(oracle_text)
    return fuels[0].need if fuels else None


DeckEntry = tuple[str, str, int]  # (rules text, type line, copies)


def deck_entries(cards: Iterable[Any]) -> list[DeckEntry]:
    """(rules text, type line, copies) for decklist entries (MagicCard or dicts)."""
    entries: list[DeckEntry] = []
    for card in cards:
        data = card if isinstance(card, dict) else card.model_dump()
        entries.append((card_text(data), data.get("type_line") or "", int(data.get("count") or 1)))
    return entries


def fuel_report(fuels: Iterable[Fuel], deck: list[DeckEntry], colors: int) -> tuple[bool, list[str]]:
    """Whether the deck supplies every fuel, and the counts as facts ("24 Sagas")."""
    ok = True
    facts: list[str] = []
    for fuel in fuels:
        if fuel.max_colors is not None:
            fits = colors <= fuel.max_colors
            facts.append(f"{colors} color(s)" + ("" if fits else f" (wants {fuel.max_colors} or fewer)"))
            ok = ok and fits
            continue
        count = sum(n for text, type_line, n in deck if fuel.supplies and fuel.supplies(text, type_line))
        fits = count >= fuel.minimum
        facts.append(f"{count} {fuel.what}" + ("" if fits else f" ({fuel.minimum}+ needed)"))
        ok = ok and fits
    return ok, facts


_SENTENCE_RE = re.compile(r"(?<=[.!])\s+|\n+| // ")


def winning_clause(oracle_text: Optional[str]) -> str:
    """The sentence of a card's rules text that wins or deals the damage ("" if none)."""
    for ability in _abilities(oracle_text):
        match = _ability_finishes(ability)
        if match is None and not takes_extra_turn(ability):
            continue
        previous = ""
        for sentence in _SENTENCE_RE.split(ability):
            # Modal cards list their modes as bullets ("\u2022 Deals 2 damage...").
            sentence = sentence.strip().lstrip("\u2022-\u2014 ").strip()
            hit = (match is not None and match.group(0) in sentence) or (
                match is None and takes_extra_turn(sentence)
            )
            if sentence and hit:
                # "Otherwise, each opponent loses 1 life." only makes sense after its condition.
                # Nor does a fixed amount whose scale was set before it ("Repeat the
                # following process X times. Each opponent loses 3 life...").
                if previous and (
                    re.match(r"(?:otherwise|then|if you do)\b", sentence, re.I)
                    or (_SCALES_RE.search(previous) and not _SCALES_RE.search(sentence))
                ):
                    sentence = f"{previous} {sentence}"
                return sentence if len(sentence) <= 260 else sentence[:257].rstrip() + "..."
            previous = sentence
    return ""


# Words that describe a win without saying how it happens.
VAGUE_WIN_RE = re.compile(
    r"\b(?:overwhelm\w*|massive|unstoppable|dominat\w*|relentless|crush\w*|explosive|"
    r"steamroll\w*|commanding|avalanche|sheer|insurmountable|take over|grind\w* (?:down|out))\b",
    re.I,
)


def is_one_sided_wipe(oracle_text: Optional[str]) -> bool:
    """A board wipe that spares your own permanents ("creatures you don't control")."""
    text = _clean(oracle_text or "")
    return bool(_ONE_SIDED_RE.search(text)) and any(regex.search(text) for regex in _WIPE_RES)


def card_text(data: dict[str, Any]) -> str:
    """Rules text of a Scryfall card dict or decklist entry, both faces joined."""
    text = data.get("oracle_text") or ""
    if not text and data.get("card_faces"):
        text = " // ".join((face or {}).get("oracle_text") or "" for face in data["card_faces"])
    return text


def jobs_of(data: dict[str, Any]) -> set[str]:
    return card_jobs(card_text(data), data.get("type_line"))


def jobs_label(jobs: Iterable[str]) -> str:
    """"ramp+draw" in role order ("" for none)."""
    return "+".join(role for role in JOB_ROLES if role in set(jobs))


_SYMBOL_RE = re.compile(r"\{([^}]+)\}")


def mana_value(card: Any) -> float:
    """A card's mana value: Scryfall's ``cmc``, else computed from its (front) mana cost."""
    data = card if isinstance(card, dict) else getattr(card, "__dict__", {})
    cmc = data.get("cmc")
    if isinstance(cmc, (int, float)):
        return float(cmc)
    cost = data.get("mana_cost") or ""
    if not cost and data.get("card_faces"):
        front = data["card_faces"][0] or {}
        # Scryfall dicts, or MagicCardFace models on a decklist entry.
        cost = (front.get("mana_cost") if isinstance(front, dict) else getattr(front, "mana_cost", "")) or ""
    total = 0.0
    for symbol in _SYMBOL_RE.findall(cost.split("//")[0]):
        if symbol.isdigit():
            total += int(symbol)
        elif symbol.upper() not in ("X", "Y", "Z"):
            total += 1
    return total


# Most basics a multicolor deck runs at bracket 2+, by number of colors: good untapped
# duals are plentiful and cheap (check, pain, slow, pathway lands, verges), so a 3-color
# deck runs about 3 of each basic, not 18. Basics above this are converted to duals.
MAX_BASICS = {2: 16, 3: 9, 4: 7, 5: 5}
MAX_BASICS_MIN_BRACKET = 2


def max_basics(colors: int) -> Optional[int]:
    """The most basics a deck of this many colors should run (None: mono-colored)."""
    return MAX_BASICS.get(min(colors, 5)) if colors >= 2 else None


def average_mana_value(values: Iterable[tuple[float, int]]) -> float:
    """Average of (mana value, copies) pairs."""
    total = count = 0.0
    for value, copies in values:
        total += value * copies
        count += copies
    return total / count if count else 0.0


def curve_cap(bracket: Optional[int]) -> float:
    """Highest healthy average mana value: 3.5, or 3.0 for High-Power and Unlimited."""
    return 3.0 if (bracket or 0) >= 4 else 3.5


def recommended_lands(colors: int, average_mv: float, bracket: Optional[int] = None) -> int:
    """28 + 2 x colors + average mana value, a land lighter at bracket 4+, within 35-40."""
    count = 28 + 2 * max(1, colors) + average_mv
    if (bracket or 0) >= 4:
        count -= 1
    return max(MIN_LANDS, min(MAX_LANDS, math.floor(count + 0.5)))


def default_targets(bracket: Optional[int] = None) -> dict[str, int]:
    """Role targets before the plan or the commander adjusts them."""
    targets = {
        "lands": 37,
        "ramp": 10,
        "draw": 9,
        "removal": 7,
        "wipe": 2,
        "protection": 2,
        "finisher": 6,
        "creatures": 0,
    }
    if (bracket or 0) >= 4:
        # Same ratios, faster cards: a lower curve, cheap interaction and a few compact
        # win conditions (plus tutors) instead of many loose finishers.
        targets.update(lands=36, removal=8, protection=3, finisher=3)
    return targets


TARGET_RANGES = {
    "lands": (MIN_LANDS, MAX_LANDS),
    "ramp": (0, 15),
    "draw": (0, 15),
    "removal": (0, 12),
    "wipe": (0, 5),
    "protection": (0, 6),
    "finisher": (0, 12),
}

# How much a commander that does a job itself lowers that job's target.
COMMANDER_CREDIT = {"draw": 2, "ramp": 2, "removal": 1, "protection": 1}


def commander_jobs(command_zone: Iterable[dict[str, Any]]) -> set[str]:
    jobs: set[str] = set()
    for commander in command_zone:
        jobs |= jobs_of(commander)
    return jobs & set(COMMANDER_CREDIT)


def credit_commander(
    targets: dict[str, int], jobs: Iterable[str], baseline: Optional[dict[str, int]] = None
) -> list[str]:
    """Lower the targets for jobs the commander does itself; returns what changed.

    With ``baseline`` (the defaults) a target the plan already set below the baseline
    is left alone, so a planner that accounted for the commander isn't double-counted.
    """
    changed = []
    for job in JOB_ROLES:
        credit = COMMANDER_CREDIT.get(job, 0)
        if job not in set(jobs) or not credit or targets.get(job, 0) <= 0:
            continue
        if baseline is not None and targets[job] < baseline.get(job, 0):
            continue
        targets[job] = max(0, targets[job] - credit)
        changed.append(JOB_LABELS[job])
    return changed


def role_counts(cards: Iterable[tuple[set[str], int]]) -> tuple[Counter, int]:
    """Job counts over (jobs, copies) pairs, and how many cards do two or more jobs."""
    counts: Counter = Counter()
    multi = 0
    for jobs, copies in cards:
        for job in jobs:
            counts[job] += copies
        if len(set(jobs) & set(JOB_ROLES)) > 1:
            multi += copies
    return counts, multi


def role_tally(counts: Counter) -> str:
    """"ramp 10, card draw 9, ..." in role order."""
    return ", ".join(f"{JOB_LABELS[role]} {counts.get(role, 0)}" for role in JOB_ROLES)


def deck_shape_note(
    decklist: Iterable[Any],
    targets: Optional[dict[str, int]] = None,
    bracket: Optional[int] = None,
) -> str:
    """One note summing up the finished deck: roles (with double-duty cards), creatures, curve.

    ``decklist`` holds hydrated MagicCard objects (or dicts with the same fields).
    """
    entries = []
    creatures = 0
    curve: list[tuple[float, int]] = []
    for card in decklist:
        data = card if isinstance(card, dict) else card.model_dump()
        copies = int(data.get("count") or 1)
        front = (data.get("type_line") or "").split("//")[0]
        if "Land" in front:
            continue
        entries.append((jobs_of(data), copies))
        if "Creature" in front:
            creatures += copies
        curve.append((mana_value(data), copies))
    counts, multi = role_counts(entries)
    average = average_mana_value(curve)
    parts = [f"Deck roles: {role_tally(counts)}"]
    if multi:
        parts[0] += f" ({multi} card(s) count for two or more roles)"
    parts.append(f"{creatures} creatures")
    parts.append(f"average mana value {average:.2f} (aim for {curve_cap(bracket):.1f} or less)")
    note = "; ".join(parts) + "."
    if targets:
        short = [
            f"{JOB_LABELS[role]} {counts.get(role, 0)}/{targets[role]}"
            for role in JOB_ROLES
            if targets.get(role, 0) - counts.get(role, 0) >= 2
        ]
        if short:
            note += f" Below target: {', '.join(short)}."
    return note
