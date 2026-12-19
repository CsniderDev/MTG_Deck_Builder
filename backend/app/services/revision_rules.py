"""Rules that carry a deck's intent across revisions.

Plan carry-over and theme changes (``_DIRECTION_WORDS``), cards the user asked
to cut (``_requested_cuts``), cards that must stay out (``cut_cards``) and cards
that must stay in (``kept_cards``).
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from ..models.schemas import DeckPlan, DeckSubstitution, MagicCard
from .budget import replacement_for
from .card_pool import (
    _to_deck_card,
    BASIC_NAMES as _BASIC_NAMES,
    fallback_theme_queries,
    sanitize_theme_queries,
)
from .decklist import _to_card


def _carry_plan(
    plan: Optional[DeckPlan],
    budget: Optional[float],
    kept_cards: list[str],
    cut_cards: Optional[list[str]] = None,
) -> Optional[DeckPlan]:
    """Carry the revision's budget (possibly newly set or lifted), kept and cut cards on the plan."""
    cut_cards = cut_cards or []
    if plan is None:
        if budget is None and not kept_cards and not cut_cards:
            return None
        plan = DeckPlan()
    return plan.model_copy(
        update={
            "budget": budget,
            "kept_cards": kept_cards[:200],
            "cut_cards": cut_cards[-MAX_CUT_CARDS:],
        }
    )


MAX_PLAN_QUERIES = 6  # a plan's own theme searches plus a revision's subtheme searches


MAX_CUT_CARDS = 300


# Words that suggest a change request is about the deck's theme or direction. A match
# only triggers the (cheap) planning step, which decides whether anything changes.
_DIRECTION_WORDS = re.compile(
    r"\b(sub-?themes?|themes?|themed|archetype|strateg\w*|game ?plan|direction|pivot\w*|"
    r"switch\w*|lean\w* (?:more |harder |heavily )?(?:in|into|towards?)|focus\w* (?:more )?on|"
    r"build (?:it |this )?around|turn (?:it|this|the deck) into|make (?:it|this|the deck) (?:a|an|more)|"
    r"synerg\w*|tribal|typal|package|splash\w*|matters)\b",
    re.I,
)


def _wants_direction_change(text: str) -> bool:
    return bool(_DIRECTION_WORDS.search(text or ""))


# Requests about the deck's overall quality or cohesion: they need a real round of swaps
# (the model tends to answer them with two or three), and so do requests that target a
# whole group of cards ("the generic ramp", "every card that doesn't...").
_QUALITY_WORDS = re.compile(
    r"\b(cohesi\w*|cohere\w*|tighten\w*|streamlin\w*|optimi[sz]\w*|improv\w*|upgrad\w*|"
    r"tun(?:e|ing)\b|better|stronger|weak\w*|clunky|refin\w*|polish\w*|clean (?:it |this )?up|"
    r"synerg\w*|more focused|on-?theme|off-?theme)",
    re.I,
)
_GROUP_WORDS = re.compile(
    r"\b(generic|all (?:the|of the|my)|every|any (?:card|of the)|cards? that (?:don'?t|do not|doesn'?t)|"
    r"the rest|staples|filler|goodstuff|good stuff)\b",
    re.I,
)
# Upgrading a deck (a precon) to bracket 3+: online upgrade guides swap about 20 nonland
# cards, and the mana base is upgraded on top of that (revision_upgrades).
# Deck-level wording only: "upgrade Sol Ring to Mana Crypt" is a single swap.
_UPGRADE_WORDS = re.compile(
    r"\b(?:precon\w*|pre-?constructed|bracket\s*(?:[345]|three|four|five)|b[345]|high[- ]power|cedh)\b"
    r"|\b(?:upgrad\w*|power(?:ed)? up)\s+(?:this|the|my|it|our)\b(?:\s+(?:deck|list|decklist|precon))?",
    re.I,
)
UPGRADE_SWAP_TARGET = 20
UPGRADE_MIN_BRACKET = 3
QUALITY_SWAP_TARGET = 8
GROUP_SWAP_TARGET = 5
MAX_SWAP_TARGET = 40


def _is_upgrade(change_request: str, bracket: int) -> bool:
    """An upgrade request ("upgrade this precon", "make it bracket 4") at bracket 3 or up."""
    return bracket >= UPGRADE_MIN_BRACKET and bool(_UPGRADE_WORDS.search(change_request or ""))


def _swap_target(
    change_request: str,
    requested_cuts: list[str],
    direction: Optional[dict[str, Any]] = None,
    planner: Any = None,
    upgrade: bool = False,
) -> int:
    """How many swaps a revision should make, so a vague request still changes the deck.

    The largest of: the theme-change plan's target, the planning step's own estimate
    (kept even when it found no theme change), one per card the request cuts, and a floor
    for quality/cohesion wording or requests aimed at a group of cards.
    """
    estimates = [1, len(requested_cuts)]
    if direction:
        estimates.append(int(direction.get("swap_target") or 0))
    if isinstance(planner, dict):
        try:
            estimates.append(int(planner.get("swap_target") or 0))
        except (TypeError, ValueError):
            pass
    if _QUALITY_WORDS.search(change_request or ""):
        estimates.append(QUALITY_SWAP_TARGET)
    if _GROUP_WORDS.search(change_request or ""):
        estimates.append(GROUP_SWAP_TARGET)
    if upgrade:
        estimates.append(UPGRADE_SWAP_TARGET)
    return max(1, min(MAX_SWAP_TARGET, max(estimates)))


def _parse_direction(raw: Any, change_request: str) -> Optional[dict[str, Any]]:
    """The planning step's answer when it adds a subtheme or a new plan, else None."""
    if not isinstance(raw, dict):
        return None
    change = re.sub(r"[\s-]+", "_", str(raw.get("change") or "").strip().lower())
    if change not in ("subtheme", "new_plan"):
        return None
    strategy = " ".join(str(raw.get("strategy") or "").split())[:2000]
    if not strategy:
        return None
    queries = sanitize_theme_queries(raw.get("theme_queries"), limit=3) or fallback_theme_queries(
        change_request
    )[:3]
    try:
        swap_target = max(0, min(40, int(raw.get("swap_target") or 0)))
    except (TypeError, ValueError):
        swap_target = 0
    return {
        "change": change,
        "strategy": strategy,
        "concept": " ".join(str(raw.get("concept") or "").split())[:2000] or strategy,
        "theme_queries": queries,
        "avoid_queries": sanitize_theme_queries(raw.get("avoid_queries"))[:3],
        "swap_target": swap_target,
    }


def _direction_plan(
    prior: Optional[DeckPlan], direction: dict[str, Any], notes: list[str]
) -> DeckPlan:
    """The plan after a revision that added a subtheme or changed the game plan."""
    new_queries = list(direction["theme_queries"])
    if direction["change"] == "subtheme":
        queries = list(dict.fromkeys(new_queries + list(prior.theme_queries if prior else [])))
        notes.append(f"Added a subtheme to the game plan: {direction['strategy']}")
    else:
        queries = new_queries
        notes.append(f"Game plan changed per your request: {direction['strategy']}")
    base = prior or DeckPlan()
    return base.model_copy(
        update={
            "strategy": direction["strategy"],
            "concept": direction["concept"],
            "theme_queries": queries[:MAX_PLAN_QUERIES],
            "avoid_queries": [q for q in direction["avoid_queries"] if q not in queries][:3],
        }
    )


def _card_aliases(name: str) -> list[str]:
    """A card's full name plus, for double-faced cards, its front face's name."""
    name = name.strip()
    aliases = [name]
    if " // " in name:
        aliases.append(name.split(" // ")[0].strip())
    return [a for a in aliases if a]


def _name_pattern(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w'])" + re.escape(name) + r"(?![\w'])", re.I)


def _mentions(text: str, name: str) -> bool:
    """Whether ``text`` names the card (whole words, case-insensitive)."""
    return bool(text) and any(_name_pattern(alias).search(text) for alias in _card_aliases(name))


_CUT_WORDS = re.compile(
    r"\b(remove|removing|cut|cutting|drop|dropping|replace|replacing|swap(?:ping)? out|"
    r"take out|taking out|get rid of|getting rid of|ditch|ditching|no more|without|axe|"
    r"don'?t want|do not want|don'?t like|do not like|instead of)\b",
    re.I,
)


_ADD_WORDS = re.compile(
    r"\b(add|adding|include|including|keep|keeping|bring back|put in|with|for|more|want|"
    r"use|using|like)\b",
    re.I,
)


_CUT_AFTER = re.compile(r"^[\s,]*(?:(?:needs?|has|have) to go|(?:should|must|can) go|is out)\b", re.I)


def _requested_cuts(text: str, deck_names: Iterable[str]) -> list[str]:
    """Deck cards the change request asks to remove ("cut Sol Ring", "replace X with Y").

    A card counts when the nearest instruction word before it in its sentence is a
    removal word (remove, cut, replace, swap out...), or it is followed by "has to go".
    """
    if not text:
        return []
    names = sorted(
        {n.strip() for n in deck_names if n and n.strip() not in _BASIC_NAMES}, key=len, reverse=True
    )
    cuts: list[tuple[int, int, str]] = []
    for index, sentence in enumerate(re.split(r"[.!?;\n]+", text)):
        taken: list[tuple[int, int]] = []
        for name in names:
            for alias in _card_aliases(name):
                match = _name_pattern(alias).search(sentence)
                if match is None or any(s < match.end() and match.start() < e for s, e in taken):
                    continue
                taken.append(match.span())
                before = sentence[: match.start()]
                cut_at = max((m.end() for m in _CUT_WORDS.finditer(before)), default=-1)
                add_at = max((m.end() for m in _ADD_WORDS.finditer(before)), default=-1)
                if (cut_at >= 0 and cut_at >= add_at) or _CUT_AFTER.match(sentence[match.end():]):
                    cuts.append((index, match.start(), name))
                break
    return list(dict.fromkeys(name for _, _, name in sorted(cuts)))


def _adds_any(llm_result: dict[str, Any], keys: set[str]) -> bool:
    return any(
        str(card.get("name") or "").strip().lower() in keys
        for sub in llm_result.get("substitutions") or []
        if isinstance(sub, dict)
        for card in sub.get("added") or []
        if isinstance(card, dict)
    )


def _replace_blocked_additions(
    llm_result: dict[str, Any],
    blocked: set[str],
    candidates: list[Any],
    unavailable: set[str],
    card_data: dict[str, dict[str, Any]],
    max_price: Optional[float],
) -> dict[str, Any]:
    """Swap out suggested additions of cards the user removed earlier.

    Each one is replaced by a candidate doing the same job (so the swap the user asked
    for still happens); with no candidate the addition is dropped, and the uneven-swap
    handling then puts the removed card back.
    """
    taken = set(unavailable) | blocked
    for sub in llm_result.get("substitutions") or []:
        if isinstance(sub, dict):
            taken.update(
                str(c.get("name") or "").strip().lower() for c in sub.get("added") or [] if isinstance(c, dict)
            )
    replaced: list[str] = []
    dropped: list[str] = []
    subs = []
    for sub in llm_result.get("substitutions") or []:
        if not isinstance(sub, dict):
            continue
        added = []
        for card in sub.get("added") or []:
            if not isinstance(card, dict):
                continue
            name = str(card.get("name") or "").strip()
            if name.lower() not in blocked:
                added.append(card)
                continue
            data = card_data.get(name.lower())
            model = _to_card(data) if data else MagicCard(name=name, count=1, category=card.get("category"))
            alt = replacement_for(model, candidates, taken, max_price=max_price)
            if alt is None:
                dropped.append(name)
                continue
            taken.add(alt.key)
            card_data[alt.key] = alt.data
            added.append({"name": alt.name, "count": 1, "category": card.get("category")})
            replaced.append(f"{name} -> {alt.name}")
        subs.append({**sub, "added": added})
    notes = list(llm_result.get("notes") or [])
    if replaced:
        notes.append(
            "Kept out card(s) you removed in an earlier revision (name one in a request to "
            f"bring it back): {'; '.join(replaced)}."
        )
    if dropped:
        notes.append(
            f"Skipped re-adding card(s) you removed earlier: {', '.join(dict.fromkeys(dropped))}."
        )
    return {**llm_result, "substitutions": subs, "notes": notes}


def _force_requested_cuts(
    decklist: list[MagicCard],
    names: set[str],
    candidates: list[Any],
    unavailable: set[str],
    max_price: Optional[float],
    notes: list[str],
) -> list[DeckSubstitution]:
    """Remove cards the user asked to cut that the model left in, each for a same-job card."""
    taken = set(unavailable)
    swaps: list[DeckSubstitution] = []
    missed: list[str] = []
    for card in [c for c in decklist if c.name.lower() in names]:
        alt = replacement_for(card, candidates, taken, max_price=max_price)
        if alt is None:
            missed.append(card.name)
            continue
        taken.add(alt.key)
        stand_in = _to_deck_card(alt)
        stand_in.category = card.category or stand_in.category
        removed = card.model_copy(update={"count": 1})
        if (card.count or 1) > 1:
            card.count -= 1
            decklist.append(stand_in)
        else:
            decklist[decklist.index(card)] = stand_in
        swaps.append(
            DeckSubstitution(
                removed=[removed],
                added=[stand_in],
                explanation=f"You asked to remove {card.name}; {alt.name} takes its place.",
            )
        )
    if swaps:
        notes.append(
            "Removed the card(s) you asked to cut that the suggestions had kept: "
            f"{', '.join(s.removed[0].name for s in swaps)}."
        )
    if missed:
        notes.append(f"Couldn't find a replacement for: {', '.join(missed)} - they're still in the deck.")
    return swaps


def _next_cut_cards(
    prior_cut: list[str],
    substitutions: list[DeckSubstitution],
    requested_cuts: list[str],
    final_keys: set[str],
) -> list[str]:
    """Cards to keep out of later revisions: earlier cuts plus this revision's removals.

    A card back in the deck (re-added on request) is no longer cut.
    """
    names = list(prior_cut)
    names += [card.name for sub in substitutions for card in sub.removed if card.name not in _BASIC_NAMES]
    names += requested_cuts
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        key = name.strip().lower()
        if not key or key in seen or key in final_keys:
            continue
        seen.add(key)
        result.append(name.strip())
    return result[-MAX_CUT_CARDS:]


def _kept_cards(plan: Optional[DeckPlan], previous_decklist: list[MagicCard]) -> list[str]:
    """Kept (reverted-in) card names that are still in the deck, in the deck's spelling."""
    if plan is None or not plan.kept_cards:
        return []
    in_deck = {card.name.lower(): card.name for card in previous_decklist if card.name not in _BASIC_NAMES}
    names = [in_deck[name.strip().lower()] for name in plan.kept_cards if name.strip().lower() in in_deck]
    return list(dict.fromkeys(names))


def _protect_locked_cards(llm_result: dict[str, Any], locked: set[str]) -> dict[str, Any]:
    """Take kept cards out of every swap's "removed" list.

    A swap that only removed a kept card is left adding cards with nothing removed, and
    the uneven-swap handling then drops its additions - so the kept card stays and the
    deck keeps its size.
    """
    keys = {name.lower() for name in locked}
    blocked: list[str] = []
    subs = []
    for sub in llm_result.get("substitutions") or []:
        if not isinstance(sub, dict):
            continue
        removed = [c for c in sub.get("removed") or [] if isinstance(c, dict)]
        kept = [c for c in removed if str(c.get("name") or "").strip().lower() not in keys]
        blocked.extend(str(c.get("name")) for c in removed if c not in kept)
        subs.append({**sub, "removed": kept})
    if not blocked:
        return llm_result
    notes = list(llm_result.get("notes") or [])
    notes.append(
        "Kept card(s) you restored by reverting a swap (name them in a request to change "
        f"them): {', '.join(dict.fromkeys(blocked))}."
    )
    return {**llm_result, "substitutions": subs, "notes": notes}


def _next_plan(
    prior: Optional[DeckPlan], llm_result: Optional[dict[str, Any]], notes: list[str]
) -> Optional[DeckPlan]:
    """The plan to carry into the next revision.

    The prior plan is kept unless the LLM reports that the change request explicitly
    changed it. Decks with no recorded plan (imported lists) adopt the one the LLM
    inferred, so later revisions stay on it.
    """
    returned = (llm_result or {}).get("plan")
    if not isinstance(returned, dict):
        return prior
    strategy = str(returned.get("strategy") or "").strip()[:2000]
    queries = sanitize_theme_queries(returned.get("theme_queries"))
    if prior is None:
        return DeckPlan(strategy=strategy, theme_queries=queries) if strategy else None
    if not prior.strategy.strip():
        if not strategy:
            return prior
        return prior.model_copy(update={"strategy": strategy, "theme_queries": queries or prior.theme_queries})
    if returned.get("changed") is True and strategy:
        notes.append(f"Game plan updated per your request: {strategy}")
        return DeckPlan(
            strategy=strategy,
            concept=strategy,
            theme_queries=queries or prior.theme_queries,
            # A new plan may embrace a theme the old one avoided.
            avoid_queries=sanitize_theme_queries(returned.get("avoid_queries"))[:3],
            budget=prior.budget,
        )
    return prior
