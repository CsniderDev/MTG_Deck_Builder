"""Land count and basic-land balancing for finished decklists.

Keeps the land count inside ``_MIN_LANDS``..``_MAX_LANDS``, trims or pads the
deck to its exact size, and splits basics by the deck's colored pips and
existing colored sources.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable, Optional

from ..models.schemas import MagicCard
from .card_pool import (
    BASIC_BY_COLOR as _BASIC_BY_COLOR,
    BASIC_NAMES as _BASIC_NAMES,
    commander_identity,
    is_land as _is_land,
)


# Land-count bounds for every LLM-built or LLM-revamped deck (front-face lands only).
# 35 is the floor; the LLM is asked for 35-38.
_MIN_LANDS = 35


_MAX_LANDS = 40


def _land_count(deck: Iterable[MagicCard]) -> int:
    return sum(card.count for card in deck if _is_land(card))


def _describe(cards: list[tuple[str, int]]) -> str:
    """Render [("Forest", 2), ("Sol Ring", 1)] as '2 Forest, Sol Ring'."""
    return ", ".join(f"{count} {name}" if count > 1 else name for name, count in cards)


def _swap_spells_for_basics(
    deck: list[MagicCard],
    identity: set[str],
    needed: int,
    lands: int,
    notes: list[str],
    protected: Optional[set[str]] = None,
) -> list[MagicCard]:
    """Replace the last ``needed`` spells with basics; return any new basic entries.

    Mana rocks and dorks are only cut as a last resort: LLMs tend to list ramp right
    before the lands, and swapping Sol Ring for a Forest trades one mana source for a
    worse one.
    """
    removed: list[tuple[str, int]] = []
    keep = {name.lower() for name in (protected or set())}
    spells = [card for card in reversed(list(deck)) if not _is_land(card)]
    unprotected = [card for card in spells if card.name.lower() not in keep]
    non_ramp = [card for card in unprotected if not card.produced_mana]
    ramp = [card for card in unprotected if card.produced_mana]
    last_resort = [card for card in spells if card.name.lower() in keep]
    for card in non_ramp + ramp + last_resort:
        while card.count > 0 and len(removed) < needed:
            card.count -= 1
            removed.append((card.name, 1))
        if card.count <= 0:
            deck.remove(card)
        if len(removed) >= needed:
            break
    if not removed:
        return []

    # Any basic will do here - _balance_basic_lands assigns the colors afterwards.
    existing = next((card for card in deck if card.name in _BASIC_NAMES), None)
    added: list[MagicCard] = []
    if existing is not None:
        existing.count += len(removed)
    else:
        color = next((c for c in "WUBRG" if c in identity), None)
        name = _BASIC_BY_COLOR[color] if color else "Wastes"
        new_card = MagicCard(name=name, count=len(removed), category="Land")
        deck.append(new_card)
        added.append(new_card)
    notes.append(
        f"Deck had only {lands} lands; swapped its last {len(removed)} spell(s) "
        f"({_describe(removed)}) for basic lands to reach {lands + len(removed)}."
    )
    return added


def _remove_lands(deck: list[MagicCard], count: int) -> list[tuple[str, int]]:
    """Remove ``count`` lands: basics from the largest pile first, then nonbasics from the end."""
    removed: Counter = Counter()
    for _ in range(count):
        basics = [card for card in deck if card.name in _BASIC_NAMES and card.count > 0]
        if basics:
            pile = max(basics, key=lambda card: card.count)
            pile.count -= 1
            removed[pile.name] += 1
            if pile.count <= 0:
                deck.remove(pile)
            continue
        nonbasic = next((card for card in reversed(deck) if _is_land(card)), None)
        if nonbasic is None:
            break
        deck.remove(nonbasic)
        removed[nonbasic.name] += 1
    return list(removed.items())


def _spell_candidates(
    recommendations: dict[str, list[dict[str, Any]]], excluded: set[str]
) -> list[tuple[str, str]]:
    """Nonland EDHREC picks not in ``excluded``, most-played first, as (name, header)."""
    seen: set[str] = set()
    ranked: list[tuple[int, str, str]] = []
    for header, cards in (recommendations or {}).items():
        if "land" in header.lower():
            continue
        for card in cards:
            name = (card.get("name") or "").strip()
            key = name.lower()
            if not name or key in excluded or key in seen:
                continue
            seen.add(key)
            ranked.append((int(card.get("num_decks") or 0), name, header))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [(name, header) for _, name, header in ranked]


def _trim_to_size(deck: dict[str, MagicCard], target: int) -> None:
    """Trim an oversized deck to ``target`` while keeping its land-to-spell ratio.

    LLMs often overshoot 99 cards. Cutting only basics (the old behavior) silently
    gutted the mana base, so cuts are split between lands and spells in proportion to
    how many of each the list has. Lands lose basics from the largest pile first;
    spells and nonbasic lands are cut from the end of the list (lowest priority).
    """
    total = sum(c.count for c in deck.values())
    excess = total - target
    if excess <= 0:
        return
    land_total = sum(c.count for c in deck.values() if _is_land(c))
    land_cuts = round(excess * land_total / total) if total else 0
    spell_cuts = excess - land_cuts

    def cut_land() -> bool:
        piles = [c for c in deck.values() if c.name in _BASIC_NAMES and c.count > 1]
        if piles:
            max(piles, key=lambda c: c.count).count -= 1
            return True
        for key in reversed(list(deck)):
            if _is_land(deck[key]) and deck[key].name not in _BASIC_NAMES:
                del deck[key]
                return True
        return False

    def cut_spell() -> bool:
        for key in reversed(list(deck)):
            if not _is_land(deck[key]):
                del deck[key]
                return True
        return False

    for _ in range(land_cuts):
        if not cut_land():
            spell_cuts += 1
    for _ in range(spell_cuts):
        if not cut_spell() and not cut_land():
            break
    # Last resort (e.g. a list of nothing but single basics): drop from the end.
    while sum(c.count for c in deck.values()) > target and deck:
        last = next(reversed(list(deck)))
        if deck[last].count > 1:
            deck[last].count -= 1
        else:
            del deck[last]


_MANA_SYMBOL_RE = re.compile(r"\{([^}]+)\}")


def _color_pips(mana_cost: Optional[str]) -> Counter:
    """Count colored mana symbols in a cost; hybrid symbols split their weight.

    "{2}{W}{W}" -> W:2, "{W/U}" -> W:0.5 U:0.5, "{2/R}" and "{G/P}" -> 1 each.
    """
    pips: Counter = Counter()
    for symbol in _MANA_SYMBOL_RE.findall(mana_cost or ""):
        colors = [part for part in symbol.upper().split("/") if part in _BASIC_BY_COLOR]
        for color in colors:
            pips[color] += 1 / len(colors)
    return pips


def _deck_color_pips(
    cards: Iterable[Any], command_zone: Iterable[dict[str, Any]], identity: Iterable[str]
) -> dict[str, float]:
    """Total colored pips across nonland cards plus the commander(s), within the identity."""
    pips: Counter = Counter()
    for card in cards:
        type_line = getattr(card, "type_line", None) or ""
        if "Land" in type_line or (not type_line and getattr(card, "category", None) == "Land"):
            continue
        for color, value in _color_pips(getattr(card, "mana_cost", None)).items():
            pips[color] += value * max(1, int(getattr(card, "count", 1) or 1))
    for commander in command_zone:
        # The commander is cast repeatedly from the command zone, so its colors matter
        # more than any single card in the 99.
        for color, value in _color_pips(commander.get("mana_cost")).items():
            pips[color] += value * 2
    allowed = {c for c in identity if c in _BASIC_BY_COLOR}
    return {color: pips[color] for color in "WUBRG" if color in allowed and pips[color] > 0}


def _allocate_proportionally(weights: dict[str, float], total: int) -> dict[str, int]:
    """Split ``total`` across keys in proportion to ``weights`` (largest-remainder rounding).

    Every key with a positive weight gets at least one when ``total`` allows, so a
    lightly-used color still has a basic to fetch.
    """
    weight_sum = sum(weights.values())
    if total <= 0 or weight_sum <= 0:
        return {key: 0 for key in weights}
    exact = {key: weight / weight_sum * total for key, weight in weights.items()}
    counts = {key: int(value) for key, value in exact.items()}
    by_remainder = sorted(
        weights, key=lambda key: (exact[key] - counts[key], weights[key]), reverse=True
    )
    for key in by_remainder[: total - sum(counts.values())]:
        counts[key] += 1
    if total >= len(weights):
        for key in [k for k, v in counts.items() if v == 0]:
            donor = max(counts, key=lambda k: (counts[k], weights[k]))
            counts[donor] -= 1
            counts[key] += 1
    return counts


# Nonland mana permanents (rocks, dorks) count for less than a land: they cost a card
# and a turn, and creatures in particular are easy to lose.
_NONLAND_SOURCE_WEIGHT = 0.5


_PERMANENT_TYPES = ("Artifact", "Creature", "Enchantment", "Planeswalker", "Battle")


_FETCH_TARGET_RE = re.compile(r"search your library for (?:an?|up to \w+) (.+?) cards?\b")


def _fetchable_colors(oracle_text: Optional[str], identity: set[str]) -> set[str]:
    """Colors a fetch land can find: named basic types, or any color for 'basic land'."""
    text = (oracle_text or "").lower()
    match = _FETCH_TARGET_RE.search(text)
    if not match:
        return set()
    target = match.group(1)
    colors = {color for color, basic in _BASIC_BY_COLOR.items() if basic.lower() in target}
    if not colors and "basic land" in target:
        colors = set(identity)
    return colors & identity


def _colored_sources(deck: Iterable[MagicCard], identity: set[str]) -> dict[str, float]:
    """Colored mana sources already in the deck, excluding the colored basics.

    Lands count 1 per color they can produce (fetch lands count for each basic type
    they can find); mana rocks and dorks count ``_NONLAND_SOURCE_WEIGHT``. "Any color"
    sources such as Command Tower or Arcane Signet count for every identity color.
    One-shot spells (Dark Ritual, Cultivate) and colorless sources are ignored.
    """
    sources: Counter = Counter()
    for card in deck:
        if card.name in _BASIC_NAMES:
            continue
        type_line = card.type_line or ""
        is_land = "Land" in type_line
        if not is_land and not any(t in type_line for t in _PERMANENT_TYPES):
            continue
        colors = {c for c in (card.produced_mana or []) if c in identity}
        if not colors and is_land:
            colors = _fetchable_colors(card.oracle_text, identity)
        weight = (1.0 if is_land else _NONLAND_SOURCE_WEIGHT) * max(1, card.count or 1)
        for color in colors:
            sources[color] += weight
    return dict(sources)


def _allocate_basics(demand: dict[str, float], existing: dict[str, float], total: int) -> dict[str, int]:
    """Give basics to whichever colors are most under-supplied relative to demand.

    Each color's supply is its existing colored sources plus the basics given so far;
    every basic goes to the color with the highest demand share per source (a
    D'Hondt-style allocation that starts from the existing sources). With no other
    sources this is a plain proportional split. Every demanded color gets at least
    one basic when ``total`` allows, so fetch effects always have a target.
    """
    counts = {color: 0 for color in demand}
    demand_sum = sum(demand.values())
    if total <= 0 or demand_sum <= 0:
        return counts
    if total >= len(demand):
        counts = {color: 1 for color in demand}
    for _ in range(total - sum(counts.values())):
        neediest = max(
            demand,
            key=lambda c: (demand[c] / demand_sum / (existing.get(c, 0) + counts[c] + 1), demand[c]),
        )
        counts[neediest] += 1
    return counts


# A tiny weight for identity colors without pips: one basic, never more.
_MIN_COLOR_DEMAND = 1e-6


def _balance_basic_lands(
    deck: list[MagicCard],
    command_zone: list[dict[str, Any]],
    notes: list[str],
) -> list[MagicCard]:
    """Redistribute the deck's colored basics so total colored sources match color needs.

    Demand is each color's share of mana symbols; supply already includes nonbasic
    lands, mana rocks and mana creatures, so basics fill in the colors those leave
    short. The total number of basics is unchanged; only the Plains/Island/Swamp/
    Mountain/Forest split moves. Wastes and nonbasic cards are never touched. Returns
    any newly-added basic entries so the caller can hydrate them.
    """
    identity = commander_identity(command_zone)
    color_by_basic = {name: color for color, name in _BASIC_BY_COLOR.items()}
    basics = {card.name: card for card in deck if card.name in color_by_basic}
    total_basics = sum(card.count for card in basics.values())
    pips = _deck_color_pips(deck, command_zone, identity)
    if total_basics == 0 or not pips:
        return []

    existing = _colored_sources(deck, identity)
    # Every identity color keeps at least one basic (when there are enough), even
    # one with no mana symbols in the deck, so fetch effects always find each type.
    demand = dict(pips)
    for color in _BASIC_BY_COLOR:
        if color in identity and color not in demand:
            demand[color] = _MIN_COLOR_DEMAND
    targets = {
        _BASIC_BY_COLOR[color]: n
        for color, n in _allocate_basics(demand, existing, total_basics).items()
    }
    before = {name: card.count for name, card in basics.items() if card.count}
    if before == {name: n for name, n in targets.items() if n}:
        return []

    for name, card in basics.items():
        card.count = targets.get(name, 0)
    deck[:] = [card for card in deck if not (card.name in color_by_basic and card.count <= 0)]
    added: list[MagicCard] = []
    for name, count in targets.items():
        if count > 0 and name not in basics:
            new_card = MagicCard(name=name, count=count, category="Land")
            deck.append(new_card)
            added.append(new_card)

    pip_total = sum(pips.values())
    shares = ", ".join(f"{color} {round(value / pip_total * 100)}%" for color, value in pips.items())
    split = ", ".join(f"{count} {name}" for name, count in targets.items() if count)
    totals = {
        color: existing.get(color, 0) + targets.get(_BASIC_BY_COLOR[color], 0) for color in pips
    }
    supply = ", ".join(f"{color} {_fmt_sources(value)}" for color, value in totals.items())
    other = " after counting nonbasic lands, mana rocks and dorks" if existing else ""
    notes.append(
        f"Balanced {total_basics} basic lands to the deck's color needs ({shares}){other}: "
        f"{split}. Colored sources now: {supply}."
    )
    return added


def _fmt_sources(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


def _pad_with_basics(deck: dict[str, MagicCard], commander_card: dict[str, Any], needed: int) -> None:
    """Pad an undersized deck with basics, weighted by mana pips when costs are known.

    During normalization cards usually don't have Scryfall data yet, so this often
    falls back to an even split; ``_balance_basic_lands`` corrects the split after
    hydration.
    """
    identity = commander_card.get("color_identity") or []
    pips = _deck_color_pips(deck.values(), [], identity)
    if not pips:
        basics = [_BASIC_BY_COLOR[c] for c in identity if c in _BASIC_BY_COLOR] or ["Wastes"]
        _distribute_round_robin(deck, basics, needed)
        return
    for color, count_to_add in _allocate_proportionally(pips, needed).items():
        if count_to_add <= 0:
            continue
        basic_name = _BASIC_BY_COLOR[color]
        key = basic_name.lower()
        if key in deck:
            deck[key].count += count_to_add
        else:
            deck[key] = MagicCard(name=basic_name, count=count_to_add, category="Land")


def _distribute_round_robin(deck, basics, needed):
    """Fallback helper for even distribution."""
    for i in range(needed):
        basic = basics[i % len(basics)]
        key = basic.lower()
        if key in deck:
            deck[key].count += 1
        else:
            deck[key] = MagicCard(name=basic, count=1, category="Land")


def _fit_deck_size(
    decklist: list[MagicCard],
    target: int,
    identity: set[str],
    notes: list[str],
    protected: Iterable[str] = (),
) -> list[MagicCard]:
    """Last-resort size fix after a revision's adjustments, touching basics first.

    Over size: trim the largest basic pile while the deck stays at the land floor,
    otherwise the last-listed spell. Under size: add basics (colors are balanced next).
    """
    total = sum(card.count for card in decklist)
    if total == target:
        return decklist
    changed: list[str] = []
    keep = {name.lower() for name in protected}
    while total > target:
        basics = [c for c in decklist if c.name in _BASIC_NAMES and c.count > 0]
        if basics and _land_count(decklist) > _MIN_LANDS:
            pile = max(basics, key=lambda c: c.count)
        else:
            pile = next(
                (c for c in reversed(decklist) if not _is_land(c) and c.name.lower() not in keep), None
            ) or max(decklist, key=lambda c: c.count)
        pile.count -= 1
        changed.append(f"-{pile.name}")
        if pile.count <= 0:
            decklist.remove(pile)
        total -= 1
    if total < target:
        basic = next((c for c in decklist if c.name in _BASIC_NAMES), None)
        if basic is None:
            color = next((c for c in "WUBRG" if c in identity), None)
            basic = MagicCard(name=_BASIC_BY_COLOR[color] if color else "Wastes", count=0, category="Land")
            decklist.append(basic)
        basic.count += target - total
        changed.append(f"+{target - total} {basic.name}")
    notes.append(f"Adjusted the deck to exactly {target} cards ({', '.join(changed[:6])}).")
    return decklist
