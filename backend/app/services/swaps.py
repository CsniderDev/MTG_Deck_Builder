"""Applying and tidying the swaps a revision proposes.

Applies the LLM's listed swaps to the previous decklist, reconciles them with
the final list, undoes swaps that cut lands or break the budget, and drops
cards that failed validation.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Optional

from ..models.schemas import DeckSubstitution, MagicCard
from .budget import cheaper_alternative, deck_total, price_of
from .card_pool import _to_deck_card, BASIC_NAMES as _BASIC_NAMES, price_text
from .land_base import _land_count, _MIN_LANDS
from .decklist import _card_counts, _to_card


def _revert_land_cutting_swaps(
    decklist: list[MagicCard],
    substitutions: list[DeckSubstitution],
    card_data: dict[str, dict[str, Any]],
    notes: list[str],
) -> tuple[list[MagicCard], list[DeckSubstitution]]:
    """Undo swaps that replaced lands with spells while the deck is under the land floor.

    Latest swaps are undone first, and only until the deck is back at ``_MIN_LANDS``:
    the removed land comes back and the added spell goes out, so the deck keeps the
    same size and no unrelated card has to be cut.
    """
    if _land_count(decklist) >= _MIN_LANDS:
        return decklist, substitutions

    def is_land_name(name: str) -> bool:
        if name in _BASIC_NAMES:
            return True
        data = card_data.get(name.strip().lower()) or {}
        return "Land" in (data.get("type_line") or "").split("//")[0]

    by_name = {card.name.lower(): card for card in decklist}
    kept = list(substitutions)
    reverted: list[str] = []
    for sub in reversed(substitutions):
        if _land_count(decklist) >= _MIN_LANDS:
            break
        removed_lands = [c for c in sub.removed if is_land_name(c.name)]
        added_lands = [c for c in sub.added if is_land_name(c.name)]
        if not removed_lands or added_lands:
            continue
        for card in sub.added:
            existing = by_name.get(card.name.lower())
            if existing is not None:
                existing.count -= max(1, card.count or 1)
                if existing.count <= 0:
                    decklist.remove(existing)
                    by_name.pop(card.name.lower(), None)
        for card in sub.removed:
            count = max(1, card.count or 1)
            existing = by_name.get(card.name.lower())
            if existing is not None:
                existing.count += count
            else:
                data = card_data.get(card.name.strip().lower())
                restored = _to_card(data) if data else MagicCard(name=card.name)
                restored.count = count
                restored.category = "Land" if is_land_name(card.name) else card.category
                decklist.append(restored)
                by_name[card.name.lower()] = restored
        kept.remove(sub)
        reverted.append(
            f"{', '.join(c.name for c in sub.removed)} -> {', '.join(c.name for c in sub.added)}"
        )
    if reverted:
        notes.append(
            f"Undid {len(reverted)} swap(s) that would have dropped the deck below {_MIN_LANDS} lands: "
            f"{'; '.join(reverted)}."
        )
    return decklist, kept


def _swaps_from_decklist_diff(
    previous_payload: list[dict[str, Any]], decklist: list[Any]
) -> list[dict[str, Any]]:
    """Turn a full revised list into swaps (removed[i] paired with added[i])."""
    before = _card_counts(previous_payload)
    after = _card_counts(e for e in decklist if isinstance(e, dict))
    names = {}
    for card in list(previous_payload) + [e for e in decklist if isinstance(e, dict)]:
        names.setdefault(str(card.get("name") or "").strip().lower(), str(card.get("name") or "").strip())
    removed = [{"name": names[k], "count": before[k] - after[k]} for k in before if before[k] > after[k]]
    added = [{"name": names[k], "count": after[k] - before[k]} for k in after if after[k] > before[k]]
    swaps = []
    for i in range(max(len(removed), len(added))):
        swaps.append(
            {
                "removed": removed[i : i + 1],
                "added": added[i : i + 1],
                "explanation": "Change from the revised list.",
            }
        )
    return swaps


def _apply_listed_swaps(
    llm_result: dict[str, Any],
    previous_payload: list[dict[str, Any]],
    deck_size: Optional[int] = None,
) -> dict[str, Any]:
    """Make the revised decklist match the swaps the LLM listed.

    LLMs often describe a swap ("X -> Y") but forget to take X out of (or put Y into)
    the decklist they return, so the UI showed replacements that never happened. Each
    swap is applied relative to the previous deck: a removed card ends up at most at its
    previous count minus the swapped count, an added card at least at its previous count
    plus the swapped count.
    """
    subs = [s for s in llm_result.get("substitutions") or [] if isinstance(s, dict)]
    if not subs:
        return llm_result
    previous = _card_counts(previous_payload)
    entries: list[dict[str, Any]] = [dict(e) for e in llm_result.get("decklist") or [] if isinstance(e, dict)]
    by_key = {str(e.get("name") or "").strip().lower(): e for e in entries}
    current = _card_counts(entries)
    fixed: list[str] = []

    # Singleton: a nonbasic card can only be added once, and never when the deck already
    # has it. Models sometimes reuse one addition in several swaps; the repeats are
    # dropped here, which leaves those swaps uneven, so the evening-out below puts their
    # removed cards back instead of the deck coming up short.
    seen_added: set[str] = set()
    duplicates: list[str] = []
    for sub in subs:
        kept_added = []
        for card in sub.get("added") or []:
            if not isinstance(card, dict):
                continue
            name = str(card.get("name") or "").strip()
            key = name.lower()
            if name not in _BASIC_NAMES and (key in seen_added or previous[key] > 0):
                duplicates.append(name)
                continue
            seen_added.add(key)
            kept_added.append(card)
        sub["added"] = kept_added

    def set_count(name: str, key: str, count: int, category: Optional[str] = None) -> None:
        if key in by_key:
            if count <= 0:
                entries.remove(by_key.pop(key))
            else:
                by_key[key]["count"] = count
        elif count > 0:
            entry = {"name": name, "count": count, "category": category}
            entries.append(entry)
            by_key[key] = entry
        current[key] = max(0, count)

    for sub in subs:
        for card in sub.get("removed") or []:
            if not isinstance(card, dict):
                continue
            key = str(card.get("name") or "").strip().lower()
            if key not in previous:
                continue  # never in the deck, nothing to remove
            target = max(0, previous[key] - max(1, int(card.get("count") or 1)))
            if current[key] > target:
                set_count(str(card.get("name")), key, target)
                fixed.append(f"removed {card.get('name')}")
        for card in sub.get("added") or []:
            if not isinstance(card, dict):
                continue
            key = str(card.get("name") or "").strip().lower()
            target = previous[key] + max(1, int(card.get("count") or 1))
            if current[key] < target:
                set_count(str(card.get("name")), key, target, "Swap")
                fixed.append(f"added {card.get('name')}")

    # Uneven swaps - adding more cards than they really remove (including "removing" a
    # card the deck doesn't have) - overfill the deck, and trimming would then cut
    # unrelated cards. Instead, drop the extra additions, latest swap and latest card
    # first, until the deck fits; a swap left with nothing real is dropped entirely.
    skipped: list[str] = []
    kept_subs = list(subs)
    if deck_size is not None:
        for sub in reversed(subs):
            if sum(current.values()) <= deck_size:
                break
            real_removed = sum(
                min(previous[str(c.get("name") or "").strip().lower()], max(1, int(c.get("count") or 1)))
                for c in sub.get("removed") or []
                if isinstance(c, dict)
            )
            added = [c for c in sub.get("added") or [] if isinstance(c, dict)]
            surplus = sum(max(1, int(c.get("count") or 1)) for c in added) - real_removed
            dropped: list[str] = []
            for card in reversed(added):
                if surplus <= 0 or sum(current.values()) <= deck_size:
                    break
                key = str(card.get("name") or "").strip().lower()
                if current[key] > previous[key]:
                    set_count(str(card.get("name")), key, current[key] - 1)
                    surplus -= 1
                    dropped.append(str(card.get("name")))
                    if current[key] <= previous[key]:
                        card["_dropped"] = True
            if not dropped:
                continue
            sub["added"] = [c for c in added if not c.get("_dropped")]
            missing = [str(c.get("name")) for c in sub.get("removed") or [] if isinstance(c, dict)]
            if not sub["added"] and not real_removed:
                kept_subs.remove(sub)
            reason = (
                f"for {', '.join(missing)}, which isn't in your deck"
                if missing and not real_removed
                else "it added more cards than it removed"
            )
            skipped.append(f"{', '.join(dropped)} ({reason})")

        # The opposite: swaps that remove more than they add leave the deck short, and
        # padding would fill the gap with basics. Put the extra removed cards back.
        for sub in reversed(kept_subs):
            if sum(current.values()) >= deck_size:
                break
            added_count = sum(
                max(1, int(c.get("count") or 1)) for c in sub.get("added") or [] if isinstance(c, dict)
            )
            removed = [c for c in sub.get("removed") or [] if isinstance(c, dict)]
            deficit = sum(
                min(previous[str(c.get("name") or "").strip().lower()], max(1, int(c.get("count") or 1)))
                for c in removed
            ) - added_count
            restored: Counter = Counter()
            for card in reversed(removed):
                if deficit <= 0 or sum(current.values()) >= deck_size:
                    break
                key = str(card.get("name") or "").strip().lower()
                if current[key] < previous[key]:
                    set_count(str(card.get("name")), key, current[key] + 1)
                    deficit -= 1
                    restored[key] += 1
            if restored:
                still_removed = []
                for card in removed:
                    key = str(card.get("name") or "").strip().lower()
                    left = max(1, int(card.get("count") or 1)) - restored[key]
                    if left > 0:
                        still_removed.append({**card, "count": left})
                sub["removed"] = still_removed
                kept_names = ", ".join(str(c.get("name")) for c in removed if restored[str(c.get("name") or "").strip().lower()])
                skipped.append(f"kept {kept_names} (the swap removed more cards than it added)")

    if not fixed and not skipped and not duplicates:
        return llm_result
    notes = list(llm_result.get("notes") or [])
    if duplicates:
        notes.append(
            "Ignored addition(s) of cards the deck already has or another swap already adds: "
            f"{', '.join(dict.fromkeys(duplicates))}."
        )
    if skipped:
        notes.append(
            f"Evened out {len(skipped)} uneven swap(s) so the deck keeps its size: {'; '.join(skipped[:6])}"
            f"{'...' if len(skipped) > 6 else ''}."
        )
    return {**llm_result, "decklist": entries, "substitutions": kept_subs, "notes": notes}


def _reconcile_substitutions(
    substitutions: list[DeckSubstitution], previous_payload: list[dict[str, Any]], final_deck: list[MagicCard]
) -> list[DeckSubstitution]:
    """Keep only the parts of each swap that really happened in the final deck.

    Later steps (trimming, the land-count floor, basic balancing) can still change the
    deck, so swaps are checked against the final list: a removed card is only shown if
    the deck now has fewer of it than before, an added card only if it now has more.
    """
    previous = _card_counts(previous_payload)
    final = _card_counts(final_deck)
    # How many copies really left / joined the deck. Each swap uses up what it shows,
    # so one added card can't be credited to several swaps.
    gone = Counter({k: previous[k] - final[k] for k in previous if previous[k] > final[k]})
    joined = Counter({k: final[k] - previous[k] for k in final if final[k] > previous[k]})

    def claim(cards: list[MagicCard], available: Counter) -> list[MagicCard]:
        shown: list[MagicCard] = []
        for card in cards:
            key = card.name.strip().lower()
            count = min(max(1, card.count or 1), available[key])
            if count > 0:
                available[key] -= count
                shown.append(card if count == (card.count or 1) else card.model_copy(update={"count": count}))
        return shown

    kept: list[DeckSubstitution] = []
    for sub in substitutions:
        removed = claim(sub.removed, gone)
        added = claim(sub.added, joined)
        if removed or added:
            kept.append(sub.model_copy(update={"removed": removed, "added": added}))
    return kept


def _undo_swap(
    decklist: list[MagicCard], sub: DeckSubstitution, card_data: dict[str, dict[str, Any]]
) -> None:
    """Take a swap's added cards back out and put its removed cards back in."""
    by_name = {card.name.lower(): card for card in decklist}
    for card in sub.added:
        existing = by_name.get(card.name.lower())
        if existing is not None:
            existing.count -= max(1, card.count or 1)
            if existing.count <= 0:
                decklist.remove(existing)
                by_name.pop(card.name.lower(), None)
    for card in sub.removed:
        count = max(1, card.count or 1)
        existing = by_name.get(card.name.lower())
        if existing is not None:
            existing.count += count
            continue
        data = card_data.get(card.name.strip().lower())
        restored = _to_card(data) if data else card.model_copy()
        restored.count = count
        restored.category = card.category or restored.category
        decklist.append(restored)
        by_name[card.name.lower()] = restored


def _swap_cost(sub: DeckSubstitution, card_data: dict[str, dict[str, Any]]) -> float:
    """How much a swap adds to the deck's price (negative when it saves money)."""

    def cost(cards: list[MagicCard]) -> float:
        total = 0.0
        for card in cards:
            data = card_data.get(card.name.strip().lower())
            price = price_of(data) if data else price_of(card)
            total += (price or 0.0) * max(1, card.count or 1)
        return total

    return cost(sub.added) - cost(sub.removed)


def _revert_costly_swaps(
    decklist: list[MagicCard],
    substitutions: list[DeckSubstitution],
    card_data: dict[str, dict[str, Any]],
    budget: float,
    notes: list[str],
    candidates: Iterable[Any] = (),
    excluded: Iterable[str] = (),
) -> tuple[list[MagicCard], list[DeckSubstitution], list[MagicCard]]:
    """Fix the swaps that raise the price the most while the deck is over budget.

    First choice is to keep the swap's intent with a cheaper card that does the same job
    (a cheaper removal spell for an expensive one), so the user's request still happens;
    a swap with no cheaper stand-in is undone. Returns the deck, the swaps, and the
    stand-in cards (not hydrated yet).
    """
    candidates = list(candidates)
    blocked_extra = {name.strip().lower() for name in excluded}
    kept = list(substitutions)
    reverted: list[str] = []
    cheapened: list[str] = []
    stand_ins: list[MagicCard] = []
    tried: set[int] = set()
    while (total := deck_total(decklist)) > budget:
        costly = [(cost, sub) for sub in kept if (cost := _swap_cost(sub, card_data)) > 0]
        if not costly:
            break
        cost, sub = max(costly, key=lambda item: item[0])
        if id(sub) not in tried and candidates:
            tried.add(id(sub))
            changed = False
            for index, added in enumerate(list(sub.added)):
                deck_card = next((c for c in decklist if c.name.lower() == added.name.lower()), None)
                if deck_card is None or added.name in _BASIC_NAMES:
                    continue
                if price_of(deck_card) is None:
                    data = card_data.get(added.name.strip().lower())
                    deck_card.price = price_text(data) if data else None
                price = price_of(deck_card) or 0.0
                over = deck_total(decklist) - budget
                if over <= 0 or price <= 0:
                    break
                blocked = {c.name.lower() for c in decklist} | blocked_extra
                alt = cheaper_alternative(deck_card, candidates, blocked, target_price=price - over)
                if alt is None:
                    continue
                stand_in = _to_deck_card(alt)
                stand_in.category = deck_card.category or stand_in.category
                decklist[decklist.index(deck_card)] = stand_in
                sub.added[index] = stand_in
                sub.explanation = (
                    f"{sub.explanation} (Budget: {added.name} at ${price:.2f} didn't fit, so this "
                    f"uses {alt.name} at ${price_of(alt) or 0:.2f} for the same job.)"
                ).strip()
                stand_ins.append(stand_in)
                cheapened.append(f"{added.name} (${price:.2f}) -> {alt.name} (${price_of(alt) or 0:.2f})")
                changed = True
            if changed:
                continue
        _undo_swap(decklist, sub, card_data)
        kept.remove(sub)
        reverted.append(
            f"{', '.join(c.name for c in sub.removed)} -> {', '.join(c.name for c in sub.added)} (+${cost:.2f})"
        )
    if cheapened:
        notes.append(
            f"Budget: used cheaper cards that do the same job in {len(cheapened)} suggested swap(s): "
            f"{'; '.join(cheapened)}."
        )
    if reverted:
        notes.append(
            f"Budget: undid {len(reverted)} swap(s) that would have pushed the deck over "
            f"${budget:.2f}: {'; '.join(reverted)}."
        )
    return decklist, kept, stand_ins


def _record_budget_swaps(
    substitutions: list[DeckSubstitution],
    budget_swaps: list[tuple[MagicCard, MagicCard]],
    budget: float,
) -> list[DeckSubstitution]:
    """Show code-made budget swaps in the replacements list.

    When the expensive card was one a suggested swap had just added, that swap is
    rewritten to add the cheaper card instead, rather than showing two half-swaps.
    """
    subs = list(substitutions)
    for old, new in budget_swaps:
        reason = (
            f"Budget: {old.name} (${price_of(old) or 0:.2f}) is replaced by {new.name} "
            f"(${price_of(new) or 0:.2f}) to keep the deck under ${budget:.2f}."
        )
        owner = next(
            (s for s in subs if any(c.name.lower() == old.name.lower() for c in s.added)), None
        )
        if owner is not None:
            added = [new if c.name.lower() == old.name.lower() else c for c in owner.added]
            subs[subs.index(owner)] = owner.model_copy(
                update={"added": added, "explanation": f"{owner.explanation} {reason}".strip()}
            )
        else:
            subs.append(DeckSubstitution(removed=[old], added=[new], explanation=reason))
    return subs


def _drop_invalid_revamp_cards(
    llm_result: dict[str, Any],
    valid_cards: dict[str, dict[str, Any]],
    invalid_labels: list[str],
    previous_payload: list[dict[str, Any]],
) -> dict[str, Any]:
    """Remove cards that failed validation from a revamp, reverting any swap that used one.

    A swap whose added card is off-color, banned or unknown is undone as a whole: it is
    dropped from the suggestions and the card(s) it removed go back into the deck, so the
    deck isn't left a card short and the UI never offers an illegal swap.
    """
    reasons = {}
    for label in dict.fromkeys(invalid_labels):
        name, _, reason = label.rpartition(" (")
        reasons[(name or label).strip().lower()] = reason.rstrip(")") or "invalid"

    def is_valid(entry: Any) -> bool:
        return isinstance(entry, dict) and str(entry.get("name") or "").strip().lower() in valid_cards

    decklist = [entry for entry in llm_result.get("decklist") or [] if is_valid(entry)]
    removed_from_list = sorted(
        {
            str(entry.get("name"))
            for entry in llm_result.get("decklist") or []
            if isinstance(entry, dict) and not is_valid(entry)
        }
    )
    in_deck = {str(entry.get("name") or "").strip().lower() for entry in decklist}
    previous_by_name = {
        str(card.get("name") or "").strip().lower(): card for card in previous_payload
    }

    kept_subs: list[Any] = []
    reverted: list[str] = []
    for sub in llm_result.get("substitutions") or []:
        added = [a for a in (sub.get("added") or []) if isinstance(a, dict)] if isinstance(sub, dict) else []
        bad = [a for a in added if not is_valid(a)]
        if not bad:
            kept_subs.append(sub)
            continue
        for card in sub.get("removed") or []:
            key = str((card or {}).get("name") or "").strip().lower()
            if key and key not in in_deck and key in previous_by_name:
                decklist.append(dict(previous_by_name[key]))
                in_deck.add(key)
        removed_names = ", ".join(str(c.get("name")) for c in sub.get("removed") or [] if isinstance(c, dict))
        bad_names = ", ".join(
            f"{a.get('name')} ({reasons.get(str(a.get('name') or '').strip().lower(), 'invalid')})" for a in bad
        )
        reverted.append(f"{removed_names or '(nothing)'} -> {bad_names}")

    notes = list(llm_result.get("notes") or [])
    if removed_from_list:
        notes.append(f"Removed invalid card(s) from the list: {', '.join(removed_from_list)}.")
    if reverted:
        notes.append(
            "Reverted swap(s) that added cards outside the deck's color identity or "
            f"legality, keeping the original card(s): {'; '.join(reverted)}."
        )
    return {**llm_result, "decklist": decklist, "substitutions": kept_subs, "notes": notes}
