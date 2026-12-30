"""High-level deck building orchestration.

Combines the Scryfall, EDHREC and LLM services into a single async pipeline that
produces a validated 99-card commander deck. If no LLM is configured (or it
fails), we fall back to a heuristic that picks the top EDHREC recommendations
by category and pads the mana base with basic lands.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import httpx

from ..config import get_settings
from ..constants import gamechanger_limit, GAMECHANGERS
from ..models.schemas import (
    BRACKET_DESCRIPTIONS,
    BuildDeckRequest,
    DeckGuide,
    DeckPlan,
    DeckResponse,
    DeckSubstitution,
    MagicCard,
    CommanderSuggestion,
    RevampDeckRequest,
    SuggestCommandersRequest,
    SuggestCommandersResponse,
    AdviceCard,
    AdviceQuery,
    AdviseDeckRequest,
    AdviseDeckResponse,
    WinCondition,
)
from .budget import (
    add_card_cap,
    budget_note,
    card_price_cap,
    deck_total,
    enforce_budget,
    MIN_BUDGET,
    parse_budget,
    price_of,
    removes_budget,
    strip_llm_budget_claims,
)
from .card_pool import (
    assemble_deck,
    BASIC_NAMES as _BASIC_NAMES,
    build_card_pool,
    CardPool,
    clamp_targets,
    commander_identity,
    retheme,
    _scale_roles_for_copies,
    fallback_theme_queries,
    is_land as _is_land,
    plan_theme_queries,
    prefetch_base_searches,
    price_text,
    render_pool,
    render_revision_candidates,
    with_play_shares as _with_play_shares,
    sanitize_theme_queries,
)
from .concept_sources import (
    MAX_EDHREC_THEMES,
    match_edhrec_themes,
    merge_groups,
    research_entries,
    theme_names,
)
from .deck_advice import (
    ADD_COUNT,
    AI_EXTRA,
    CUT_COUNT,
    CUT_SPARES,
    SCRYFALL_PAGE,
    SEARCH_LIMIT,
    advice_card,
    cares_about_landfall,
    check_addition,
    deck_lines,
    edhrec_shares,
    find,
    index_by_name,
    mana_advice,
    merge_deck,
    model_entries,
    name_keys,
    rank_cuts,
    search_query,
)
from .deck_guide import clean_guide, deck_facts, facts_text, fallback_guide, find_win_conditions
from .deck_roles import (
    JOB_ROLES,
    commander_jobs as _commander_jobs,
    credit_commander,
    deck_shape_note,
    VAGUE_WIN_RE,
    default_targets,
    role_counts,
    role_tally,
)
from .edhrec import EDHRecClient, EDHRecError
from .llm import LLMService
from .scryfall import ScryfallClient, ScryfallError
from .land_base import (
    _balance_basic_lands,
    _describe,
    _fit_deck_size,
    _land_count,
    _MAX_LANDS,
    _MIN_LANDS,
    _remove_lands,
    _spell_candidates,
    _swap_spells_for_basics,
)
from .decklist import (
    DECK_SIZE,
    DECK_SIZE_WITH_PARTNER,
    _card_matches_requested_name,
    _deck_size,
    _decklist_signature,
    _enforce_gamechanger_limit,
    _normalize_decklist,
    _normalize_substitutions,
    _to_card,
    _to_card_faces,
    _to_image_uris,
    _with_scryfall_text,
)
from .revision_rules import (
    _adds_any,
    _carry_plan,
    _direction_plan,
    _force_requested_cuts,
    _is_upgrade,
    _kept_cards,
    _mentions,
    _next_cut_cards,
    _next_plan,
    _parse_direction,
    _protect_locked_cards,
    _QUALITY_WORDS,
    _replace_blocked_additions,
    _requested_cuts,
    _swap_target,
    _wants_direction_change,
    MAX_PLAN_QUERIES,
    UPGRADE_MIN_BRACKET,
)
from .revision_upgrades import (
    MAX_BASICS_MIN_BRACKET,
    basics_to_duals,
    mana_base_swaps,
    merge_chained_swaps,
    role_floor_swaps,
    undo_unpowered_finishers,
    upgrade_lands,
)
from .swaps import (
    _apply_listed_swaps,
    _changed_card_count,
    _drop_invalid_revamp_cards,
    _enforce_add_budget,
    added_cost,
    _multi_copy_names,
    _reconcile_substitutions,
    _record_budget_swaps,
    _revert_costly_swaps,
    _resolve_removed_names,
    _revert_land_cutting_swaps,
    _revision_feedback,
    _swaps_from_decklist_diff,
)

logger = logging.getLogger(__name__)

# Errors that mean "EDHREC data unavailable" rather than a broken request.
_EDHREC_ERRORS = (EDHRecError, httpx.HTTPError, ValueError)


class DeckBuilderError(RuntimeError):
    pass


def _rules_lists(request: BuildDeckRequest | RevampDeckRequest | AdviseDeckRequest) -> tuple[set[str], set[str]]:
    """The request's banned list and game-changer list, lower-cased.

    The frontend sends the live lists; if it couldn't fetch the game-changers, the
    bundled list is used so bracket limits and prompts still have names to go on.
    """
    banned = {name.strip().lower() for name in request.banned_list or [] if name.strip()}
    gamechangers = {name.strip().lower() for name in request.gamechangers or [] if name.strip()}
    return banned, gamechangers or {name.lower() for name in GAMECHANGERS}


@dataclass
class _RevisionContext:
    """What a revision's stages share, worked out once from the request."""

    request: RevampDeckRequest
    commander_card: dict[str, Any]
    secondary_commander_card: Optional[dict[str, Any]]
    command_zone: dict[str, Any]
    bracket_description: str
    gamechanger_limit: Optional[int]
    previous_payload: list[dict[str, Any]]
    previous_normalized: list[MagicCard]
    banned_list: set[str]
    gamechangers: set[str]
    deck_size: int
    prior_plan: Optional[DeckPlan]
    direction: Optional[dict[str, Any]]
    plan_strategy: str
    concept: str
    change_request: str
    pool_queries: list[str]
    avoid_queries: list[str]
    budget: Optional[float]
    current_total: Optional[float]
    kept_cards: list[str]
    locked: set[str]
    prior_cut: list[str]
    cut_block: set[str]
    requested_cuts: list[str]
    swap_target: int = 1
    # "Upgrade this precon to bracket 4": ~20 nonland swaps, roles filled to the bracket's
    # targets and a mana base without lands that always enter tapped.
    upgrade: bool = False
    recommendations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    theme_recommendations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tag_recommendations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    researched: list[dict[str, str]] = field(default_factory=list)
    edhrec_themes: list[str] = field(default_factory=list)
    theme_pool: Optional[CardPool] = None
    # The budget box: what this revision's additions may cost (replaces ``budget``),
    # and the 99's cap to keep on the plan for later revisions.
    add_budget: Optional[float] = None
    plan_budget: Optional[float] = None

    @property
    def card_cap(self) -> Optional[float]:
        """The most one added card may cost under this revision's budget."""
        if self.add_budget is not None:
            return add_card_cap(self.add_budget)
        return card_price_cap(self.budget)

    @property
    def command_cards(self) -> list[dict[str, Any]]:
        return [c for c in (self.commander_card, self.secondary_commander_card) if c]


class DeckBuilder:
    def __init__(
        self,
        scryfall: ScryfallClient,
        edhrec: EDHRecClient,
        llm: LLMService,
    ) -> None:
        """Store the service dependencies used by the deck-building pipeline."""
        self._scryfall = scryfall
        self._edhrec = edhrec
        self._llm = llm
        self._response_cache: dict[str, tuple[float, DeckResponse]] = {}
        self._response_cache_ttl = get_settings().response_cache_ttl_seconds

    def _cache_get(self, key: str) -> Optional[DeckResponse]:
        """Return a cached response for an identical prior request, if still fresh."""
        entry = self._response_cache.get(key)
        if entry is None:
            return None
        cached_at, response = entry
        if time.monotonic() - cached_at > self._response_cache_ttl:
            del self._response_cache[key]
            return None
        return response

    def _cache_set(self, key: str, response: DeckResponse) -> None:
        """Store a response for a short time so identical repeat requests are free."""
        if len(self._response_cache) > 500:
            self._response_cache.clear()
        self._response_cache[key] = (time.monotonic(), response)

    @staticmethod
    def _build_cache_key(request: BuildDeckRequest) -> str:
        """Hash the parts of a build request that fully determine its response."""
        payload = {
            "kind": "build",
            "commander": request.commander.strip().lower(),
            "secondary_commander": (request.secondary_commander or "").strip().lower(),
            "bracket": request.bracket,
            "prompt": (request.prompt or "").strip(),
            "budget": request.budget,
            "gamechangers": sorted(name.strip().lower() for name in request.gamechangers or []),
            "banned_list": sorted(name.strip().lower() for name in request.banned_list or []),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _revamp_cache_key(request: RevampDeckRequest) -> str:
        """Hash the parts of a revamp request that fully determine its response."""
        payload = {
            "kind": "revamp",
            "commander": request.commander.strip().lower(),
            "secondary_commander": (request.secondary_commander or "").strip().lower(),
            "bracket": request.bracket,
            "prompt": (request.prompt or "").strip(),
            "gamechangers": sorted(name.strip().lower() for name in request.gamechangers or []),
            "banned_list": sorted(name.strip().lower() for name in request.banned_list or []),
            "previous_version": request.previous_version,
            "previous_decklist": sorted(
                (card.name.strip().lower(), int(card.count or 1)) for card in request.previous_decklist
            ),
            "change_request": (request.change_request or "").strip(),
            "selected_cuts": sorted(name.strip().lower() for name in request.selected_cuts),
            "upgrade_budget": request.upgrade_budget,
            "plan": request.plan.model_dump() if request.plan else None,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    async def suggest_commanders(self, request: SuggestCommandersRequest) -> SuggestCommandersResponse:
        """Five commanders for a deck idea, each checked on Scryfall.

        The model proposes more than needed; a name counts when Scryfall knows it, it can be a
        commander, it isn't banned, it wasn't shown already and (with a budget) it costs no more
        than ``SUGGEST_MAX_BUDGET_SHARE`` of the budget. One more call fills any shortfall.
        Up to ``SUGGEST_SPARES`` extra valid picks are kept so that ``_ground_reasons`` can drop
        commanders whose real text doesn't fit the idea.
        """
        if not self._llm.enabled:
            raise DeckBuilderError("Finding commanders for an idea needs the LLM, which isn't configured.")
        cache_key = "suggest:" + hashlib.sha256(
            json.dumps(
                {
                    "prompt": request.prompt.strip(),
                    "bracket": request.bracket,
                    "budget": request.budget,
                    "exclude": sorted(name.strip().lower() for name in request.exclude),
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached  # type: ignore[return-value]
        banned = {name.strip().lower() for name in request.banned_list}
        rejected = {name.strip().lower() for name in request.exclude}
        found: list[CommanderSuggestion] = []
        keep = SUGGEST_COUNT + SUGGEST_SPARES
        for attempt in range(2):
            wanted = SUGGEST_COUNT - len(found)
            if wanted <= 0:
                break
            raw = await self._llm.suggest_commanders(
                idea=request.prompt,
                bracket=request.bracket,
                bracket_description=BRACKET_DESCRIPTIONS[request.bracket],
                count=wanted + SUGGEST_EXTRA,
                budget=request.budget,
                exclude=[*request.exclude, *(s.card.name for s in found)],
            )
            if raw is None:
                if found:
                    break
                if attempt == 0:
                    continue  # a cut-off or malformed reply: ask once more
                reason = getattr(self._llm, "last_failure_reason", None) or "no response"
                raise DeckBuilderError(f"Couldn't get commander ideas ({reason}). Please try again.")
            entries = [
                entry for entry in (raw.get("commanders") or []) if isinstance(entry, dict) and entry.get("name")
            ]
            names = [str(entry["name"]).strip() for entry in entries]
            reasons = {name.lower(): " ".join(str(entry.get("reason") or "").split())[:400] for name, entry in zip(names, entries)}
            cards = await self._scryfall.get_collection(names) if names else []
            by_name: dict[str, dict[str, Any]] = {}
            for card in cards:
                for key in {str(card.get("name") or "").lower(), str(card.get("name") or "").split(" // ")[0].lower()}:
                    by_name.setdefault(key, card)
            for name in names:
                card = by_name.get(name.lower()) or by_name.get(name.split(" // ")[0].lower())
                if card is None or not _can_lead(card):
                    continue
                key = str(card.get("name") or "").lower()
                if key in rejected or key in banned or any(s.card.name.lower() == key for s in found):
                    continue
                price = price_of(_to_card(card))
                if request.budget and price is not None and price > request.budget * SUGGEST_MAX_BUDGET_SHARE:
                    continue
                found.append(CommanderSuggestion(card=_to_card(card), reason=reasons.get(name.lower(), "")))
                if len(found) == keep:
                    break
        if not found:
            raise DeckBuilderError("Couldn't find commanders for that idea. Try describing it differently.")
        found = await self._ground_reasons(request.prompt, found)
        response = SuggestCommandersResponse(suggestions=found[:SUGGEST_COUNT])
        self._cache_set(cache_key, response)  # type: ignore[arg-type]
        return response

    async def _ground_reasons(self, idea: str, found: list[CommanderSuggestion]) -> list[CommanderSuggestion]:
        """Rewrites each suggestion's reason from the card's rules text and drops misfits.

        The first call names commanders from memory and gets abilities wrong; a failed or
        partial answer keeps the original reason for the cards it misses. A commander the
        grounded answer says doesn't fit is dropped - four good picks beat a fifth whose reason
        says it doesn't fit - unless every pick is a misfit.
        """
        def rules(card: MagicCard) -> str:
            if card.oracle_text:
                return card.oracle_text
            return " // ".join(face.oracle_text or "" for face in card.card_faces or [])

        raw = await self._llm.ground_commander_reasons(idea, [(s.card.name, rules(s.card)) for s in found])
        if not raw:
            return found
        entries = {
            str(entry.get("name") or "").strip().lower(): entry
            for entry in raw.get("reasons") or []
            if isinstance(entry, dict)
        }
        misfits: list[CommanderSuggestion] = []
        for suggestion in found:
            entry = entries.get(suggestion.card.name.lower()) or {}
            reason = " ".join(str(entry.get("reason") or "").split())[:400]
            if reason:
                suggestion.reason = reason
            if entry.get("fits") is False:
                misfits.append(suggestion)
        kept = [s for s in found if s not in misfits]
        return kept or found

    async def advise(self, request: AdviseDeckRequest) -> AdviseDeckResponse:
        """Suggestions for an existing deck, which is left unchanged.

        "full": the model writes a Scryfall search for the request (shown with its plain-
        English description), picks its own cards and ranks cuts; the search's first
        ``SCRYFALL_PAGE`` usable cards and enough model picks make ``ADD_COUNT`` additions.
        "more" pages through the same search with fresh picks; "alter" changes the search.
        Every card is checked on Scryfall (legal, in colors, not banned, not in the deck,
        within the budget's per-card cap). Lands come from code when asked for.
        """
        if not self._llm.enabled:
            raise DeckBuilderError("Deck suggestions need the LLM, which isn't configured.")
        cache_key = "advise:" + hashlib.sha256(
            json.dumps(request.model_dump(exclude={"turnstile_token"}), sort_keys=True, default=str).encode()
        ).hexdigest()
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached  # type: ignore[return-value]
        full = request.mode == "full"
        commander_card = await self._resolve_commander(request.commander)
        secondary_card = await self._resolve_secondary_commander(commander_card, request.secondary_commander)
        command_zone = self._combine_command_zone(commander_card, secondary_card)
        command_cards = [c for c in (commander_card, secondary_card) if c]
        command_names = {
            name.lower()
            for c in command_cards
            for name in (str(c.get("name") or ""), str(c.get("name") or "").split(" // ")[0])
            if name
        }
        identity = commander_identity(command_cards)
        banned, gamechangers = _rules_lists(request)
        gc_cap = gamechanger_limit(request.bracket)
        deck = merge_deck(request.decklist, command_names)
        if not deck:
            raise DeckBuilderError("The decklist has no cards besides the commander.")
        missing = [card for card in deck if not card.type_line]
        if missing:
            await self._hydrate_cards(missing)
        unknown_cards = [card.name for card in deck if not card.type_line]
        recommendations, _ = await self._fetch_edhrec(commander_card["name"])
        shares = edhrec_shares(recommendations)
        card_cap = add_card_cap(request.budget)
        deck_keys = name_keys(card.name for card in deck) | name_keys(command_names)
        blocked = deck_keys | name_keys(request.exclude)
        notes: list[str] = []

        write_query = request.mode != "more" or not request.query.strip()
        raw = await self._llm.advise_deck(
            commander=command_zone,
            bracket=request.bracket,
            bracket_description=BRACKET_DESCRIPTIONS[request.bracket],
            request=request.prompt,
            deck_lines=deck_lines(deck, shares),
            add_count=ADD_COUNT + AI_EXTRA,
            cut_count=CUT_COUNT + CUT_SPARES if full else 0,
            card_cap=card_cap,
            exclude=request.exclude[:150],
            previous_query=request.query,
            previous_description=request.query_description,
            alteration=request.alteration if request.mode == "alter" else "",
            write_query=write_query,
        )
        if raw is None:
            reason = getattr(self._llm, "last_failure_reason", None) or "no response"
            raise DeckBuilderError(f"Couldn't get suggestions ({reason}). Please try again.")

        def checked(data: dict[str, Any], extra: set[str]) -> bool:
            return check_addition(
                data, identity, banned, command_names, extra, card_cap, request.bracket, gamechangers, gc_cap
            ) is None

        # The Scryfall list: the model's search, scoped to the deck's colors in code.
        if write_query:
            fragment = str(raw.get("scryfall_query") or "")
            description = " ".join(str(raw.get("query_description") or "").split())[:300]
            offset = 0
        else:
            fragment, description, offset = request.query, request.query_description, request.query_offset
        terms, full_query = search_query(fragment, identity)
        query = AdviceQuery(
            query=terms or " ".join(fragment.split())[:200], full_query=full_query, description=description, offset=offset
        )
        scryfall_adds: list[AdviceCard] = []
        if not terms:
            query.status = "invalid"
            query.message = "The AI's search couldn't be used, so its own picks fill the list. Try describing the change you want."
        else:
            try:
                results = await self._scryfall.search(full_query, order="edhrec", limit=SEARCH_LIMIT)
            except ScryfallError as exc:
                results = None
                query.status = "invalid"
                query.message = f"Scryfall couldn't read this search ({exc}); the AI's picks fill the list."
            except httpx.HTTPError as exc:
                results = None
                query.status = "failed"
                query.message = f"Scryfall didn't answer ({type(exc).__name__}); the AI's picks fill the list."
            if results is not None:
                # Offsets count cards the deck could use, so pages stay put between refreshes.
                eligible = [data for data in results if checked(data, deck_keys)]
                query.total = len(eligible)
                page = eligible[offset: offset + SCRYFALL_PAGE]
                if offset + SCRYFALL_PAGE < len(eligible):
                    query.next_offset = offset + SCRYFALL_PAGE
                excluded = name_keys(request.exclude)
                scryfall_adds = [
                    advice_card(data, "", "scryfall", shares, gamechangers)
                    for data in page
                    if not (name_keys([str(data.get("name") or "")]) & excluded)
                ]
                if not results:
                    query.status = "none"
                    query.message = "No cards in your colors match this search, so the AI's picks fill the list."
                elif not eligible:
                    query.status = "none"
                    query.message = (
                        f"{len(results)} card(s) matched, but they're already in the deck, banned, over the "
                        "budget or not allowed at this bracket. The AI's picks fill the list."
                    )
                elif not page:
                    query.status = "exhausted"
                    query.message = "That's every card this search finds. Change the search to see others."
                elif offset == 0 and len(eligible) < SCRYFALL_PAGE:
                    query.status = "few"
                    query.message = f"Only {len(eligible)} card(s) match this search; the AI filled the rest."
                elif query.next_offset is None and len(results) >= SEARCH_LIMIT:
                    query.message = "These are the last of the search's most-played results."

        # The model's own picks, as many as the search left room for.
        ai_entries = model_entries(raw, "adds")
        found = index_by_name(await self._scryfall.get_collection([n for n, _ in ai_entries])) if ai_entries else {}
        taken = blocked | name_keys(a.card.name for a in scryfall_adds)
        ai_adds: list[AdviceCard] = []
        unknown = 0
        for name, why in ai_entries:
            if len(ai_adds) >= ADD_COUNT - len(scryfall_adds):
                break
            data = find(found, name)
            if data is None:
                unknown += 1
                continue
            if checked(data, taken):
                ai_adds.append(advice_card(data, why, "ai", shares, gamechangers))
                taken |= name_keys([str(data.get("name") or "")])
        if unknown:
            logger.info("Advice: %d model pick(s) unknown to Scryfall", unknown)

        cuts: list[AdviceCard] = []
        mana_cuts: list[AdviceCard] = []
        mana_adds: list[AdviceCard] = []
        if full:
            cuts = rank_cuts(
                model_entries(raw, "cuts"),
                deck,
                shares,
                commander_card.get("name") or "the commander",
                identity=identity,
                banned=banned,
            )
            if unknown_cards:
                notes.append(
                    f"Scryfall doesn't know {', '.join(unknown_cards[:8])}"
                    + (" and more" if len(unknown_cards) > 8 else "")
                    + " - check the spelling; they're first in the cut list."
                )
            if request.optimize_mana_base:
                lands = await self._fixing_lands(
                    identity, [], {card.name.lower() for card in deck} | {n.lower() for n in request.exclude}, card_cap
                )
                if card_cap is not None:
                    # An unknown price could be anything (Tropical Island has none in some prints).
                    lands = [land for land in lands if price_of(land) is not None]
                landfall = cares_about_landfall(str(command_zone.get("oracle_text") or ""), request.prompt)
                mana_cuts, mana_adds, mana_notes = mana_advice(deck, lands, identity, request.bracket, landfall)
                # Images and prices from the search results already fetched (no new requests).
                fetched = {str(land.get("name") or "").lower(): land for land in lands}
                await self._hydrate_cards([a.card for a in mana_adds], fetched)
                notes.extend(mana_notes)
            expected = DECK_SIZE_WITH_PARTNER if secondary_card else DECK_SIZE
            size = sum(card.count or 1 for card in deck)
            if size != expected:
                notes.append(
                    f"The list has {size} cards besides the commander{'s' if secondary_card else ''}; "
                    f"a Commander deck needs {expected}."
                )
        if not scryfall_adds and not ai_adds:
            notes.append("No new cards passed the checks this time - try changing the request or the budget.")
        response = AdviseDeckResponse(
            mode=request.mode,
            commander=_to_card(commander_card),
            secondary_commander=_to_card(secondary_card) if secondary_card else None,
            bracket=request.bracket,
            decklist=deck if full else [],
            summary=" ".join(str(raw.get("summary") or "").split())[:600],
            query=query,
            scryfall_adds=scryfall_adds,
            ai_adds=ai_adds,
            cuts=cuts,
            mana_cuts=mana_cuts,
            mana_adds=mana_adds,
            notes=notes,
            deck_gamechangers=[card.name for card in deck if card.name.lower() in gamechangers],
            gamechanger_limit=gc_cap,
        )
        self._cache_set(cache_key, response)  # type: ignore[arg-type]
        return response

    async def build(self, request: BuildDeckRequest) -> DeckResponse:
        """Build a new deck: plan (LLM), gather a validated card pool, pick (LLM), assemble.

        Without a deck concept the LLM is skipped and the deck is assembled from the
        same pool using default role targets, ranked by EDHREC data.
        """
        cache_key = self._build_cache_key(request)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        started = time.monotonic()
        stages: dict[str, float] = {}
        commander_card = await self._resolve_commander(request.commander)
        secondary_commander_card = await self._resolve_secondary_commander(
            commander_card,
            request.secondary_commander,
        )
        command_zone = self._combine_command_zone(commander_card, secondary_commander_card)
        command_cards = [c for c in (commander_card, secondary_commander_card) if c]
        identity = set(command_zone.get("color_identity") or [])
        deck_size = _deck_size(secondary_commander_card)
        bracket_desc = BRACKET_DESCRIPTIONS[request.bracket]
        limit = gamechanger_limit(request.bracket)
        has_prompt = bool((request.prompt or "").strip())
        # The budget box covers the whole deck: the 99 get what the commanders leave.
        # Without it, a budget in the concept caps the 99.
        deck_budget = request.budget
        commander_cost: Optional[float] = None
        if deck_budget is not None:
            commander_cost = round(sum(price_of(card) or 0.0 for card in command_cards), 2)
            budget: Optional[float] = round(max(deck_budget - commander_cost, MIN_BUDGET), 2)
        else:
            budget = parse_budget(request.prompt)
        banned_list, gamechangers = _rules_lists(request)
        own_jobs = _commander_jobs(command_cards)

        if has_prompt and not self._llm.enabled:
            raise DeckBuilderError(
                "A deck concept was provided but no LLM API key is configured. "
                "Set GEMINI_API_KEY (or LLM_PROVIDER=openai with OPENAI_API_KEY) in "
                "backend/.env to enable LLM-driven builds, "
                "or clear the deck concept to use a heuristic build instead."
            )

        # Step 1 (LLM): plan the strategy, role counts, theme searches and matching
        # EDHREC themes, while web research looks for cards for the concept.
        plan: dict[str, Any] = {}
        recommendations, edhrec_themes = await self._fetch_edhrec(commander_card["name"])
        stages["commander+edhrec"] = time.monotonic()
        research: list[dict[str, str]] = []
        if has_prompt:
            logger.info(
                "Build request: commander=%s bracket=%s prompt_chars=%d",
                command_zone.get("name"),
                request.bracket,
                len(request.prompt or ""),
            )
            plan_result, research, _ = await asyncio.gather(
                self._llm.plan_deck(
                    commander=command_zone,
                    bracket=request.bracket,
                    bracket_description=bracket_desc,
                    user_prompt=request.prompt,
                    gamechanger_limit=limit,
                    budget=budget,
                    commander_cost=commander_cost,
                    edhrec_themes=edhrec_themes,
                    commander_jobs=own_jobs,
                ),
                self._research(command_zone, request.prompt),
                prefetch_base_searches(self._scryfall, command_cards, bracket=request.bracket),
            )
            if plan_result is None:
                raise DeckBuilderError(self._llm_failure_message("deck plan"))
            plan = plan_result
            stages["plan+research"] = time.monotonic()
        targets = clamp_targets(plan.get("targets"), deck_size, request.bracket)
        # A commander that draws or ramps itself needs fewer such cards. A plan that
        # already went below the defaults is taken to have counted the commander.
        credited = credit_commander(
            targets,
            own_jobs,
            baseline=default_targets(request.bracket) if isinstance(plan.get("targets"), dict) else None,
        )
        retheme(targets, deck_size)
        theme_queries = sanitize_theme_queries(plan_theme_queries(plan))
        if has_prompt and not theme_queries:
            # Never let a missing/garbled field silently drop the concept from the pool.
            theme_queries = fallback_theme_queries(request.prompt)
            logger.warning("Plan had no usable theme queries; derived %s from the concept", theme_queries)
        # Searches for the commander's usual themes that the concept rules out. A query
        # that is also a theme query would empty the theme, so those are dropped.
        avoid_queries = [
            q for q in sanitize_theme_queries(plan.get("avoid_queries"))[:3] if q not in theme_queries
        ] if has_prompt else []
        # EDHREC's pages for the concept's theme ("energy", "hare-apparent"...).
        theme_slugs = (
            match_edhrec_themes(request.prompt, edhrec_themes, plan.get("edhrec_themes") or [])
            if has_prompt
            else []
        )
        theme_recs, tag_recs = await self._fetch_theme_pages(commander_card["name"], theme_slugs)

        # Step 2: a numbered pool of real, legal, on-color candidates.
        pool = await build_card_pool(
            self._scryfall,
            command_cards,
            recommendations,
            theme_queries,
            banned_list,
            gamechangers,
            limit,
            max_card_price=card_price_cap(budget),
            avoid_queries=avoid_queries,
            bracket=request.bracket,
            theme_recommendations=theme_recs,
            tag_recommendations=tag_recs,
            researched=research,
        )
        researched_names = [c.name for c in pool.cards if "researched" in c.tags]
        stages["pool"] = time.monotonic()

        # Step 3 (LLM): pick from the pool by number.
        notes: list[str] = []
        picks: list[Any] = []
        win_conditions: Any = None
        win_summary = ""
        if has_prompt:
            selection = await self._llm.select_cards(
                commander=command_zone,
                bracket=request.bracket,
                bracket_description=bracket_desc,
                user_prompt=request.prompt,
                plan=plan,
                targets=targets,
                pool_text=render_pool(pool, include_prices=budget is not None),
                deck_size=deck_size,
                gamechanger_limit=limit,
                budget=budget,
                commander_cost=commander_cost,
            )
            if selection is None or not isinstance(selection.get("picks"), (list, dict)):
                raise DeckBuilderError(self._llm_failure_message("deck"))
            stages["select"] = time.monotonic()
            picks = selection["picks"]
            win_conditions = selection.get("win_conditions")
            win_summary = str(selection.get("win_summary") or "")
            strategy = str(plan.get("strategy") or "").strip()
            explanation = str(selection.get("explanation") or "").strip() or strategy or "(no explanation provided)"
            extra_notes = selection.get("notes")
            if isinstance(extra_notes, list):
                llm_notes = [str(n) for n in extra_notes if n]
                notes.extend(strip_llm_budget_claims(llm_notes) if budget is not None else llm_notes)
            if theme_queries:
                notes.append(f"Searched for theme cards with: {'; '.join(theme_queries)}.")
            if avoid_queries:
                notes.append(
                    f"Kept off-concept themes out of the candidates: {'; '.join(avoid_queries)}."
                )
            if theme_recs:
                notes.append(
                    "Used EDHREC's decks of this commander built around: "
                    f"{', '.join(theme_names(edhrec_themes, theme_slugs))}."
                )
            if research:
                notes.append(
                    f"Web research suggested {len(research)} card(s) for the concept; "
                    f"{len(researched_names)} were legal for this deck and joined the candidates."
                )
            source = "llm"
        else:
            explanation = _heuristic_explanation(commander_card, recommendations)
            notes.append(
                "Built without an LLM - role staples and top EDHREC picks from the candidate pool."
            )
            source = "heuristic"

        # Step 4 (code): exact-size deck, roles filled, land count and colors balanced.
        decklist = assemble_deck(pool, picks, targets, deck_size, identity, limit, notes, bracket=request.bracket)
        decklist = await self._hydrate_cards(decklist, {card.key: card.data for card in pool.cards})
        decklist = await self._enforce_land_count(
            decklist, command_cards, recommendations, banned_list | gamechangers, notes
        )
        colors = identity & set("WUBRG")
        if request.bracket >= MAX_BASICS_MIN_BRACKET and len(colors) >= 2:
            lands = await self._fixing_lands(
                colors,
                pool.cards,
                banned_list | gamechangers | {c.name.lower() for c in decklist},
                card_price_cap(budget),
            )
            if request.bracket >= UPGRADE_MIN_BRACKET:
                # Bracket 3+ mana bases: lands that always enter tapped make way for
                # untapped duals (on-theme lands, e.g. Gates in a Gates deck, stay).
                on_theme_lands = {c.name for c in pool.cards if c.is_land and "theme" in c.roles}
                mana_base_swaps(decklist, lands, colors, on_theme_lands, request.bracket, notes)
            # A 3-color deck runs about 3 of each basic: the rest become duals.
            basics_to_duals(decklist, lands, colors, request.bracket, notes)
        decklist = await self._balance_basics(decklist, command_cards, notes)
        if budget is not None:
            pool_data = {card.key: card.data for card in pool.cards}
            budget_swaps, total = await self._apply_budget(
                decklist, budget, pool.cards, pool_data, command_cards, banned_list | gamechangers, notes
            )
            if deck_budget is not None and commander_cost is not None and commander_cost + MIN_BUDGET > deck_budget:
                notes.append(
                    f"Budget: the command zone alone costs ${commander_cost:.2f} of your "
                    f"${deck_budget:.2f} budget, so the 99 were kept as cheap as possible."
                )
            notes.extend(budget_note(budget, total, budget_swaps, commander_cost, deck_budget))
        notes.extend(_exploration_note(pool, decklist))
        if credited:
            notes.append(
                f"The commander provides {', '.join(credited)} itself, so the deck runs fewer of "
                "those cards and more for the theme."
            )
        notes.append(deck_shape_note(decklist, _shape_targets(decklist, targets, deck_size), request.bracket))
        wins: list[WinCondition] = []
        if has_prompt:
            wins, win_notes = _win_conditions(win_conditions, pool, decklist, len(identity & set("WUBRG")))
            notes.extend(win_notes)
        win_names = [win.card for win in wins]
        strategy = (
            _concrete_strategy(str(plan.get("strategy") or ""), win_summary, win_names) if has_prompt else ""
        )
        # The play guide is written from the final deck; its overview becomes the
        # explanation (the selection's own explanation is the fallback).
        guide = await self._deck_guide(
            command_zone, command_cards, request.bracket, request.prompt, strategy, decklist,
            wins, explain_wins=False,
        )
        if guide.source == "llm" and guide.overview:
            explanation = guide.overview
        stages["assemble+finish"] = time.monotonic()
        _log_stage_times("Build", started, stages)
        response = DeckResponse(
            version=1,
            commander=_to_card(commander_card),
            secondary_commander=_to_card(secondary_commander_card) if secondary_commander_card else None,
            bracket=request.bracket,
            bracket_description=bracket_desc,
            prompt=request.prompt,
            decklist=decklist,
            explanation=explanation,
            notes=notes,
            substitutions=[],
            source=source,
            guide=guide,
            plan=(
                DeckPlan(
                    strategy=strategy[:2000],
                    theme_queries=theme_queries,
                    budget=budget,
                    avoid_queries=avoid_queries,
                    edhrec_themes=theme_slugs,
                    research_cards=researched_names[:60],
                )
                if has_prompt
                else None
            ),
        )
        self._cache_set(cache_key, response)
        return response


    async def validate_decklist(self, llm_generated_list, commander_colors):
        """Validate LLM-proposed cards for Commander legality and color identity."""
        names = [str(c.get("name") if isinstance(c, dict) else c).strip() for c in llm_generated_list if (c.get("name") if isinstance(c, dict) else c)]
        all_card_data = await self._scryfall.get_collection(names)

        resolved_cards: dict[str, dict[str, Any]] = {}
        for requested_name in names:
            requested_key = requested_name.lower()
            matched_card = next(
                (card for card in all_card_data if _card_matches_requested_name(card, requested_name)),
                None,
            )
            if matched_card is not None:
                resolved_cards[requested_key] = matched_card

        valid_cards: dict[str, dict[str, Any]] = {}
        invalid_cards: list[str] = []
        commander_identity = set(commander_colors)

        for requested_name in names:
            requested_key = requested_name.lower()
            data = resolved_cards.get(requested_key)
            if data is None:
                data = await self._scryfall.get_card(requested_name)
                if data is None:
                    invalid_cards.append(f"{requested_name} (Not found)")
                    continue

            is_legal = data.get('legalities', {}).get('commander') == 'legal'
            card_identity = set(data.get('color_identity', []))
            is_color_valid = card_identity.issubset(commander_identity)

            if is_legal and is_color_valid:
                valid_cards[requested_key] = data
                actual_name = (data.get('name') or '').strip().lower()
                if actual_name:
                    valid_cards[actual_name] = data
            else:
                reason = "Banned" if not is_legal else "Color Mismatch"
                invalid_cards.append(f"{requested_name} ({reason})")

        return valid_cards, invalid_cards

    async def revamp(self, request: RevampDeckRequest) -> DeckResponse:
        """Revise an existing decklist and return the next version of the deck.

        Stages: work out the revision's context (plan, theme change, budget, kept and
        cut cards), ask the LLM for swaps, apply them to the current deck, then finish
        the deck (requested cuts, land floor, size, basics, budget).
        """
        cache_key = self._revamp_cache_key(request)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        started = time.monotonic()
        stages: dict[str, float] = {}

        def mark(stage: str) -> None:
            stages[stage] = time.monotonic()

        ctx = await self._revision_context(request)
        mark("context")
        theme_candidates = ""
        prompt_decklist = ctx.previous_payload
        if self._llm.enabled:
            # Theme cards, fresh finds, EDHREC staples and role cards, so any kind of
            # request ("more removal", "more cohesive") has real cards to choose from.
            pool = await self._revision_pool(ctx)
            mark("pool")
            theme_candidates = render_revision_candidates(
                pool,
                {card.name for card in request.previous_decklist} | ctx.cut_block,
                include_prices=ctx.budget is not None or ctx.add_budget is not None,
            )
            # How much EDHREC play each current card sees, so "cut the generic cards"
            # doesn't cut the deck's proven pieces (Skullclamp in a token deck...).
            prompt_decklist = _with_play_shares(ctx.previous_payload, pool)
        role_summary = _role_summary(prompt_decklist, ctx.command_cards, request.bracket)

        revamp_args = dict(
            commander=ctx.command_zone,
            bracket=request.bracket,
            bracket_description=ctx.bracket_description,
            user_prompt=ctx.concept,
            previous_decklist=prompt_decklist,
            change_request=ctx.change_request,
            gamechanger_limit=ctx.gamechanger_limit,
            gamechangers=ctx.gamechangers,
            banned_list=ctx.banned_list,
            plan_strategy=ctx.plan_strategy,
            theme_candidates=theme_candidates,
            budget=ctx.budget,
            current_total=ctx.current_total,
            add_budget=ctx.add_budget,
            avoid_queries=ctx.avoid_queries,
            locked_cards=sorted(ctx.locked),
            cut_cards=sorted(name for name in ctx.prior_cut if name.strip().lower() in ctx.cut_block),
            requested_cuts=ctx.requested_cuts,
            direction=ctx.direction,
            swap_target=ctx.swap_target,
            role_summary=role_summary,
            upgrade=ctx.upgrade,
        )
        llm_result = await self._llm.revamp_deck(**revamp_args)
        mark("llm")
        prefetched_cards: dict[str, dict[str, Any]] = {}
        if llm_result is None:
            reason = getattr(self._llm, "last_failure_reason", None)
            notes = [
                "LLM unavailable"
                + (f" ({reason})" if reason else "")
                + " - kept the current decklist instead of revamping."
            ]
            substitutions: list[DeckSubstitution] = []
            decklist = _normalize_decklist(
                ctx.previous_payload,
                ctx.command_zone,
                notes,
                ctx.secondary_commander_card,
            )
            explanation = "LLM failed to revamp the deck. The previous decklist was preserved unchanged."
            source = "heuristic"
        else:
            llm_result, prefetched_cards = await self._apply_revision_with_retry(
                ctx, llm_result, revamp_args
            )
            decklist, explanation, notes, substitutions = self._materialize(
                llm_result,
                ctx.command_zone,
                request.bracket,
                ctx.gamechangers,
                ctx.secondary_commander_card,
                prefetched_cards,
            )
            source = "llm"
        mark("swaps")
        decklist = await self._hydrate_cards(decklist, prefetched_cards)
        if llm_result is not None:
            # Only adjust decks the LLM produced; a preserved (failed-revamp) deck is the
            # user's own list and is returned untouched.
            decklist, substitutions = await self._finish_revision(
                ctx, decklist, substitutions, prefetched_cards, notes
            )
            notes.append(
                deck_shape_note(decklist, _revision_targets(ctx.command_cards, request.bracket), request.bracket)
            )
        # A guide to the whole revised deck (the explanation covers what changed).
        colors = len(set(ctx.command_zone.get("color_identity") or []) & set("WUBRG"))
        guide = await self._deck_guide(
            ctx.command_zone,
            ctx.command_cards,
            request.bracket,
            ctx.concept,
            ctx.plan_strategy,
            decklist,
            find_win_conditions(decklist, colors)[0],
            use_llm=llm_result is not None,
        )
        mark("guide")
        substitutions = await self._hydrate_substitutions(substitutions, prefetched_cards)
        mark("finish")
        _log_stage_times("Revamp", started, stages)
        next_version = (
            request.previous_version + 1
            if _decklist_signature(decklist) != _decklist_signature(ctx.previous_normalized)
            else request.previous_version
        )

        final_keys = {card.name.lower() for card in decklist}
        response = DeckResponse(
            version=next_version,
            commander=_to_card(ctx.commander_card),
            secondary_commander=(
                _to_card(ctx.secondary_commander_card) if ctx.secondary_commander_card else None
            ),
            bracket=request.bracket,
            bracket_description=ctx.bracket_description,
            prompt=request.prompt,
            decklist=decklist,
            explanation=explanation,
            notes=notes,
            substitutions=substitutions,
            source=source,
            guide=guide,
            revision=True,
            plan=_carry_plan(
                _direction_plan(ctx.prior_plan, ctx.direction, notes)
                if ctx.direction is not None and llm_result is not None
                else _next_plan(ctx.prior_plan, llm_result, notes),
                ctx.plan_budget,
                # A kept card stays protected as long as it's in the deck.
                [name for name in ctx.kept_cards if name.lower() in final_keys],
                _next_cut_cards(ctx.prior_cut, substitutions, ctx.requested_cuts, final_keys),
            ),
        )
        if response.plan is not None:
            research_names = (
                [c.name for c in ctx.theme_pool.cards if "researched" in c.tags]
                if ctx.theme_pool is not None
                else [entry["name"] for entry in ctx.researched]
            )
            response.plan = response.plan.model_copy(
                update={"edhrec_themes": ctx.edhrec_themes, "research_cards": research_names[:60]}
            )
        self._cache_set(cache_key, response)
        return response

    async def _deck_guide(
        self,
        command_zone: dict[str, Any],
        command_cards: list[dict[str, Any]],
        bracket: int,
        concept: str,
        strategy: str,
        decklist: list[MagicCard],
        win_conditions: Iterable[WinCondition] = (),
        explain_wins: bool = True,
        use_llm: bool = True,
    ) -> DeckGuide:
        """How to play the final deck: overview, early/mid/late game, opening hand.

        The LLM writes it from the deck's facts (``deck_guide``); without the LLM, or if
        it fails, the guide is written from the facts in code.
        """
        wins = list(win_conditions)
        facts = deck_facts(decklist, command_cards, [win.card for win in wins])
        fallback = fallback_guide(facts, strategy)
        if use_llm and self._llm.enabled:
            raw = await self._llm.write_guide(
                commander=command_zone,
                bracket=bracket,
                concept=concept,
                strategy=strategy,
                facts=facts_text(facts),
                explain_wins=explain_wins,
            )
            guide = clean_guide(raw, fallback)
        else:
            guide = fallback
        return guide.model_copy(update={"win_conditions": wins})

    async def _apply_revision_with_retry(
        self,
        ctx: _RevisionContext,
        llm_result: dict[str, Any],
        revamp_args: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Apply the model's swaps; if they changed (almost) nothing, ask once more.

        Swaps vanish when they remove cards the deck doesn't have, add illegal or
        duplicate cards, or the model simply returns none. The retry tells the model
        exactly what went wrong, instead of handing the user an unchanged deck.
        """
        applied, prefetched_cards = await self._apply_revision_swaps(ctx, llm_result)
        if not ctx.change_request.strip():
            return applied, prefetched_cards
        # Retry below half the target: a "more cohesive" request answered with two swaps
        # is as much a miss as no change at all.
        wanted = max(1, -(-ctx.swap_target // 2))
        made = _changed_card_count(applied, ctx.previous_payload)
        if made >= wanted:
            return applied, prefetched_cards
        feedback = _revision_feedback(llm_result, applied, ctx.previous_payload, ctx.swap_target)
        logger.info("Revision made %d change(s) (wanted %d); retrying with feedback", made, wanted)
        retry = await self._llm.revamp_deck(**revamp_args, feedback=feedback)
        if retry is None:
            return applied, prefetched_cards
        retried, retry_cards = await self._apply_revision_swaps(ctx, retry)
        if _changed_card_count(retried, ctx.previous_payload) <= made:
            return applied, prefetched_cards
        retried["notes"] = list(retried.get("notes") or []) + [
            "The first attempt barely changed the deck, so the request was retried with the "
            "problems it ran into."
        ]
        return retried, retry_cards

    async def _revision_context(self, request: RevampDeckRequest) -> _RevisionContext:
        """Work out everything a revision needs before the LLM is asked for swaps."""
        commander_card = await self._resolve_commander(request.commander)
        secondary_commander_card = await self._resolve_secondary_commander(
            commander_card,
            request.secondary_commander,
        )
        command_zone = self._combine_command_zone(commander_card, secondary_commander_card)
        previous_payload = [card.model_dump() for card in request.previous_decklist]
        previous_normalized = _normalize_decklist(
            previous_payload,
            command_zone,
            [],
            secondary_commander_card,
        )
        banned_list, gamechangers = _rules_lists(request)

        # Keep revisions on the deck's game plan: send the recorded strategy, plus real
        # on-theme candidates from the plan's theme searches so additions fit the deck
        # instead of drifting toward generic staples.
        prior_plan = request.plan
        theme_queries = (
            sanitize_theme_queries(prior_plan.theme_queries, limit=MAX_PLAN_QUERIES) if prior_plan else []
        )
        avoid_queries = sanitize_theme_queries(prior_plan.avoid_queries)[:3] if prior_plan else []
        plan_strategy = prior_plan.strategy if prior_plan else ""
        concept = (prior_plan.concept.strip() if prior_plan else "") or request.prompt
        change_request = request.change_request or ""
        # A request that adds a subtheme or changes the game plan gets a planning step
        # first, so the new theme has real candidates and the old plan stops fighting it.
        direction: Optional[dict[str, Any]] = None
        planner: Optional[dict[str, Any]] = None
        if self._llm.enabled and _wants_direction_change(change_request):
            planner = await self._llm.plan_revision(
                commander=command_zone,
                concept=concept,
                plan_strategy=plan_strategy,
                theme_queries=theme_queries,
                avoid_queries=avoid_queries,
                change_request=change_request,
            )
            direction = _parse_direction(planner, change_request)
        pool_queries = theme_queries
        if direction is not None:
            # The candidates offered are the NEW theme's; the old plan's cards are mostly
            # in the deck already.
            pool_queries = direction["theme_queries"]
            avoid_queries = [q for q in direction["avoid_queries"] if q not in pool_queries]
            plan_strategy = direction["strategy"]
            concept = direction["concept"]
        # EDHREC's pages for the deck's themes, and web-researched cards: the plan's own,
        # or fresh ones when this request changes the theme.
        recommendations, edhrec_themes = await self._fetch_edhrec(commander_card["name"])
        theme_slugs = list(prior_plan.edhrec_themes) if prior_plan else []
        researched = [{"name": name, "why": ""} for name in (prior_plan.research_cards if prior_plan else [])]
        if direction is not None:
            found = match_edhrec_themes(concept, edhrec_themes)
            fresh = await self._research(command_zone, concept, plan_strategy)
            if direction["change"] == "new_plan":
                theme_slugs, researched = found, fresh
            else:
                theme_slugs = list(dict.fromkeys(found + theme_slugs))[:MAX_EDHREC_THEMES]
                researched = fresh + researched
        elif not theme_slugs:
            theme_slugs = match_edhrec_themes(concept, edhrec_themes)
        theme_recs, tag_recs = await self._fetch_theme_pages(commander_card["name"], theme_slugs)
        # The budget is a hard cap that carries across revisions; a change request can set
        # a new one ("get it under $75") or lift it ("ignore the budget").
        budget = parse_budget(request.change_request)
        if budget is None and not removes_budget(request.change_request):
            budget = (prior_plan.budget if prior_plan else None) or parse_budget(request.prompt)
        # The budget box caps only what this revision adds; the deck's own cap waits
        # on the plan for revisions made without it.
        add_budget = request.upgrade_budget
        plan_budget = budget
        if add_budget is not None:
            budget = None
        # Cards the user brought back by reverting a swap stay in the deck, unless this
        # change request names one of them (then the user is asking about it directly).
        kept_cards = _kept_cards(prior_plan, request.previous_decklist)
        # Cards picked to cut in the deck view, in the deck's spelling.
        deck_names = {card.name.strip().lower(): card.name for card in request.previous_decklist}
        selected_cuts = [
            deck_names[key]
            for key in dict.fromkeys(name.strip().lower() for name in request.selected_cuts)
            if key in deck_names
        ]
        selected_keys = {name.lower() for name in selected_cuts}
        locked = {
            name
            for name in kept_cards
            if not _mentions(change_request, name) and name.lower() not in selected_keys
        }
        # Cards the user took out earlier (or whose swap they reverted) stay out, unless
        # this request names them.
        prior_cut = list(prior_plan.cut_cards) if prior_plan else []
        cut_block = {name.strip().lower() for name in prior_cut if not _mentions(change_request, name)}
        requested_cuts = list(dict.fromkeys(selected_cuts + _requested_cuts(
            change_request, [card.name for card in request.previous_decklist]
        )))
        current_total: Optional[float] = None
        if budget is not None:
            priced = [card.model_copy() for card in request.previous_decklist]
            if any(price_of(card) is None for card in priced):
                priced = await self._hydrate_cards(priced, {})
            current_total = deck_total(priced)
            previous_payload = [
                {**entry, "price": card.price} for entry, card in zip(previous_payload, priced)
            ]
        return _RevisionContext(
            request=request,
            commander_card=commander_card,
            secondary_commander_card=secondary_commander_card,
            command_zone=command_zone,
            bracket_description=BRACKET_DESCRIPTIONS[request.bracket],
            gamechanger_limit=gamechanger_limit(request.bracket),
            previous_payload=previous_payload,
            previous_normalized=previous_normalized,
            banned_list=banned_list,
            gamechangers=gamechangers,
            deck_size=_deck_size(secondary_commander_card),
            prior_plan=prior_plan,
            direction=direction,
            plan_strategy=plan_strategy,
            concept=concept,
            change_request=change_request,
            pool_queries=pool_queries,
            avoid_queries=avoid_queries,
            budget=budget,
            current_total=current_total,
            add_budget=add_budget,
            plan_budget=plan_budget,
            kept_cards=kept_cards,
            locked=locked,
            prior_cut=prior_cut,
            cut_block=cut_block,
            requested_cuts=requested_cuts,
            swap_target=_swap_target(
                change_request, requested_cuts, direction, planner,
                upgrade=_is_upgrade(change_request, request.bracket),
            ),
            upgrade=_is_upgrade(change_request, request.bracket),
            recommendations=recommendations,
            theme_recommendations=theme_recs,
            tag_recommendations=tag_recs,
            researched=researched,
            edhrec_themes=theme_slugs,
        )

    async def _revision_pool(self, ctx: _RevisionContext) -> CardPool:
        """Candidates for theme suggestions, budget swaps, and stand-ins for cards the
        user asked to cut or that may not come back. Role searches (ramp, draw,
        removal...) are always included. Built once per revision, on first use."""
        if ctx.theme_pool is None:
            ctx.theme_pool = await build_card_pool(
                self._scryfall,
                ctx.command_cards,
                ctx.recommendations,
                ctx.pool_queries,
                ctx.banned_list,
                ctx.gamechangers,
                ctx.gamechanger_limit,
                max_card_price=ctx.card_cap,
                avoid_queries=ctx.avoid_queries,
                bracket=ctx.request.bracket,
                theme_recommendations=ctx.theme_recommendations,
                tag_recommendations=ctx.tag_recommendations,
                researched=ctx.researched,
            )
        return ctx.theme_pool

    async def _apply_revision_swaps(
        self, ctx: _RevisionContext, llm_result: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Apply the LLM's swaps to the current deck; returns the result and the cards
        fetched while validating it."""
        # Swap-based revisions: the current deck is the source of truth and only the
        # listed swaps are applied. Rewriting all 99 cards let the LLM silently add,
        # drop (often lands) or duplicate cards, which then got trimmed or padded
        # without ever showing up as a swap. A model that returns a full list
        # instead of swaps has its changes converted into swaps first.
        previous_payload = ctx.previous_payload
        if not llm_result.get("substitutions") and llm_result.get("decklist"):
            llm_result = {
                **llm_result,
                "substitutions": _swaps_from_decklist_diff(previous_payload, llm_result["decklist"]),
            }
        llm_result = _resolve_removed_names(llm_result, previous_payload)
        llm_result = {**llm_result, "decklist": [dict(card) for card in previous_payload]}
        if ctx.locked:
            llm_result = _protect_locked_cards(llm_result, ctx.locked)

        # Validate the deck AND every card a suggested swap adds - swaps used to
        # skip validation, so off-color suggestions reached the UI.
        swap_additions = [
            added
            for sub in llm_result.get("substitutions") or []
            if isinstance(sub, dict)
            for added in sub.get("added") or []
            if isinstance(added, dict)
        ]
        prefetched_cards, invalid_cards = await self.validate_decklist(
            list(llm_result.get("decklist") or []) + swap_additions,
            ctx.command_zone.get("color_identity", []),
        )
        if invalid_cards:
            llm_result = _drop_invalid_revamp_cards(
                llm_result, prefetched_cards, invalid_cards, previous_payload
            )
        if ctx.cut_block and _adds_any(llm_result, ctx.cut_block):
            llm_result = _replace_blocked_additions(
                llm_result,
                ctx.cut_block,
                (await self._revision_pool(ctx)).cards,
                {str(e.get("name") or "").strip().lower() for e in previous_payload}
                | ctx.banned_list
                | ctx.gamechangers,
                prefetched_cards,
                ctx.card_cap,
            )
        llm_result = _apply_listed_swaps(
            llm_result, previous_payload, ctx.deck_size, multi_copy=_multi_copy_names(prefetched_cards)
        )
        return llm_result, prefetched_cards

    async def _finish_revision(
        self,
        ctx: _RevisionContext,
        decklist: list[MagicCard],
        substitutions: list[DeckSubstitution],
        prefetched_cards: dict[str, dict[str, Any]],
        notes: list[str],
    ) -> tuple[list[MagicCard], list[DeckSubstitution]]:
        """Enforce what the swaps alone can't: requested cuts, the land floor, deck
        size, basic balance and the budget. Cards the revamp just added are protected
        when spells must become lands."""
        command_cards = ctx.command_cards
        excluded = ctx.banned_list | ctx.gamechangers | ctx.cut_block
        # Cards the user explicitly asked to remove go, even if the model kept them.
        ignored = {name.lower() for name in ctx.requested_cuts} & {c.name.lower() for c in decklist}
        forced: list[DeckSubstitution] = []
        if ignored:
            pool = await self._revision_pool(ctx)
            forced = _force_requested_cuts(
                decklist,
                ignored,
                pool.cards,
                {c.name.lower() for c in decklist} | excluded,
                ctx.card_cap,
                notes,
            )
            if forced:
                await self._hydrate_cards(
                    [sub.added[0] for sub in forced], {c.key: c.data for c in pool.cards}
                )
                substitutions = list(substitutions) + forced
        # Below the land floor because a swap traded a land for a spell? Undo that
        # swap first, rather than cutting an unrelated spell the user never saw.
        decklist, substitutions = _revert_land_cutting_swaps(
            decklist, substitutions, prefetched_cards, notes
        )
        substitutions = await self._keep_revision_shape(ctx, decklist, substitutions, excluded, notes)
        if ctx.upgrade:
            substitutions = merge_chained_swaps(
                substitutions, await self._upgrade_mana_base(ctx, decklist, excluded, notes)
            )
        just_added = {card.name for sub in substitutions for card in sub.added}
        decklist = await self._enforce_land_count(
            decklist,
            command_cards,
            {},
            excluded,
            notes,
            protected=just_added | ctx.locked,
        )
        decklist = _fit_deck_size(
            decklist,
            ctx.deck_size,
            set(ctx.command_zone.get("color_identity") or []),
            notes,
            protected=ctx.locked,
        )
        decklist = await self._balance_basics(decklist, command_cards, notes)
        if ctx.budget is not None:
            decklist, substitutions = await self._enforce_revision_budget(
                ctx, decklist, substitutions, forced, prefetched_cards, notes
            )
        if ctx.add_budget is not None:
            decklist, substitutions = await self._enforce_add_budget(
                ctx, decklist, substitutions, forced, prefetched_cards, notes
            )
        substitutions = _reconcile_substitutions(substitutions, ctx.previous_payload, decklist)
        return decklist, substitutions

    async def _keep_revision_shape(
        self,
        ctx: _RevisionContext,
        decklist: list[MagicCard],
        substitutions: list[DeckSubstitution],
        excluded: set[str],
        notes: list[str],
    ) -> list[DeckSubstitution]:
        """The build's deck-shape rules, applied to a revision: swaps that added a
        finisher the deck can't power are undone, then ramp, draw, removal, wipes and
        protection are held at their floors (the bracket's targets for upgrade and
        quality requests, else no lower than before) with role cards from the pool."""
        if not self._llm.enabled:
            return list(substitutions)
        previous = await self._hydrate_cards(
            [card.model_copy() for card in ctx.previous_normalized], {}
        )
        pool = await self._revision_pool(ctx)
        substitutions = undo_unpowered_finishers(
            decklist,
            list(substitutions),
            previous,
            {c.key for c in pool.cards if "theme" in c.roles},
            len(set(ctx.command_zone.get("color_identity") or []) & set("WUBRG")),
            ctx.change_request,
            notes,
        )
        just_added = {card.name for sub in substitutions for card in sub.added}
        # Cards this revision took out stay out.
        just_removed = {card.name.lower() for sub in substitutions for card in sub.removed}
        swaps = role_floor_swaps(
            decklist,
            previous,
            _revision_targets(ctx.command_cards, ctx.request.bracket),
            pool.cards,
            excluded | just_removed,
            just_added | ctx.locked,
            fill_to_target=ctx.upgrade or _QUALITY_WORDS.search(ctx.change_request) is not None,
            change_request=ctx.change_request,
            max_price=ctx.card_cap,
            notes=notes,
            strong=ctx.gamechangers,
        )
        if swaps:
            await self._hydrate_cards(
                [sub.added[0] for sub in swaps], {c.key: c.data for c in pool.cards}
            )
        return substitutions + swaps

    async def _upgrade_mana_base(
        self,
        ctx: _RevisionContext,
        decklist: list[MagicCard],
        excluded: set[str],
        notes: list[str],
    ) -> list[DeckSubstitution]:
        """Bracket 3+ upgrades: lands that always enter tapped make way for shocks,
        fetches, check, pain and fast lands in the deck's colors, then some basics do."""
        identity = set(ctx.command_zone.get("color_identity") or []) & set("WUBRG")
        if len(identity) < 2:
            return []
        pool = ctx.theme_pool.cards if ctx.theme_pool else []
        lands = await self._fixing_lands(identity, pool, excluded | {c.name.lower() for c in decklist}, ctx.card_cap)
        swaps = mana_base_swaps(decklist, lands, identity, ctx.locked, ctx.request.bracket, notes)
        # Then basics become duals, up to a bracket 3-4 count of lands that fix colors.
        return swaps + basics_to_duals(decklist, lands, identity, ctx.request.bracket, notes)

    async def _fixing_lands(
        self,
        identity: set[str],
        pool_cards: Iterable[Any],
        blocked: set[str],
        max_price: Optional[float],
    ) -> list[dict[str, Any]]:
        """Untapped (or conditionally tapped) lands for 2+ of the deck's colors: the ones
        this commander's decks play (pool) first, then the most played in its colors."""
        ci = "".join(c for c in "WUBRG" if c in identity)
        results: list[dict[str, Any]] = [c.data for c in pool_cards if c.is_land]
        try:
            results += await self._scryfall.search(f"t:land -t:basic id<={ci}", order="edhrec")
        except Exception as exc:  # optional extra candidates, like the pool's own searches
            logger.warning("Dual land search failed: %s", exc)
        seen: set[str] = set()
        unique = [d for d in results if not ((n := (d.get("name") or "").lower()) in seen or seen.add(n))]
        return upgrade_lands(unique, identity, {name.lower() for name in blocked}, max_price)

    async def _enforce_revision_budget(
        self,
        ctx: _RevisionContext,
        decklist: list[MagicCard],
        substitutions: list[DeckSubstitution],
        forced: list[DeckSubstitution],
        prefetched_cards: dict[str, dict[str, Any]],
        notes: list[str],
    ) -> tuple[list[MagicCard], list[DeckSubstitution]]:
        """Swaps that made the deck pricier go first (the user's own cards come back),
        then the priciest cards are traded for cheaper ones doing the same job - each
        shown as a swap."""
        budget = ctx.budget
        assert budget is not None
        excluded = ctx.banned_list | ctx.gamechangers | ctx.cut_block
        notes[:] = strip_llm_budget_claims(notes)
        pool_cards = ctx.theme_pool.cards if ctx.theme_pool else []
        pool_data = {card.key: card.data for card in pool_cards}
        # Swaps that cut a card the user asked to remove are never undone.
        forced_ids = {id(sub) for sub in forced}
        decklist, undoable, stand_ins = _revert_costly_swaps(
            decklist,
            [sub for sub in substitutions if id(sub) not in forced_ids],
            prefetched_cards,
            budget,
            notes,
            candidates=pool_cards,
            excluded=excluded,
        )
        substitutions = undoable + [sub for sub in substitutions if id(sub) in forced_ids]
        if stand_ins:
            await self._hydrate_cards(stand_ins, pool_data)
        budget_swaps, total = await self._apply_budget(
            decklist,
            budget,
            pool_cards,
            pool_data,
            ctx.command_cards,
            excluded,
            [],
            protected=ctx.locked,
        )
        substitutions = _record_budget_swaps(substitutions, budget_swaps, budget)
        notes.extend(budget_note(budget, total, budget_swaps))
        return decklist, substitutions

    async def _enforce_add_budget(
        self,
        ctx: _RevisionContext,
        decklist: list[MagicCard],
        substitutions: list[DeckSubstitution],
        forced: list[DeckSubstitution],
        prefetched_cards: dict[str, dict[str, Any]],
        notes: list[str],
    ) -> tuple[list[MagicCard], list[DeckSubstitution]]:
        """The budget box on a revision: the cards added (lands included) must fit it;
        cuts free up nothing. The priciest additions become cheaper same-job cards, or
        their swaps are undone."""
        add_budget = ctx.add_budget
        assert add_budget is not None
        notes[:] = strip_llm_budget_claims(notes)
        pool_cards = ctx.theme_pool.cards if ctx.theme_pool else []
        pool_data = {card.key: card.data for card in pool_cards}
        await self._hydrate_cards(
            [card for card in decklist if price_of(card) is None and card.name not in _BASIC_NAMES],
            prefetched_cards,
        )
        decklist, substitutions, stand_ins = _enforce_add_budget(
            decklist,
            substitutions,
            ctx.previous_payload,
            {**pool_data, **prefetched_cards},
            add_budget,
            notes,
            candidates=pool_cards,
            excluded=ctx.banned_list | ctx.gamechangers | ctx.cut_block,
            keep_swaps=forced,
        )
        if stand_ins:
            await self._hydrate_cards(stand_ins, pool_data)
        decklist = await self._balance_basics(decklist, ctx.command_cards, notes)
        spent = added_cost(ctx.previous_payload, decklist)
        state = "of your" if spent <= add_budget else "- over your"
        notes.append(
            f"Upgrade budget: the cards added cost ${spent:.2f} {state} ${add_budget:.2f} "
            "(cards taken out don't count toward it)."
        )
        return decklist, substitutions

    async def _apply_budget(
        self,
        decklist: list[MagicCard],
        budget: float,
        candidates: list[Any],
        candidate_data: dict[str, dict[str, Any]],
        command_cards: list[dict[str, Any]],
        excluded: set[str],
        notes: list[str],
        protected: Iterable[str] = (),
    ) -> tuple[list[tuple[MagicCard, MagicCard]], float]:
        """Bring the deck under ``budget`` in code, re-checking with hydrated prices.

        Replacement basics only get real prices once hydrated, and rebalancing basics
        can shift the total by cents, so the check runs again (at most 3 passes).
        """
        identity = commander_identity(command_cards)
        all_swaps: list[tuple[MagicCard, MagicCard]] = []
        total = deck_total(decklist)
        for _ in range(3):
            swaps, total = enforce_budget(
                decklist,
                budget,
                candidates,
                identity,
                excluded=excluded | {c.name.lower() for c, _ in all_swaps},
                protected=protected,
            )
            if not swaps:
                break
            all_swaps.extend(swaps)
            await self._hydrate_cards([new for _, new in swaps], candidate_data)
            if any(new.name in _BASIC_NAMES for _, new in swaps):
                await self._balance_basics(decklist, command_cards, notes)
            total = deck_total(decklist)
            if total <= budget:
                break
        return all_swaps, total

    async def _enforce_land_count(
        self,
        decklist: list[MagicCard],
        command_zone: list[dict[str, Any]],
        recommendations: dict[str, list[dict[str, Any]]],
        excluded_names: set[str],
        notes: list[str],
        protected: Optional[set[str]] = None,
    ) -> list[MagicCard]:
        """Keep a built deck between ``_MIN_LANDS`` and ``_MAX_LANDS`` lands (needs hydrated types).

        Too few lands: the lowest-priority spells (end of the list) become basics.
        Too many: excess lands (basics from the largest pile first) are swapped for the
        most-played EDHREC spells not already in the deck. The deck size is unchanged;
        ``_balance_basics`` then decides which colors the basics should be.
        """
        identity = commander_identity(command_zone)
        lands = _land_count(decklist)

        if lands < _MIN_LANDS:
            added = _swap_spells_for_basics(
                decklist, identity, _MIN_LANDS - lands, lands, notes, protected
            )
            if added:
                await self._hydrate_cards(added)
            return decklist

        if lands > _MAX_LANDS:
            excess = lands - _MAX_LANDS
            in_deck = {card.name.lower() for card in decklist}
            in_deck.update((c.get("name") or "").lower() for c in command_zone)
            candidates = _spell_candidates(recommendations, in_deck | excluded_names)
            # Hydrate a few spares: EDHREC's mixed groups can still contain lands.
            pool = [MagicCard(name=name, count=1, category=header) for name, header in candidates[: excess * 3]]
            if pool:
                await self._hydrate_cards(pool)
            picks = [card for card in pool if card.type_line and not _is_land(card)][:excess]
            if not picks:
                notes.append(
                    f"Deck has {lands} lands (more than {_MAX_LANDS}); no replacement spells were "
                    "available, so consider cutting a few lands yourself."
                )
                return decklist
            removed = _remove_lands(decklist, len(picks))
            decklist.extend(picks)
            notes.append(
                f"Deck had {lands} lands (more than {_MAX_LANDS}); swapped {_describe(removed)} for "
                f"popular EDHREC picks: {', '.join(card.name for card in picks)}."
            )
        return decklist

    async def _balance_basics(
        self,
        decklist: list[MagicCard],
        command_zone: list[dict[str, Any]],
        notes: list[str],
    ) -> list[MagicCard]:
        """Match the basic-land split to the deck's color needs (requires hydrated costs)."""
        added = _balance_basic_lands(decklist, command_zone, notes)
        if added:
            await self._hydrate_cards(added)
        return decklist

    def _llm_failure_message(self, what: str) -> str:
        """Explain an LLM failure to the user, including the (client-safe) reason when known."""
        label = getattr(self._llm, "provider_label", None) or "The LLM"
        reason = getattr(self._llm, "last_failure_reason", None)
        detail = f": {reason}." if reason else "."
        return (
            f"{label} failed to produce a valid {what}{detail} Retry, or clear the deck concept "
            "to use a heuristic build."
        )

    async def _resolve_commander(self, name: str) -> dict[str, Any]:
        """Resolve a commander name through Scryfall and surface user-safe errors."""
        try:
            return await self._scryfall.resolve_commander(name)
        except ScryfallError as exc:
            raise DeckBuilderError(str(exc)) from exc

    async def _resolve_secondary_commander(
        self,
        commander_card: dict[str, Any],
        secondary_name: Optional[str],
    ) -> Optional[dict[str, Any]]:
        """Resolve and validate an optional second commander/background selection."""
        if not secondary_name or not secondary_name.strip():
            return None
        options_payload = await self._scryfall.get_commander_companion_options(commander_card.get("name", ""))
        allowed_names = options_payload.get("options") or []
        if not allowed_names:
            raise DeckBuilderError(
                f"{commander_card.get('name')} does not support a secondary commander or background."
            )
        secondary_card = await self._scryfall.get_card(secondary_name)
        if secondary_card is None:
            raise DeckBuilderError(f"Could not resolve secondary commander/background {secondary_name!r}.")
        if not any(_card_matches_requested_name(secondary_card, option_name) for option_name in allowed_names):
            relationship = options_payload.get("relationship") or "secondary command-zone option"
            raise DeckBuilderError(
                f"{secondary_card.get('name', secondary_name)!r} is not a valid {relationship.lower()} for "
                f"{commander_card.get('name')!r}."
            )
        return secondary_card

    def _combine_command_zone(
        self,
        commander_card: dict[str, Any],
        secondary_commander_card: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        """Merge one or two command-zone cards into a single prompt/validation context."""
        if secondary_commander_card is None:
            return commander_card
        ordered_colors = [
            color
            for color in ["W", "U", "B", "R", "G"]
            if color in set(commander_card.get("color_identity") or []) | set(secondary_commander_card.get("color_identity") or [])
        ]
        return {
            "name": f"{commander_card.get('name')} + {secondary_commander_card.get('name')}",
            "type_line": f"{commander_card.get('type_line') or '(unknown)'} / {secondary_commander_card.get('type_line') or '(unknown)'}",
            "oracle_text": (
                f"{commander_card.get('name')}: {commander_card.get('oracle_text') or '(none)'}\n\n"
                f"{secondary_commander_card.get('name')}: {secondary_commander_card.get('oracle_text') or '(none)'}"
            ),
            "color_identity": ordered_colors,
        }

    async def _fetch_edhrec(
        self, commander_name: str
    ) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        """The commander's EDHREC card groups and themes (empty when EDHREC is unavailable)."""
        try:
            page = await self._edhrec.commander_page(commander_name)
        except _EDHREC_ERRORS as exc:
            logger.warning("EDHREC fetch failed for %s: %s", commander_name, exc)
            return {}, []
        return self._edhrec.extract_recommendations(page), EDHRecClient.extract_themes(page)

    async def _fetch_recommendations(self, commander_name: str) -> dict[str, list[dict[str, Any]]]:
        """Fetch EDHREC category recommendations for a commander."""
        recommendations, _ = await self._fetch_edhrec(commander_name)
        return recommendations

    async def _fetch_theme_pages(
        self, commander_name: str, slugs: list[str]
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        """Card groups from the commander's theme pages and the themes' cross-commander pages."""
        if not slugs:
            return {}, {}

        async def fetch(coro) -> dict[str, list[dict[str, Any]]]:
            try:
                return EDHRecClient.extract_recommendations(await coro)
            except _EDHREC_ERRORS as exc:
                logger.warning("EDHREC theme page fetch failed: %s", exc)
                return {}

        pages = await asyncio.gather(
            *(fetch(self._edhrec.commander_theme_page(commander_name, slug)) for slug in slugs),
            *(fetch(self._edhrec.tag_page(slug)) for slug in slugs),
        )
        return merge_groups(pages[: len(slugs)]), merge_groups(pages[len(slugs):])

    async def _research(
        self, command_zone: dict[str, Any], concept: str, strategy: str = ""
    ) -> list[dict[str, str]]:
        """Cards the LLM found on the web for a concept (names unchecked; the pool checks them)."""
        if not self._llm.enabled or not (concept or "").strip():
            return []
        raw = await self._llm.research_cards(commander=command_zone, concept=concept, strategy=strategy)
        entries = research_entries(raw)
        logger.info("Web research returned %d card name(s)", len(entries))
        return entries

    @staticmethod
    def _materialize(
        llm_result: dict[str, Any],
        commander_card: dict[str, Any],
        bracket: int,
        gamechangers: set[str],
        secondary_commander_card: Optional[dict[str, Any]],
        prefetched_cards: dict[str, dict[str, Any]],
    ) -> tuple[list[MagicCard], str, list[str], list[DeckSubstitution]]:
        """Turn a revamp's LLM result into normalized cards, explanation, notes and swaps."""
        notes = [str(n) for n in llm_result.get("notes") or [] if n] if isinstance(llm_result.get("notes"), list) else []
        # The LLM doesn't write oracle text; fill it from Scryfall so normalization can
        # still spot "any number of cards named" cards like Relentless Rats.
        raw_list = _with_scryfall_text(list(llm_result.get("decklist") or []), prefetched_cards)
        explanation = (llm_result.get("explanation") or "").strip() or "(no explanation provided)"
        substitutions = _normalize_substitutions(llm_result.get("substitutions"))
        raw_list = _enforce_gamechanger_limit(raw_list, bracket, notes, gamechangers)
        decklist = _normalize_decklist(raw_list, commander_card, notes, secondary_commander_card)
        return decklist, explanation, notes, substitutions

    async def _hydrate_cards(
        self,
        decklist: list[MagicCard],
        prefetched_cards: Optional[dict[str, dict[str, Any]]] = None,
    ) -> list[MagicCard]:
        """Attach Scryfall metadata like images, oracle text, and price to deck cards."""
        if not decklist:
            return decklist
        cards_by_name = dict(prefetched_cards or {})
        missing_names = [card.name for card in decklist if card.name.lower() not in cards_by_name]
        if missing_names:
            try:
                collection = await self._scryfall.get_collection(missing_names)
            except ScryfallError as exc:
                logger.warning("Unable to hydrate decklist card metadata from Scryfall: %s", exc)
                collection = []
        else:
            collection = []

        cards_by_name.update(
            {
                (card.get("name") or "").lower(): card
                for card in collection
                if isinstance(card, dict) and card.get("name")
            }
        )
        for missing_name in missing_names:
            if missing_name.lower() in cards_by_name:
                continue
            fuzzy_card = await self._scryfall.get_card(missing_name)
            if fuzzy_card is None:
                continue
            cards_by_name[missing_name.lower()] = fuzzy_card
            actual_name = (fuzzy_card.get("name") or "").lower()
            if actual_name:
                cards_by_name[actual_name] = fuzzy_card
        for deck_card in decklist:
            data = cards_by_name.get(deck_card.name.lower())
            if not data:
                continue
            deck_card.scryfall_id = data.get("id") or deck_card.scryfall_id
            deck_card.mana_cost = data.get("mana_cost") or deck_card.mana_cost
            deck_card.produced_mana = data.get("produced_mana") or deck_card.produced_mana
            deck_card.type_line = data.get("type_line") or deck_card.type_line
            deck_card.oracle_text = data.get("oracle_text") or deck_card.oracle_text
            deck_card.price = price_text(data) or deck_card.price
            deck_card.colors = data.get("colors") or deck_card.colors
            deck_card.color_identity = data.get("color_identity") or deck_card.color_identity
            deck_card.image_uris = _to_image_uris(data.get("image_uris")) or deck_card.image_uris
            deck_card.card_faces = _to_card_faces(data.get("card_faces")) or deck_card.card_faces
        return decklist

    async def _hydrate_substitutions(
        self,
        substitutions: list[DeckSubstitution],
        prefetched_cards: Optional[dict[str, dict[str, Any]]] = None,
    ) -> list[DeckSubstitution]:
        """Attach card metadata to the cards used in substitution explanations."""
        swap_cards = [card for substitution in substitutions for card in (*substitution.removed, *substitution.added)]
        await self._hydrate_cards(swap_cards, prefetched_cards)
        return substitutions


def _log_stage_times(what: str, started: float, stages: dict[str, float]) -> None:
    """Log how long each stage took ("context 3.1s, pool 9.0s, ...") to find slow steps
    on the server (e.g. Render's free tier) without a profiler."""
    parts, previous = [], started
    for stage, at in stages.items():
        parts.append(f"{stage} {at - previous:.1f}s")
        previous = at
    logger.info("%s timing: %s; total %.1fs", what, ", ".join(parts), time.monotonic() - started)


def _shape_targets(decklist: list[MagicCard], targets: dict[str, int], deck_size: int) -> dict[str, int]:
    """The role targets assembly actually used: extra copies of a multi-copy card
    (Hare Apparent...) take role slots too (``_scale_roles_for_copies``)."""
    extra = sum(
        max(0, (card.count or 1) - 1)
        for card in decklist
        if card.name not in _BASIC_NAMES and not _is_land(card)
    )
    if not extra:
        return targets
    return _scale_roles_for_copies(targets, deck_size - targets["lands"], extra)


def _revision_targets(command_cards: list[dict[str, Any]], bracket: int) -> dict[str, int]:
    """Role targets for a deck under revision: the bracket's defaults, less what the
    commander does itself (revisions don't keep the build's exact targets)."""
    targets = default_targets(bracket)
    credit_commander(targets, _commander_jobs(command_cards))
    return targets


def _role_summary(
    entries: list[dict[str, Any]], command_cards: list[dict[str, Any]], bracket: int
) -> str:
    """"Current counts: ramp 9, ... (typical for this deck: ramp 10, ...). " for the revamp prompt."""
    counts, _ = role_counts(
        (set(str(e.get("roles") or "").split("+")) - {""}, int(e.get("count") or 1)) for e in entries
    )
    if not counts:
        return ""
    targets = _revision_targets(command_cards, bracket)
    typical = ", ".join(f"{role} {targets[role]}" for role in JOB_ROLES)
    return f"Current counts: {role_tally(counts)} (typical for this deck: {typical}). "


def _exploration_note(pool: CardPool, decklist: list[MagicCard]) -> list[str]:
    """Summarize how many recent releases and lesser-played theme cards made the deck."""
    in_deck = {card.name.lower() for card in decklist}

    def listing(tag: str) -> list[str]:
        return [c.name for c in pool.cards if c.key in in_deck and tag in c.tags]

    def describe(names: list[str], label: str) -> str:
        shown = ", ".join(names[:6]) + ("..." if len(names) > 6 else "")
        return f"{len(names)} {label} ({shown})"

    parts = []
    if new_cards := listing("new"):
        parts.append(describe(new_cards, "recent release(s)"))
    if gems := listing("gem"):
        parts.append(describe(gems, "lesser-played theme card(s)"))
    if researched := listing("researched"):
        parts.append(describe(researched, "card(s) found by web research"))
    return [f"Beyond the usual staples: {'; '.join(parts)}."] if parts else []


# Commander suggestions for an idea: how many are shown, how many extra the model is
# asked for (some names fail the Scryfall check), and the most a commander may cost
# as a share of the deck's budget.
SUGGEST_COUNT = 5
SUGGEST_EXTRA = 3
SUGGEST_SPARES = 2
SUGGEST_MAX_BUDGET_SHARE = 0.25


def _can_lead(card: dict[str, Any]) -> bool:
    """A card that can be a commander and isn't banned (same rule as ``resolve_commander``)."""
    if (card.get("legalities") or {}).get("commander") == "banned":
        return False
    type_line = str(card.get("type_line") or "").lower()
    oracle = str(card.get("oracle_text") or "").lower()
    if not oracle and card.get("card_faces"):
        oracle = str((card["card_faces"][0] or {}).get("oracle_text") or "").lower()
        type_line = type_line or str((card["card_faces"][0] or {}).get("type_line") or "").lower()
    front = type_line.split("//")[0]
    return ("legendary" in front and "creature" in front) or "can be your commander" in oracle


def _win_conditions(
    raw: Any, pool: CardPool, decklist: list[MagicCard], colors: int
) -> tuple[list[WinCondition], list[str]]:
    """The build's win conditions: the selection's ``win_conditions`` (pool number + how)
    checked by ``find_win_conditions``, plus a note on finishers the deck can't power.
    """
    reasons: dict[str, str] = {}
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            card = pool.get(entry.get("card"))
            how = " ".join(str(entry.get("how") or "").split())[:300]
            if card is not None and how and card.key not in reasons:
                reasons[card.key] = how
    wins, unpowered = find_win_conditions(decklist, colors, reasons)
    notes = (
        [
            "Not counted as win conditions - the deck doesn't supply what they need: "
            + "; ".join(unpowered) + "."
        ]
        if unpowered
        else []
    )
    return wins, notes


_SENTENCES_RE = re.compile(r"(?<=[.!?])\s+")


def _concrete_strategy(strategy: str, win_summary: str, win_names: list[str]) -> str:
    """Replace a vague "wins by overwhelming opponents" sentence with the real win.

    Uses the model's win summary when it names one of the deck's win conditions and
    isn't vague itself, otherwise names the win conditions.
    """
    strategy = " ".join(strategy.split())
    if not win_names:
        return strategy
    summary = " ".join(win_summary.split())
    named = any(name.lower() in summary.lower() or name.split(",")[0].lower() in summary.lower() for name in win_names)
    if not (summary and named and not VAGUE_WIN_RE.search(summary)):
        listed = ", ".join(win_names[:-1]) + (" and " if len(win_names) > 1 else "") + win_names[-1]
        summary = f"It wins with {listed} (see How this deck wins)."
    sentences = _SENTENCES_RE.split(strategy) if strategy else []
    kept = [
        sentence for sentence in sentences
        if not (re.search(r"\bwin", sentence, re.I) and VAGUE_WIN_RE.search(sentence))
    ]
    if len(kept) == len(sentences) and not VAGUE_WIN_RE.search(strategy):
        return strategy  # already concrete
    return " ".join(kept + [summary])


def _heuristic_explanation(
    commander_card: dict[str, Any],
    recommendations: dict[str, list[dict[str, Any]]],
) -> str:
    """Explain how a heuristic deck was assembled when no LLM result is available."""
    name = commander_card.get("name") or "the commander"
    categories = ", ".join(list(recommendations.keys())[:6]) or "no EDHREC categories"
    return (
        f"This is a heuristic build for {name}. It seeds the deck with the most-played "
        f"EDHREC cards across categories ({categories}) and pads the mana base with "
        f"basic lands matching the commander's color identity. Configure an LLM API "
        f"key (Gemini or OpenAI) to enable LLM-guided card selection and explanations."
    )
