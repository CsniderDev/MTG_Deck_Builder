"""Candidate card pool for deck building.

Instead of letting the LLM write card names from memory (which favors old, popular
cards and invents names), every build gathers a numbered pool of real, pre-validated
candidates from several sources:

* EDHREC's commander page - what people actually play with this commander, plus
  "hidden gems" (high synergy, low play rate).
* EDHREC's pages for the concept's theme: the commander's theme page (e.g. Kenrith
  decks built around energy) and the theme's page across all commanders, whose cards
  this commander's players don't run yet are tagged gems.
* Cards the LLM found by searching the web for the concept (tagged ``researched``).
* Scryfall role searches (ramp, card draw, removal, board wipes, mana lands) within the
  deck's color identity, across every legal printing.
* Scryfall theme searches the LLM writes from the user's concept (e.g. ``o:proliferate``),
  each run twice: by popularity, and newest-first restricted to first printings, so new
  sets and Universes Beyond cards show up even if the model has never heard of them.
* The newest cards in the color identity.

Every card is checked for Commander legality, color identity, the banned list and
game-changer status before the LLM sees it. The LLM then picks card numbers, and
``assemble_deck`` turns those picks into an exact-size deck, filling any role the
model left short from the same pool.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable, Optional

import httpx

from ..constants import (
    FAST_MANA_GAMECHANGERS,
    BracketRules,
    bracket_rules,
    is_mass_land_denial,
    takes_extra_turn,
)
from ..models.schemas import MagicCard
from .deck_roles import (
    JOB_LABELS,
    JOB_ROLES,
    MIN_THEME_SLOTS,
    TARGET_RANGES,
    average_mana_value,
    card_jobs,
    curve_cap,
    default_targets,
    finisher_needs,
    is_one_sided_wipe,
    jobs_label,
    mana_value,
    recommended_lands,
)
from .scryfall import ScryfallError

logger = logging.getLogger(__name__)

BASIC_BY_COLOR = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}
BASIC_NAMES = frozenset({*BASIC_BY_COLOR.values(), "Wastes"})


def commander_identity(command_zone: Iterable[dict[str, Any]]) -> set[str]:
    """The combined color identity of the command-zone cards."""
    identity: set[str] = set()
    for commander in command_zone:
        identity.update(commander.get("color_identity") or [])
    return identity


def is_land(card: MagicCard) -> bool:
    """Best-effort land check before/after hydration (type line, then name/category).

    Only the front face counts: a "Sorcery // Land" modal card is a spell for land-count
    purposes, so it can't quietly stand in for one of the deck's 35+ real lands.
    """
    if card.name in BASIC_NAMES:
        return True
    if card.type_line:
        return "Land" in card.type_line.split("//")[0]
    return "land" in (card.category or "").lower()

# Role -> (Scryfall query fragment, how many top results to keep). Searches are
# sorted by EDHREC popularity across all commanders, so these are proven staples for
# each job within the deck's colors.
ROLE_SEARCHES: dict[str, tuple[str, int]] = {
    "ramp": ("otag:ramp -t:land", 25),
    "draw": ("otag:card-advantage -t:land", 25),
    "removal": ("otag:removal -t:land", 25),
    "wipe": ("otag:board-wipe -t:land", 10),
    "protection": ("otag:protection -t:land", 15),
    "finisher": (
        '(otag:overrun or otag:extra-combat or o:"each opponent loses" or o:"you win the game") -t:land',
        15,
    ),
    "land": ('t:land -t:basic (o:"add {" or o:"search your library")', 30),
}
# High-Power and Unlimited decks win with a few compact threats and tutors to find them.
TUTOR_SEARCH = ("otag:tutor -otag:ramp -t:land", 15)
TUTOR_MIN_BRACKET = 4
THEME_POPULAR_LIMIT = 50  # the tail of this list is where theme-relevant deep cuts live
THEME_NEW_LIMIT = 12
GENERAL_NEW_LIMIT = 15
NEW_CARD_WINDOW_DAYS = 548  # ~18 months
MAX_THEME_QUERIES = 4
# A theme card that isn't on the commander's EDHREC page and is rarely played overall
# is a "gem": relevant to the concept but easy to overlook.
GEM_MIN_EDHREC_RANK = 5000
MAX_THEME_QUERY_CHARS = 120
# Searches for themes the concept rules out (e.g. "t:god" for a clone deck). Each costs
# one rate-limited Scryfall request, so keep them few.
MAX_AVOID_QUERIES = 3
AVOID_SEARCH_LIMIT = 175
# Roles whose searches make a card useful even if an avoid search also matches it.
_USEFUL_ROLES = {"theme", "land", "tutor", *JOB_ROLES}

# Category label shown in the UI, by priority when a card has several roles.
ROLE_LABELS = [
    ("land", "Land"),
    ("wipe", "Board Wipe"),
    ("removal", "Removal"),
    ("protection", "Protection"),
    ("draw", "Card Draw"),
    ("ramp", "Ramp"),
    ("finisher", "Finisher"),
    ("tutor", "Tutor"),
    ("theme", "Theme"),
    ("synergy", "Synergy"),
]
_ROLE_OF_LABEL = {label: role for role, label in ROLE_LABELS}
# Jobs with slot targets; a card counts toward every job its rules text does.
FILL_ROLES = JOB_ROLES
# A deck with this many creatures doesn't get symmetric board wipes from the filler.
CREATURE_DECK = 25
# Up to this many of the model's own [new]/[gem]/[researched] picks survive trimming.
EXPLORE_KEEP = 12
EXPLORE_TAGS = frozenset({"new", "gem", "researched"})
# Cards taken from each list of a theme's cross-commander EDHREC page.
TAG_PAGE_PER_LIST = 25
# Most copies of an "any number" card a build will run.
MAX_COPIES = 30

_ANY_NUMBER_RE = re.compile(r"a deck can have any number of cards named", re.I)
_UP_TO_RE = re.compile(r"a deck can have up to (\w+) cards named", re.I)
_NUMBER_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "twenty": 20,
}

DEFAULT_TARGETS = default_targets()

# Scryfall keywords the LLM must not use in theme queries: the server adds its own
# identity / legality filters and ordering, and these would override or widen them.
_FORBIDDEN_QUERY_KEYS = re.compile(
    r"\b(?:id|identity|ci|commander|f|format|legal|banned|restricted|order|unique|"
    r"include|direction|dir|game|in|lang|display|prefer)\s*[:=<>!]",
    re.IGNORECASE,
)


@dataclass
class PoolCard:
    id: int
    data: dict[str, Any]
    roles: set[str] = field(default_factory=set)
    tags: set[str] = field(default_factory=set)  # "new", "gem", "edhrec", "researched", ...
    num_decks: int = 0  # commander-specific EDHREC play count, when known
    inclusion: float = 0.0  # share of this commander's EDHREC decks running the card
    theme_inclusion: float = 0.0  # share of the commander's decks of the concept's theme
    note: str = ""  # why web research suggested the card
    _text_jobs: Optional[set[str]] = field(default=None, repr=False, compare=False)

    @property
    def jobs(self) -> set[str]:
        """Every job the card does: from the role searches that found it and its rules text.

        Solemn Simulacrum is {"ramp", "draw"}, so it counts toward both targets.
        """
        if self._text_jobs is None:
            self._text_jobs = card_jobs(oracle_text(self.data), self.type_line)
        return (self.roles & set(JOB_ROLES)) | self._text_jobs

    @property
    def mana_value(self) -> float:
        return mana_value(self.data)

    @property
    def name(self) -> str:
        return self.data.get("name") or ""

    @property
    def key(self) -> str:
        return self.name.lower()

    @property
    def type_line(self) -> str:
        return self.data.get("type_line") or ""

    @property
    def is_land(self) -> bool:
        front = self.type_line.split("//")[0]
        return "Land" in front

    @property
    def is_game_changer(self) -> bool:
        return "game changer" in self.tags

    @property
    def is_fast_mana(self) -> bool:
        """A Game Changer from the "Permanent Fast Mana" category (its own bracket limit)."""
        return self.key in FAST_MANA_GAMECHANGERS

    @property
    def takes_extra_turn(self) -> bool:
        return takes_extra_turn(oracle_text(self.data))

    @property
    def max_copies(self) -> int:
        """How many copies a deck may run: 1, or more for "any number"/"up to N" cards."""
        text = oracle_text(self.data)
        if _ANY_NUMBER_RE.search(text):
            return MAX_COPIES
        match = _UP_TO_RE.search(text)
        if match:
            word = match.group(1).lower()
            return int(word) if word.isdigit() else _NUMBER_WORDS.get(word, 1)
        return 1

    @property
    def label(self) -> str:
        for role, label in ROLE_LABELS:
            if role in self.roles:
                return label
        return "Synergy"

    def score(self) -> tuple[int, float, float, int, int]:
        """Higher is better: EDHREC data for this commander (its theme page first, then
        its main page), then global popularity."""
        rank = self.data.get("edhrec_rank")
        return (
            1 if self.num_decks or self.theme_inclusion else 0,
            round(self.theme_inclusion, 2),
            round(self.inclusion, 3),
            self.num_decks,
            -(rank if rank is not None else 10**7),
        )


class CardPool:
    def __init__(self) -> None:
        self.cards: list[PoolCard] = []
        self._by_key: dict[str, PoolCard] = {}
        self.rejected: Counter = Counter()

    def __len__(self) -> int:
        return len(self.cards)

    def get(self, ref: Any) -> Optional[PoolCard]:
        """Look a card up by pool number (int or "#12") or by exact name."""
        if isinstance(ref, bool):
            return None
        if isinstance(ref, int):
            return self.cards[ref - 1] if 1 <= ref <= len(self.cards) else None
        text = str(ref or "").strip()
        if text.lstrip("#").isdigit():
            return self.get(int(text.lstrip("#")))
        return self._by_key.get(text.lower())

    def add(self, data: dict[str, Any], role: Optional[str] = None, tag: Optional[str] = None) -> Optional[PoolCard]:
        key = (data.get("name") or "").lower()
        if not key:
            return None
        card = self._by_key.get(key)
        if card is None:
            card = PoolCard(id=len(self.cards) + 1, data=data)
            self.cards.append(card)
            self._by_key[key] = card
        if role:
            card.roles.add(role)
        if tag:
            card.tags.add(tag)
        return card

    def ranked(self, role: Optional[str] = None) -> list[PoolCard]:
        """Cards with ``role`` (for jobs: any card doing it), best first."""
        cards = [
            c for c in self.cards
            if role is None or role in c.roles or (role in JOB_ROLES and role in c.jobs)
        ]
        return sorted(cards, key=lambda c: c.score(), reverse=True)


def sanitize_theme_queries(queries: Any, limit: int = MAX_THEME_QUERIES) -> list[str]:
    """Keep up to ``limit`` short Scryfall queries without scope-changing keys."""
    cleaned: list[str] = []
    if not isinstance(queries, list):
        return cleaned
    for raw in queries:
        query = " ".join(str(raw or "").split())[:MAX_THEME_QUERY_CHARS]
        if not query or _FORBIDDEN_QUERY_KEYS.search(query):
            continue
        if query.count('"') % 2 or query.count("(") != query.count(")"):
            continue
        if query not in cleaned:
            cleaned.append(query)
        if len(cleaned) >= limit:
            break
    return cleaned


_CONCEPT_STOPWORDS = {
    "a", "an", "the", "and", "or", "with", "deck", "build", "focus", "focused", "focusing",
    "on", "of", "for", "my", "to", "that", "in", "around", "using", "use", "uses", "theme",
    "themed", "strategy", "plan", "lots", "lot", "more", "less", "some", "very", "really",
    "aggressive", "budget", "fast", "slow", "value", "good", "best", "cards", "card", "want",
    "i", "is", "it", "be", "make", "lean", "heavy", "bracket", "casual", "competitive", "cedh",
}


def plan_theme_queries(plan: Any) -> list[Any]:
    """Theme queries from an LLM plan, tolerating the key names models tend to use."""
    if not isinstance(plan, dict):
        return []
    for key in ("theme_queries", "themeQueries", "scryfall_queries", "queries", "searches"):
        value = plan.get(key)
        if isinstance(value, list) and value:
            return value
    return []


def fallback_theme_queries(concept: str) -> list[str]:
    """Rules-text searches built straight from the user's concept, when the plan gave none.

    "proliferate experience counters" -> ['o:"experience counter"', 'o:proliferate'].
    Crude, but a theme search that finds nothing is harmless, while no theme search at
    all silently drops the concept from the card pool.
    """
    queries: list[str] = []
    padded = " " + (concept or "").lower().replace(",", " , ") + " "
    for phrase in re.split("[,.;&!?]| and | with | plus ", padded):
        words = [w for w in re.findall(r"[a-z0-9+/'-]+", phrase) if w not in _CONCEPT_STOPWORDS]
        words = [w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w for w in words]
        if not words:
            continue
        queries.append(f'o:"{" ".join(words[-2:])}"' if len(words) > 1 else f"o:{words[0]}")
        if len(words) > 2:
            queries.append(f"o:{words[0]}")
    return sanitize_theme_queries(queries)


def usd_price(data: dict[str, Any]) -> Optional[float]:
    """Cheapest-known USD price of a Scryfall card dict (non-foil first), or None."""
    prices = data.get("prices") if isinstance(data, dict) else None
    if not isinstance(prices, dict):
        return None
    for key in ("usd", "usd_foil", "usd_etched"):
        try:
            if prices.get(key):
                return float(prices[key])
        except (TypeError, ValueError):
            continue
    return None


def oracle_text(data: dict[str, Any]) -> str:
    """A card's rules text, joining both faces of a double-faced card."""
    text = data.get("oracle_text") or ""
    if not text and data.get("card_faces"):
        text = " // ".join((face or {}).get("oracle_text") or "" for face in data["card_faces"])
    return text


def price_text(data: dict[str, Any]) -> Optional[str]:
    """A card's displayed USD price, using the same non-foil/foil/etched order as ``usd_price``.

    Keeping display and budget math on one rule means a foil-only card counts toward the
    budget and also shows in the deck's total price.
    """
    price = usd_price(data)
    return f"{price:.2f}" if price is not None else None


def _identity_filter(identity: Iterable[str]) -> str:
    colors = "".join(c for c in "WUBRG" if c in set(identity)).lower()
    return f"id<={colors or 'c'} f:commander"


def _is_valid(
    data: dict[str, Any],
    identity: set[str],
    banned: set[str],
    command_zone_names: set[str],
) -> Optional[str]:
    """Return a rejection reason, or None when the card may go in the pool."""
    name = (data.get("name") or "").lower()
    if not name or name in command_zone_names:
        return "commander"
    if (data.get("legalities") or {}).get("commander") != "legal":
        return "not legal"
    if not set(data.get("color_identity") or []) <= identity:
        return "off-color"
    if name in banned:
        return "banned list"
    if "Basic Land" in (data.get("type_line") or ""):
        return "basic"  # basics are added by the assembler, not picked
    return None


def _base_searches(
    identity: set[str], since: str, bracket: Optional[int] = None
) -> list[tuple[Optional[str], Optional[str], str, str, str, int]]:
    """Searches that depend only on the color identity and bracket (role staples, newest cards)."""
    base = _identity_filter(identity)
    searches: list[tuple[Optional[str], Optional[str], str, str, str, int]] = []
    for role, (fragment, limit) in ROLE_SEARCHES.items():
        searches.append((role, None, f"{fragment} {base}", "edhrec", "auto", limit))
    if (bracket or 0) >= TUTOR_MIN_BRACKET:
        fragment, limit = TUTOR_SEARCH
        searches.append(("tutor", None, f"{fragment} {base}", "edhrec", "auto", limit))
    searches.append(
        ("synergy", "new", f"{base} -t:land new:card date>={since}", "released", "desc", GENERAL_NEW_LIMIT)
    )
    return searches


def _since(today: Optional[date]) -> str:
    return ((today or date.today()) - timedelta(days=NEW_CARD_WINDOW_DAYS)).isoformat()


async def prefetch_base_searches(
    scryfall: Any,
    command_zone: list[dict[str, Any]],
    today: Optional[date] = None,
    bracket: Optional[int] = None,
) -> None:
    """Warm the Scryfall search cache with the plan-independent searches.

    Run alongside the LLM planning call so these requests (rate-limited to ~2/s) are
    already done when the pool is built.
    """
    identity = commander_identity(command_zone)
    for _, _, query, order, direction, limit in _base_searches(identity, _since(today), bracket):
        try:
            await scryfall.search(query, order=order, direction=direction, limit=limit)
        except (ScryfallError, AttributeError, httpx.HTTPError) as exc:
            logger.warning("Card pool prefetch failed (%s): %s", query, exc)


async def build_card_pool(
    scryfall: Any,
    command_zone: list[dict[str, Any]],
    recommendations: dict[str, list[dict[str, Any]]],
    theme_queries: list[str],
    banned: set[str],
    gamechangers: set[str],
    gamechanger_limit: Optional[int],
    today: Optional[date] = None,
    max_card_price: Optional[float] = None,
    avoid_queries: Iterable[str] = (),
    bracket: Optional[int] = None,
    theme_recommendations: Optional[dict[str, list[dict[str, Any]]]] = None,
    tag_recommendations: Optional[dict[str, list[dict[str, Any]]]] = None,
    researched: Optional[list[dict[str, Any]]] = None,
) -> CardPool:
    """Gather and validate candidates from EDHREC and Scryfall searches.

    ``theme_recommendations`` are the commander's EDHREC theme pages for the concept;
    their cards are theme cards ranked by how many of those decks run them.
    ``tag_recommendations`` are the theme's cross-commander pages; cards from them that
    this commander's page doesn't list are tagged gems. ``researched`` entries
    (``{"name", "why"}``) come from the LLM's web search.

    With ``bracket`` set, cards the bracket forbids outright are left out: fast-mana
    Game Changers in brackets 1-3 and mass land denial below bracket 5.

    ``max_card_price`` drops cards a budget can't afford (unpriced cards stay).
    ``avoid_queries`` are searches for themes the user's concept rules out; matching
    cards are dropped unless a role or theme search also found them, so a clone deck
    for a God-themed commander isn't offered a pile of Gods from EDHREC.
    """
    identity = commander_identity(command_zone)
    command_zone_names = {(c.get("name") or "").lower() for c in command_zone}
    base = _identity_filter(identity)
    since = _since(today)

    # (role, tag, query, order, direction, limit)
    searches = _base_searches(identity, since, bracket)
    for query in theme_queries:
        searches.append(("theme", None, f"({query}) {base}", "edhrec", "auto", THEME_POPULAR_LIMIT))
        searches.append(
            ("theme", "new", f"({query}) {base} new:card date>={since}", "released", "desc", THEME_NEW_LIMIT)
        )
    for query in list(avoid_queries)[:MAX_AVOID_QUERIES]:
        searches.append(("avoid", None, f"({query}) {base}", "edhrec", "auto", AVOID_SEARCH_LIMIT))

    async def run(search):
        role, tag, query, order, direction, limit = search
        try:
            return search, await scryfall.search(query, order=order, direction=direction, limit=limit)
        except (ScryfallError, AttributeError, httpx.HTTPError) as exc:
            logger.warning("Card pool search failed (%s): %s", query, exc)
            return search, []

    def entries_of(groups, per_list: Optional[int] = None, skip_lands: bool = False):
        return [
            (header, entry)
            for header, entries in (groups or {}).items()
            if not (skip_lands and "land" in header.lower())
            for entry in entries[:per_list]
            if entry.get("name")
        ]

    edhrec_entries = entries_of(recommendations)
    theme_entries = entries_of(theme_recommendations)
    tag_entries = entries_of(tag_recommendations, TAG_PAGE_PER_LIST, skip_lands=True)
    research_entries = [
        r for r in (researched or []) if isinstance(r, dict) and str(r.get("name") or "").strip()
    ]

    async def edhrec_lookup():
        names = list(
            dict.fromkeys(
                [entry["name"] for _, entry in edhrec_entries + theme_entries + tag_entries]
                + [str(r["name"]).strip() for r in research_entries]
            )
        )
        if not names:
            return []
        try:
            return await scryfall.get_collection(names, recover=False)
        except (ScryfallError, httpx.HTTPError) as exc:
            logger.warning("Card pool EDHREC lookup failed: %s", exc)
            return []

    search_results, edhrec_cards = await asyncio.gather(
        asyncio.gather(*(run(s) for s in searches)), edhrec_lookup()
    )

    pool = CardPool()
    gc_names = {g.lower() for g in gamechangers}
    rules: Optional[BracketRules] = bracket_rules(bracket) if bracket else None

    def names_for(roles: set[str]) -> set[str]:
        return {
            (data.get("name") or "").lower()
            for (role, *_), cards in search_results
            if role in roles
            for data in cards
        }

    off_plan = names_for({"avoid"}) - names_for(_USEFUL_ROLES)

    def consider(data: dict[str, Any], role: Optional[str], tag: Optional[str]) -> Optional[PoolCard]:
        reason = _is_valid(data, identity, banned, command_zone_names)
        if reason:
            pool.rejected[reason] += 1
            return None
        # Theme cards came from the concept itself, so an avoid search can't veto them.
        if role != "theme" and (data.get("name") or "").lower() in off_plan:
            pool.rejected["off-plan"] += 1
            return None
        if max_card_price is not None:
            price = usd_price(data)
            if price is not None and price > max_card_price:
                pool.rejected["over budget"] += 1
                return None
        is_gc = (data.get("name") or "").lower() in gc_names
        if is_gc and gamechanger_limit == 0:
            pool.rejected["game changer"] += 1
            return None
        if rules is not None:
            if rules.max_fast_mana == 0 and (data.get("name") or "").lower() in FAST_MANA_GAMECHANGERS:
                pool.rejected["fast mana"] += 1
                return None
            if not rules.mass_land_denial and is_mass_land_denial(oracle_text(data)):
                pool.rejected["mass land denial"] += 1
                return None
        card = pool.add(data, role, tag)
        if card is not None and is_gc:
            card.tags.add("game changer")
            if card.is_fast_mana:
                card.tags.add("fast mana")
        if card is not None and card.takes_extra_turn:
            card.tags.add("extra turn")
        if card is not None and card.is_land:
            card.roles.add("land")
        return card

    by_name: dict[str, dict[str, Any]] = {}
    for c in edhrec_cards:
        if isinstance(c, dict) and c.get("name"):
            by_name[c["name"].lower()] = c
            front = c["name"].split(" // ")[0].lower()
            by_name.setdefault(front, c)

    def share(entry: dict[str, Any]) -> float:
        potential = int(entry.get("potential_decks") or 0)
        return int(entry.get("num_decks") or 0) / potential if potential else 0.0

    # The commander's theme page for the concept first: what players run in exactly
    # this version of the deck.
    for header, entry in theme_entries:
        data = by_name.get(entry["name"].lower())
        if data is None:
            continue
        card = consider(data, "land" if "land" in header.lower() else "theme", "edhrec theme")
        if card is not None:
            card.theme_inclusion = max(card.theme_inclusion, share(entry))

    # Then the commander's main page: the most commander-relevant general source, with
    # the play counts used for ranking.
    for header, entry in edhrec_entries:
        data = by_name.get(entry["name"].lower())
        if data is None:
            continue
        role = "land" if "land" in header.lower() else "synergy"
        card = consider(data, role, "edhrec")
        if card is None:
            continue
        card.num_decks = max(card.num_decks, int(entry.get("num_decks") or 0))
        card.inclusion = max(card.inclusion, share(entry))
        potential = int(entry.get("potential_decks") or 0)
        synergy = float(entry.get("synergy") or 0)
        if potential and synergy >= 0.25 and card.num_decks / potential < 0.15:
            card.tags.add("gem")

    # The theme across every commander: proven in the theme, and a gem for this
    # commander when its own page doesn't list the card.
    for _, entry in tag_entries:
        data = by_name.get(entry["name"].lower())
        if data is None:
            continue
        card = consider(data, "theme", "edhrec tag")
        rank = (card.data.get("edhrec_rank") if card is not None else None)
        if (
            card is not None
            and not card.num_decks
            and not card.theme_inclusion
            and (rank is None or rank >= GEM_MIN_EDHREC_RANK)  # staples like Mind Stone aren't gems
        ):
            card.tags.add("gem")

    # Web research last: real cards (checked above) the model found for this concept.
    for entry in research_entries:
        data = by_name.get(str(entry["name"]).strip().lower())
        if data is None:
            pool.rejected["research: not found"] += 1
            continue
        card = consider(data, "theme", "researched")
        if card is not None and not card.note:
            card.note = " ".join(str(entry.get("why") or "").split())[:100]

    for (role, tag, *_), cards in search_results:
        if role == "avoid":
            continue
        for data in cards:
            consider(data, role, tag)

    for card in pool.cards:
        rank = card.data.get("edhrec_rank")
        if "theme" in card.roles and not card.num_decks and "new" not in card.tags and (
            rank is None or rank >= GEM_MIN_EDHREC_RANK
        ):
            card.tags.add("gem")

    logger.info(
        "Card pool: %d candidates (%s) from %d searches + %d EDHREC/research cards "
        "(%d theme-page, %d tag-page, %d researched); rejected %s",
        len(pool),
        ", ".join(f"{label} {sum(1 for c in pool.cards if c.label == label)}" for _, label in ROLE_LABELS),
        len(searches),
        len(edhrec_cards),
        len(theme_entries),
        len(tag_entries),
        len(research_entries),
        dict(pool.rejected),
    )
    return pool


def _needs_oracle_text(card: PoolCard) -> bool:
    """Include rules text only for cards the model may not know (saves prompt space)."""
    rank = card.data.get("edhrec_rank")
    return bool(EXPLORE_TAGS & card.tags) or card.max_copies > 1 or rank is None or rank > 3000


def _card_line(card: PoolCard, include_prices: bool = False, numbered: bool = True) -> str:
    """One compact prompt line: '#12 Name {cost} | type $price [tags] :: rules text'."""
    cost = card.data.get("mana_cost") or ""
    if not cost and card.data.get("card_faces"):
        cost = (card.data["card_faces"][0] or {}).get("mana_cost") or ""
    tags = sorted(card.tags - {"edhrec", "edhrec theme", "edhrec tag"})
    if "theme" in card.roles and card.label != "Theme":
        tags.append("on-theme")  # matched a concept search but is listed under its role
    jobs = card.jobs
    if jobs and jobs != {_ROLE_OF_LABEL.get(card.label)}:
        tags.append(jobs_label(jobs))  # e.g. "ramp+draw": counts toward both targets
    if "wipe" in jobs:
        tags.append("one-sided" if is_one_sided_wipe(oracle_text(card.data)) else "symmetric")
    if "finisher" in jobs and (needs := finisher_needs(oracle_text(card.data))):
        tags.append(needs)  # e.g. Craterhoof: only a finisher in a deck with a wide board
    if card.theme_inclusion >= 0.01:
        tags.append(f"theme {card.theme_inclusion:.0%}")
    if card.inclusion >= 0.01:
        tags.append(f"edh {card.inclusion:.0%}")
    if card.max_copies > 1:
        tags.append("any number" if card.max_copies >= MAX_COPIES else f"up to {card.max_copies}")
    extra = f" [{', '.join(tags)}]" if tags else ""
    price = ""
    if include_prices:
        usd = usd_price(card.data)
        price = f" ${usd:.2f}" if usd is not None else ""
    prefix = f"#{card.id} " if numbered else ""
    line = f"{prefix}{card.name} {cost} | {card.type_line}{price}{extra}"
    if _needs_oracle_text(card):
        text = " ".join((card.data.get("oracle_text") or "").split())
        if not text and card.data.get("card_faces"):
            text = " // ".join(
                " ".join((f.get("oracle_text") or "").split()) for f in card.data["card_faces"]
            )
        if text:
            line += f" :: {text[:160]}"
    if card.note:
        line += f" (found for this concept: {card.note})"
    return line


_SECTION_NOTES = {
    "Theme": " (found by the concept searches - the deck's identity comes from here)",
    "Synergy": " (what players run with this commander - proven; use what serves the concept)",
}


# Most cards shown per pool section (best-ranked first); new, gem and researched cards
# are shown on top of the cap so the exploration picks never get cut. Cards past the cap
# can still fill gaps during assembly.
_SECTION_CAPS = {"Land": 40, "Theme": 120, "Synergy": 60}
_ROLE_SECTION_CAP = 30
_EXPLORE_EXTRA = 40


def render_pool(pool: CardPool, include_prices: bool = False) -> str:
    """Render the pool as compact numbered lines grouped by category."""
    groups: dict[str, list[PoolCard]] = {}
    for card in pool.cards:
        groups.setdefault(card.label, []).append(card)
    lines: list[str] = []
    for _, label in ROLE_LABELS:
        cards = sorted(groups.get(label, []), key=lambda c: c.score(), reverse=True)
        cap = _SECTION_CAPS.get(label, _ROLE_SECTION_CAP)
        extra = [c for c in cards[cap:] if EXPLORE_TAGS & c.tags][:_EXPLORE_EXTRA]
        cards = cards[:cap] + extra
        if not cards:
            continue
        lines.append(f"## {label}{_SECTION_NOTES.get(label, '')}")
        lines.extend(_card_line(card, include_prices) for card in cards)
    return "\n".join(lines)


def play_share(card: PoolCard) -> str:
    """A card's EDHREC play shares, e.g. "theme 78%, edh 64%" ("" when unknown)."""
    parts = []
    if card.theme_inclusion >= 0.01:
        parts.append(f"theme {card.theme_inclusion:.0%}")
    if card.inclusion >= 0.01:
        parts.append(f"edh {card.inclusion:.0%}")
    return ", ".join(parts)


def with_play_shares(entries: list[dict[str, Any]], pool: CardPool) -> list[dict[str, Any]]:
    """Decklist entries with ``played`` (the pool's EDHREC shares) and ``roles`` (the jobs
    the card does, e.g. "ramp+draw") fields, where known."""
    annotated = []
    for entry in entries:
        card = pool.get(str(entry.get("name") or ""))
        extra: dict[str, Any] = {}
        share = play_share(card) if card is not None else ""
        if share:
            extra["played"] = share
        jobs = card.jobs if card is not None else card_jobs(oracle_text(entry), entry.get("type_line"))
        if jobs:
            extra["roles"] = jobs_label(jobs)
        annotated.append({**entry, **extra} if extra else entry)
    return annotated


_REVISION_SECTIONS = (
    ("theme", "On-theme", 35),
    ("explore", "New releases, gems and web-researched finds", 15),
    ("synergy", "Proven with this commander (EDHREC)", 20),
    ("ramp", "Ramp", 8),
    ("draw", "Card draw", 8),
    ("removal", "Removal / interaction", 8),
    ("wipe", "Board wipes", 4),
    ("protection", "Protection", 4),
    ("finisher", "Finishers", 5),
    ("land", "Lands", 8),
)


def render_revision_candidates(
    pool: CardPool, exclude: set[str], include_prices: bool = False
) -> str:
    """Cards a revision may add, by section, skipping cards already in the deck.

    Theme cards lead, then fresh picks, then what this commander's players run, then the
    best candidates for each role - so "more removal" has real options too. Within a
    role, cards that also fit the theme come first.
    """
    excluded = {name.lower() for name in exclude}
    available = [c for c in pool.cards if c.key not in excluded]
    shown: set[str] = set()
    lines: list[str] = []
    for key, title, limit in _REVISION_SECTIONS:
        if key == "explore":
            cards = [c for c in available if EXPLORE_TAGS & c.tags and not c.is_land]
            cards.sort(key=lambda c: ("theme" in c.roles, c.score()), reverse=True)
        elif key == "theme":
            cards = [c for c in available if "theme" in c.roles and not c.is_land]
            cards.sort(key=lambda c: c.score(), reverse=True)
        elif key == "synergy":
            cards = [c for c in available if "edhrec" in c.tags and not c.is_land and c.label == "Synergy"]
            cards.sort(key=lambda c: c.score(), reverse=True)
        elif key == "land":
            cards = [c for c in available if "land" in c.roles and c.is_land]
            cards.sort(key=lambda c: c.score(), reverse=True)
        else:
            cards = [c for c in available if key in c.jobs and not c.is_land]
            cards.sort(key=lambda c: ("theme" in c.roles, len(c.jobs) > 1, c.score()), reverse=True)
        picked = [c for c in cards if c.key not in shown][:limit]
        if not picked:
            continue
        shown.update(c.key for c in picked)
        lines.append(f"## {title}")
        lines.extend(_card_line(c, include_prices, numbered=False) for c in picked)
    return "\n".join(lines)


def clamp_targets(raw: Any, deck_size: int, bracket: Optional[int] = None) -> dict[str, int]:
    """Turn the LLM plan's role counts into safe, deck-size-consistent targets.

    Missing counts come from the bracket's defaults (``deck_roles.default_targets``).
    ``creatures`` (0 = no target) is guidance only; it takes no slots of its own.
    """
    raw = raw if isinstance(raw, dict) else {}
    defaults = default_targets(bracket)

    def number(key: str, low: int, high: int) -> int:
        try:
            value = int(raw.get(key, defaults[key]))
        except (TypeError, ValueError):
            value = defaults[key]
        return max(low, min(high, value))

    targets = {"lands": number("lands", *TARGET_RANGES["lands"])}
    for role in FILL_ROLES:
        targets[role] = number(role, *TARGET_RANGES[role])
    nonland = deck_size - targets["lands"]
    fixed = sum(targets[r] for r in FILL_ROLES)
    if fixed > nonland - MIN_THEME_SLOTS:  # always leave room for the deck's actual theme
        scale = (nonland - MIN_THEME_SLOTS) / fixed
        for role in FILL_ROLES:
            targets[role] = int(targets[role] * scale)
    targets["theme"] = nonland - sum(targets[r] for r in FILL_ROLES)
    targets["creatures"] = number("creatures", 0, 50)
    return targets


def retheme(targets: dict[str, int], deck_size: int) -> dict[str, int]:
    """Recompute the theme count after role targets changed."""
    targets["theme"] = deck_size - targets["lands"] - sum(targets[r] for r in FILL_ROLES)
    return targets


def _nonbasic_land_allowance(identity: set[str], land_target: int) -> int:
    """How many nonbasic lands to auto-add when the LLM picked none."""
    by_colors = {0: 4, 1: 4, 2: 9, 3: 13, 4: 16, 5: 18}
    return min(by_colors[len(identity & set("WUBRG"))], land_target)


def flatten_picks(picks: Any, targets: dict[str, int]) -> list[Any]:
    """Turn grouped picks ({"ramp": [...], "theme": [...], ...}) into one priority order.

    Each role's list is taken up to its target first, then the theme list, then any
    extra role picks - so trimming an over-long answer cuts the least important cards.
    A plain list is returned unchanged.
    """
    if isinstance(picks, list):
        return picks
    if not isinstance(picks, dict):
        return []
    groups = {str(k).lower(): v for k, v in picks.items() if isinstance(v, list)}
    ordered: list[Any] = []
    extras: list[Any] = []
    for role in FILL_ROLES:
        group = groups.get(role, [])
        ordered.extend(group[: targets.get(role, 0)])
        extras.extend(group[targets.get(role, 0):])
    ordered.extend(groups.get("theme", []))
    ordered.extend(extras)
    ordered.extend(groups.get("lands", []) + groups.get("land", []))
    for key, group in groups.items():  # any group name we didn't ask for
        if key not in (*FILL_ROLES, "theme", "lands", "land"):
            ordered.extend(group)
    return ordered


def assemble_deck(
    pool: CardPool,
    picks: Any,
    targets: dict[str, int],
    deck_size: int,
    identity: set[str],
    gamechanger_limit: Optional[int],
    notes: list[str],
    bracket: Optional[int] = None,
) -> list[MagicCard]:
    """Build an exact-size deck from LLM picks (pool numbers), filling gaps from the pool.

    With ``bracket`` set, its fast-mana Game Changer and extra-turn card limits apply too.
    """
    land_target = targets["lands"]
    nonland_target = deck_size - land_target
    colors = identity & set("WUBRG")
    max_curve = curve_cap(bracket)
    chosen: list[PoolCard] = []
    seen: set[str] = set()
    gc_count = 0
    skipped_gc = 0
    rules = bracket_rules(bracket) if bracket else None
    fast_mana_count = 0
    extra_turn_count = 0
    skipped_rules: list[str] = []

    def take(card: PoolCard, picked: bool = False) -> bool:
        nonlocal gc_count, skipped_gc, fast_mana_count, extra_turn_count
        if card.key in seen:
            return False
        if card.is_game_changer and gamechanger_limit is not None and gc_count >= gamechanger_limit:
            skipped_gc += picked  # only report the model's own over-picks
            return False
        if rules is not None:
            if card.is_fast_mana and rules.max_fast_mana is not None and fast_mana_count >= rules.max_fast_mana:
                if picked:
                    skipped_rules.append(f"{card.name} (fast mana)")
                return False
            if (
                card.takes_extra_turn
                and rules.max_extra_turn_cards is not None
                and extra_turn_count >= rules.max_extra_turn_cards
            ):
                if picked:
                    skipped_rules.append(f"{card.name} (extra turns)")
                return False
        seen.add(card.key)
        gc_count += card.is_game_changer
        fast_mana_count += card.is_fast_mana
        extra_turn_count += card.takes_extra_turn
        chosen.append(card)
        return True

    raw_picks = picks
    picks = [_parse_pick(p) for p in flatten_picks(raw_picks, targets)]
    unknown = [ref for ref, _ in picks if pool.get(ref) is None]
    # Copies of "any number" cards (Hare Apparent...) use up nonland slots.
    copies: dict[str, int] = {}
    for ref, count in picks:
        card = pool.get(ref)
        if card is not None and count > 1 and card.max_copies > 1:
            copies[card.key] = max(copies.get(card.key, 1), min(count, card.max_copies))
    # Role targets shrink to 60% at most when copies take their slots (_scale_roles_for_copies).
    room = max(0, nonland_target - sum(-(-targets.get(r, 0) * 6 // 10) for r in FILL_ROLES) - 5)
    while sum(n - 1 for n in copies.values()) > room:
        biggest = max(copies, key=copies.get)
        copies[biggest] -= 1
    extra_copies = sum(n - 1 for n in copies.values())
    if extra_copies:
        # The copies replace both theme and role slots: otherwise a 20-copy Hare Apparent
        # deck keeps every generic ramp/draw card and cuts its best theme cards instead.
        targets = _scale_roles_for_copies(targets, nonland_target, extra_copies)
        picks = [_parse_pick(p) for p in flatten_picks(raw_picks, targets)]
    nonland_target -= extra_copies
    for ref, _ in picks:
        card = pool.get(ref)
        if card is not None:
            take(card, picked=True)
    if unknown:
        notes.append(f"Ignored {len(unknown)} pick(s) that were not in the candidate pool.")

    def average_mv(cards: list[PoolCard]) -> float:
        return average_mana_value((c.mana_value, copies.get(c.key, 1)) for c in cards)

    # Lands follow the curve: 28 + 2 x colors + average mana value (35-40). A plan that
    # asked for fewer than its picks' curve needs gets the extra lands.
    picked_spells = [c for c in chosen if not c.is_land]
    if picked_spells:
        wanted = recommended_lands(len(colors), average_mv(picked_spells), bracket)
        if wanted > land_target:
            notes.append(
                f"Raised the land count from {land_target} to {wanted} for the picks' average "
                f"mana value of {average_mv(picked_spells):.2f} ({max(1, len(colors))} color(s))."
            )
            nonland_target -= wanted - land_target
            land_target = wanted

    nonlands = [c for c in chosen if not c.is_land]
    lands = [c for c in chosen if c.is_land]
    if len(nonlands) > nonland_target:
        kept = _keep_with_roles(nonlands, targets, nonland_target)
        cut = [c for c in nonlands if c.key not in kept]
        nonlands = [c for c in nonlands if c.key in kept]
        for card in cut:
            seen.discard(card.key)
            # A cut multi-copy card gives its extra slots back.
            nonland_target += copies.pop(card.key, 1) - 1
        notes.append(
            f"Picked {len(nonlands) + len(cut)} nonland cards for {nonland_target} slots; kept the "
            f"role cards and top theme picks, dropped: {', '.join(c.name for c in cut[:8])}"
            f"{'...' if len(cut) > 8 else ''}."
        )
    # A picked finisher this deck can't feed (Craterhoof in a 15-creature Saga deck) is
    # dropped; the filler gives its slot to a finisher that fits. On-theme cards stay.
    # Measured on the trimmed picks without the finishers being judged.
    finishers = [c for c in nonlands if "finisher" in c.jobs and "theme" not in c.roles]
    feed = _deck_feed([c for c in nonlands if c not in finishers], copies, len(colors))
    unfit = [c for c in finishers if not _finisher_fits(c, feed)]
    if unfit:
        nonlands = [c for c in nonlands if c not in unfit]
        for card in unfit:
            seen.discard(card.key)
        notes.append(
            "Left out finisher(s) this deck can't power: "
            + ", ".join(f"{c.name} ({finisher_needs(oracle_text(c.data))})" for c in unfit)
            + f" - the rest of the deck has {feed.board} creatures and creature-token makers "
            f"and {feed.outlets} sacrifice outlet(s)."
        )

    # Fill roles the picks left short, then the theme, from the best-ranked candidates.
    # Every job a card does counts, so a ramp+draw card fills both gaps at once.
    role_counts = Counter(role for card in nonlands for role in card.jobs)
    filled: list[str] = []

    def fill_order(candidates: list[PoolCard], role: Optional[str] = None) -> list[PoolCard]:
        """Proven cards first; among them on-theme, double-duty and (if the curve runs
        high) cheaper cards; cheap ramp - 2 mana or less - before expensive ramp."""
        high_curve = bool(nonlands) and average_mv(nonlands) > max_curve

        def key(card: PoolCard):
            score = card.score()
            return (
                not (high_curve and card.mana_value >= 5),
                score[0],
                "theme" in card.roles,
                len(card.jobs) > 1,
                role == "ramp" and card.mana_value <= 2,
                score,
            )

        ordered = sorted(candidates, key=key, reverse=True)
        if role == "wipe":
            # One-sided wipes first; a creature deck gets no symmetric wipe from the
            # filler at all (it would kill its own board - Blasphemous Act in a token deck).
            creatures = sum(copies.get(c.key, 1) for c in nonlands if "Creature" in c.type_line)
            one_sided = [c for c in ordered if is_one_sided_wipe(oracle_text(c.data))]
            others = [c for c in ordered if c not in one_sided]
            ordered = one_sided + ([] if creatures >= CREATURE_DECK else others)
        elif role == "finisher":
            # Finishers that win through the concept first; a finisher that needs what
            # this deck lacks (an overrun with few creatures) is never filled in.
            feed = _deck_feed(nonlands, copies, len(colors))
            ordered = [c for c in ordered if "theme" in c.roles] + [
                c for c in ordered if "theme" not in c.roles and _finisher_fits(c, feed)
            ]
        return ordered

    def fill_from(candidates: list[PoolCard], limit: Optional[int] = None, role: Optional[str] = None) -> int:
        added = 0
        for card in fill_order(candidates, role):
            if len(nonlands) >= nonland_target or (limit is not None and added >= limit):
                break
            if card.is_land or not take(card):
                continue
            nonlands.append(card)
            role_counts.update(card.jobs)
            filled.append(card.name)
            added += 1
        return added

    for role in FILL_ROLES:
        shortfall = targets.get(role, 0) - role_counts[role]
        if shortfall > 0:
            fill_from(pool.ranked(role), shortfall, role)
    fill_from(pool.ranked("theme"))
    fill_from(pool.ranked("synergy"))
    fill_from(pool.ranked())
    if filled:
        notes.append(
            f"Added {len(filled)} card(s) from the candidate pool to fill out the deck's roles: "
            f"{', '.join(filled[:10])}{'...' if len(filled) > 10 else ''}."
        )

    if nonlands and average_mv(nonlands) > max_curve:
        notes.append(
            f"The spells' average mana value is {average_mv(nonlands):.2f}, above the "
            f"{max_curve:.1f} this bracket wants - consider swapping a few expensive cards for cheaper ones."
        )

    # Lands: the LLM's nonbasic picks (or the best-ranked ones if it chose none),
    # leaving at least one basic per color for fetch effects; basics fill the rest.
    max_nonbasic = max(0, land_target - len(colors))
    if not lands:
        lands = [c for c in pool.ranked("land") if c.key not in seen][
            : min(_nonbasic_land_allowance(identity, land_target), max_nonbasic)
        ]
    lands = lands[:max_nonbasic]
    basics_needed = land_target - len(lands)
    shortfall = nonland_target - len(nonlands)
    if shortfall > 0:
        basics_needed += shortfall
        notes.append(f"The candidate pool ran short; added {shortfall} extra basic land(s).")
    if skipped_gc:
        notes.append(
            f"Skipped {skipped_gc} game-changer pick(s) beyond the bracket limit of {gamechanger_limit}."
        )
    if skipped_rules and rules is not None:
        notes.append(
            f"Skipped pick(s) over the {rules.name} bracket's limits: {', '.join(skipped_rules)}."
        )

    deck = [_to_deck_card(card) for card in nonlands + lands]
    for deck_card in deck:
        deck_card.count = copies.get(deck_card.name.lower(), 1)
    if copies:
        notes.append(
            "Running multiple copies: "
            + ", ".join(f"{n} {card.name}" for card in nonlands if (n := copies.get(card.key, 1)) > 1)
            + "."
        )
    deck.extend(_even_basics(colors, basics_needed))
    return deck


_TOKEN_MAKER_RE = re.compile(r"\bcreate\b[^.]*?(?:\d+/\d+|creature tok)", re.I)


# "Sacrifice a creature: ..." (Viscera Seer, Ashnod's Altar): what turns a death-drain
# payoff like Zulaport Cutthroat into a finisher.
_SAC_OUTLET_RE = re.compile(
    r"\bsacrifice (?:a|an|another|one or more|any number of) (?:other )?(?:nontoken )?"
    r"(?:creature|token|artifact or creature|creature or artifact)s?(?: you control)?[^.:]{0,20}:",
    re.I,
)
SAC_OUTLETS_NEEDED = 2


@dataclass(frozen=True)
class _DeckFeed:
    """What the deck gives its finishers: a board, sacrifice outlets, colors."""

    board: int
    outlets: int
    colors: int


def _deck_feed(cards: list[PoolCard], copies: dict[str, int], colors: int) -> _DeckFeed:
    return _DeckFeed(
        board=_board_size(cards, copies),
        outlets=sum(1 for c in cards if _SAC_OUTLET_RE.search(oracle_text(c.data))),
        colors=colors,
    )


def _board_size(cards: list[PoolCard], copies: dict[str, int]) -> int:
    """Creatures plus creature-token makers: how wide a board the deck can build."""
    return sum(
        copies.get(c.key, 1)
        for c in cards
        if "Creature" in c.type_line or _TOKEN_MAKER_RE.search(oracle_text(c.data))
    )


def _finisher_fits(card: PoolCard, feed: _DeckFeed) -> bool:
    """Whether a finisher can work with what the rest of the deck provides."""
    needs = finisher_needs(oracle_text(card.data))
    if needs == "needs a wide board":
        return feed.board >= CREATURE_DECK
    if needs == "needs a sacrifice engine":
        return feed.outlets >= SAC_OUTLETS_NEEDED and feed.board >= CREATURE_DECK
    if needs == "needs heavy devotion":
        return feed.colors <= 2
    return True


def _scale_roles_for_copies(targets: dict[str, int], nonland: int, extra: int) -> dict[str, int]:
    """Shrink role targets in proportion to the slots extra copies take (to at least 60%)."""
    scale = (nonland - extra) / nonland if nonland else 1.0
    scaled = dict(targets)
    for role in FILL_ROLES:
        target = targets.get(role, 0)
        scaled[role] = max(-(-target * 6 // 10), round(target * scale))
    scaled["theme"] = nonland - extra - sum(scaled[r] for r in FILL_ROLES)
    return scaled


_PICK_COUNT_RE = re.compile(r"^\s*#?(\d+)\s*[x\u00d7*]\s*(\d+)\s*$", re.I)


def _parse_pick(ref: Any) -> tuple[Any, int]:
    """A pick and its copy count: 12, "#12", "12x8" or {"card": 12, "count": 8}."""
    if isinstance(ref, dict):
        card = next((ref[k] for k in ("card", "id", "number", "pick", "name") if k in ref), None)
        try:
            count = int(ref.get("count") or ref.get("copies") or 1)
        except (TypeError, ValueError):
            count = 1
        return card, max(1, count)
    if isinstance(ref, str):
        match = _PICK_COUNT_RE.match(ref)
        if match:
            return int(match.group(1)), max(1, int(match.group(2)))
    return ref, 1


def _keep_with_roles(picks: list[PoolCard], targets: dict[str, int], slots: int) -> set[str]:
    """Choose which of too many picks to keep, protecting each role's target count.

    LLMs tend to list theme cards first and ramp/removal last, so simply cutting from
    the end strips the deck's interaction. Instead, for each role take picks (in the
    model's order) until that role's target is met, then fill the remaining slots with
    the highest-priority remaining picks.
    """
    kept: list[PoolCard] = []
    counts: Counter = Counter()
    for role in FILL_ROLES:
        for card in picks:
            if counts[role] >= targets.get(role, 0) or len(kept) >= slots:
                break
            if role in card.jobs and card not in kept:
                kept.append(card)
                counts.update(card.jobs)
    # The model's own exploration picks (recent releases, deep cuts) come next.
    explore = [c for c in picks if EXPLORE_TAGS & c.tags and c not in kept]
    for card in explore[:EXPLORE_KEEP]:
        if len(kept) >= slots:
            break
        kept.append(card)
    for card in picks:
        if len(kept) >= slots:
            break
        if card not in kept:
            kept.append(card)
    return {card.key for card in kept}


def _to_deck_card(card: PoolCard) -> MagicCard:
    data = card.data
    return MagicCard(
        name=card.name,
        count=1,
        category=card.label,
        scryfall_id=data.get("id"),
        mana_cost=data.get("mana_cost"),
        produced_mana=data.get("produced_mana") or [],
        type_line=data.get("type_line"),
        oracle_text=data.get("oracle_text"),
        price=price_text(data),
        colors=data.get("colors") or [],
        color_identity=data.get("color_identity") or [],
    )


def _even_basics(colors: set[str], count: int) -> list[MagicCard]:
    """Placeholder basics split evenly; ``_balance_basic_lands`` sets the real split."""
    if count <= 0:
        return []
    names = [BASIC_BY_COLOR[c] for c in "WUBRG" if c in colors] or ["Wastes"]
    counts = Counter(names[i % len(names)] for i in range(count))
    return [MagicCard(name=name, count=n, category="Land") for name, n in counts.items()]
