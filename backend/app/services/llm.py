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
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional

import httpx
from ..config import get_settings
from ..constants import GAMECHANGER_CATEGORIES, bracket_rules
from .budget import budget_instructions
from .deck_roles import JOB_LABELS, MAX_BASICS_MIN_BRACKET, curve_cap, default_targets, max_basics
from .llm_providers import LLMEmptyResponseError, LLMProvider, create_provider

logger = logging.getLogger(__name__)


_DECK_SCHEMA_INSTRUCTIONS = """
Respond ONLY with a single JSON object, no prose, no markdown fences. Do NOT return the
full decklist - return only the swaps; the server applies them to the current list. Schema:
{
  "request_analysis": {
    "asks": ["<each separate thing the user's change request asks for>"],
    "cuts": ["<each current-deck card you will remove, with a 3-8 word reason>"],
    "swap_count": <how many swaps you will make>
  },
  "explanation": "<1-3 short paragraphs: what you changed and why>",
  "notes": ["<optional short bullet>", "..."],
  "substitutions": [
    {
      "removed": [{"name": "<card from the current decklist>", "count": <int>}],
      "added": [{"name": "<added card>", "count": <int>}],
      "explanation": "<why this change does what the user asked>"
    }
  ]
}
Rules:
- Fill in request_analysis FIRST, then make the substitutions match it: every ask gets
  swaps, and swap_count is the number of substitutions you return.
- The deck stays at its current size (99 cards, or 98 with a partner/background): every
  swap removes exactly as many cards as it adds, and "removed" cards must come from the
  current decklist. Keep at least 35 lands - only swap a land for a land.
- Use the commander's color identity only. Never include cards outside it.
- Basic lands may repeat; every other card is singleton UNLESS its rules text allows
  more copies (e.g. "A deck can have any number of cards named Hare Apparent"). To add
  copies of such a card, give the number of new copies as "count".
- When swapping lands, keep each color's share of colored sources close to its share
  of colored mana symbols in the deck's spells.
- Cards already in the user's deck are valid cards. Every card in the provided lists is
  real and Commander-legal: this app handles Universes Beyond, alternate printed names and
  sets newer than your training data. Never call a listed card a hallucination or
  placeholder - judge a card you don't recognize by the rules text provided.
- Use official Scryfall card names.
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
        rule = (
            "Game-changers are unrestricted at this bracket; include them as the "
            "concept and curve dictate."
        )
    elif limit == 0:
        rule = (
            "ZERO game-changers are allowed at this bracket. Do NOT include any "
            "card from the list below."
        )
    else:
        rule = (
            f"AT MOST {limit} game-changer(s) are allowed at this bracket. "
            f"Include no more than {limit} card(s) from the list below."
        )
    if bracket is not None:
        rule += _bracket_extra_rules(bracket)
    return (
        "Game-changer constraint:\n"
        f"{rule}\n"
        f"Official game-changer list: {', '.join(names)}\n\n"
    )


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
    def daily_call_limit(self) -> int:
        """Report the configured daily LLM call ceiling."""
        return self._daily_call_limit

    @staticmethod
    def _today() -> date:
        return datetime.now(timezone.utc).date()

    def _check_and_increment_budget(self) -> bool:
        """Consume one unit of the daily LLM call budget; return False once exhausted."""
        today = self._today()
        if today != self._call_count_date:
            self._call_count_date = today
            self._call_count = 0
            self._alerted_thresholds.clear()
        if self._call_count >= self._daily_call_limit:
            return False
        self._call_count += 1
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
            f"{budget_instructions(budget)}"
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
            "- The concept decides what the deck is. If it names a specific or niche plan (e.g. "
            "\"only clones and copies of the commander\", \"strictly enchantments\"), build THAT "
            "plan and nothing else - even if the commander is usually built another way. Use "
            "the commander's other abilities only where they directly help the concept.\n"
            "- strategy: restate the concept faithfully. Do not add themes the user didn't ask "
            "for (tribal types, counters, tokens...) unless they are needed to make the concept work. "
            "Say concretely how the deck wins - the board or resources it builds and what kind of "
            "card turns that into a win (e.g. \"Sagas finishing each turn drain the table through "
            "Narci, Fable Singer\", \"a wide rabbit board plus an overrun\"). Never describe the win "
            "with words like overwhelm, massive, unstoppable, relentless, dominate or a "
            "commanding board state - name the mechanism that takes the opponents' life totals "
            "to zero (or wins outright).\n"
            "- targets are card counts for a 99-card deck; cards for the theme fill the rest, "
            "which should leave 25-35 cards for the strategy. Typical: lands 36-38 (at least 35; "
            "28 + 2 per color + the average mana value is a good estimate, a little lower for a "
            "very low curve with lots of cheap ramp), ramp 10-12 (more with 3+ colors or an "
            "expensive commander), draw 8-10, removal 6-8 (targeted removal and counterspells), "
            "wipe 2-3 (0-1 for a creature or token deck that symmetric wipes would hurt), "
            f"protection 2-4, finisher {defaults['finisher']} - {_finisher_rule(bracket)} "
            "creatures: how many creatures the plan wants (25-30 typical, 30-35 for tribal, "
            "tokens or combat decks, 10-20 for spellslinger or control). Adjust for the bracket, "
            "curve and concept. A card that does two jobs (Solemn Simulacrum: ramp and draw) "
            "counts toward both - the server credits it twice, so give normal targets.\n"
            f"{commander_line}"
            "- theme_queries: 2-4 Scryfall search queries, EACH of which finds cards that directly "
            "carry out the concept (or, with no concept, the commander's main plan), using "
            "Scryfall syntax such as o:\"text\" (rules text), t:type, kw:keyword, otag:tag, "
            "cmc<=3, pow>=4. Examples: o:proliferate, o:\"+1/+1 counter\" t:creature, t:goblin, "
            "otag:clone, o:\"token that's a copy\", otag:sacrifice-outlet, o:\"{E}\" (energy). "
            "Never add a query for a theme the concept doesn't call for.\n"
            "- avoid_queries: 0-3 Scryfall queries for the themes this commander is commonly "
            "built around that the user's concept does NOT ask for (e.g. for a clone-focused "
            "deck of a commander that cares about Gods: t:god). Cards they find are removed "
            "from the candidate pool unless a concept search also finds them. Leave it empty "
            "when there is no concept or the concept is the commander's usual plan.\n"
            "- edhrec_themes: 0-2 slugs, copied from the EDHREC theme list above, of themes that "
            "match the concept (e.g. concept \"energy\" -> \"energy\"; \"hare apparent tokens\" -> "
            "\"hare-apparent\"). Leave it empty if none match - never pick a theme the concept "
            "doesn't ask for.\n"
            "- Do NOT add color, format, legality or ordering filters to any query - the server "
            "adds those. Keep each query short and specific.\n"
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
            f"{budget_instructions(budget)}"
            f"USER'S DECK CONCEPT (a hard requirement): {user_prompt or '(none)'}\n"
            f"Plan: {plan.get('strategy') or '(none)'}\n"
            f"Targets: {nonland} nonland cards - including about {targets['ramp']} ramp, "
            f"{targets['draw']} card draw, {targets['removal']} removal/counterspells, "
            f"{targets['wipe']} board wipes, {targets.get('protection', 0)} protection and "
            f"{targets.get('finisher', 0)} finishers, and the rest for the theme - plus "
            f"{targets['lands']} lands in total."
            + (f" Aim for about {targets['creatures']} creatures." if targets.get("creatures") else "")
            + f" Keep the spells' average mana value around 2.5-{curve_cap(bracket):.1f}.\n\n"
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
            '  "win_conditions": [{"card": <pool number of a finisher you picked>, "how": "<one '
            'sentence: how this card wins the game in THIS deck>"}, "..."],\n'
            '  "win_summary": "<one sentence naming the main win conditions and how they end the '
            'game>",\n'
            '  "explanation": "<2-4 paragraph plain-text explanation of the deck plan>",\n'
            '  "notes": ["<optional short bullet>", "..."]\n'
            "}\n"
            "Rules:\n"
            f"- Pick {nonland} nonland cards in total (copies of [any number] cards count), each "
            "list MOST IMPORTANT FIRST, using pool numbers (e.g. 12, not \"#12\" or a name). A "
            "card goes in only one group. \"theme\" holds the creatures, synergy pieces and "
            "payoffs that make this deck what it is.\n"
            "- Tags like [ramp+draw] or [draw+removal] list every job a card does, and the server "
            "counts the card toward EACH of those targets. Double-duty cards are worth more: "
            "prefer them, list each in the group of its main job, and give the slots they save "
            "to \"theme\" (3 double-duty cards = 3 fewer role picks, 3 more theme cards). Best of "
            "all are role cards that also carry out the concept (draw that makes tokens, removal "
            "on a theme creature).\n"
            "- Interaction: cheap, instant-speed removal and counterspells where possible. Board "
            "wipes: prefer [one-sided] ones; a creature or token deck should skip [symmetric] "
            "wipes that would kill its own board (pick fewer wipes rather than those). Protection: cards that keep the commander and the board alive "
            "(Heroic Intervention, Lightning Greaves...).\n"
            f"- Finishers: {_finisher_rule(bracket)} Every finisher must win THROUGH this "
            "deck's plan, not just be a famous finisher. Check what it needs: tags like [needs a "
            "wide board] (overruns such as Craterhoof Behemoth, Bolas's Citadel's sacrifice) want "
            "about 25+ creatures or a token engine; [needs a sacrifice engine] (Zulaport "
            "Cutthroat, Mirkwood Bats) wants a steady stream of creatures or tokens to "
            "sacrifice AND sacrifice outlets (Viscera Seer, Ashnod's Altar) - the server drops it "
            "otherwise; [needs heavy devotion] wants a deck mostly of that color. Skip one this "
            "deck can't feed. Prefer payoffs of the theme itself ([on-theme], Theme section): "
            "a card that wins through the commander's or the concept's engine beats a generic "
            "bomb, and it may count as a finisher even if it is listed elsewhere. When the pool has "
            "them, at least half the finishers should be such theme payoffs.\n"
            "- win_conditions: one entry per card you picked that wins games - the finishers AND "
            "theme payoffs that drain, burn or overrun (e.g. Narci, Fable Singer in a Saga deck) - "
            "saying concretely how it ends the game in this deck: what its rules text (shown "
            "after ::) does to the opponents - life loss, damage, extra combat, an alternate win - "
            "and what in this deck powers it (the Sagas, tokens, counters or sacrifice outlets "
            "you picked). The server counts that fuel in the final deck and leaves out a card "
            "the deck can't power. No vague words (overwhelm, massive, unstoppable, relentless, "
            "dominate); if you can't say how, pick another card.\n"
            "- win_summary: one sentence naming the win conditions and how they take the "
            "opponents out (e.g. \"Narci and Dathon drain each opponent as Sagas resolve, and "
            "The Coming of Galactus finishes them\").\n"
            "- explanation: the plan, engine, card flow and interaction. Leave the finishers "
            "out of it - win_conditions explains them, and the server adds that section.\n"
            "- Ramp: prefer cheap ramp (2 mana or less), ramp that fixes colors in 3+ color decks, "
            "and rocks that stay useful late. Card draw that also advances the board beats plain "
            "draw.\n"
            "- Follow the user's concept strictly. Every \"theme\" pick must directly carry out "
            "the concept - take them from the Theme section and [on-theme] cards first. Never "
            "fill theme slots with the commander's other popular archetypes (other tribes, "
            "counters, tokens...) that the concept didn't ask for. Where a role card (ramp, "
            "draw, removal) that also fits the concept exists, prefer it over a generic one.\n"
            "- Build the core from proven cards. [theme NN%] means NN% of EDHREC decks of this "
            "commander built around this concept run the card; [edh NN%] means NN% of all of "
            "this commander's decks run it. High-percentage cards that fit the concept are the "
            "backbone of the deck - prefer them over generic staples.\n"
            "- Then explore: the user wants to discover cards beyond the usual lists. Use about "
            "10-15 slots for cards tagged [new] (recent releases), [gem] (on-theme, rarely "
            "played) or [researched] (found by searching the web for this concept) that "
            "genuinely fit - judge them by their rules text - but never at the cost of the "
            "deck's core ramp, draw and interaction, and never an off-concept card just to "
            "reach the count.\n"
            "- Cards tagged [any number] (e.g. Hare Apparent, Relentless Rats) may be run in "
            "multiples. When the concept is built around one, pick it as {\"card\": <pool "
            "number>, \"count\": <copies>} in \"theme\" (typically 10-25 copies); the copies count "
            "toward the nonland total, so shorten the theme list by the extra copies.\n"
            "- Basic lands are added automatically - do not pick them - and the server balances "
            "their colors.\n"
            "- Only pick numbers from the pool. Every card in it is verified Commander-legal and "
            "in the deck's colors.\n"
            f"- {gc_rule}\n"
            f"- Nonbasic lands: {_land_mix_rule(ci, targets['lands'], bracket)} Prefer lands that "
            "enter untapped (shock, fetch, check, pain, fast, slow, pathway and verge lands, "
            "Command Tower), weight colors by how many mana symbols the spells need, and add a "
            "few utility lands that fit the plan.\n"
            f"- Mana curve: keep the nonland picks' average mana value around 2.5-{curve_cap(bracket):.1f}"
            + (" - this bracket rewards a low curve and cheap interaction" if bracket >= 4 else "")
            + ". The server adds lands for a higher curve, at the cost of theme slots.\n"
            + (
                "- Stay within the HARD BUDGET above: add up the prices of your picks (basics cost "
                "about $0.30 each) and leave a margin. Do not state a total in your notes - the "
                "server reports the real one.\n"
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
        attempt changed too little, for the one retry.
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
                f"least {swap_target} NONLAND swaps, as a real precon upgrade does: cut the "
                "weakest cards - clunky 5+ mana cards with little impact, vanilla value "
                "creatures, slow or tapped ramp, sorcery-speed or narrow removal, filler that "
                "doesn't serve the plan - for efficient, proven upgrades: 1-2 mana ramp, card "
                "draw engines, cheap instant-speed interaction, protection and stronger theme "
                "payoffs and finishers. Keep the commander's core synergy pieces. Do NOT swap "
                "lands: the server upgrades the mana base (tapped lands become shocks, fetches "
                "and other untapped duals).\n"
            )
        elif swap_target > 1:
            direction_line = (
                f"THIS REQUEST NEEDS ABOUT {swap_target} SWAPS - make at least {swap_target}. "
                "Go through the whole current decklist and find every card the request applies "
                "to; two or three token changes are not enough.\n"
            )
        plan_rule = (
            "- The change request changes the theme, so follow the UPDATED game plan; the old "
            "plan and the original concept apply only where they don't conflict with it.\n"
            if theme_change
            else "- Keep the game plan itself unless the request clearly asks to change it (e.g. "
            "\"switch to...\", \"make it a ... deck instead\", \"add a ... subtheme\") - but "
            "cutting cards, even theme cards, is always allowed when the request asks for it.\n"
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
            "CARDS YOU MAY ADD - verified Commander-legal, in the deck's colors and NOT in the "
            "deck, grouped by why they are here ([theme NN%] / [edh NN%] = share of EDHREC decks "
            "running it; [new], [gem] and [researched] are fresh or overlooked picks). Prefer "
            "these; you may add other real cards when none of them does what the request asks. "
            "Never list them as \"removed\":\n"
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
            f"{budget_instructions(budget, current_total)}\n"
            f"{feedback_block}"
            "How to revise:\n"
            "- The change request comes first. Do all of it, fully. If it asks to cut or replace "
            "cards, cut them - even theme pieces or popular cards. If it asks for more of "
            "something, add enough that the difference is noticeable (usually 3-8 swaps per ask).\n"
            "- Requests about quality or cohesion (\"make it more cohesive\", \"this feels weak\", "
            "\"tighten it up\", \"improve the deck\") mean: find the weakest, least on-plan cards - "
            "off-theme goodstuff, cards that don't work with the commander or the plan, clunky or "
            "outclassed cards - and replace them with cards that fit. That is usually 8-15 swaps.\n"
            "- A current card's \"played\" value is the share of EDHREC decks of this commander "
            "built around this theme (\"theme\") and of all its decks (\"edh\") that run it. A card "
            "most of those decks run is a proven part of the plan, not generic filler - when "
            "cutting generic or off-plan cards, cut low-share and unlisted cards first, unless "
            "the request names the card.\n"
            "- A current card's \"roles\" are the jobs it does (ramp, draw, removal, wipe, "
            f"protection, finisher); a card with two roles counts for both. {role_summary}"
            "Keep each role near its count unless the request asks to change it: when you cut a "
            "card that does a job, add one that does the same job - ideally one that also fits "
            "the plan (\"swap the generic ramp for on-theme cards\" means on-theme RAMP, not theme "
            "cards that don't ramp). Prefer additions that do two jobs.\n"
            "- Check what an addition does to YOUR deck: don't add a board wipe that destroys "
            "your own key creatures (e.g. one that spares only tokens in a deck of nontoken "
            "creatures). A finisher you add must win through this deck's plan: an overrun "
            "(Craterhoof Behemoth) needs a wide board, a sacrifice payoff (Zulaport Cutthroat) "
            "needs creatures or tokens to sacrifice; the swap's explanation says how it wins here.\n"
            "- Use the game plan to decide WHAT to add where the request doesn't say: prefer cards "
            "that do the requested job AND fit the plan. When the request doesn't say what to "
            "cut, cut the least on-plan, weakest cards first.\n"
            "- Never add cards for a theme neither the concept nor this request asked for (other "
            "tribes, counters, tokens...) just because the commander is popular with it.\n"
            "- Never add a card the deck already has (except more copies of a card that allows "
            "any number), and never re-add a card from the NEVER ADD list.\n"
            "- Every card in a substitution's \"removed\" list MUST be copied exactly from the "
            "current decklist below - never remove a card the deck doesn't have. Each swap "
            "removes as many cards as it adds, so the deck stays the same size. List EVERY "
            "change as a swap - the server applies exactly your swaps and nothing else.\n"
            "- Return at least one swap. Return none only if the deck already does everything "
            "the request asks - then say why in \"notes\".\n"
            f"{plan_rule}\n"
            f"{candidates_block}"
            f"Here is a current list of banned cards. DO NOT include any of these cards at all:\n{json.dumps(list(banned_list or []))}\n\n"
            f"{gc_block}"
            "CURRENT DECKLIST - the ONLY cards that can appear in \"removed\" lists (compact "
            f"JSON):\n{json.dumps(compact_previous_decklist)}\n\n"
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
        if not self._check_and_increment_budget():
            self.last_failure_reason = (
                f"the daily limit of {self._daily_call_limit} LLM calls has been reached"
            )
            logger.warning(
                "Daily LLM call budget (%d) exhausted; skipping request and falling back "
                "to the heuristic path.",
                self._daily_call_limit,
            )
            return None
        logger.info(
            "%s request: model=%s prompt_chars=%d", provider.label, provider.model, len(prompt)
        )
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
