"""Decklist conversion and normalization shared by builds and revisions.

Turns raw LLM/heuristic card entries into ``MagicCard`` objects, enforces
singleton rules, deck size and bracket limits on a revised list, and
parses the LLM's substitution blocks.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Optional

from ..constants import (
    bracket_rules,
    FAST_MANA_GAMECHANGERS,
    GAMECHANGERS,
    is_mass_land_denial,
    takes_extra_turn,
)
from ..models.schemas import DeckSubstitution, MagicCard, MagicCardFace, ScryfallImageUris
from .card_pool import BASIC_NAMES as _BASIC_NAMES, price_text
from .land_base import _pad_with_basics, _trim_to_size


DECK_SIZE = 99  # cards in the 99, commander is tracked separately


DECK_SIZE_WITH_PARTNER = 98  # max non-commander cards when a partner is present


def _deck_size(secondary_commander_card: Optional[dict[str, Any]]) -> int:
    """Cards in the deck besides the command zone (one fewer with a partner/background)."""
    return DECK_SIZE_WITH_PARTNER if secondary_commander_card else DECK_SIZE


def _to_card(card: dict[str, Any]) -> MagicCard:
    """Convert a raw Scryfall commander payload into the API's ``MagicCard`` model."""
    return MagicCard(
        name=card.get("name", ""),
        count=1,
        category="Commander",
        scryfall_id=card.get("id"),
        mana_cost=card.get("mana_cost"),
        produced_mana=card.get("produced_mana") or [],
        type_line=card.get("type_line"),
        oracle_text=card.get("oracle_text"),
        price=price_text(card),
        colors=card.get("colors") or [],
        color_identity=card.get("color_identity") or [],
        image_uris=_to_image_uris(card.get("image_uris")),
        card_faces=_to_card_faces(card.get("card_faces")),
    )


def _to_image_uris(image_uris: Any) -> Optional[ScryfallImageUris]:
    """Validate a raw ``image_uris`` mapping into the typed schema model."""
    if not isinstance(image_uris, dict):
        return None
    return ScryfallImageUris.model_validate(image_uris)


def _to_card_faces(card_faces: Any) -> list[MagicCardFace]:
    """Validate a raw ``card_faces`` list into typed face models."""
    if not isinstance(card_faces, list):
        return []
    return [MagicCardFace.model_validate(face) for face in card_faces if isinstance(face, dict)]


def _normalize_substitutions(raw_substitutions: Any) -> list[DeckSubstitution]:
    """Normalize LLM substitution payloads into typed substitution objects."""
    if not isinstance(raw_substitutions, list):
        return []
    substitutions: list[DeckSubstitution] = []
    for entry in raw_substitutions:
        if not isinstance(entry, dict):
            continue
        removed = _normalize_swap_cards(entry.get("removed"))
        added = _normalize_swap_cards(entry.get("added"))
        explanation = str(entry.get("explanation") or entry.get("reason") or "").strip()
        if not removed and not added:
            continue
        substitutions.append(
            DeckSubstitution(
                removed=removed,
                added=added,
                explanation=explanation or "(no substitution explanation provided)",
            )
        )
    return substitutions


def _normalize_swap_cards(raw_cards: Any) -> list[MagicCard]:
    """Normalize the added/removed card lists inside an LLM substitution entry."""
    if isinstance(raw_cards, str):
        raw_cards = [{"name": raw_cards, "count": 1}]
    if not isinstance(raw_cards, list):
        return []

    normalized: list[MagicCard] = []
    for entry in raw_cards:
        if isinstance(entry, str):
            name = entry.strip()
            count = 1
        elif isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            try:
                count = int(entry.get("count") or 1)
            except (TypeError, ValueError):
                count = 1
        else:
            continue
        if not name:
            continue
        normalized.append(MagicCard(name=name, count=max(1, count)))
    return normalized


def _decklist_signature(decklist: list[MagicCard]) -> list[tuple[str, int]]:
    """Create a stable deck identity using card names and counts only."""
    return sorted(
        ((card.name.strip().lower(), int(card.count or 1)) for card in decklist if card.name.strip()),
        key=lambda item: (item[0], item[1]),
    )


def _with_scryfall_text(
    raw_list: list[Any], prefetched_cards: dict[str, dict[str, Any]]
) -> list[Any]:
    """Copy oracle text, type line and card faces from prefetched Scryfall data onto raw LLM entries."""
    enriched: list[Any] = []
    for entry in raw_list:
        if isinstance(entry, dict):
            data = prefetched_cards.get(str(entry.get("name") or "").strip().lower())
            if data:
                entry = dict(entry)
                if not entry.get("oracle_text"):
                    entry["oracle_text"] = data.get("oracle_text") or ""
                if not entry.get("type_line") and data.get("type_line"):
                    entry["type_line"] = data["type_line"]
                if data.get("card_faces") and "card_faces" not in entry:
                    entry["card_faces"] = data["card_faces"]
        enriched.append(entry)
    return enriched


def _normalize_decklist(
    raw_list: list[Any],
    commander_card: dict[str, Any],
    notes: list[str],
    secondary_commander_card: Optional[dict[str, Any]] = None,
) -> list[MagicCard]:
    """Enforce singleton rules and size constraints on a raw 99-card decklist."""
    commander_names = {
        (commander_card.get("name") or "").lower(),
        (secondary_commander_card or {}).get("name", "").lower(),
    }
    
    total_cards_for_deck = _deck_size(secondary_commander_card)
    seen: dict[str, MagicCard] = {}
    
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
            
        name = (entry.get("name") or "").strip()
        if not name or name.lower() in commander_names:
            continue
            
        try:
            count = int(entry.get("count") or 1)
        except (TypeError, ValueError):
            count = 1
        count = max(1, count)
        
        category = (entry.get("category") or "").strip() or None
        key = name.lower()
        is_basic = name in _BASIC_NAMES

        # Check if the card allows any number in a deck (including checking card_faces layout)
        oracle_text = (entry.get("oracle_text") or "").lower()
        allows_any_number = "a deck can have any number of cards named" in oracle_text
        
        if not allows_any_number and "card_faces" in entry:
            allows_any_number = any(
                "a deck can have any number of cards named" in (face.get("oracle_text") or "").lower()
                for face in entry["card_faces"]
            )

        # Handle duplicate entries found in the raw input parsing stream
        if key in seen:
            if is_basic or allows_any_number:
                seen[key].count += count
            else:
                # Enforce singleton behavior for normal duplicate rows
                pass 
            continue  # Explicitly move to next entry

        # Enforce count = 1 for normal cards on their very first structural pass
        if not is_basic and not allows_any_number:
            count = 1
            
        type_line = entry.get("type_line") if isinstance(entry.get("type_line"), str) else None
        seen[key] = MagicCard(name=name, count=count, category=category, type_line=type_line)

    # Calculate current size state
    total = sum(card.count for card in seen.values())
    
    if total > total_cards_for_deck:
        notes.append(f"Trimmed {total - total_cards_for_deck} extra cards to reach {total_cards_for_deck}.")
        _trim_to_size(seen, total_cards_for_deck)
    elif total < total_cards_for_deck:
        notes.append(f"Padded {total_cards_for_deck - total} basic lands to reach {total_cards_for_deck}.")
        _pad_with_basics(seen, commander_card, total_cards_for_deck - total)

    return list(seen.values())


def _enforce_gamechanger_limit(
    raw_list: list[Any], bracket: int, notes: list[str], gamechangers: Optional[set[str]] = None
) -> list[Any]:
    """Drop cards over the bracket's limits from a candidate list (earliest entries are kept).

    Covers the Game Changer cap, the fast-mana Game Changer cap, extra-turn cards (at most
    one below bracket 4) and mass land denial (bracket 5 only). The last two are read from
    rules text, so entries need ``oracle_text`` (``_with_scryfall_text`` adds it).
    """
    rules = bracket_rules(bracket)
    source_names = gamechangers or {name.lower() for name in GAMECHANGERS}
    gamechanger_names = {name.strip().lower() for name in source_names if name}
    kept: list[Any] = []
    counts: Counter = Counter()
    dropped: dict[str, list[str]] = {}

    def over(kind: str, limit: Optional[int]) -> bool:
        return limit is not None and counts[kind] >= limit

    for entry in raw_list:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        name = (entry.get("name") or "").strip()
        key = name.lower()
        text = entry.get("oracle_text") or " // ".join(
            (face or {}).get("oracle_text") or "" for face in entry.get("card_faces") or []
        )
        kinds = {
            "gc": key in gamechanger_names,
            "fast": key in FAST_MANA_GAMECHANGERS,
            "turns": takes_extra_turn(text),
        }
        reason = None
        if not rules.mass_land_denial and is_mass_land_denial(text):
            reason = "mass land denial"
        elif kinds["gc"] and over("gc", rules.max_gamechangers):
            reason = f"over the limit of {rules.max_gamechangers} Game Changers"
        elif kinds["fast"] and over("fast", rules.max_fast_mana):
            reason = (
                "fast-mana Game Changers"
                if rules.max_fast_mana == 0
                else f"over the limit of {rules.max_fast_mana} fast-mana Game Changers"
            )
        elif kinds["turns"] and over("turns", rules.max_extra_turn_cards):
            reason = "more than one extra-turn card"
        if reason:
            dropped.setdefault(reason, []).append(name)
            continue
        counts.update(kind for kind, applies in kinds.items() if applies)
        kept.append(entry)
    for reason, names in dropped.items():
        notes.append(
            f"Removed card(s) the {rules.name} bracket (bracket {bracket}) doesn't allow - "
            f"{reason}: {', '.join(names)}."
        )
    return kept


def _card_counts(cards: Iterable[Any]) -> Counter:
    """Name (lowercased) -> total count, for dicts or MagicCards."""
    counts: Counter = Counter()
    for card in cards:
        name = card.get("name") if isinstance(card, dict) else getattr(card, "name", None)
        count = card.get("count") if isinstance(card, dict) else getattr(card, "count", 1)
        key = str(name or "").strip().lower()
        if key:
            try:
                counts[key] += max(1, int(count or 1))
            except (TypeError, ValueError):
                counts[key] += 1
    return counts


def _card_reference_names(card: dict[str, Any]) -> set[str]:
    """Collect all useful names that can legitimately identify a Scryfall card."""
    names = {
        str(card.get("name") or "").strip().lower(),
        str(card.get("printed_name") or "").strip().lower(),
    }
    for face in card.get("card_faces") or []:
        if not isinstance(face, dict):
            continue
        names.add(str(face.get("name") or "").strip().lower())
        names.add(str(face.get("printed_name") or "").strip().lower())
    return {name for name in names if name}


def _card_matches_requested_name(card: dict[str, Any], requested_name: str) -> bool:
    """Check whether a requested name matches any canonical or alternate card name."""
    return requested_name.strip().lower() in _card_reference_names(card)
