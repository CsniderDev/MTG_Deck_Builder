"""Suggestions for an existing deck: lists of cards to consider adding and cutting.

Nothing here changes the deck. ``DeckBuilder.advise`` asks the model for a Scryfall search,
its own picks and ranked cuts; these helpers check every card, page the search, fill the
cut list from EDHREC play shares and work out the mana-base lists in code. This module
imports no other deck-building module that imports it (and never ``deck_builder``).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable, Optional

from ..constants import is_mass_land_denial
from ..models.schemas import AdviceCard, MagicCard
from .budget import price_of
from .card_pool import (
    BASIC_NAMES,
    MAX_THEME_QUERY_CHARS,
    _identity_filter,
    _is_valid,
    oracle_text,
    sanitize_theme_queries,
)
from .deck_roles import card_jobs, jobs_label, mana_value, max_basics, recommended_lands
from .decklist import _to_card
from .revision_upgrades import (
    _basic_color,
    _joined_colors,
    _land_colors,
    basics_to_duals,
    is_slow_land,
    mana_base_swaps,
)

# Each list of additions holds this many cards: SCRYFALL_PAGE from the search and the rest
# from the model (more when the search finds fewer).
ADD_COUNT = 20
SCRYFALL_PAGE = 10
# Cuts shown at first; the spares replace nothing but appear when more additions are picked.
CUT_COUNT = 20
CUT_SPARES = 20
# The model is asked for a few more picks than it needs: some fail the checks.
AI_EXTRA = 4
# Scryfall's first page; "show the next 10" pages through it.
SEARCH_LIMIT = 175
# A model cut of a card at least this share of the commander's EDHREC decks play (Sol Ring,
# Cultivate) goes below the other cuts: models call staples "generic" too readily.
PROVEN_SHARE = 0.5

# Scope terms the model adds despite the prompt ("id<=gu", "f:commander"); the server sets
# colors and format itself, so they are removed rather than the whole search refused.
_SCOPE_TERM_RE = re.compile(
    r"-?\b(?:id|identity|ci|commander|f|format|legal|banned|restricted|order|unique|include|"
    r"direction|dir|game|in|lang|display|prefer)\s*[:=<>!]+\s*(?:\"[^\"]*\"|[^\s()]+)",
    re.IGNORECASE,
)
_LANDFALL_RE = re.compile(r"landfall|whenever (?:a|one or more) lands? (?:you control )?enters?", re.IGNORECASE)
_FETCHES_LAND_RE = re.compile(
    r"search your library for [^.]*\b(?:lands?|plains|island|swamp|mountain|forest)\b", re.IGNORECASE
)


def _key(name: str) -> str:
    text = (name or "").lower().replace("’", "'").replace("‘", "'")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _front_key(name: str) -> str:
    return _key((name or "").split(" // ")[0])


def index_by_name(cards: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Scryfall cards by full-name and front-face keys."""
    index: dict[str, dict[str, Any]] = {}
    for data in cards:
        name = str((data or {}).get("name") or "")
        if name:
            index.setdefault(_key(name), data)
            index.setdefault(_front_key(name), data)
    return index


def find(index: dict[str, Any], name: str) -> Any:
    return index.get(_key(name)) or index.get(_front_key(name))


def merge_deck(cards: Iterable[MagicCard], command_names: set[str]) -> list[MagicCard]:
    """The deck as sent, one entry per card name (copies added up), commanders left out."""
    merged: dict[str, MagicCard] = {}
    for card in cards:
        name = " ".join((card.name or "").split())
        if not name or name.lower() in command_names or name.split(" // ")[0].lower() in command_names:
            continue
        key = _key(name)
        if key in merged:
            merged[key].count = (merged[key].count or 1) + max(1, card.count or 1)
        else:
            merged[key] = card.model_copy(update={"name": name, "count": max(1, card.count or 1)})
    return list(merged.values())


def edhrec_shares(recommendations: dict[str, list[dict[str, Any]]]) -> dict[str, float]:
    """Each card's share of the commander's EDHREC decks, by name key."""
    shares: dict[str, float] = {}
    for cards in recommendations.values():
        for card in cards:
            name = str(card.get("name") or "")
            try:
                share = float(card.get("num_decks") or 0) / float(card.get("potential_decks") or 0)
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            if name:
                shares[_front_key(name)] = max(shares.get(_front_key(name), 0.0), min(1.0, share))
    return shares


def played_label(name: str, shares: dict[str, float]) -> str:
    share = shares.get(_front_key(name))
    return f"edh {share:.0%}" if share is not None and share >= 0.01 else ""


def _is_land_card(card: MagicCard) -> bool:
    return "Land" in (card.type_line or "").split("//")[0]


def deck_lines(decklist: list[MagicCard], shares: dict[str, float]) -> str:
    """One prompt line per card: "1 Sol Ring (roles: ramp; played: edh 85%)"."""
    lines = []
    for card in decklist:
        details = []
        jobs = card_jobs(card.oracle_text, card.type_line)
        if jobs:
            details.append(f"roles: {jobs_label(jobs)}")
        elif _is_land_card(card):
            details.append("land")
        played = played_label(card.name, shares)
        if played:
            details.append(f"played: {played}")
        lines.append(f"{card.count or 1} {card.name}" + (f" ({'; '.join(details)})" if details else ""))
    return "\n".join(lines)


def strip_scope_terms(query: str) -> str:
    """The query without color-identity, format, legality or ordering terms."""
    text = " ".join(_SCOPE_TERM_RE.sub(" ", query or "").split())
    previous = None
    while text != previous:  # "(id<=g OR f:x)" -> "( OR )" -> "()" -> ""
        previous = text
        text = re.sub(r"\(\s*(?:or\s+)+", "(", text, flags=re.IGNORECASE)
        text = re.sub(r"(?:\s+or)+\s*\)", ")", text, flags=re.IGNORECASE)
        text = re.sub(r"\(\s*(?:or)?\s*\)", " ", text, flags=re.IGNORECASE)
        text = re.sub(r"^\s*or\s+|\s+or\s*$|\bor\s+or\b", "", " ".join(text.split()), flags=re.IGNORECASE)
        text = " ".join(text.split())
    return text


def search_query(fragment: str, identity: Iterable[str]) -> tuple[str, str]:
    """(terms, full query): the model's terms without scope terms, then scoped to the deck's
    colors, Commander and nonbasic cards. A search that is still unsafe comes back empty."""
    cleaned = sanitize_theme_queries([strip_scope_terms(fragment)], limit=1)
    if not cleaned:
        return "", ""
    terms = cleaned[0][:MAX_THEME_QUERY_CHARS]
    return terms, f"({terms}) -t:basic {_identity_filter(identity)}"


def name_keys(names: Iterable[str]) -> set[str]:
    keys: set[str] = set()
    for name in names:
        keys.add(_key(name))
        keys.add(_front_key(name))
    keys.discard("")
    return keys


def check_addition(
    data: dict[str, Any],
    identity: set[str],
    banned: set[str],
    command_names: set[str],
    blocked: set[str],
    card_cap: Optional[float],
    bracket: int,
    gamechangers: set[str],
    gamechanger_cap: Optional[int],
) -> Optional[str]:
    """Why a card can't be suggested (None when it can). ``blocked`` holds name keys of
    the deck's cards and of cards already suggested."""
    name = str(data.get("name") or "")
    reason = _is_valid(data, identity, banned, command_names)
    if reason:
        return reason
    if _key(name) in blocked or _front_key(name) in blocked:
        return "already in deck or suggested"
    if card_cap is not None and (price_of(data) or 0.0) > card_cap:
        return "over budget"
    if bracket < 5 and is_mass_land_denial(oracle_text(data)):
        return "mass land denial"
    if gamechanger_cap == 0 and name.lower() in gamechangers:
        return "game changer"
    return None


def advice_card(
    data: dict[str, Any],
    reason: str,
    source: str,
    shares: dict[str, float],
    gamechangers: set[str],
) -> AdviceCard:
    card = _to_card(data)
    card.category = None
    return AdviceCard(
        card=card,
        reason=" ".join(reason.split())[:300],
        source=source,  # type: ignore[arg-type]
        played=played_label(card.name, shares),
        game_changer=card.name.lower() in gamechangers,
    )


def model_entries(raw: Optional[dict[str, Any]], key: str) -> list[tuple[str, str]]:
    """(name, why) pairs from a list in the model's answer, first mention of a name kept."""
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in (raw or {}).get(key) or []:
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            continue
        name = " ".join(str(entry.get("name") or "").split())[:200]
        if not name or _key(name) in seen:
            continue
        seen.add(_key(name))
        entries.append((name, str(entry.get("why") or entry.get("reason") or "")))
    return entries


def must_go(card: MagicCard, identity: set[str], banned: set[str]) -> str:
    """Why a deck card can't stay at all ("" when it can)."""
    if not card.type_line:
        return "Scryfall doesn't know this card - check the spelling."
    if card.name.lower() in banned:
        return "Banned in Commander."
    if not set(card.color_identity or []) <= identity:
        return "Outside the commander's color identity, so not legal in this deck."
    return ""


def rank_cuts(
    model_cuts: list[tuple[str, str]],
    decklist: list[MagicCard],
    shares: dict[str, float],
    commander_name: str,
    limit: int = CUT_COUNT + CUT_SPARES,
    identity: Optional[set[str]] = None,
    banned: frozenset[str] | set[str] = frozenset(),
) -> list[AdviceCard]:
    """Cards that can't be in the deck first (unknown, banned, off-color), then the model's
    cuts (matched to the deck's spelling; lands and basics left to the mana base list), then
    the deck's least-played nonland cards; the model's cuts of proven staples come last."""
    index: dict[str, MagicCard] = {}
    for card in decklist:
        index.setdefault(_key(card.name), card)
        index.setdefault(_front_key(card.name), card)
    cuts: list[AdviceCard] = []
    taken: set[str] = set()

    def add(card: MagicCard, reason: str, source: str) -> None:
        taken.add(card.name)
        cut = card.model_copy(update={"count": 1})
        cuts.append(
            AdviceCard(
                card=cut,
                reason=" ".join(reason.split())[:300],
                source=source,  # type: ignore[arg-type]
                played=played_label(card.name, shares),
            )
        )

    if identity is not None:
        for card in decklist:
            reason = must_go(card, identity, set(banned))
            if reason and card.name not in BASIC_NAMES:
                add(card, reason, "edhrec")
    proven: list[tuple[MagicCard, str]] = []
    for name, why in model_cuts:
        card = index.get(_key(name)) or index.get(_front_key(name))
        if card is None or card.name in taken or _is_land_card(card) or card.name in BASIC_NAMES:
            continue
        if shares.get(_front_key(card.name), 0.0) >= PROVEN_SHARE:
            proven.append((card, why))
            continue
        add(card, why, "ai")
        if len(cuts) >= limit:
            return cuts

    def weakness(card: MagicCard) -> tuple[float, int, float]:
        share = shares.get(_front_key(card.name), 0.0)
        jobs = card_jobs(card.oracle_text, card.type_line)
        return (share, 1 if jobs else 0, -mana_value(card.model_dump()))

    rest = [
        c for c in decklist
        if c.name not in taken and not _is_land_card(c) and c.name not in BASIC_NAMES
    ]
    for card in sorted(rest, key=weakness):
        share = shares.get(_front_key(card.name))
        if share is not None and share >= 0.01:
            reason = f"Played in only {share:.0%} of {commander_name}'s decks on EDHREC."
        elif shares:
            reason = f"Not among EDHREC's cards for {commander_name}."
        else:
            reason = "One of the deck's least-proven cards."
        if not card_jobs(card.oracle_text, card.type_line):
            reason += " Does none of the deck's core jobs (ramp, draw, removal, protection)."
        if any(card is c for c, _ in proven):
            continue
        add(card, reason, "edhrec")
        if len(cuts) >= limit:
            return cuts
    for card, why in proven:
        if len(cuts) >= limit:
            break
        if card.name not in taken:
            add(card, why, "ai")
    return cuts


def cares_about_landfall(*texts: str) -> bool:
    return any(_LANDFALL_RE.search(text or "") for text in texts)


def mana_advice(
    decklist: list[MagicCard],
    lands: list[dict[str, Any]],
    identity: set[str],
    bracket: int,
    landfall: bool = False,
) -> tuple[list[AdviceCard], list[AdviceCard], list[str]]:
    """(lands to cut, lands to add, notes): the build's mana-base rules run on a copy of the
    deck. Lands that always enter tapped and basics above the color count's cap make way for
    untapped lands that fix the deck's colors. In a ``landfall`` deck, lands that fetch other
    lands (Evolving Wilds, Krosan Verge) stay: each is two landfall triggers."""
    notes: list[str] = []
    colors = len(identity)
    nonland = [c for c in decklist if not _is_land_card(c)]
    land_count = sum(c.count or 1 for c in decklist if _is_land_card(c))
    curve = [mana_value(c.model_dump()) for c in nonland for _ in range(c.count or 1)]
    average = sum(curve) / len(curve) if curve else 0.0
    wanted = recommended_lands(colors, average, bracket)
    if land_count < wanted - 1:
        notes.append(
            f"The deck runs {land_count} lands; about {wanted} suits its curve (average mana value "
            f"{average:.1f}) - consider cutting a spell or two for lands."
        )
    elif land_count > wanted + 1:
        notes.append(f"The deck runs {land_count} lands; about {wanted} is enough for its curve.")
    if colors < 2:
        slow = [c.name for c in decklist if is_slow_land(c)]
        notes.append(
            "One color: no dual lands to add."
            + (f" Lands that always enter tapped: {', '.join(slow)}." if slow else "")
        )
        return [], [], notes
    work = [c.model_copy() for c in decklist]
    ignored: list[str] = []
    keep = {
        c.name for c in decklist if landfall and _is_land_card(c) and _FETCHES_LAND_RE.search(c.oracle_text or "")
    }
    swaps = mana_base_swaps(work, lands, identity, keep, bracket, ignored)
    swaps += basics_to_duals(work, lands, identity, bracket, ignored)
    cut_counts: Counter = Counter()
    cut_cards: dict[str, MagicCard] = {}
    adds: list[AdviceCard] = []
    for swap in swaps:
        for card in swap.removed:
            cut_counts[card.name] += card.count or 1
            cut_cards.setdefault(card.name, card)
        for card in swap.added:
            data = card.model_dump()
            adds.append(
                AdviceCard(
                    card=card.model_copy(update={"category": None}),
                    reason=f"Can enter untapped and makes {_joined_colors(_land_colors(data, identity))}.",
                    source="mana",
                )
            )
    basics_total = sum(c.count or 1 for c in decklist if _basic_color(c) in identity)
    cap = max_basics(colors)
    cuts: list[AdviceCard] = []
    for name, count in cut_counts.items():
        card = cut_cards[name].model_copy(update={"count": count})
        if _basic_color(card):
            reason = (
                f"{basics_total} basics is more than a {colors}-color deck wants (about {cap}); "
                f"{count} can become lands that make two or more colors."
            )
        else:
            reason = "Always enters tapped and only makes mana - a slow start for the turn you play it."
        cuts.append(AdviceCard(card=card, reason=reason, source="mana"))
    if not swaps:
        notes.append("The mana base already looks good: no tapped lands or extra basics to replace.")
    return cuts, adds, notes
