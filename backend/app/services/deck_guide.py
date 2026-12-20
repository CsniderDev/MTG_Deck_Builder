"""A play guide for a finished deck: overview, early/mid/late game and the opening hand.

Written after a build or revision, from the final list, for players new to Commander.
``deck_facts`` reads what the deck holds (roles, curve, lands, the commander's cost and
jobs) and works out opening-hand odds; the LLM turns those facts into the guide
(``LLMService.write_guide``), and ``fallback_guide`` writes one from the same facts when
the LLM is off or fails. ``clean_guide`` fills any part the model left out.

Depends only on ``deck_roles`` (no other service module).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from ..models.schemas import DeckGuide, MagicCard, WinCondition
from .deck_roles import (
    JOB_LABELS,
    JOB_ROLES,
    VAGUE_WIN_RE,
    card_jobs,
    card_text,
    chip_damage_only,
    commander_jobs,
    deck_entries,
    finisher_fuels,
    fuel_report,
    jobs_of,
    mana_value,
    winning_clause,
)

HAND_SIZE = 7
# Mana value at or below which ramp counts as "cheap" (turn 1-2 plays).
CHEAP_RAMP_MV = 2
MAX_GUIDE_FIELD = 2500
_COLOR_NAMES = {"W": "white", "U": "blue", "B": "black", "R": "red", "G": "green"}
_BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"}


@dataclass
class DeckFacts:
    commander: str
    commander_mv: int
    colors: list[str]
    commander_jobs: set[str]
    deck_size: int
    lands: int
    basics: int
    creatures: int
    average_mv: float
    curve: dict[str, int]
    by_role: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    win_conditions: list[str] = field(default_factory=list)
    others: list[tuple[str, int]] = field(default_factory=list)

    @property
    def cheap_ramp(self) -> list[str]:
        return [name for name, mv in self.by_role.get("ramp", []) if mv <= CHEAP_RAMP_MV]


def _front_type(card: MagicCard) -> str:
    type_line = card.type_line or (card.card_faces[0].type_line if card.card_faces else "") or ""
    return type_line.split("//")[0]


def deck_facts(
    decklist: Iterable[MagicCard],
    command_cards: list[dict[str, Any]],
    win_conditions: Iterable[str] = (),
) -> DeckFacts:
    """What the guide is built from: the deck's roles, curve, lands and commander."""
    by_role: dict[str, list[tuple[str, int]]] = {role: [] for role in JOB_ROLES}
    others: list[tuple[str, int]] = []
    curve = {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0, "6+": 0}
    lands = basics = creatures = size = 0
    mv_total = 0.0
    nonland = 0
    for card in decklist:
        copies = max(1, card.count or 1)
        size += copies
        front = _front_type(card)
        if "Land" in front:
            lands += copies
            if card.name in _BASICS:
                basics += copies
            continue
        mv = int(mana_value(card))
        mv_total += mv * copies
        nonland += copies
        curve["6+" if mv >= 6 else str(max(1, mv))] += copies
        if "Creature" in front:
            creatures += copies
        jobs = jobs_of(card.model_dump())
        for job in JOB_ROLES:
            if job in jobs:
                by_role[job].append((card.name, mv))
        if not jobs & set(JOB_ROLES):
            others.append((card.name, mv))
    colors = [c for c in "WUBRG" if any(c in (cmd.get("color_identity") or []) for cmd in command_cards)]
    commander_mv = max((int(cmd.get("cmc") or mana_value(cmd)) for cmd in command_cards), default=0)
    jobs: set[str] = set()
    for cmd in command_cards:
        jobs |= card_jobs(cmd.get("oracle_text") or "", cmd.get("type_line"))
    return DeckFacts(
        commander=" + ".join(str(cmd.get("name")) for cmd in command_cards),
        commander_mv=commander_mv,
        colors=colors,
        commander_jobs=(jobs | commander_jobs(command_cards)) & set(JOB_ROLES),
        deck_size=size,
        lands=lands,
        basics=basics,
        creatures=creatures,
        average_mv=mv_total / nonland if nonland else 0.0,
        curve=curve,
        by_role={role: sorted(cards, key=lambda c: (c[1], c[0])) for role, cards in by_role.items()},
        win_conditions=list(win_conditions),
        others=sorted(others, key=lambda c: (c[1], c[0])),
    )


def _without_name_lead(how: str, name: str) -> str:
    """'Tinybones, Pocket Nuisance deals...' -> 'It deals...': the card's name is the heading."""
    for lead in dict.fromkeys((name, name.split(",")[0], name.split(" // ")[0])):
        if lead and how.lower().startswith(lead.lower() + " "):
            return "It " + how[len(lead) + 1:]
    return how


def find_win_conditions(
    decklist: Iterable[MagicCard], colors: int, reasons: Optional[dict[str, str]] = None
) -> tuple[list[WinCondition], list[str]]:
    """The deck's win conditions: finishers (and cards the model named) the deck can power.

    A card counts when the rest of the deck supplies what it runs on (Sagas for Narci,
    +1/+1 counters for Simic Ascendancy...). Each gets the model's reason (``reasons``,
    by lowercase name) unless it's missing or vague ("overwhelms opponents"); then the
    card's own winning rules text is quoted instead. Returns the win conditions and
    "Name (what's missing)" for finishers the deck can't power.
    """
    reasons = reasons or {}
    cards = list(decklist)
    entries = deck_entries(cards)
    wins: list[WinCondition] = []
    unpowered: list[str] = []
    for index, card in enumerate(cards):
        data = card.model_dump()
        key = card.name.lower()
        text = card_text(data)
        if "finisher" not in jobs_of(data) and (key not in reasons or chip_damage_only(text)):
            # A card the model named still has to do more than a few points of damage once.
            continue
        fits, facts = fuel_report(finisher_fuels(text), entries[:index] + entries[index + 1:], colors)
        if not fits:
            unpowered.append(f"{card.name} ({', '.join(facts)})")
            continue
        how = " ".join(reasons.get(key, "").split())
        quote = ""
        if not how or VAGUE_WIN_RE.search(how):
            how, quote = "", winning_clause(text)
        if not (how or quote):
            continue
        if how:
            how = _without_name_lead(how, card.name)
            how = how[0].upper() + how[1:]
            if not how.endswith((".", "!", '"')):
                how += "."
        wins.append(WinCondition(card=card.name, how=how, quote=quote, fuel=", ".join(facts)))
    return wins, unpowered


def powered_finishers(decklist: Iterable[MagicCard], colors: int) -> list[str]:
    """Names of the finishers the deck can power (see ``find_win_conditions``)."""
    return [win.card for win in find_win_conditions(decklist, colors)[0]]


def _hypergeom_at_least(successes: int, population: int, draws: int, at_least: int) -> float:
    """Chance of drawing at least ``at_least`` of ``successes`` cards in ``draws`` cards."""
    if population <= 0 or draws <= 0:
        return 0.0
    total = math.comb(population, draws)
    hit = sum(
        math.comb(successes, k) * math.comb(population - successes, draws - k)
        for k in range(at_least, min(successes, draws) + 1)
    )
    return hit / total if total else 0.0


def hand_odds(facts: DeckFacts) -> dict[str, float]:
    """Opening-hand numbers for a 7-card hand from the 99 (or 98)."""
    size = facts.deck_size or 99
    keep_lands = _hypergeom_at_least(facts.lands, size, HAND_SIZE, 2) - _hypergeom_at_least(
        facts.lands, size, HAND_SIZE, 5
    )
    return {
        "average_lands": HAND_SIZE * facts.lands / size,
        "two_to_four_lands": keep_lands,
        "cheap_ramp": _hypergeom_at_least(len(facts.cheap_ramp), size, HAND_SIZE, 1),
        "interaction": _hypergeom_at_least(len(facts.by_role.get("removal", [])), size, HAND_SIZE, 1),
    }


def commander_turn(facts: DeckFacts) -> int:
    """The turn the commander usually comes down: a turn early with a cheap ramp piece."""
    if facts.commander_mv <= 2:
        return max(1, facts.commander_mv)
    return facts.commander_mv - (1 if facts.cheap_ramp else 0)


def _names(cards: list[tuple[str, int]], limit: int = 4) -> str:
    return ", ".join(name for name, _ in cards[:limit])


def _color_text(colors: list[str]) -> str:
    names = [_COLOR_NAMES[c] for c in colors]
    if not names:
        return "colorless mana"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def keep_lands(facts: DeckFacts) -> str:
    """The land count to look for in an opening hand ("3-4")."""
    if facts.lands >= 38:
        return "3-5"
    if facts.lands <= 34 or (len(facts.cheap_ramp) >= 10 and facts.average_mv <= 2.8):
        return "2-4"
    return "3-4"


def facts_text(facts: DeckFacts) -> str:
    """The facts as prompt lines."""
    odds = hand_odds(facts)
    own = ", ".join(JOB_LABELS[j] for j in JOB_ROLES if j in facts.commander_jobs) or "none of the usual jobs"
    lines = [
        f"Commander: {facts.commander} - mana value {facts.commander_mv}; it provides {own} itself. "
        f"Colors: {_color_text(facts.colors)}.",
        f"Deck: {facts.deck_size} cards, {facts.lands} lands ({facts.basics} basics), "
        f"{facts.creatures} creatures, average mana value {facts.average_mv:.2f}. Curve (nonland): "
        + ", ".join(f"{mv}: {n}" for mv, n in facts.curve.items()) + ".",
        f"Opening hand (7 cards): {odds['average_lands']:.1f} lands on average; "
        f"{odds['two_to_four_lands']:.0%} chance of 2-4 lands; {odds['cheap_ramp']:.0%} chance of a "
        f"ramp card costing {CHEAP_RAMP_MV} or less; {odds['interaction']:.0%} chance of removal. "
        f"The commander usually comes down on turn {commander_turn(facts)}.",
    ]
    for role in JOB_ROLES:
        cards = facts.by_role.get(role) or []
        if cards:
            lines.append(
                f"{JOB_LABELS[role].capitalize()} ({len(cards)}): "
                + ", ".join(f"{name} ({mv})" for name, mv in cards)
            )
    if facts.others:
        lines.append(
            f"Theme and other cards ({len(facts.others)}): "
            + ", ".join(f"{name} ({mv})" for name, mv in facts.others)
        )
    if facts.win_conditions:
        lines.append(f"Checked win conditions: {', '.join(facts.win_conditions)}.")
    return "\n".join(lines)


def fallback_guide(facts: DeckFacts, strategy: str = "") -> DeckGuide:
    """A guide written from the facts alone (no LLM)."""
    role = facts.by_role
    turn = commander_turn(facts)
    commander_short = facts.commander.split(",")[0]
    counts = ", ".join(f"{len(role.get(r) or [])} {JOB_LABELS[r]}" for r in JOB_ROLES)
    overview = (
        (strategy.strip() + " " if strategy.strip() else "")
        + f"The deck runs {facts.lands} lands, {facts.creatures} creatures and {counts}, with an "
        f"average mana value of {facts.average_mv:.1f}."
    )
    ramp = _names(facts.cheap_ramp and [(n, 0) for n in facts.cheap_ramp] or role.get("ramp", []), 3)
    early = (
        "Turns 1-3: make a land drop every turn and spend your mana each turn"
        + (f" - cheap ramp such as {ramp} gets you ahead" if ramp else "")
        + f", so {commander_short} ({facts.commander_mv} mana) can come down around turn {turn}."
    )
    draw = _names(role.get("draw", []), 3)
    removal = _names(role.get("removal", []), 3)
    mid = (
        f"Turns 4-6: cast {commander_short} and build its engine with your theme cards."
        + (f" Keep cards flowing with draw like {draw}." if draw else "")
        + (f" Save removal ({removal}) for the threats that stop your plan." if removal else "")
    )
    finishers = ", ".join(facts.win_conditions[:4]) or _names(role.get("finisher", []), 4)
    protection = _names(role.get("protection", []), 3)
    late = (
        "Turn 7 and later: "
        + (f"close the game with {finishers}" if finishers else "turn your board into damage each turn")
        + (f", and keep protection ({protection}) ready for when you commit to it." if protection else ".")
    )
    needs = []
    if "ramp" not in facts.commander_jobs and facts.commander_mv >= 4:
        needs.append("a ramp card, so the commander arrives early")
    if "draw" in facts.commander_jobs:
        needs.append("cheap plays - the commander draws your cards, so get it out early")
    elif role.get("draw"):
        needs.append("a source of card draw")
    if role.get("removal"):
        needs.append("a piece of interaction if you can")
    opening = (
        f"Keep a 7-card hand with {keep_lands(facts)} lands that make {_color_text(facts.colors)}"
        + (", plus " + "; ".join(needs) if needs else "")
        + f". This deck averages {hand_odds(facts)['average_lands']:.1f} lands per opening hand; "
        "mulligan hands with 0-1 lands or with 6-7 lands."
    )
    return DeckGuide(
        overview=overview, early_game=early, mid_game=mid, late_game=late, opening_hand=opening,
        source="heuristic",
    )


_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")


def _drop_vague(text: str) -> str:
    """Drop sentences built on vague words ("overwhelm them with a massive board") when
    the part has other sentences to stand on; the model keeps using them."""
    out = []
    for paragraph in text.split("\n"):
        sentences = _SENTENCE_END_RE.split(paragraph)
        kept = [s for s in sentences if not VAGUE_WIN_RE.search(s)]
        out.append(" ".join(kept) if kept else paragraph)
    result = "\n".join(out).strip()
    return result or text


def _trim(text: str) -> str:
    """Cut an over-long part at the last sentence end within the limit."""
    if len(text) <= MAX_GUIDE_FIELD:
        return text
    cut = text[:MAX_GUIDE_FIELD]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    return cut[: end + 1] if end > 0 else cut


def clean_guide(raw: Optional[dict[str, Any]], fallback: DeckGuide) -> DeckGuide:
    """The model's guide, each part trimmed; parts it left out come from ``fallback``."""
    if not isinstance(raw, dict):
        return fallback
    parts = {}
    used = False
    for key in ("overview", "early_game", "mid_game", "late_game", "opening_hand"):
        value = raw.get(key)
        if isinstance(value, list):
            value = " ".join(str(v) for v in value if v)
        text = str(value or "").strip()
        if text:
            used = True
        parts[key] = _trim(_drop_vague(text)) if text else getattr(fallback, key)
    return DeckGuide(**parts, source="llm" if used else fallback.source)
