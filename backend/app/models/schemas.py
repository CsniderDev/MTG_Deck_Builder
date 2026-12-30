from typing import Literal, Optional
from pydantic import BaseModel, Field

from ..constants import BRACKET_RULES, describe_bracket

BracketLevel = Literal[1, 2, 3, 4, 5]

# Shown in the UI and given to the LLM; generated from the bracket rules in constants.py.
BRACKET_DESCRIPTIONS: dict[int, str] = {bracket: describe_bracket(bracket) for bracket in BRACKET_RULES}


class ScryfallImageUris(BaseModel):
    small: Optional[str] = None
    normal: Optional[str] = None
    large: Optional[str] = None
    png: Optional[str] = None
    art_crop: Optional[str] = None
    border_crop: Optional[str] = None


class MagicCardFace(BaseModel):
    name: str
    image_uris: Optional[ScryfallImageUris] = None
    type_line: Optional[str] = None
    oracle_text: Optional[str] = None


class MagicCard(BaseModel):
    name: str
    count: int = 1
    category: Optional[str] = None
    scryfall_id: Optional[str] = None
    mana_cost: Optional[str] = None
    produced_mana: list[str] = Field(default_factory=list)
    type_line: Optional[str] = None
    oracle_text: Optional[str] = None
    price: Optional[str] = None
    colors: list[str] = Field(default_factory=list)
    color_identity: list[str] = Field(default_factory=list)
    image_uris: Optional[ScryfallImageUris] = None
    card_faces: list[MagicCardFace] = Field(default_factory=list)


class DeckSubstitution(BaseModel):
    removed: list[MagicCard] = Field(default_factory=list)
    added: list[MagicCard] = Field(default_factory=list)
    explanation: str = ""


class SuggestCommandersRequest(BaseModel):
    """A deck idea without a commander: the server suggests commanders that fit it."""

    prompt: str = Field(..., min_length=1, max_length=4000)
    bracket: BracketLevel = 2
    # The whole deck's budget (USD); commanders that alone cost too much are skipped.
    budget: Optional[float] = Field(default=None, gt=0, le=100000)
    # Commanders already shown, for "show me different ones".
    exclude: list[str] = Field(default_factory=list, max_length=40)
    banned_list: list[str] = Field(default_factory=list, max_length=500)
    turnstile_token: Optional[str] = Field(default=None, max_length=4000)


class CommanderSuggestion(BaseModel):
    card: MagicCard
    # Why this commander fits the idea, from the model.
    reason: str = ""


class SuggestCommandersResponse(BaseModel):
    suggestions: list[CommanderSuggestion]


class BuildDeckRequest(BaseModel):
    commander: str = Field(..., min_length=1, max_length=200)
    secondary_commander: Optional[str] = Field(default=None, max_length=200)
    bracket: BracketLevel
    prompt: str = Field(default="", max_length=4000)
    # The budget box: what the whole deck may cost (USD), commanders and basics included.
    # Overrides a budget written in the prompt; empty keeps that behaviour.
    budget: Optional[float] = Field(default=None, gt=0, le=100000)
    gamechangers: list[str] = Field(default_factory=list, max_length=500)
    banned_list: list[str] = Field(default_factory=list, max_length=500)
    turnstile_token: Optional[str] = Field(default=None, max_length=4000)


class DeckPlan(BaseModel):
    """A deck's core game plan, kept across revisions so revamps stay on theme."""

    strategy: str = Field(default="", max_length=2000)
    # Up to 6: a plan's own searches plus those of a subtheme added in a revision.
    theme_queries: list[str] = Field(default_factory=list, max_length=6)
    # The deck concept as revised by later requests (a new subtheme or game plan);
    # empty means the original build prompt still describes the deck.
    concept: str = Field(default="", max_length=2000)
    # Hard cap on the 99's total price (USD), read from the concept or a change request.
    budget: Optional[float] = Field(default=None, ge=0, le=100000)
    # Scryfall searches for themes the concept rules out (kept out of candidate pools).
    avoid_queries: list[str] = Field(default_factory=list, max_length=4)
    # Cards the user restored by reverting a swap: revisions must keep them unless a
    # change request names them explicitly.
    kept_cards: list[str] = Field(default_factory=list, max_length=200)
    # Cards taken out by a revision or by reverting the swap that added them: later
    # revisions must not add them back unless a change request names them.
    cut_cards: list[str] = Field(default_factory=list, max_length=300)
    # EDHREC theme slugs that match the concept (e.g. "energy", "hare-apparent"); their
    # pages seed the candidate pool for builds and revisions.
    edhrec_themes: list[str] = Field(default_factory=list, max_length=4)
    # Real cards the LLM's web research found for the concept, offered again in revisions
    # without repeating the search.
    research_cards: list[str] = Field(default_factory=list, max_length=60)


class RevampDeckRequest(BaseModel):
    commander: str = Field(..., min_length=1, max_length=200)
    secondary_commander: Optional[str] = Field(default=None, max_length=200)
    bracket: BracketLevel
    prompt: str = Field(default="", max_length=4000)
    gamechangers: list[str] = Field(default_factory=list, max_length=500)
    banned_list: list[str] = Field(default_factory=list, max_length=500)
    previous_version: int = 1
    previous_decklist: list[MagicCard] = Field(..., max_length=300)
    change_request: str = Field(..., min_length=1, max_length=4000)
    # Cards the user picked to cut in the deck view; they are cut like "cut X" in
    # the change request (names not in the deck are ignored).
    selected_cuts: list[str] = Field(default_factory=list, max_length=100)
    # The budget box: what the cards this revision ADDS may cost in total (USD), lands
    # included; cutting cards frees up nothing. Empty keeps the deck's own budget rules.
    upgrade_budget: Optional[float] = Field(default=None, gt=0, le=100000)
    turnstile_token: Optional[str] = Field(default=None, max_length=4000)
    # The plan returned with the deck being revised; omitted for imported decks, in
    # which case the revision infers one and returns it.
    plan: Optional[DeckPlan] = None


class AdviseDeckRequest(BaseModel):
    """An existing deck to suggest changes for: nothing is changed, the server returns
    lists of cards to consider adding and cutting (and, optionally, lands)."""

    commander: str = Field(..., min_length=1, max_length=200)
    secondary_commander: Optional[str] = Field(default=None, max_length=200)
    bracket: BracketLevel
    # What the player wants from the deck; empty asks for general upgrades.
    prompt: str = Field(default="", max_length=4000)
    decklist: list[MagicCard] = Field(..., min_length=1, max_length=300)
    # What the suggested additions may cost in total (USD); one card may use 25% of it.
    budget: Optional[float] = Field(default=None, gt=0, le=100000)
    optimize_mana_base: bool = False
    # "full": first request (query, adds, cuts, lands). "more": the next page of the same
    # Scryfall search plus new AI picks. "alter": a changed search and new AI picks.
    mode: Literal["full", "more", "alter"] = "full"
    # The Scryfall search terms from the previous answer ("more" and "alter").
    query: str = Field(default="", max_length=200)
    query_description: str = Field(default="", max_length=400)
    query_offset: int = Field(default=0, ge=0, le=1000)
    # How to change the search ("alter"), e.g. "only creatures" or "cheaper cards".
    alteration: str = Field(default="", max_length=1000)
    # Cards already suggested or picked: never suggested again.
    exclude: list[str] = Field(default_factory=list, max_length=400)
    gamechangers: list[str] = Field(default_factory=list, max_length=500)
    banned_list: list[str] = Field(default_factory=list, max_length=500)
    turnstile_token: Optional[str] = Field(default=None, max_length=4000)


class AdviceCard(BaseModel):
    """A card to consider adding or cutting, and why."""

    card: MagicCard
    reason: str = ""
    # "ai" (the model's pick), "scryfall" (the search), "edhrec" (a low-play cut), "mana".
    source: Literal["ai", "scryfall", "edhrec", "mana"] = "ai"
    # EDHREC play share with this commander, e.g. "edh 12%" ("" when unknown).
    played: str = ""
    game_changer: bool = False


class AdviceQuery(BaseModel):
    """The Scryfall search behind the "from Scryfall" list."""

    # The search terms the model wrote; the server adds color identity and format.
    query: str = ""
    full_query: str = ""
    description: str = ""
    offset: int = 0
    # Cards the search found that could be suggested (after the deck, banned list,
    # bracket and budget filters).
    total: int = 0
    next_offset: Optional[int] = None
    # ok / few (under a page) / none (nothing matched) / invalid (unreadable or unsafe
    # search) / exhausted (no more pages) / failed (Scryfall error).
    status: Literal["ok", "few", "none", "invalid", "exhausted", "failed"] = "ok"
    message: str = ""


class AdviseDeckResponse(BaseModel):
    mode: Literal["full", "more", "alter"] = "full"
    commander: MagicCard
    secondary_commander: Optional[MagicCard] = None
    bracket: BracketLevel
    # The deck as sent, with Scryfall details (only in "full" answers).
    decklist: list[MagicCard] = Field(default_factory=list)
    # The model's short read of the deck and the request.
    summary: str = ""
    query: AdviceQuery = Field(default_factory=AdviceQuery)
    scryfall_adds: list[AdviceCard] = Field(default_factory=list)
    ai_adds: list[AdviceCard] = Field(default_factory=list)
    # Ranked best cut first; the UI shows the first 20 and more as additions are picked.
    cuts: list[AdviceCard] = Field(default_factory=list)
    mana_cuts: list[AdviceCard] = Field(default_factory=list)
    mana_adds: list[AdviceCard] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    # Deck cards that are Game Changers, and the bracket's cap (None: no cap).
    deck_gamechangers: list[str] = Field(default_factory=list)
    gamechanger_limit: Optional[int] = None


class WinCondition(BaseModel):
    """A card the deck wins with, and why it works in THIS deck."""

    card: str
    # The model's explanation; empty when it was missing or vague.
    how: str = ""
    # The card's own winning rules text, used when there is no usable explanation.
    quote: str = ""
    # What the rest of the deck supplies it, e.g. "14 Sagas".
    fuel: str = ""


class DeckGuide(BaseModel):
    """How to play the finished deck, written for players new to Commander."""

    overview: str = ""
    early_game: str = ""
    mid_game: str = ""
    late_game: str = ""
    opening_hand: str = ""
    # Finishers whose fuel the final deck supplies, each with a checked reason.
    win_conditions: list[WinCondition] = Field(default_factory=list)
    source: Literal["llm", "heuristic"] = "heuristic"


class DeckResponse(BaseModel):
    version: int
    commander: MagicCard
    secondary_commander: Optional[MagicCard] = None
    bracket: BracketLevel
    bracket_description: str
    prompt: str
    decklist: list[MagicCard]
    explanation: str
    notes: list[str] = Field(default_factory=list)
    substitutions: list[DeckSubstitution] = Field(default_factory=list)
    source: Literal["llm", "heuristic"]
    plan: Optional[DeckPlan] = None
    # A play guide for the final deck (overview, early/mid/late game, opening hand).
    guide: Optional[DeckGuide] = None
    # True when this response revised a deck: ``explanation`` then describes the changes
    # and ``guide.overview`` the whole deck.
    revision: bool = False


class AutocompleteResponse(BaseModel):
    suggestions: list[str]


class BannedListResponse(BaseModel):
    banned_list: list[str] = Field(default_factory=list)


class GamechangersResponse(BaseModel):
    gamechangers: list[str] = Field(default_factory=list)


class CommanderCompanionOptionsResponse(BaseModel):
    primary_name: str
    relationship: Optional[str] = None
    secondary_kind: Optional[Literal["commander", "background"]] = None
    options: list[str] = Field(default_factory=list)
