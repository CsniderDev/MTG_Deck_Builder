"""Deck-shape rules a revision must keep, and the mana base upgrade for bracket 3+ upgrades.

Builds fill every role target from the card pool (``card_pool.assemble_deck``); a revision
only applies the model's swaps, so without this a revision could quietly drop a deck to
six ramp cards or two removal spells. ``role_floor_swaps`` keeps each role at its floor:
the bracket's target for upgrade and quality requests, otherwise no lower than the deck
already was. ``mana_base_swaps`` replaces lands that always enter tapped (guildgates, gain
lands, Evolving Wilds) with lands a bracket 3-4 deck runs (shocks, fetches, check, pain,
fast and pathway lands) when a deck is upgraded.

Pure functions: ``deck_builder`` fetches the candidates and applies the swaps.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable, Optional

from ..models.schemas import DeckSubstitution, MagicCard
from .budget import price_of
from .card_pool import PoolCard, _to_deck_card, is_land, usd_price
from .deck_roles import (
    JOB_LABELS,
    JOB_ROLES,
    card_text,
    deck_entries,
    finisher_fuels,
    fuel_report,
    is_one_sided_wipe,
    MAX_BASICS,
    MAX_BASICS_MIN_BRACKET,
    jobs_of,
    mana_value,
    max_basics,
)
from .land_base import _fetchable_colors

# Roles a revision refills in code. Finishers are left to the model: whether one fits
# depends on the deck's fuel (deck_roles.finisher_fuels), not on a count.
ENFORCED_ROLES = ("ramp", "draw", "removal", "wipe", "protection")
CREATURE_DECK = 25  # no symmetric wipes are added to a deck with this many creatures
# A request that talks about a role decides that role itself ("fewer wipes", "cut the ramp").
_ROLE_WORDS = {
    "ramp": re.compile(r"\b(?:ramp\w*|mana rocks?|rocks|dorks?|mana dorks?|acceleration)\b", re.I),
    "draw": re.compile(r"\b(?:draw\w*|card advantage|cards? flow)\b", re.I),
    "removal": re.compile(r"\b(?:removal|interaction|counterspells?|counters? magic|answers)\b", re.I),
    "wipe": re.compile(r"\b(?:wipes?|wraths?|sweepers?|board ?wipes?)\b", re.I),
    "protection": re.compile(r"\b(?:protection|protect\w*)\b", re.I),
}


def _front_type(card: MagicCard) -> str:
    return (card.type_line or "").split("//")[0]


def _role_counts(cards: Iterable[MagicCard]) -> Counter:
    counts: Counter = Counter()
    for card in cards:
        if is_land(card):
            continue
        for job in jobs_of(card.model_dump()):
            counts[job] += card.count or 1
    return counts


def role_floors(
    targets: dict[str, int], before: Counter, fill_to_target: bool, change_request: str
) -> dict[str, int]:
    """Each role's floor: the target for an upgrade or quality request, else what the deck
    had (never above the target). A role the request talks about has no floor."""
    floors: dict[str, int] = {}
    for role in JOB_ROLES:
        words = _ROLE_WORDS.get(role)
        if words is not None and words.search(change_request or ""):
            continue
        target = targets.get(role, 0)
        floors[role] = target if fill_to_target else min(target, before.get(role, 0))
    return floors


def role_floor_swaps(
    decklist: list[MagicCard],
    previous: list[MagicCard],
    targets: dict[str, int],
    candidates: list[PoolCard],
    unavailable: set[str],
    protected: set[str],
    fill_to_target: bool,
    change_request: str,
    max_price: Optional[float],
    notes: list[str],
    strong: frozenset[str] | set[str] = frozenset(),
) -> list[DeckSubstitution]:
    """Swap the least-played cards that do no needed job for role cards until every
    enforced role is back at its floor. Mutates ``decklist``; returns the swaps."""
    floors = role_floors(targets, _role_counts(previous), fill_to_target, change_request)
    counts = _role_counts(decklist)
    if all(counts[role] >= floors.get(role, 0) for role in ENFORCED_ROLES):
        return []
    pool = {c.key: c for c in candidates}
    blocked = {name.lower() for name in unavailable} | {c.name.lower() for c in decklist}
    # Game Changers are among the deck's strongest cards: never the ones to cut.
    keep = {name.lower() for name in protected} | {name.lower() for name in strong}
    creatures = sum(c.count or 1 for c in decklist if "Creature" in _front_type(c))

    def play(card: MagicCard) -> tuple:
        entry = pool.get(card.name.lower())
        if entry is None:
            return (False, 0.0, 0.0)
        return ("theme" in entry.roles, entry.theme_inclusion, entry.inclusion)

    def cuttable(card: MagicCard) -> bool:
        if is_land(card) or (card.count or 1) > 1 or card.name.lower() in keep:
            return False
        if card.name.lower() in (change_request or "").lower():
            return False  # the request is about this card; the model decided
        # Never take another role below its floor to fill this one.
        return all(counts[job] - 1 >= floors.get(job, 0) for job in jobs_of(card.model_dump()))

    def addable(card: PoolCard, role: str) -> bool:
        if card.is_land or card.key in blocked or role not in card.jobs:
            return False
        if max_price is not None and (price_of(card) or 0.0) > max_price:
            return False
        if role == "wipe" and creatures >= CREATURE_DECK:
            return is_one_sided_wipe(card_text(card.data))
        return True

    swaps: list[DeckSubstitution] = []
    short: list[str] = []
    for role in ENFORCED_ROLES:
        floor = floors.get(role, 0)
        while counts[role] < floor:
            options = [c for c in candidates if addable(c, role)]
            cuts = [c for c in decklist if cuttable(c)]
            if not options or not cuts:
                short.append(f"{JOB_LABELS[role]} {counts[role]}/{floor}")
                break
            add = max(
                options,
                key=lambda c: (
                    "theme" in c.roles,
                    role == "wipe" and is_one_sided_wipe(card_text(c.data)),
                    len(c.jobs) > 1,
                    c.score(),
                ),
            )
            # Least played first; among equals, the most expensive to cast.
            cut = min(cuts, key=lambda c: (play(c), -mana_value(c), -len(jobs_of(c.model_dump()))))
            had = counts[role]
            stand_in = _to_deck_card(add)
            decklist[decklist.index(cut)] = stand_in
            counts.subtract(Counter(jobs_of(cut.model_dump())))
            counts.update(add.jobs)
            blocked.add(add.key)
            label = JOB_LABELS[role]
            swaps.append(
                DeckSubstitution(
                    removed=[cut.model_copy(update={"count": 1})],
                    added=[stand_in],
                    explanation=(
                        f"Keeps the deck's {label} at {floor} (it was at {had}): "
                        f"{add.name} replaces {cut.name}, one of the least-played cards here "
                        "that does none of the deck's core jobs."
                    ),
                )
            )
    if swaps:
        notes.append(
            "Kept the deck's ramp, card draw and interaction at a healthy count with "
            f"{len(swaps)} extra swap(s): "
            + ", ".join(f"{s.removed[0].name} -> {s.added[0].name}" for s in swaps)
            + "."
        )
    if short:
        notes.append(f"Still below the usual count, with no suitable swap found: {', '.join(short)}.")
    return swaps


def undo_unpowered_finishers(
    decklist: list[MagicCard],
    substitutions: list[DeckSubstitution],
    previous: list[MagicCard],
    on_theme: set[str],
    colors: int,
    change_request: str,
    notes: list[str],
) -> list[DeckSubstitution]:
    """Undo swaps that added a finisher the deck can't power (the build's rule): an
    overrun without a wide board, a sacrifice payoff without outlets... The removed card
    comes back. On-theme cards and cards the request names stay. Mutates ``decklist``."""
    originals = {card.name.lower(): card for card in previous}
    request = (change_request or "").lower()
    kept: list[DeckSubstitution] = []
    undone: list[str] = []
    for sub in substitutions:
        added = sub.added[0] if len(sub.added) == 1 and len(sub.removed) == 1 else None
        card = next((c for c in decklist if added is not None and c.name == added.name), None)
        if (
            card is None
            or card.name.lower() in on_theme
            or card.name.lower() in request
            or "finisher" not in jobs_of(card.model_dump())
        ):
            kept.append(sub)
            continue
        others = deck_entries([c for c in decklist if c is not card])
        fits, facts = fuel_report(finisher_fuels(card_text(card.model_dump())), others, colors)
        original = originals.get(sub.removed[0].name.lower())
        if fits or original is None:
            kept.append(sub)
            continue
        restored = original.model_copy(update={"count": 1})
        if (card.count or 1) > 1:
            card.count -= 1
            decklist.append(restored)
        else:
            decklist[decklist.index(card)] = restored
        undone.append(f"{card.name} ({', '.join(facts)}; kept {restored.name})")
    if undone:
        notes.append(
            "Undid swap(s) that added a finisher this deck can't power: " + "; ".join(undone) + "."
        )
    return kept


def merge_chained_swaps(
    substitutions: list[DeckSubstitution], new: list[DeckSubstitution]
) -> list[DeckSubstitution]:
    """Fold a server swap that replaced a card this revision had just added into the
    original swap (Guildgate -> Temple of Triumph, then Temple -> Sacred Foundry becomes
    Guildgate -> Sacred Foundry), so no swap shows an empty side."""
    merged = list(substitutions)
    for swap in new:
        gone = swap.removed[0].name.lower() if len(swap.removed) == 1 else ""
        earlier = next(
            (
                i for i, sub in enumerate(merged)
                if len(sub.added) == 1 and sub.added[0].name.lower() == gone
            ),
            None,
        )
        if earlier is None:
            merged.append(swap)
            continue
        first = merged[earlier]
        # The server's reason, told about the card that actually left the deck.
        original = first.removed[0].name if len(first.removed) == 1 else ""
        explanation = swap.explanation.replace(swap.removed[0].name, original) if original else swap.explanation
        merged[earlier] = first.model_copy(update={"added": list(swap.added), "explanation": explanation})
    return merged


# --- mana base ------------------------------------------------------------------------------

_TAPPED_RE = re.compile(r"^(?:this land|it|this|[^.,]{1,40}?) enters (?:the battlefield )?tapped\.$", re.I)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=\.)\s+|\n+")
_BASIC_TYPES = ("Plains", "Island", "Swamp", "Mountain", "Forest")


def always_enters_tapped(text: str) -> bool:
    """"This land enters tapped." with no condition, or a fetch that puts its land in tapped."""
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text or "") if s.strip()]
    if any(_TAPPED_RE.match(s) for s in sentences):
        return True
    lower = (text or "").lower()
    return "onto the battlefield tapped" in lower and "untap" not in lower and "search your library" in lower


def is_slow_land(card: MagicCard) -> bool:
    """A nonbasic land that always enters tapped and isn't a fetchable dual or triome
    (lands with two or more basic land types are worth their tapped entry)."""
    front = _front_type(card)
    if "Land" not in front or "Basic" in front:
        return False
    if sum(t in front for t in _BASIC_TYPES) >= 2:
        return False
    text = card_text(card.model_dump())
    return always_enters_tapped(text) and _only_mana(text)


# What a plain mana land's text says: enters tapped, taps for mana, a life or scry
# rider, a chosen color (Thriving lands), or fetching basics (Evolving Wilds). Anything
# else - making tokens (Memorial to Glory), hideaway, cycling - is why the land is there.
_MANA_ONLY_RE = re.compile(
    r"enters (?:the battlefield )?tapped|^\(?\{t\}: add|^add \{|you gain 1 life|\bscry 1\b|"
    r"choose a color|search your library for [^.]*\bland cards?|^\(.*\)$|^[^.]*\bthen shuffle",
    re.I,
)


def _only_mana(text: str) -> bool:
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(_strip_reminders(text)) if s.strip()]
    return all(_MANA_ONLY_RE.search(s) for s in sentences)


def _strip_reminders(text: str) -> str:
    return re.sub(r"\([^)]*\)", "", text or "")


def _land_colors(data: dict[str, Any], identity: set[str]) -> set[str]:
    produced = set(data.get("produced_mana") or []) & identity
    fetched = _fetchable_colors(card_text(data), identity)
    return produced | fetched


def upgrade_lands(results: list[dict[str, Any]], identity: set[str], blocked: set[str], max_price: Optional[float]) -> list[dict[str, Any]]:
    """Untapped (or conditionally tapped) lands for at least two of the deck's colors,
    most played first: shocks, fetches, check, pain, fast, pathway lands, Command Tower."""
    lands: list[dict[str, Any]] = []
    for data in results:
        name = (data.get("name") or "").lower()
        front = (data.get("type_line") or "").split("//")[0]
        if not name or name in blocked or "Land" not in front or "Basic" in front:
            continue
        if (data.get("legalities") or {}).get("commander") != "legal":
            continue
        if not set(data.get("color_identity") or []) <= identity:
            continue
        if always_enters_tapped(card_text(data)):
            continue
        if len(_land_colors(data, identity)) < min(2, len(identity)):
            continue
        if max_price is not None and (usd_price(data) or 0.0) > max_price:
            continue
        lands.append(data)
    return lands


def mana_base_swaps(
    decklist: list[MagicCard],
    upgrades: list[dict[str, Any]],
    identity: set[str],
    protected: set[str],
    bracket: int,
    notes: list[str],
) -> list[DeckSubstitution]:
    """Replace each land that always enters tapped with the best upgrade land, preferring
    one that makes the same colors. Mutates ``decklist``; returns the swaps."""
    keep = {name.lower() for name in protected}
    slow = [c for c in decklist if is_slow_land(c) and c.name.lower() not in keep]
    if not slow or len(identity) < 2:
        return []
    remaining = list(upgrades)
    swaps: list[DeckSubstitution] = []
    for land in slow:
        if not remaining:
            break
        wanted = _land_colors(land.model_dump(), identity)
        best = max(
            range(len(remaining)),
            key=lambda i: (len(_land_colors(remaining[i], identity) & wanted), -i),
        )
        data = remaining.pop(best)
        same = bool(_land_colors(data, identity) & wanted)
        stand_in = _to_deck_card(PoolCard(id=0, data=data))
        stand_in.category = "Land"
        decklist[decklist.index(land)] = stand_in
        swaps.append(
            DeckSubstitution(
                removed=[land.model_copy(update={"count": 1})],
                added=[stand_in],
                explanation=(
                    f"Mana base upgrade for bracket {bracket}: {land.name} always enters tapped; "
                    f"{stand_in.name} can come in untapped and "
                    + ("makes the same colors." if same else "fixes the deck's colors.")
                ),
            )
        )
    if swaps:
        notes.append(
            f"Upgraded the mana base for bracket {bracket}: replaced {len(swaps)} land(s) that "
            "always enter tapped: "
            + ", ".join(f"{s.removed[0].name} -> {s.added[0].name}" for s in swaps)
            + "."
        )
    left = [c.name for c in decklist if is_slow_land(c)]
    if left:
        notes.append(f"Still entering tapped (no suitable replacement or kept on purpose): {', '.join(left)}.")
    return swaps


# Basics above deck_roles.MAX_BASICS become duals, this many at most per build or revision.
MAX_BASIC_CONVERSIONS = 25
MIN_BASICS_PER_COLOR = 2
_BASIC_COLOR = {"Plains": "W", "Island": "U", "Swamp": "B", "Mountain": "R", "Forest": "G"}
# Ramp and fetches that need basics in the library (Cultivate, Farseek, Fabled Passage).
_BASIC_SEARCH_RE = re.compile(
    r"search your library for [^.]*\b(?:basic land|plains|island|swamp|mountain|forest)\b", re.I
)


_COLOR_NAMES = {"W": "white", "U": "blue", "B": "black", "R": "red", "G": "green"}


def _joined_colors(colors: set[str]) -> str:
    names = [_COLOR_NAMES[c] for c in "WUBRG" if c in colors]
    if len(names) >= 3:
        return "any of the deck's colors" if len(names) >= 4 else ", ".join(names[:-1]) + " or " + names[-1]
    return " or ".join(names) or "colored mana"


def _basic_color(card: MagicCard) -> Optional[str]:
    if "Basic" not in _front_type(card):
        return None
    return next((color for basic, color in _BASIC_COLOR.items() if basic in card.name), None)


def basics_to_duals(
    decklist: list[MagicCard],
    upgrades: list[dict[str, Any]],
    identity: set[str],
    bracket: int,
    notes: list[str],
) -> list[DeckSubstitution]:
    """Swap basics for dual lands until the deck is down to ``max_basics`` for its colors,
    keeping enough basics for basic-land ramp and fetches (at least two of each color,
    and one per card that searches for them). The most plentiful basic goes first; the
    dual that makes its color (and most others) comes in. Mutates ``decklist``."""
    colors = len(identity)
    cap = max_basics(colors)
    if cap is None:
        return []
    in_deck = {c.name.lower() for c in decklist}
    searchers = sum(
        c.count or 1 for c in decklist if _BASIC_SEARCH_RE.search(card_text(c.model_dump()))
    )
    floor = max(cap, MIN_BASICS_PER_COLOR * colors, searchers + colors)
    remaining = [d for d in upgrades if (d.get("name") or "").lower() not in in_deck]
    swaps: list[DeckSubstitution] = []
    while len(swaps) < MAX_BASIC_CONVERSIONS and remaining:
        basics = [c for c in decklist if _basic_color(c) in identity]
        total = sum(c.count or 1 for c in basics)
        spare = [c for c in basics if (c.count or 1) > MIN_BASICS_PER_COLOR]
        if total <= floor or not spare:
            break
        basic = max(spare, key=lambda c: c.count or 1)
        color = _basic_color(basic)
        best = max(
            range(len(remaining)),
            key=lambda i: (color in _land_colors(remaining[i], identity), -i),
        )
        data = remaining.pop(best)
        stand_in = _to_deck_card(PoolCard(id=0, data=data))
        stand_in.category = "Land"
        basic.count = (basic.count or 1) - 1
        if basic.count <= 0:
            decklist.remove(basic)
        decklist.append(stand_in)
        swaps.append(
            DeckSubstitution(
                removed=[basic.model_copy(update={"count": 1})],
                added=[stand_in],
                explanation=(
                    f"Mana base for bracket {bracket}: {stand_in.name} takes a basic land's "
                    f"place and makes {_joined_colors(_land_colors(data, identity))}, so the deck "
                    "finds its colors on time."
                ),
            )
        )
    if swaps:
        left = sum(c.count or 1 for c in decklist if _basic_color(c) in identity)
        notes.append(
            f"Converted {len(swaps)} basic land(s) to dual lands "
            f"({', '.join(s.added[0].name for s in swaps)}): a {colors}-color deck runs about "
            f"{cap} basics at most; this one now has {left}."
        )
    return swaps
