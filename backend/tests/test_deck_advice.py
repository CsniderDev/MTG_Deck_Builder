"""Suggestions for an existing deck: lists of cards to add and cut, the deck unchanged."""
from app.models.schemas import AdviseDeckRequest, MagicCard
from app.services.deck_advice import (
    ADD_COUNT,
    CUT_COUNT,
    CUT_SPARES,
    SCRYFALL_PAGE,
    mana_advice,
    merge_deck,
    rank_cuts,
    search_query,
)
from app.services.deck_builder import DeckBuilder
from app.services.scryfall import ScryfallError


def _card(name, type_line="Creature - Elf", oracle="", price="1.00", ci=("G",), legal="legal", produced=()):
    return {
        "name": name,
        "type_line": type_line,
        "oracle_text": oracle,
        "legalities": {"commander": legal},
        "prices": {"usd": price},
        "color_identity": list(ci),
        "produced_mana": list(produced),
        "image_uris": {"normal": f"{name}.jpg"},
    }


COMMANDER = _card(
    "Tatyova, Benthic Druid", "Legendary Creature - Merfolk Druid",
    "Landfall - Whenever a land you control enters, you gain 1 life and draw a card.", ci=("G", "U"),
)


def _deck_card(name, count=1, type_line="Creature - Elf", oracle=""):
    return MagicCard(name=name, count=count, type_line=type_line, oracle_text=oracle, price="0.50")


def _deck():
    spells = [_deck_card(f"Deck Spell {i}") for i in range(30)]
    spells.append(_deck_card("Delver of Secrets // Insectile Aberration", type_line="Creature - Human // Creature - Insect"))
    spells.append(_deck_card("Rampant Growth", type_line="Sorcery", oracle="Search your library for a basic land card, put it onto the battlefield tapped, then shuffle."))
    lands = [
        _deck_card("Forest", 18, "Basic Land - Forest"),
        _deck_card("Island", 18, "Basic Land - Island"),
        _deck_card("Simic Guildgate", 1, "Land - Gate", "Simic Guildgate enters tapped.\n{T}: Add {G} or {U}."),
    ]
    return spells + lands


# What Scryfall knows: search results and the model's picks.
SEARCH = [_card(f"Search Card {i}", oracle="Landfall - draw a card.") for i in range(14)]
SEARCH.insert(0, _card("Deck Spell 3"))  # already in the deck
SEARCH.insert(1, _card("Pricey Card", price="80.00"))  # over the per-card cap
SEARCH.insert(2, _card("Off Color", ci=("R",)))
SEARCH.insert(3, _card("Armageddon", "Sorcery", "Destroy all lands."))  # mass land denial at bracket 3
PICKS = {c["name"]: c for c in [_card(f"AI Pick {i}") for i in range(30)] + SEARCH}
DUALS = [
    _card(f"Fixing Land {i}", "Land", "{T}: Add {G} or {U}.", ci=("G", "U"), produced=("G", "U"))
    for i in range(12)
]


class _Scryfall:
    def __init__(self, search=None, error=None):
        self.results = SEARCH if search is None else search
        self.error = error
        self.queries = []

    async def resolve_commander(self, name):
        return COMMANDER

    async def search(self, query, order="edhrec", direction="auto", limit=175):
        self.queries.append(query)
        if query.startswith("t:land"):
            return DUALS
        if self.error:
            raise self.error
        return self.results[:limit]

    async def get_collection(self, names, recover=True):
        return [PICKS[n] for n in names if n in PICKS]


class _LLM:
    enabled = True
    last_failure_reason = None

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def advise_deck(self, **kwargs):
        self.calls.append(kwargs)
        return self.answer


def _builder(llm, scryfall=None):
    builder = DeckBuilder(scryfall or _Scryfall(), object(), llm)

    async def edhrec(name):
        return {"Creatures": [{"name": "Deck Spell 0", "num_decks": 900, "potential_decks": 1000},
                              {"name": "Deck Spell 1", "num_decks": 20, "potential_decks": 1000}]}, []

    builder._fetch_edhrec = edhrec
    return builder


def _answer(**extra):
    return {
        "summary": "A landfall value deck.",
        "scryfall_query": "o:landfall t:creature",
        "query_description": "Creatures with landfall",
        "adds": [{"name": "Search Card 0", "why": "dupe of the search"}, {"name": "Made Up Card", "why": "?"}]
        + [{"name": f"AI Pick {i}", "why": f"pick {i}"} for i in range(30)],
        "cuts": [{"name": "delver of secrets", "why": "off plan"}, {"name": "Forest", "why": "no"},
                 {"name": "Simic Guildgate", "why": "slow"}, {"name": "Deck Spell 5", "why": "weak"}],
        **extra,
    }


def _request(**extra):
    payload = {
        "commander": "Tatyova, Benthic Druid",
        "bracket": 3,
        "prompt": "more landfall",
        "decklist": [c.model_dump() for c in _deck()],
        "budget": 100,
        **extra,
    }
    return AdviseDeckRequest(**payload)


async def test_full_advice_pages_the_search_and_fills_with_checked_ai_picks():
    llm = _LLM(_answer())
    scryfall = _Scryfall()
    result = await _builder(llm, scryfall).advise(_request())
    # The model's terms are scoped to the deck's colors and Commander in code.
    assert scryfall.queries[0] == "(o:landfall t:creature) -t:basic id<=ug f:commander"
    assert result.query.description == "Creatures with landfall"
    # Deck cards, over-budget ($25 cap on a $100 budget), off-color and land denial are out.
    names = [a.card.name for a in result.scryfall_adds]
    assert names == [f"Search Card {i}" for i in range(SCRYFALL_PAGE)]
    assert result.query.total == 14 and result.query.next_offset == SCRYFALL_PAGE
    assert result.query.status == "ok"
    # AI picks fill the rest; the search's own card and made-up names are dropped.
    ai = [a.card.name for a in result.ai_adds]
    assert ai == [f"AI Pick {i}" for i in range(ADD_COUNT - SCRYFALL_PAGE)]
    assert result.ai_adds[0].reason == "pick 0" and result.ai_adds[0].source == "ai"
    assert llm.calls[0]["cut_count"] == CUT_COUNT + CUT_SPARES
    # Cuts: the model's first (deck spelling, no lands), then the least played.
    cuts = [c.card.name for c in result.cuts]
    assert cuts[:2] == ["Delver of Secrets // Insectile Aberration", "Deck Spell 5"]
    assert "Forest" not in cuts and "Simic Guildgate" not in cuts
    assert len(cuts) == 32  # every nonland card (the list holds up to CUT_COUNT + CUT_SPARES)
    assert cuts.index("Deck Spell 1") < cuts.index("Deck Spell 0")  # 2% played goes before 90%
    assert result.cuts[-1].card.name == "Deck Spell 0" and result.cuts[-1].played == "edh 90%"
    assert result.summary == "A landfall value deck."
    assert len(result.decklist) == len(_deck()) and not result.mana_adds


async def test_a_search_with_few_results_lets_the_ai_fill_the_gap():
    llm = _LLM(_answer())
    result = await _builder(llm, _Scryfall(search=SEARCH[:7])).advise(_request())
    assert len(result.scryfall_adds) == 3
    assert result.query.status == "few" and "Only 3" in result.query.message
    assert len(result.ai_adds) == ADD_COUNT - 3


async def test_no_matches_and_unsafe_searches_are_reported():
    result = await _builder(_LLM(_answer()), _Scryfall(search=[])).advise(_request())
    assert result.query.status == "none" and "No cards" in result.query.message
    assert len(result.ai_adds) == ADD_COUNT

    unsafe = await _builder(_LLM(_answer(scryfall_query="(o:landfall")), _Scryfall()).advise(_request())
    assert unsafe.query.status == "invalid" and unsafe.query.full_query == ""
    assert len(unsafe.ai_adds) == ADD_COUNT

    broken = await _builder(_LLM(_answer()), _Scryfall(error=ScryfallError("bad syntax"))).advise(_request())
    assert broken.query.status == "invalid" and "bad syntax" in broken.query.message


async def test_more_keeps_the_search_and_skips_cuts():
    llm = _LLM({"adds": [{"name": f"AI Pick {i}", "why": ""} for i in range(30)]})
    scryfall = _Scryfall()
    result = await _builder(llm, scryfall).advise(
        _request(mode="more", query="o:landfall t:creature", query_description="Creatures with landfall",
                 query_offset=10, exclude=["AI Pick 0", "AI Pick 1", "Search Card 11"])
    )
    assert llm.calls[0]["write_query"] is False and llm.calls[0]["cut_count"] == 0
    # The next page, minus a card already shown; offsets count the same eligible list.
    assert [a.card.name for a in result.scryfall_adds] == ["Search Card 10", "Search Card 12", "Search Card 13"]
    assert result.query.next_offset is None and result.query.offset == 10
    assert [a.card.name for a in result.ai_adds][:2] == ["AI Pick 2", "AI Pick 3"]
    assert not result.cuts and not result.decklist

    done = await _builder(_LLM({"adds": []}), _Scryfall()).advise(
        _request(mode="more", query="o:landfall t:creature", query_offset=20)
    )
    assert done.query.status == "exhausted"


async def test_alter_sends_the_old_search_and_the_change():
    llm = _LLM(_answer(scryfall_query="o:landfall t:enchantment", query_description="Landfall enchantments"))
    await _builder(llm).advise(
        _request(mode="alter", query="o:landfall t:creature", query_description="Creatures with landfall",
                 alteration="enchantments instead")
    )
    call = llm.calls[0]
    assert call["write_query"] is True and call["alteration"] == "enchantments instead"
    assert call["previous_query"] == "o:landfall t:creature"


async def test_mana_base_lists_come_from_code():
    result = await _builder(_LLM(_answer())).advise(_request(optimize_mana_base=True))
    cut = {c.card.name: c.card.count for c in result.mana_cuts}
    assert cut["Simic Guildgate"] == 1
    # 36 basics in two colors: down to 16 at most, limited by the 12 fixing lands found.
    assert sum(cut.values()) == len(result.mana_adds) == 12
    assert all(a.card.name.startswith("Fixing Land") for a in result.mana_adds)
    assert all(a.card.image_uris and a.card.image_uris.normal for a in result.mana_adds)
    assert "always enters tapped" in next(c.reason for c in result.mana_cuts if c.card.name == "Simic Guildgate").lower()


def test_search_query_drops_scope_terms_and_refuses_broken_searches():
    assert search_query("o:draw", {"U"}) == ("o:draw", "(o:draw) -t:basic id<=u f:commander")
    # Models add the deck's colors or format despite the prompt; those terms are removed.
    assert search_query("o:draw id:wubrg", {"U"})[0] == "o:draw"
    assert search_query("o:landfall o:token (t:creature OR t:enchantment) id<=gu", {"G", "U"})[0] == (
        "o:landfall o:token (t:creature OR t:enchantment)"
    )
    assert search_query("(f:modern OR legal:commander) kw:flying", {"U"})[0] == "kw:flying"
    assert search_query("(o:draw", {"U"}) == ("", "")
    assert search_query("id<=gu f:commander", {"U"}) == ("", "")


def test_merge_deck_adds_copies_and_drops_commanders():
    merged = merge_deck(
        [MagicCard(name="Forest", count=3), MagicCard(name="forest", count=2), MagicCard(name="Tatyova, Benthic Druid")],
        {"tatyova, benthic druid"},
    )
    assert [(c.name, c.count) for c in merged] == [("Forest", 5)]


def test_rank_cuts_without_edhrec_data():
    deck = [_deck_card("A"), _deck_card("B", oracle="Draw a card.")]
    cuts = rank_cuts([], deck, {}, "Tatyova")
    assert [c.card.name for c in cuts] == ["A", "B"]  # no job goes first
    assert "least-proven" in cuts[0].reason and "none of the deck's core jobs" in cuts[0].reason


def test_cards_that_cant_stay_are_cut_first_and_proven_staples_last():
    deck = [
        _deck_card("Sol Ring", type_line="Artifact"),
        _deck_card("Misspeled Card", type_line=None),
        MagicCard(name="Lightning Bolt", type_line="Instant", color_identity=["R"]),
        _deck_card("Weak Card"),
        _deck_card("Hullbreacher"),
    ]
    shares = {"sol ring": 0.67, "weak card": 0.05}
    cuts = rank_cuts(
        [("Sol Ring", "generic"), ("Weak Card", "slow")], deck, shares, "Tatyova",
        identity={"G", "U"}, banned={"hullbreacher"},
    )
    names = [c.card.name for c in cuts]
    assert names[:3] == ["Misspeled Card", "Lightning Bolt", "Hullbreacher"]
    assert "spelling" in cuts[0].reason and "color identity" in cuts[1].reason and "Banned" in cuts[2].reason
    assert names[3] == "Weak Card" and names[-1] == "Sol Ring"


def test_landfall_decks_keep_their_fetch_lands():
    wilds = _deck_card(
        "Evolving Wilds", type_line="Land",
        oracle="{T}, Sacrifice Evolving Wilds: Search your library for a basic land card, put it onto the battlefield tapped, then shuffle.",
    )
    gate = _deck_card("Simic Guildgate", type_line="Land - Gate", oracle="Simic Guildgate enters tapped.\n{T}: Add {G} or {U}.")
    verge = _deck_card(
        "Krosan Verge", type_line="Land",
        oracle="Krosan Verge enters tapped.\n{T}: Add {C}.\n{2}, {T}, Sacrifice Krosan Verge: Search your library for a Forest card and a Plains card, put them onto the battlefield tapped, then shuffle.",
    )
    deck = [wilds, verge, gate, _deck_card("Forest", 8, "Basic Land - Forest"), _deck_card("Island", 8, "Basic Land - Island")]
    plain, _, _ = mana_advice(deck, DUALS, {"G", "U"}, 3)
    landfall, _, _ = mana_advice(deck, DUALS, {"G", "U"}, 3, landfall=True)
    assert {"Evolving Wilds", "Simic Guildgate"} <= {c.card.name for c in plain}
    assert not {"Evolving Wilds", "Krosan Verge"} & {c.card.name for c in landfall}
    assert "Simic Guildgate" in {c.card.name for c in landfall}


def test_mono_color_mana_advice_only_notes():
    deck = [_deck_card("Forest", 36, "Basic Land - Forest"), _deck_card("Spell", 63)]
    cuts, adds, notes = mana_advice(deck, DUALS, {"G"}, 3)
    assert not cuts and not adds and any("One color" in n for n in notes)
