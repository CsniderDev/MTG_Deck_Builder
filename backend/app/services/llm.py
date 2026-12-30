"""LLM wrapper that returns structured deck JSON.

The actual vendor call (Gemini or OpenAI/ChatGPT, chosen by ``LLM_PROVIDER``) lives
in ``llm_providers``; this module owns the prompts, retries, JSON parsing, the
daily call budget and the circuit breaker. If no API key is configured we simply
return ``None`` from the public methods so the deck builder can fall back to a
heuristic. This keeps the app usable without any LLM credentials.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from typing import Any, Iterable, Iterator, Optional

import httpx
from ..config import get_settings
from ..constants import GAMECHANGER_CATEGORIES, bracket_rules
from .budget import budget_instructions
from .deck_roles import JOB_LABELS, MAX_BASICS_MIN_BRACKET, curve_cap, default_targets, max_basics
from .llm_providers import CALL_USAGE, LLMEmptyResponseError, LLMProvider, create_provider

logger = logging.getLogger(__name__)


_DECK_SCHEMA_INSTRUCTIONS = """
Respond ONLY with one JSON object (no markdown). Return only the swaps, not the full
decklist - the server applies them. Schema:
{
  "request_analysis": {
    "asks": ["<each separate thing the change request asks for>"],
    "cuts": ["<each current card you will remove, with a 3-8 word reason>"],
    "swap_count": <number of swaps you will make>
  },
  "explanation": "<1-3 short paragraphs: what you changed and why>",
  "notes": ["<optional short bullet>"],
  "substitutions": [
    {"removed": [{"name": "<card from the current decklist>", "count": <int>}],
     "added": [{"name": "<new card>", "count": <int>}],
     "explanation": "<why this change does what the user asked>"}
  ]
}
Rules:
- Fill in request_analysis FIRST; every ask gets swaps and swap_count matches the swaps.
- Each swap removes exactly as many cards as it adds, and "removed" names are copied
  exactly from the current decklist. Keep at least 35 lands: swap a land only for a land,
  keeping each color's share of sources close to its share of the spells' mana symbols.
- Only cards in the commander's color identity, by official Scryfall names. Basics may
  repeat; every other card is singleton unless its rules text allows more copies (give the
  number of new copies as "count").
- Every card in the deck and in these lists is real and Commander-legal (Universes Beyond,
  alternate names and sets newer than your training data included): never call one a
  hallucination or placeholder - judge an unfamiliar card by its rules text.
""".strip()


def _bracket_extra_rules(bracket: int, tagged: bool = False) -> str:
    """The bracket's limits beyond the Game Changer count, as prompt sentences.

    ``tagged`` refers to the pool's [fast mana] / [extra turn] tags (build selection).
    """
    rules = bracket_rules(bracket)
    fast = "cards tagged [fast mana]" if tagged else f"fast-mana Game Changers ({', '.join(sorted(GAMECHANGER_CATEGORIES['Permanent Fast Mana']))})"
    parts = []
    if rules.max_fast_mana == 0 and rules.max_gamechangers != 0:
        parts.append(f"No {fast} at this bracket.")
    elif rules.max_fast_mana is not None and rules.max_fast_mana > 0:
        parts.append(f"At most {rules.max_fast_mana} of them may be {fast}.")
    if not rules.two_card_combos:
        parts.append("No two-card combos (two cards that together win, lock or loop the game).")
    if not rules.mass_land_denial:
        parts.append("No mass land denial (Armageddon, Winter Orb...).")
    if rules.max_extra_turn_cards is not None:
        turn_cards = "cards tagged [extra turn]" if tagged else "extra-turn cards"
        parts.append(f"At most {rules.max_extra_turn_cards} of the {turn_cards} - don't chain extra turns.")
    return (" " + " ".join(parts)) if parts else ""


# A bare pool number like #12 right after "[", "," or ":" (never inside a string).
_BARE_POOL_NUMBER_RE = re.compile(r'([\[,:]\s*)#(\d+)\b')


def _land_mix_rule(ci: str, lands: int, bracket: int) -> str:
    """How many basics vs. dual lands the deck should run (revision_upgrades.MAX_BASICS)."""
    colors = len(set(ci) & set("WUBRG"))
    cap = max_basics(colors) if bracket >= MAX_BASICS_MIN_BRACKET else None
    if cap is None:
        return f"pick enough color fixing for the deck's colors within the {lands} lands."
    return (
        f"a {colors}-color deck runs at most about {cap} basics, so pick about {lands - cap} "
        f"nonbasic lands of the {lands} (the server swaps extra basics for duals)."
    )


def _finisher_rule(bracket: int) -> str:
    """How the deck should win at this bracket (MTG Agents / EDHREC deck-shape guidance)."""
    if bracket >= 4:
        return (
            "2-4 compact, efficient win conditions (two-card combos are allowed at this "
            "bracket) plus a few tutors (the Tutor section) to find them - not a pile of slow "
            "finishers."
        )
    return (
        "5-8 cards that actually close out the game through the board or the theme "
        "(overruns, extra combats, drains, big payoffs) - not two-card combos, which this "
        "bracket doesn't allow."
    )


def _gamechanger_block(
    limit: Optional[int], gamechangers: Optional[Iterable[str]], bracket: Optional[int] = None
) -> str:
    """Render a prompt block describing the bracket's game-changer and other deck limits."""
    if gamechangers is None:
        return ""
    names = sorted(set(gamechangers))
    if limit is None:
        rule = "Game-changers are unrestricted at this bracket."
    elif limit == 0:
        rule = "ZERO game-changers allowed at this bracket - add none of these."
    else:
        rule = f"AT MOST {limit} game-changer(s) allowed at this bracket, counting the deck's own."
    if bracket is not None:
        rule += _bracket_extra_rules(bracket)
    return f"Game-changers: {rule}\nGame-changer list: {', '.join(names)}\n\n"


def _decklist_lines(compact: list[dict[str, Any]]) -> str:
    """One line per card: "1 Sol Ring (Ramp; roles: ramp; played: edh 85%; $1.20)"."""
    lines = []
    for card in compact:
        details = [str(card["category"])] if card.get("category") else []
        if card.get("roles"):
            details.append(f"roles: {card['roles']}")
        if card.get("played"):
            details.append(f"played: {card['played']}")
        if card.get("usd"):
            details.append(f"${card['usd']}")
        lines.append(f"{card['count']} {card['name']}" + (f" ({'; '.join(details)})" if details else ""))
    return "\n".join(lines)


def _compact_decklist_for_prompt(
    previous_decklist: list[dict[str, Any]], include_prices: bool = False
) -> list[dict[str, Any]]:
    """Reduce a hydrated decklist to the minimal fields the LLM needs for revisions."""
    compact_cards: list[dict[str, Any]] = []
    for card in previous_decklist:
        if not isinstance(card, dict):
            continue
        name = str(card.get("name") or "").strip()
        if not name:
            continue
        compact_card: dict[str, Any] = {
            "name": name,
            "count": int(card.get("count") or 1),
        }
        category = card.get("category")
        if category:
            compact_card["category"] = str(category)
        if include_prices and card.get("price"):
            compact_card["usd"] = str(card.get("price"))
        if card.get("played"):
            compact_card["played"] = str(card.get("played"))
        if card.get("roles"):
            compact_card["roles"] = str(card.get("roles"))
        compact_cards.append(compact_card)
    return compact_cards


def _classify_llm_error(exc: Exception) -> str:
    """Map a provider exception to a short, client-safe reason (never raw upstream text)."""
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    message = f"{type(exc).__name__} {exc}".upper()
    if status == 429 or "429" in message or "RESOURCE_EXHAUSTED" in message or "QUOTA" in message:
        return "rate limited or out of quota at the provider - wait a minute and retry"
    if status in (500, 502, 503, 504) or "UNAVAILABLE" in message or "OVERLOADED" in message:
        return "the model is overloaded or temporarily unavailable - retry shortly"
    if status in (401, 403) or "API_KEY" in message or "API KEY" in message or "PERMISSION" in message:
        return "the API key was rejected - check the key configured on the server"
    if status == 404 or "NOT_FOUND" in message:
        return "the configured model was not found - check the model setting on the server"
    if "TIMEOUT" in message or "TIMED OUT" in message:
        return "the request to the model timed out"
    if isinstance(status, int) and 400 <= status < 500:
        # Status enum (e.g. INVALID_ARGUMENT) is a fixed vocabulary, safe to show.
        enum = getattr(exc, "status", None)
        suffix = f" {enum}" if isinstance(enum, str) and enum.isupper() else ""
        return f"the provider rejected the request ({status}{suffix}) - see server logs"
    return f"unexpected error calling the model ({type(exc).__name__})"


# Calls made / allowed for the request being served (set by ``llm_call_scope``).
_request_calls: ContextVar[Optional[list[int]]] = ContextVar("llm_request_calls", default=None)

# Rough characters per token, for the daily token budget (no tokenizer needed).
CHARS_PER_TOKEN = 4


@contextmanager
def llm_call_scope(limit: int) -> Iterator[None]:
    """Allow at most ``limit`` LLM calls inside this block (one build or revision).

    Tasks started inside the block copy the context, so they share the count.
    """
    token = _request_calls.set([0, max(1, limit)])
    try:
        yield
    finally:
        _request_calls.reset(token)


def estimate_tokens(text: str) -> int:
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


class LLMService:
    def __init__(self) -> None:
        """Initialize the configured LLM provider when its API key is set."""
        settings = get_settings()
        self._provider: Optional[LLMProvider] = create_provider(settings)
        if self._provider is not None:
            logger.info(
                "LLMService initialized with provider=%s model=%s",
                self._provider.name,
                self._provider.model,
            )

        # --- Daily call budget: a hard ceiling on real LLM calls per UTC day. ---
        self._daily_call_limit = settings.llm_daily_call_limit
        self._call_count = 0
        self._call_count_date = self._today()
        self._daily_token_limit = settings.llm_daily_token_limit
        self._max_prompt_tokens = settings.llm_max_prompt_tokens
        self._tokens_today = 0
        self._alert_webhook_url = settings.alert_webhook_url
        self._alerted_thresholds: set[int] = set()

        # --- Circuit breaker: stop hammering the LLM after repeated failures. ---
        self._circuit_failure_threshold = settings.llm_circuit_failure_threshold
        self._circuit_cooldown_seconds = settings.llm_circuit_cooldown_seconds
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

        # Short, client-safe description of why the most recent call returned None.
        self.last_failure_reason: Optional[str] = None

    @property
    def enabled(self) -> bool:
        """Report whether LLM-backed deck generation is currently available."""
        return self._provider is not None

    @property
    def provider_label(self) -> Optional[str]:
        """Report a human-friendly provider name ("Gemini"/"ChatGPT"), or None when disabled."""
        return self._provider.label if self._provider else None

    @property
    def calls_today(self) -> int:
        """Report how many real LLM calls have been made so far in the current UTC day."""
        if self._today() != self._call_count_date:
            return 0
        return self._call_count

    @property
    def tokens_today(self) -> int:
        """Report the estimated LLM tokens (prompt + reply) used so far today."""
        if self._today() != self._call_count_date:
            return 0
        return self._tokens_today

    @property
    def daily_token_limit(self) -> int:
        return self._daily_token_limit

    @property
    def daily_call_limit(self) -> int:
        """Report the configured daily LLM call ceiling."""
        return self._daily_call_limit

    @staticmethod
    def _today() -> date:
        return datetime.now(timezone.utc).date()

    def _check_and_increment_budget(self, prompt_tokens: int = 0) -> bool:
        """Consume one daily call (and reserve the prompt's tokens); False once exhausted."""
        today = self._today()
        if today != self._call_count_date:
            self._call_count_date = today
            self._call_count = 0
            self._tokens_today = 0
            self._alerted_thresholds.clear()
        if self._call_count >= self._daily_call_limit:
            return False
        if self._daily_token_limit and self._tokens_today + prompt_tokens > self._daily_token_limit:
            return False
        self._call_count += 1
        self._tokens_today += prompt_tokens
        self._maybe_alert_budget_threshold()
        return True

    def _maybe_alert_budget_threshold(self) -> None:
        """Fire an optional webhook the first time usage crosses 80% and 100% of budget."""
        ratio = self._call_count / self._daily_call_limit if self._daily_call_limit else 0
        for threshold in (100, 80):
            if ratio * 100 >= threshold and threshold not in self._alerted_thresholds:
                self._alerted_thresholds.add(threshold)
                logger.warning(
                    "Daily LLM call budget at %d%% (%d/%d calls today).",
                    threshold,
                    self._call_count,
                    self._daily_call_limit,
                )
                self._send_alert_webhook(
                    f"Daily LLM call budget at {threshold}% "
                    f"({self._call_count}/{self._daily_call_limit} calls today)."
                )
                break

    def _send_alert_webhook(self, message: str) -> None:
        """Best-effort, non-blocking notification to an optional Slack-style webhook."""
        if not self._alert_webhook_url:
            return
        try:
            asyncio.get_running_loop().create_task(self._post_alert_webhook(message))
        except RuntimeError:
            logger.debug("No running event loop; skipping alert webhook.")

    async def _post_alert_webhook(self, message: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(self._alert_webhook_url, json={"text": message})
        except Exception as exc:  # noqa: BLE001 - alerting must never break the request path
            logger.warning("Failed to deliver alert webhook: %s", exc)

    def _circuit_open(self) -> bool:
        """Report whether the circuit breaker is currently open (skipping LLM calls)."""
        return time.monotonic() < self._circuit_open_until

    def _record_llm_failure(self) -> None:
        """Track a failed LLM call and open the circuit breaker after repeated failures."""
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._circuit_failure_threshold:
            self._circuit_open_until = time.monotonic() + self._circuit_cooldown_seconds
            logger.error(
                "LLM calls failed %d times in a row; opening circuit breaker for %.0fs.",
                self._consecutive_failures,
                self._circuit_cooldown_seconds,
            )

    def _record_llm_success(self) -> None:
        """Reset the circuit breaker's failure count after a successful LLM call."""
        self._consecutive_failures = 0

    async def plan_deck(
        self,
        commander: dict[str, Any],
        bracket: int,
        bracket_description: str,
        user_prompt: str,
        gamechanger_limit: Optional[int] = None,
        budget: Optional[float] = None,
        edhrec_themes: Optional[list[dict[str, Any]]] = None,
        commander_jobs: Optional[Iterable[str]] = None,
        commander_cost: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Step 1 of a build: strategy, role counts, Scryfall theme searches, EDHREC themes.

        ``commander_jobs`` are the jobs the commander's own abilities do (e.g. draw), whose
        targets the plan should lower.

        A user concept is a hard requirement: the theme searches implement it, and the
        commander's other popular archetypes are listed as ``avoid_queries`` so the pool
        doesn't drift back to the commander's default build. ``edhrec_themes`` are the
        commander's EDHREC themes; the plan names the ones that match the concept so their
        pages (what players run in that version of the deck) seed the pool.
        """
        if self._provider is None:
            return None
        ci = "".join(commander.get("color_identity") or []) or "C"
        gc_rule = (
            "unlimited" if gamechanger_limit is None else f"at most {gamechanger_limit}"
        )
        concept = (user_prompt or "").strip()
        defaults = default_targets(bracket)
        own_jobs = [JOB_LABELS[j] for j in JOB_LABELS if j in set(commander_jobs or [])]
        commander_line = (
            f"- The commander itself provides {', '.join(own_jobs)} - lower those targets by "
            "about 2 (1 for removal or protection).\n"
            if own_jobs
            else ""
        )
        themes = [t for t in (edhrec_themes or []) if t.get("slug")][:40]
        themes_block = (
            "EDHREC themes players build this commander around (name [slug], decks): "
            + "; ".join(f"{t['name']} [{t['slug']}], {t.get('count', 0)}" for t in themes)
            + "\n\n"
            if themes
            else ""
        )
        prompt = (
            "You are an expert Magic: The Gathering Commander deck builder planning a deck.\n\n"
            f"Commander: {commander.get('name')}\n"
            f"Type line: {commander.get('type_line')}\n"
            f"Color identity: {ci}\n"
            f"Oracle text: {commander.get('oracle_text') or '(none)'}\n\n"
            f"Bracket {bracket}: {bracket_description} Game-changers allowed: {gc_rule}.\n"
            f"{budget_instructions(budget, commander_cost=commander_cost)}"
            + (
                f"USER'S DECK CONCEPT (a hard requirement, not a suggestion): {concept}\n\n"
                if concept
                else "No concept given - build around the commander's strengths.\n\n"
            )
            + themes_block
            + "Plan the deck. Respond ONLY with a JSON object:\n"
            "{\n"
            '  "strategy": "<2-3 sentences: the user\'s concept as the game plan, and concretely '
            'how it wins>",\n'
            '  "targets": {"lands": <35-40>, "ramp": <int>, "draw": <int>, "removal": <int>, '
            '"wipe": <int>, "protection": <int>, "finisher": <int>, "creatures": <int>},\n'
            '  "theme_queries": ["<Scryfall search query>", "..."],\n'
            '  "avoid_queries": ["<Scryfall search query for an off-concept theme>", "..."],\n'
            '  "edhrec_themes": ["<slug of an EDHREC theme above that IS the concept>"]\n'
            "}\n"
            "Rules:\n"
            "- The concept decides what the deck is. A specific or niche plan (\"only clones and "
            "copies of the commander\", \"strictly enchantments\") means THAT plan only, even if "
            "the commander is usually built another way; use its other abilities only where they "
            "help the concept.\n"
            "- strategy: restate the concept faithfully - no themes the user didn't ask for unless "
            "the concept needs them - and say concretely how the deck wins: what it builds and what "
            "turns that into a win (\"Sagas finishing each turn drain the table through Narci, "
            "Fable Singer\"; \"a wide rabbit board plus an overrun\"). Never describe the win with "
            "overwhelm, massive, unstoppable, relentless, dominate or \"a commanding board state\" "
            "- name the mechanism "
            "that takes the opponents' life totals to zero (or wins outright).\n"
            "- targets: card counts for the 99, leaving 25-35 for the strategy. Typical: lands "
            "36-38 (at least 35; about 28 + 2 per color + the average mana value, a bit lower for a "
            "very low curve with lots of cheap ramp), ramp 10-12 (more with 3+ colors or an "
            "expensive commander), draw 8-10, removal 6-8 (counterspells included), wipe 2-3 (0-1 "
            "for creature or token decks), protection 2-4, "
            f"finisher {defaults['finisher']} - {_finisher_rule(bracket)} creatures: 25-30 typical, "
            "30-35 for tribal, tokens or combat, 10-20 for spellslinger or control. Adjust for the "
            "bracket, curve and concept. A double-duty card (Solemn Simulacrum: ramp and draw) "
            "counts for both, so give normal targets.\n"
            f"{commander_line}"
            "- theme_queries: 2-4 Scryfall queries, EACH finding cards that directly carry out the "
            "concept (or the commander's main plan without one): o:\"text\", t:type, kw:keyword, "
            "otag:tag, cmc<=3, pow>=4 - e.g. o:proliferate, o:\"+1/+1 counter\" t:creature, "
            "t:goblin, otag:clone, otag:sacrifice-outlet, o:\"{E}\" (energy).\n"
            "- avoid_queries: 0-3 queries for themes this commander is usually built around that "
            "the concept does NOT ask for (a clone deck of a commander that cares about Gods: "
            "t:god); the pool drops what they find unless a concept search finds it too. Empty "
            "without a concept or when the concept is the usual plan.\n"
            "- edhrec_themes: 0-2 slugs copied from the EDHREC theme list that match the concept "
            "(\"energy\" -> \"energy\"; \"hare apparent tokens\" -> \"hare-apparent\"); empty if "
            "none match.\n"
            "- No color, format, legality or ordering filters in queries (the server adds them). "
            "Keep each query short.\n"
        )
        return await self._generate_json(prompt)

    async def research_cards(
        self,
        commander: dict[str, Any],
        concept: str,
        strategy: str = "",
    ) -> Optional[dict[str, Any]]:
        """Search the web for cards that make a concept work with this commander.

        Returns ``{"cards": [{"name", "why"}], "notes": str}``. The names are only
        suggestions: the deck builder checks every one on Scryfall before it reaches the
        candidate pool.
        """
        if self._provider is None or not get_settings().llm_web_research or not (concept or "").strip():
            return None
        ci = "".join(commander.get("color_identity") or []) or "C"
        prompt = (
            "You are researching cards for a Magic: The Gathering Commander deck. Search the "
            "web - EDHREC theme and card pages, decklists on Moxfield and Archidekt, Reddit "
            "(r/EDH, r/magicTCG), deck techs, set reviews and strategy articles - for cards that "
            "make this deck's concept work.\n\n"
            f"Commander: {commander.get('name')} (color identity {ci})\n"
            f"Oracle text: {commander.get('oracle_text') or '(none)'}\n"
            f"Deck concept: {concept.strip()}\n"
            + (f"Game plan: {strategy.strip()}\n" if strategy.strip() else "")
            + "\nFind 25-40 real cards (not the commander) that carry out this concept with this "
            "commander. Favor:\n"
            "- cards that are specifically good for this concept, including niche and overlooked "
            "ones, and cards from the newest sets that most lists haven't picked up yet;\n"
            "- engines, payoffs and enablers for the concept over generic staples - skip "
            "auto-includes such as Sol Ring, Arcane Signet, Command Tower and Swords to "
            "Plowshares.\n"
            "Every card must actually use or feed the concept (its mechanic, creature type or "
            "plan) - no lands, and no generic cards with a made-up connection.\n"
            f"Only cards whose color identity fits {ci}, legal in Commander.\n\n"
            "Respond ONLY with a JSON object (no markdown):\n"
            '{"cards": [{"name": "<exact English card name>", "why": "<under 15 words>"}], '
            '"notes": "<one sentence on what you found>"}\n'
        )
        return await self._generate_json(prompt, research=True)

    async def suggest_commanders(
        self,
        idea: str,
        bracket: int,
        bracket_description: str,
        count: int,
        budget: Optional[float] = None,
        exclude: Iterable[str] = (),
    ) -> Optional[dict[str, Any]]:
        """Commanders for a deck idea that names none: ``count`` names with a reason each.

        The server checks every name on Scryfall (real, legal, able to be a commander), so
        the model is asked for a few more than it needs.
        """
        if self._provider is None:
            return None
        skip = [name for name in exclude if name]
        prompt = (
            "You are a Magic: The Gathering Commander expert. A player describes the deck they "
            "want but hasn't picked a commander. Suggest commanders whose OWN abilities make the "
            "idea work.\n\n"
            f"Idea: {idea}\n"
            f"Bracket {bracket}: {bracket_description}\n"
            + (
                f"Budget: ${budget:.0f} for the whole deck - skip commanders that cost a large share of it.\n"
                if budget
                else ""
            )
            + (f"Already suggested (don't repeat): {', '.join(skip)}\n" if skip else "")
            + "\nRespond ONLY with a JSON object:\n"
            '{"commanders": [{"name": "<exact English card name>", "reason": "<1-2 sentences: '
            "which of its abilities carry the idea and how the deck would use them>\"}]}\n"
            "Rules:\n"
            f"- Exactly {count} different commanders, best fit first: legendary creatures or cards "
            "that say they can be your commander. No pair that needs a partner or background to work.\n"
            "- Vary them: different colors and different takes on the idea, including at least one "
            "less obvious pick and recent cards (newer sets) when they fit.\n"
            "- A reason names the commander's actual abilities - no vague praise (overwhelm, "
            "powerful, synergy).\n"
        )
        return await self._generate_json(prompt)

    async def ground_commander_reasons(
        self, idea: str, commanders: list[tuple[str, str]]
    ) -> Optional[dict[str, Any]]:
        """Rewrites suggestion reasons from each commander's real rules text.

        ``suggest_commanders`` names cards from memory and often misremembers their abilities
        (an end-step trigger called upkeep, a tribal clause that isn't there); this call sees
        the Scryfall text. ``commanders`` is (name, rules text) pairs.
        """
        if self._provider is None or not commanders:
            return None
        cards = "\n\n".join(f"{name}\n{text.strip() or '(no rules text)'}" for name, text in commanders)
        prompt = (
            "A Magic: The Gathering Commander player wants this deck but has no commander yet.\n"
            f"Idea: {idea}\n\n"
            "For each commander below, write 1-2 sentences on how ITS rules text (given) carries "
            "the idea. Use only what the text says - no abilities, triggers, timings or creature "
            "types it doesn't state - no vague praise (overwhelm, powerful, synergy), and no "
            "closing sentence that just says it fits. Set "
            '"fits" to false when the text does little for the idea.\n\n'
            f"{cards}\n\n"
            'Respond ONLY with a JSON object: {"reasons": [{"name": "<name as given>", '
            '"reason": "<1-2 sentences>", "fits": true}]}\n'
        )
        return await self._generate_json(prompt)

    async def advise_deck(
        self,
        commander: dict[str, Any],
        bracket: int,
        bracket_description: str,
        request: str,
        deck_lines: str,
        add_count: int,
        cut_count: int = 0,
        card_cap: Optional[float] = None,
        exclude: Iterable[str] = (),
        previous_query: str = "",
        previous_description: str = "",
        alteration: str = "",
        write_query: bool = True,
    ) -> Optional[dict[str, Any]]:
        """Suggestions for an existing deck, which stays unchanged: a Scryfall search for the
        request (with a plain-English description), ``add_count`` cards to add and, when
        ``cut_count`` is set, the deck's weakest cards ranked best cut first.

        ``alteration`` asks for a changed search based on ``previous_query``; without
        ``write_query`` the previous search is kept and only new picks are wanted.
        """
        if self._provider is None:
            return None
        ci = "".join(commander.get("color_identity") or []) or "C"
        skip = [name for name in exclude if name]
        goal = request.strip() or "No specific request: suggest the upgrades that most improve what the deck already does."
        query_rules = ""
        if write_query:
            query_rules = (
                "\nscryfall_query: Scryfall search terms that find cards for the request - o: (rules "
                "text, the safest), t:, kw:, mv<=, pow>=, is:, -, and OR in parentheses; otag: only for "
                "common tags (otag:ramp, otag:removal, otag:card-draw) - a made-up tag finds nothing. "
                "No id:, c:, f:, format:, legal:, "
                "order: or usd: (the server adds the deck's colors and Commander legality). Under 120 "
                "characters, broad enough to find 30+ cards.\n"
                "query_description: one plain-English sentence saying what the search finds, so the "
                "player can ask for a change (e.g. \"Creatures that make tokens when they enter\").\n"
            )
            if alteration.strip():
                query_rules += (
                    f"Previous search: {previous_query or '(none)'}"
                    + (f" ({previous_description})" if previous_description else "")
                    + f"\nChange it as the player asks: {alteration.strip()}\n"
                )
        cut_rules = ""
        if cut_count:
            cut_rules = (
                f"cuts: exactly {cut_count} different nonland cards FROM THE DECK, best cut first - "
                "cards that don't serve the request or the deck's plan, are clunky or slow, or do a "
                "job the deck has plenty of. Keep proven pieces (high 'played' shares) unless the "
                "request rules them out. Never the commander.\n"
            )
        prompt = (
            "You are a Magic: The Gathering Commander deck expert. The player wants SUGGESTIONS for "
            "their deck; they will pick which changes to make.\n\n"
            f"Commander: {commander.get('name')}\n"
            f"Rules text: {commander.get('oracle_text') or '(none)'}\n"
            f"Color identity: {ci}\n"
            f"Bracket {bracket}: {bracket_description}\n"
            f"Request: {goal}\n"
            + (f"Each added card should cost at most ${card_cap:.2f}.\n" if card_cap else "")
            + f"\nCurrent deck (count, name, roles, EDHREC play share):\n{deck_lines}\n\n"
            + (f"Already suggested - don't repeat: {', '.join(skip)}\n\n" if skip else "")
            + "Respond ONLY with a JSON object:\n{"
            + ('"scryfall_query": "<terms>", "query_description": "<sentence>", ' if write_query else "")
            + '"summary": "<2 sentences: what the deck does and what the suggestions aim for>", '
            '"adds": [{"name": "<exact English card name>", "why": "<under 20 words>"}]'
            + (', "cuts": [{"name": "<card in the deck>", "why": "<under 20 words>"}]' if cut_count else "")
            + "}\n"
            + query_rules
            + f"adds: exactly {add_count} different cards NOT in the deck that do what the request asks, "
            f"legal in Commander, color identity within {ci}, best first. Include some recent cards. "
            "No basic lands.\n"
            + cut_rules
            + "A why names what the card does in THIS deck - no vague praise (powerful, synergy).\n"
        )
        return await self._generate_json(prompt)

    async def write_guide(
        self,
        commander: dict[str, Any],
        bracket: int,
        concept: str,
        strategy: str,
        facts: str,
        explain_wins: bool = True,
    ) -> Optional[dict[str, Any]]:
        """A play guide for the finished deck: overview, early/mid/late game, opening hand.

        ``facts`` is ``deck_guide.facts_text`` (roles with every card, curve, opening-hand
        odds). ``explain_wins`` is False for builds, whose checked win conditions the server
        writes itself.
        """
        if self._provider is None:
            return None
        wins = (
            "and how it wins - only through the checked win conditions listed"
            if explain_wins
            else "but not its win conditions (the server lists them separately)"
        )
        prompt = (
            "You are a Magic: The Gathering Commander coach. Write a play guide for this finished "
            "deck for a player who may be new to Commander.\n\n"
            f"Commander: {commander.get('name')}\n"
            f"Oracle text: {commander.get('oracle_text') or '(none)'}\n"
            f"Bracket {bracket}. Concept: {concept or '(none)'}\n"
            f"Game plan: {strategy or '(not recorded)'}\n"
            f"{facts}\n\n"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            f'  "overview": "<2 short paragraphs: what the deck does, its engine and how its key '
            f'cards work together, its interaction, {wins}>",\n'
            '  "early_game": "<turns 1-3 goal, 2-3 sentences>",\n'
            '  "mid_game": "<turns 4-6 goal, 2-3 sentences>",\n'
            '  "late_game": "<turn 7+ goal, 2-3 sentences: which win conditions listed above end '
            'the game and what they do (drain, damage, extra combat...)>",\n'
            '  "opening_hand": "<2-4 sentences: what a keepable 7-card hand has - how many lands '
            'and which colors, which kinds of cards (ramp, card draw, interaction, a theme piece) '
            'and WHY for this deck - and when to mulligan>"\n'
            "}\n"
            "Rules:\n"
            "- Use only cards from the lists above, as examples (\"cheap ramp such as Arcane "
            "Signet\"); the opening hand describes kinds of cards, not exact cards.\n"
            "- Be specific to this deck and use its numbers: the land count and opening-hand "
            "odds, the turn the commander comes down, what the commander does itself (if it "
            "draws cards, an early commander matters more than draw spells in hand).\n"
            "- Plain language, no greeting; briefly explain terms a new player may not know "
            "(ramp = extra mana, interaction = answers to opponents' cards).\n"
            "- Never use overwhelm, overwhelming, massive, unstoppable, relentless or dominate - "
            "say what actually happens (\"each token that dies drains every opponent for 1\").\n"
        )
        return await self._generate_json(prompt)

    async def plan_revision(
        self,
        commander: dict[str, Any],
        concept: str,
        plan_strategy: str,
        theme_queries: Iterable[str],
        avoid_queries: Iterable[str],
        change_request: str,
    ) -> Optional[dict[str, Any]]:
        """Decide whether a change request changes the deck's direction, and how.

        Runs before a revamp whose request mentions themes or strategy, so a new subtheme
        or a new game plan gets real Scryfall candidates and an updated plan instead of
        being fought by the old one.
        """
        if self._provider is None:
            return None
        ci = "".join(commander.get("color_identity") or []) or "C"
        prompt = (
            "You are an expert Magic: The Gathering Commander deck builder. A user is revising "
            "their deck. Decide whether their change request changes the deck's direction.\n\n"
            f"Commander: {commander.get('name')} (color identity: {ci})\n"
            f"Oracle text: {commander.get('oracle_text') or '(none)'}\n"
            f"Current concept: {concept or '(none)'}\n"
            f"Current game plan: {plan_strategy or '(not recorded)'}\n"
            f"Current theme searches: {'; '.join(theme_queries) or '(none)'}\n"
            f"Themes currently kept out: {'; '.join(avoid_queries) or '(none)'}\n"
            f"Change request: {change_request}\n\n"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "change": "none" | "subtheme" | "new_plan",\n'
            '  "concept": "<the deck concept after this request, 1-2 sentences>",\n'
            '  "strategy": "<the game plan after this request, 1-3 sentences>",\n'
            '  "theme_queries": ["<Scryfall query for the NEW theme or subtheme>", "..."],\n'
            '  "avoid_queries": ["<Scryfall query for a theme the deck should now keep out>", "..."],\n'
            '  "swap_target": <how many swaps this revision should make>\n'
            "}\n"
            "Rules:\n"
            "- \"subtheme\": the request adds or strengthens a secondary theme (\"add a small "
            "artifact subtheme\", \"lean more into tokens\", \"splash some lifegain\") while "
            "keeping the current plan. strategy = the current plan plus the subtheme; concept = "
            "the current concept plus the subtheme.\n"
            "- \"new_plan\": the request replaces the theme or strategy (\"switch to...\", "
            "\"make it a ... deck instead\", \"change the theme to...\"). strategy and concept "
            "describe the new plan only.\n"
            "- \"none\": anything else (more removal, lower the curve, cut a card, budget...). "
            "Then repeat the current concept and plan and leave theme_queries empty.\n"
            "- theme_queries: 1-3 Scryfall queries that find cards for the NEW theme or subtheme "
            "only, using syntax such as o:\"text\", t:type, kw:keyword, otag:tag (e.g. "
            "otag:artifact-payoff, t:artifact o:\"whenever\", o:\"create\" o:\"treasure\"). "
            "No color, format, legality or ordering filters - the server adds those.\n"
            "- avoid_queries: the kept-out themes that still don't fit, with any the request "
            "now wants removed from the list (0-3 queries).\n"
            "- swap_target: how many swaps the request needs, whatever \"change\" is: about 1 per "
            "card it names, 3-6 for \"more X\" / \"less X\", 8-15 for \"more cohesive\", \"improve "
            "it\" or \"replace the generic/off-theme cards\", 8-15 for a subtheme, 20-35 for a new plan.\n"
        )
        return await self._generate_json(prompt)

    async def select_cards(
        self,
        commander: dict[str, Any],
        bracket: int,
        bracket_description: str,
        user_prompt: str,
        plan: dict[str, Any],
        targets: dict[str, int],
        pool_text: str,
        deck_size: int,
        gamechanger_limit: Optional[int] = None,
        budget: Optional[float] = None,
        commander_cost: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Step 2 of a build: choose cards from the numbered candidate pool."""
        if self._provider is None:
            return None
        ci = "".join(commander.get("color_identity") or []) or "C"
        nonland = deck_size - targets["lands"]
        gc_rule = (
            "Game-changers (tagged [game changer]) are unrestricted."
            if gamechanger_limit is None
            else f"Pick at most {gamechanger_limit} card(s) tagged [game changer]."
        ) + _bracket_extra_rules(bracket, tagged=True)
        prompt = (
            "You are an expert Magic: The Gathering Commander deck builder. Choose the cards "
            "for this deck from the numbered candidate pool below.\n\n"
            f"Commander: {commander.get('name')} (color identity {ci})\n"
            f"Oracle text: {commander.get('oracle_text') or '(none)'}\n"
            f"Bracket {bracket}: {bracket_description}\n"
            f"{budget_instructions(budget, commander_cost=commander_cost)}"
            f"USER'S DECK CONCEPT (a hard requirement): {user_prompt or '(none)'}\n"
            f"Plan: {plan.get('strategy') or '(none)'}\n"
            f"Targets: {nonland} nonland cards - including about {targets['ramp']} ramp, "
            f"{targets['draw']} card draw, {targets['removal']} removal/counterspells, "
            f"{targets['wipe']} board wipes, {targets.get('protection', 0)} protection and "
            f"{targets.get('finisher', 0)} finishers, and the rest for the theme - plus "
            f"{targets['lands']} lands in total."
            + (f" Aim for about {targets['creatures']} creatures." if targets.get("creatures") else "")
            + "\n\n"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "picks": {\n'
            f'    "ramp": [<{targets["ramp"]} pool numbers>],\n'
            f'    "draw": [<{targets["draw"]} pool numbers>],\n'
            f'    "removal": [<{targets["removal"]} pool numbers>],\n'
            f'    "wipe": [<{targets["wipe"]} pool numbers>],\n'
            f'    "protection": [<{targets.get("protection", 0)} pool numbers>],\n'
            f'    "finisher": [<{targets.get("finisher", 0)} pool numbers>],\n'
            f'    "theme": [<{targets["theme"]} pool numbers, plus the slots double-duty cards save>],\n'
            '    "lands": [<nonbasic land pool numbers>]\n'
            "  },\n"
            '  "win_conditions": [{"card": <pool number of a picked card that wins games>, "how": '
            '"<one sentence: how it wins in THIS deck>"}],\n'
            '  "win_summary": "<one sentence naming the main win conditions and how they end the '
            'game>",\n'
            '  "explanation": "<2-4 plain-text paragraphs on the deck plan>",\n'
            '  "notes": ["<optional short bullet>"]\n'
            "}\n"
            "Rules:\n"
            f"- Pick {nonland} nonland cards in total (copies of [any number] cards count), each "
            "list MOST IMPORTANT FIRST, by pool number (12, not \"#12\" or a name). A card goes in "
            "one group only; \"theme\" holds the creatures, synergy pieces and payoffs that make "
            "the deck what it is.\n"
            "- Follow the concept strictly: theme picks come from the Theme section and "
            "[on-theme] cards first, never from the commander's other popular archetypes (other "
            "tribes, counters, tokens...) the concept didn't ask for. Prefer role cards that also "
            "fit the concept (draw that makes tokens, removal on a theme creature).\n"
            "- Tags like [ramp+draw] list every job a card does, and the card counts toward EACH "
            "of those targets. Prefer such double-duty cards, list each under its main job, and "
            "give the slots they save to \"theme\".\n"
            "- Build the core from proven cards: [theme NN%] = share of EDHREC decks of this "
            "commander built around this concept that run the card, [edh NN%] = share of all its "
            "decks. Then use about 10-15 slots to explore [new], [gem] (on-theme, rarely played) "
            "and [researched] (found on the web for this concept) cards that genuinely fit - judge "
            "them by rules text - never at the cost of ramp, draw and interaction, and never "
            "off-concept.\n"
            "- Ramp: cheap (2 mana or less), fixing in 3+ colors, rocks that stay useful. Draw that "
            "also advances the board beats plain draw. Interaction: cheap, instant-speed removal "
            "and counterspells. Wipes: prefer [one-sided]; a creature or token deck skips "
            "[symmetric] ones (pick fewer). Protection keeps the commander and board alive "
            "(Heroic Intervention, Lightning Greaves...).\n"
            f"- Finishers: {_finisher_rule(bracket)} Each must win THROUGH this deck's plan - "
            "check its tag: [needs a wide board] (Craterhoof Behemoth) wants 25+ creatures or a "
            "token engine, [needs a sacrifice engine] (Zulaport Cutthroat) wants fodder AND "
            "sacrifice outlets, [needs heavy devotion] a deck mostly of that color; the server "
            "drops one the deck can't power. Payoffs that win through the commander's or the "
            "concept's engine ([on-theme], Theme section) beat generic bombs and count as "
            "finishers even if listed elsewhere - when the pool has them, make at least half the "
            "finishers such payoffs.\n"
            "- win_conditions: every picked card that wins games (finishers and theme payoffs "
            "that drain, burn or overrun) and how it ends the game HERE: what its rules text "
            "(after ::) does to the opponents and what in this deck powers it (the Sagas, tokens, "
            "counters or outlets you picked). No vague words (overwhelm, massive, unstoppable, "
            "relentless, dominate); if you can't say how, pick another card. Opponents start at 40: "
            "a few points once (Boltwave, Grab the Prize) or a once-a-turn ping (Zhur-Taa Druid) "
            "is not a win condition. win_summary: e.g. "
            "\"Narci and Dathon drain each opponent as Sagas resolve, and The Coming of Galactus "
            "finishes them\".\n"
            "- explanation: plan, engine, card flow and interaction - not the finishers (the "
            "server adds the win conditions).\n"
            "- [any number] cards (Hare Apparent, Relentless Rats): when the concept is built on "
            "one, pick {\"card\": <pool number>, \"count\": <copies>} in \"theme\" (typically "
            "10-25); the copies count toward the nonland total.\n"
            f"- {gc_rule} Pick only pool numbers - every pool card is verified legal and in the "
            "deck's colors.\n"
            f"- Lands: the server adds and balances basics - don't pick them. Nonbasic: "
            f"{_land_mix_rule(ci, targets['lands'], bracket)} Prefer lands that enter untapped "
            "(shock, fetch, check, pain, fast, slow, pathway, verge, Command Tower), weighted by "
            "the spells' mana symbols, plus a few utility lands for the plan.\n"
            f"- Curve: nonland average mana value around 2.5-{curve_cap(bracket):.1f}"
            + (" - this bracket rewards a low curve and cheap interaction" if bracket >= 4 else "")
            + "; the server adds lands for a higher curve, at the cost of theme slots.\n"
            + (
                "- Stay within the HARD BUDGET: add up your picks' prices (basics about $0.30) and "
                "leave a margin. Don't state a total in notes - the server reports the real one.\n"
                if budget is not None
                else ""
            )
            + "\n"
            "Candidate pool (#number name cost | type [$price] [tags] :: rules text for less-known cards):\n"
            f"{pool_text}\n"
        )
        return await self._generate_json(prompt)

    async def revamp_deck(
        self,
        commander: dict[str, Any],
        bracket: int,
        bracket_description: str,
        user_prompt: str,
        previous_decklist: list[dict[str, Any]],
        change_request: str,
        gamechanger_limit: Optional[int] = None,
        gamechangers: Optional[Iterable[str]] = None,
        banned_list: Optional[Iterable[str]] = None,
        plan_strategy: str = "",
        theme_candidates: str = "",
        budget: Optional[float] = None,
        current_total: Optional[float] = None,
        add_budget: Optional[float] = None,
        avoid_queries: Optional[Iterable[str]] = None,
        locked_cards: Optional[Iterable[str]] = None,
        cut_cards: Optional[Iterable[str]] = None,
        requested_cuts: Optional[Iterable[str]] = None,
        direction: Optional[dict[str, Any]] = None,
        feedback: Optional[str] = None,
        swap_target: int = 0,
        role_summary: str = "",
        upgrade: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Ask the LLM to revise an existing decklist and explain each substitution.

        The user's change request comes first; the deck's recorded game plan decides what
        to add where the request doesn't say. ``direction`` is set when a planning step
        found that the request adds a subtheme or a new plan (keys ``change``,
        ``strategy``, ``swap_target``). ``swap_target`` is how many swaps the request
        needs (``revision_rules._swap_target``). ``feedback`` describes why a previous
        attempt changed too little, for the one retry. ``banned_list`` is not sent: every
        addition is checked for Commander legality on Scryfall, and candidates are pre-checked.
        """
        if self._provider is None:
            return None
        cut = [name for name in (cut_cards or []) if name]
        cut_line = (
            "NEVER ADD THESE CARDS - the user removed them (or undid swaps that added them) in "
            f"earlier revisions: {', '.join(cut)}\n"
            if cut
            else ""
        )
        wanted_cuts = [name for name in (requested_cuts or []) if name]
        requested_line = (
            "The user asked to remove these cards - each one MUST appear in a \"removed\" list, "
            f"replaced by a card that is NOT already in the deck: {', '.join(wanted_cuts)}\n"
            if wanted_cuts
            else ""
        )
        change = (direction or {}).get("change")
        theme_change = change in ("subtheme", "new_plan")
        direction_line = ""
        if change in ("subtheme", "new_plan"):
            swap_target = max(swap_target, int((direction or {}).get("swap_target") or 0))
            if change == "subtheme":
                size = f"about {swap_target or 10}"
                what = (
                    "adds a SUBTHEME on top of the current plan. Keep the core plan's key "
                    "pieces, but cut its weakest or most generic cards to make room"
                )
            else:
                size = f"about {swap_target or 25}"
                what = (
                    "CHANGES THE DECK'S GAME PLAN. The plan below replaces the old one: cut the "
                    "cards that only served the old plan"
                )
            if swap_target > 1:
                size = f"about {swap_target}"
            direction_line = (
                f"THIS REQUEST {what}. Make {size} swaps so the change is really there - a "
                "token gesture of one or two cards is not enough. Take most additions from the "
                "candidates listed below.\n"
            )
        elif upgrade:
            direction_line = (
                f"THIS IS AN UPGRADE TO BRACKET {bracket} (often a preconstructed deck). Make at "
                f"least {swap_target} NONLAND swaps (aim for {swap_target + 4}), as a real precon "
                "upgrade does: cut the "
                "weakest cards - clunky 5+ mana cards with little impact, vanilla value "
                "creatures, slow or tapped ramp, sorcery-speed or narrow removal, filler that "
                "doesn't serve the plan - for efficient, proven upgrades: 1-2 mana ramp, card "
                "draw engines, cheap instant-speed interaction, protection and stronger theme "
                "payoffs and finishers. Keep the commander's core synergy pieces. Do NOT swap "
                "lands - land swaps don't count toward the "
                f"{swap_target}, and the server upgrades the mana base itself (tapped lands "
                "become shocks, fetches and other untapped duals).\n"
            )
        elif swap_target > 1:
            direction_line = (
                f"THIS REQUEST NEEDS ABOUT {swap_target} SWAPS - make at least {swap_target}. "
                "Go through the whole current decklist and find every card the request applies "
                "to; two or three token changes are not enough.\n"
            )
        plan_rule = (
            "- The request changes the theme: follow the UPDATED game plan; the old plan and "
            "concept apply only where they don't conflict with it.\n"
            if theme_change
            else "- Keep the game plan unless the request clearly changes it (\"switch to...\", "
            "\"add a ... subtheme\"); cutting cards, even theme cards, is always allowed when "
            "asked.\n"
        )
        gc_block = _gamechanger_block(gamechanger_limit, gamechangers, bracket)
        compact_previous_decklist = _compact_decklist_for_prompt(
            previous_decklist, include_prices=budget is not None
        )
        locked = [name for name in (locked_cards or []) if name]
        locked_line = (
            "KEEP THESE CARDS - the user restored them by reverting earlier swaps, so never put "
            f"them in a \"removed\" list: {', '.join(locked)}\n"
            if locked
            else ""
        )
        avoid = [q for q in (avoid_queries or []) if q]
        avoid_line = (
            "Off-concept themes - do NOT add cards whose main purpose is any of these (Scryfall "
            f"searches) unless the change request asks for them: {'; '.join(avoid)}\n"
            if avoid
            else ""
        )
        plan_line = plan_strategy.strip() or (
            "(not recorded - work it out from the commander, the original concept and the "
            "current list)"
        )
        candidates_block = (
            "CARDS YOU MAY ADD - verified legal, in the deck's colors, not in the deck ([theme "
            "NN%] / [edh NN%] = share of EDHREC decks running it; [new], [gem], [researched] = "
            "fresh or overlooked picks). Prefer these; add other real cards only when none does "
            "what the request asks:\n"
            f"{theme_candidates}\n\n"
            if theme_candidates
            else ""
        )
        feedback_block = (
            "YOUR PREVIOUS ATTEMPT AT THIS REQUEST DID NOT CHANGE THE DECK. The server found:\n"
            f"{feedback.strip()}\n"
            "Try again: do what the change request asks, remove only cards that are in the "
            "current decklist (copy their names exactly), and add only real cards that are not "
            "already in the deck.\n\n"
            if feedback
            else ""
        )

        prompt = (
            f"You are revising an existing Magic: The Gathering Commander deck for its owner.\n"
            f"Commander: {commander.get('name')} "
            f"(color identity: {''.join(commander.get('color_identity') or []) or 'C'}).\n"
            f"Bracket {bracket} - {bracket_description}\n\n"
            f"USER'S CHANGE REQUEST - your top priority, do everything it asks: {change_request}\n"
            f"{direction_line}"
            f"{requested_line}\n"
            + (
                f"UPDATED GAME PLAN (from this change request - follow it): {plan_line}\n"
                if theme_change
                else f"Deck's game plan (guides what you add where the request doesn't say): {plan_line}\n"
            )
            + f"Deck concept{' (as updated by this request)' if theme_change else ''}: "
            f"{user_prompt or '(none)'}\n"
            f"{avoid_line}"
            f"{locked_line}"
            f"{cut_line}"
            f"{budget_instructions(budget, current_total, add_budget=add_budget)}\n"
            f"{feedback_block}"
            "How to revise:\n"
            "- Do everything the change request asks, fully. Cut what it says to cut, even theme "
            "pieces or popular cards; for \"more X\", add enough to notice (usually 3-8 swaps per "
            "ask).\n"
            "- Quality requests (\"more cohesive\", \"feels weak\", \"improve the deck\") mean "
            "replacing the weakest, least on-plan cards - off-theme goodstuff, cards that don't "
            "work with the commander, clunky or outclassed cards: usually 8-15 swaps.\n"
            "- \"played\" is the share of EDHREC decks of this commander that run a card (theme = "
            "decks built around this theme, edh = all). High-share cards are proven, not filler: "
            "cut low-share and unlisted cards first unless the request names the card.\n"
            "- \"roles\" are the jobs a card does (ramp, draw, removal, wipe, protection, "
            f"finisher); two roles count for both. {role_summary}"
            "Keep each role near its count unless the request changes it: replace a card that "
            "does a job with one doing the same job, ideally on-plan (\"swap the generic ramp for "
            "on-theme cards\" means on-theme RAMP). Prefer additions that do two jobs.\n"
            "- Check additions against this deck: no wipe that kills your own key creatures; a "
            "finisher must win through this deck's plan (an overrun needs a wide board, a "
            "sacrifice payoff needs fodder) - say how in the swap's explanation.\n"
            "- Where the request doesn't say, the game plan decides: add cards that do the job "
            "AND fit the plan, cut the least on-plan, weakest cards. Never add a theme neither the "
            "concept nor the request asked for.\n"
            "- Never add a card the deck already has (except extra copies of an any-number card) "
            "or one on the NEVER ADD list. The server applies exactly your swaps, nothing else.\n"
            "- Return at least one swap, unless the deck already does everything asked - then say "
            "why in \"notes\".\n"
            f"{plan_rule}\n"
            f"{candidates_block}"
            f"{gc_block}"
            "CURRENT DECKLIST (count name (category; roles; played; price)) - the ONLY cards a "
            f"swap may remove:\n{_decklist_lines(compact_previous_decklist)}\n\n"
            f"{_DECK_SCHEMA_INSTRUCTIONS}\n"
            "Also include in the JSON object:\n"
            '  "plan": {"changed": <true only if the change request explicitly changed the game '
            'plan>, "strategy": "<the deck\'s core game plan after this revision, 1-3 '
            'sentences>", "theme_queries": ["<only when changed: 2-4 Scryfall queries for the '
            'new theme, e.g. o:proliferate>"], "avoid_queries": ["<only when changed: 0-3 '
            'Scryfall queries for themes the new plan rules out>"]}'
        )
        return await self._generate_json(prompt)

    async def _generate_json(self, prompt: str, research: bool = False) -> Optional[dict[str, Any]]:
        """Send a prompt to the configured provider and parse the JSON-mode response.

        With ``research`` the provider may search the web first (no strict JSON mode);
        a provider without web search answers from its own knowledge instead.
        """
        provider = self._provider
        self.last_failure_reason = None
        if provider is None:
            self.last_failure_reason = "no LLM is configured"
            return None
        if self._circuit_open():
            remaining = max(0, int(self._circuit_open_until - time.monotonic()))
            self.last_failure_reason = (
                f"paused after {self._circuit_failure_threshold} failed calls in a row - "
                f"retry in about {remaining}s"
            )
            logger.warning(
                "%s circuit breaker is open after repeated failures; skipping request "
                "and falling back to the heuristic path.",
                provider.label,
            )
            return None
        prompt_tokens = estimate_tokens(prompt)
        if self._max_prompt_tokens and prompt_tokens > self._max_prompt_tokens:
            # Legitimate prompts stay well under this; a bigger one means a padded request.
            self.last_failure_reason = "the request is too large for the LLM"
            logger.warning(
                "Refusing an LLM prompt of ~%d tokens (limit %d).", prompt_tokens, self._max_prompt_tokens
            )
            return None
        scope = _request_calls.get()
        if scope is not None and scope[0] >= scope[1]:
            self.last_failure_reason = f"this request already used its {scope[1]} LLM calls"
            logger.warning("Per-request LLM call cap (%d) reached; skipping the call.", scope[1])
            return None
        if not self._check_and_increment_budget(prompt_tokens):
            self.last_failure_reason = "the daily LLM limit has been reached"
            logger.warning(
                "Daily LLM budget exhausted (%d/%d calls, ~%d/%d tokens); skipping request "
                "and falling back to the heuristic path.",
                self._call_count,
                self._daily_call_limit,
                self._tokens_today,
                self._daily_token_limit,
            )
            return None
        if scope is not None:
            scope[0] += 1
        logger.info(
            "%s request: model=%s prompt_chars=%d", provider.label, provider.model, len(prompt)
        )
        text: Optional[str] = None
        # What the vendor reports billing for this call (every attempt), thinking included.
        call_usage: list[dict[str, Any]] = []
        usage_token = CALL_USAGE.set(call_usage)
        try:
            return await self._attempt_calls(provider, prompt, research, prompt_tokens, call_usage)
        finally:
            CALL_USAGE.reset(usage_token)

    async def _attempt_calls(
        self,
        provider: LLMProvider,
        prompt: str,
        research: bool,
        prompt_tokens: int,
        call_usage: list[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """The call with its retries, then the budget correction and JSON parsing."""
        try:
            return await self._attempt_calls_inner(provider, prompt, research)
        finally:
            # The prompt's estimate was reserved up front; swap it for what was billed.
            # Thinking tokens never appear in the reply text, so only real usage sees them.
            billed = sum(u["input_tokens"] + u["output_tokens"] for u in call_usage)
            if billed:
                self._tokens_today += max(0, billed - prompt_tokens)

    async def _attempt_calls_inner(
        self, provider: LLMProvider, prompt: str, research: bool
    ) -> Optional[dict[str, Any]]:
        text: Optional[str] = None
        # Overload/rate-limit errors from free tiers usually clear within a few seconds.
        retry_delays = [0.0, 2.0, 5.0]
        for attempt, delay in enumerate(retry_delays, start=1):
            if delay:
                await asyncio.sleep(delay)
            try:
                generate = (
                    getattr(provider, "generate_research_text", None) if research else None
                ) or provider.generate_json_text
                text = await generate(prompt)
                break
            except LLMEmptyResponseError as exc:
                logger.error("%s returned empty text. %s", provider.label, exc)
                self.last_failure_reason = "the model returned an empty response (it may have been blocked or cut off)"
                self._record_llm_failure()
                return None
            except Exception as exc:  # noqa: BLE001 - propagate as None, log details
                if provider.is_retryable(exc) and attempt < len(retry_delays):
                    logger.warning(
                        "%s request attempt %d/%d failed with a retryable error: %s",
                        provider.label,
                        attempt,
                        len(retry_delays),
                        exc,
                    )
                    continue
                logger.exception("%s request raised: %s", provider.label, exc)
                self.last_failure_reason = _classify_llm_error(exc)
                self._record_llm_failure()
                return None
        if text is None:
            self.last_failure_reason = "the model returned no response"
            self._record_llm_failure()
            return None
        if not getattr(provider, "usage", None):
            # A provider that reports no usage: fall back to estimating the reply.
            self._tokens_today += estimate_tokens(text)
        logger.info("%s response: %d chars", provider.label, len(text))
        parsed = self._extract_json(text)
        if parsed is None:
            logger.error(
                "%s output was non-empty but JSON parsing failed. First 500 chars: %s",
                provider.label,
                text[:500],
            )
            self.last_failure_reason = "the model's reply was not valid JSON (it may have been cut off)"
            self._record_llm_failure()
        else:
            self._record_llm_success()
        return parsed

    @staticmethod
    def _extract_json(text: str) -> Optional[dict[str, Any]]:
        """Extract the first JSON object from raw model output, tolerating fences."""
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        candidate = fence.group(1) if fence else text
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        body = candidate[start : end + 1]
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            pass
        # Models sometimes write pool numbers as bare #12 (invalid JSON) or leave a
        # trailing comma; repair both outside strings and try once more.
        repaired = _BARE_POOL_NUMBER_RE.sub(r"\1\2", body)
        repaired = re.sub(r",(\s*[\]}])", r"\1", repaired)
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            logger.warning("Failed to parse JSON from LLM output: %s", text[:300])
            return None
