"""EDHREC theme pages, web research, multi-copy cards and revisions that must change the deck."""
import httpx
import pytest
import respx

from app.models.schemas import BuildDeckRequest, DeckPlan, MagicCard, RevampDeckRequest
from app.services.card_pool import (
    _parse_pick,
    assemble_deck,
    build_card_pool,
    render_pool,
    render_revision_candidates,
)
from app.services.concept_sources import match_edhrec_themes, research_entries
from app.services.deck_builder import DeckBuilder
from app.services.edhrec import EDHRecClient, theme_to_slug
from app.services.swaps import _apply_listed_swaps, _resolve_removed_names, _revision_feedback
from tests.test_deck_builder import _own_deck, _PricedScryfall, _StubEDHRec, _StubLLM, _StubScryfall
from tests.test_llm import _service_with_fake

BAYLEN = {"name": "Baylen, the Haymaker", "color_identity": ["R", "G", "W"]}
HARE_TEXT = "When this enters, create a 1/1 Rabbit. A deck can have any number of cards named Hare Apparent."
THEMES = [
    {"name": "Tokens", "slug": "tokens", "count": 3260},
    {"name": "Rabbits", "slug": "rabbits", "count": 436},
    {"name": "Combo", "slug": "combo", "count": 332},
    {"name": "Hare Apparent", "slug": "hare-apparent", "count": 163},
    {"name": "Energy", "slug": "energy", "count": 12},
]


def _card(name, oracle="Does a thing.", type_line="Creature - Rabbit", identity=("R",), rank=100):
    return {
        "name": name,
        "type_line": type_line,
        "oracle_text": oracle,
        "mana_cost": "{1}{R}",
        "legalities": {"commander": "legal"},
        "color_identity": list(identity),
        "edhrec_rank": rank,
    }


class _Scryfall:
    """Collection lookups from a fixed catalog; searches find nothing."""

    def __init__(self, cards):
        self.cards = {c["name"].lower(): c for c in cards}

    async def search(self, query, order="edhrec", direction="auto", limit=175):
        return []

    async def get_collection(self, names, count=True, **_):
        return [self.cards[n.lower()] for n in names if n.lower() in self.cards]


# --- EDHREC client --------------------------------------------------------------


def test_theme_to_slug():
    assert theme_to_slug("+1/+1 Counters") == "plus-1-plus-1-counters"
    assert theme_to_slug("Hare Apparent") == "hare-apparent"


def test_extract_themes_sorted_by_decks():
    page = {"panels": {"taglinks": [{"value": "Energy", "slug": "energy", "count": 12}, {"value": "Tokens", "slug": "tokens", "count": 300}]}}
    assert [t["slug"] for t in EDHRecClient.extract_themes(page)] == ["tokens", "energy"]


@pytest.mark.asyncio
async def test_theme_and_tag_pages_skip_commander_groups():
    theme_page = {"container": {"json_dict": {"cardlists": [{"header": "Creatures", "cardviews": [{"name": "Hare Apparent", "num_decks": 150, "potential_decks": 163, "lift": 3.2}]}]}}}
    tag_page = {
        "container": {
            "json_dict": {
                "cardlists": [
                    {"header": "Top Commanders", "tag": "topcommanders", "cardviews": [{"name": "Some Commander"}]},
                    {"header": "Creatures", "tag": "creatures", "cardviews": [{"name": "Tag Gem"}]},
                ]
            }
        }
    }
    with respx.mock(base_url="https://json.edhrec.com") as router:
        router.get("/pages/commanders/baylen-the-haymaker/hare-apparent.json").mock(return_value=httpx.Response(200, json=theme_page))
        router.get("/pages/tags/hare-apparent.json").mock(return_value=httpx.Response(200, json=tag_page))
        client = EDHRecClient()
        try:
            theme = EDHRecClient.extract_recommendations(await client.commander_theme_page("Baylen, the Haymaker", "hare-apparent"))
            tag = EDHRecClient.extract_recommendations(await client.tag_page("hare-apparent"))
        finally:
            await client.aclose()
    assert theme["Creatures"][0]["lift"] == 3.2
    assert list(tag) == ["Creatures"]


# --- concept -> EDHREC themes, research cleanup ------------------------------------


def test_concept_wording_picks_the_matching_edhrec_theme():
    assert match_edhrec_themes("Baylen going wide with hare apparents", THEMES) == ["hare-apparent"]
    assert match_edhrec_themes("Kenrith built around energy counters", THEMES) == ["energy"]
    assert match_edhrec_themes("rabbit tribal tokens", THEMES) == ["rabbits", "tokens"]


def test_plan_picks_come_first_and_unknown_or_generic_themes_are_ignored():
    assert match_edhrec_themes("hare apparent", THEMES, ["combo", "made-up"]) == ["combo", "hare-apparent"]
    assert match_edhrec_themes("a combo deck", THEMES) == []  # too generic to infer from wording


def test_research_entries_are_cleaned_and_deduplicated():
    raw = {"cards": [{"name": " Hare  Apparent ", "why": "core"}, "hare apparent", "Rabbit Response", {"bad": 1}, 7]}
    assert research_entries(raw) == [
        {"name": "Hare Apparent", "why": "core"},
        {"name": "Rabbit Response", "why": ""},
    ]
    assert research_entries(None) == []


# --- card pool --------------------------------------------------------------------------


async def _baylen_pool():
    cards = [
        _card("Hare Apparent", HARE_TEXT),
        _card("Common Card"),
        _card("Tag Gem", rank=9000),
        _card("Tag Staple", rank=50),
        _card("Tag Land", "Add {R}.", "Land"),
        _card("Web Find", "Whenever a Rabbit enters, draw a card."),
        _card("Off Color", identity=("B",)),
    ]
    return await build_card_pool(
        _Scryfall(cards),
        [BAYLEN],
        {"Creatures": [{"name": "Common Card", "num_decks": 50, "potential_decks": 100}]},
        [],
        set(),
        set(),
        3,
        theme_recommendations={"Creatures": [{"name": "Hare Apparent", "num_decks": 150, "potential_decks": 163}]},
        tag_recommendations={
            "Creatures": [{"name": "Tag Gem"}, {"name": "Tag Staple"}, {"name": "Common Card"}, {"name": "Off Color"}],
            "Lands": [{"name": "Tag Land"}],
        },
        researched=[{"name": "Web Find", "why": "Draws off every Rabbit"}, {"name": "Made Up Card", "why": ""}],
    )


@pytest.mark.asyncio
async def test_pool_uses_theme_pages_tag_pages_and_research():
    pool = await _baylen_pool()
    hare, common, gem, find = (pool.get(n) for n in ("Hare Apparent", "Common Card", "Tag Gem", "Web Find"))
    assert "theme" in hare.roles and round(hare.theme_inclusion, 2) == 0.92 and hare.max_copies > 1
    assert "gem" in gem.tags and "gem" not in common.tags  # common is on the commander's own page
    assert "gem" not in pool.get("Tag Staple").tags  # popular everywhere, so not a hidden gem
    assert pool.get("Tag Land") is None  # mana bases come from the commander's page
    assert pool.get("Off Color") is None
    assert "researched" in find.tags and find.note == "Draws off every Rabbit"
    assert pool.rejected["research: not found"] == 1
    assert hare.score() > common.score()  # the theme page outranks the general page

    text = render_pool(pool)
    assert "theme 92%" in text and "any number" in text and "edh 50%" in text
    assert "found for this concept: Draws off every Rabbit" in text


@pytest.mark.asyncio
async def test_assembly_runs_copies_of_an_any_number_card():
    pool = await _baylen_pool()
    for i in range(60):
        pool.add(_card(f"Filler {i}", type_line="Sorcery"), role="theme")
    targets = {"lands": 36, "ramp": 0, "draw": 0, "removal": 0, "wipe": 0, "theme": 63}
    filler = [pool.get(f"Filler {i}").id for i in range(60)]
    notes = []
    deck = assemble_deck(pool, {"theme": [{"card": pool.get("Hare Apparent").id, "count": 15}] + filler}, targets, 99, {"R"}, 3, notes)
    counts = {c.name: c.count for c in deck}
    assert counts["Hare Apparent"] == 15
    assert sum(c.count for c in deck) == 99
    assert any("15 Hare Apparent" in n for n in notes)


def test_extra_copies_shrink_role_targets_too():
    from app.services.card_pool import _scale_roles_for_copies

    targets = {"lands": 36, "ramp": 10, "draw": 8, "removal": 8, "wipe": 2, "theme": 35}
    scaled = _scale_roles_for_copies(targets, 63, 20)
    assert (scaled["ramp"], scaled["draw"], scaled["removal"], scaled["wipe"]) == (7, 5, 5, 2)
    assert scaled["theme"] == 24 and sum(scaled[r] for r in ("ramp", "draw", "removal", "wipe", "theme")) == 43


def test_parse_pick_forms():
    assert _parse_pick(12) == (12, 1)
    assert _parse_pick("12x8") == (12, 8)
    assert _parse_pick({"card": 3, "count": "4"}) == (3, 4)
    assert _parse_pick("#5") == ("#5", 1)


@pytest.mark.asyncio
async def test_revision_candidates_cover_roles_and_edhrec_not_just_the_theme():
    pool = await _baylen_pool()
    pool.add(_card("Big Ramp", type_line="Sorcery"), role="ramp")
    pool.add(_card("Staple"), role="synergy", tag="edhrec").num_decks = 40
    text = render_revision_candidates(pool, {"Web Find"})
    assert "## On-theme" in text and "## Ramp" in text and "Big Ramp" in text
    assert "## Proven with this commander (EDHREC)" in text and "Staple" in text
    assert text.count("Common Card") == 1  # shown once, in its first section
    assert "Web Find" not in text  # already in the deck


# --- applying swaps -------------------------------------------------------------------


def test_removed_names_are_matched_to_the_decks_spelling():
    previous = [{"name": "Delver of Secrets // Insectile Aberration", "count": 1}, {"name": "Urza's Saga", "count": 1}]
    result = _resolve_removed_names(
        {"substitutions": [{"removed": ["delver of secrets"], "added": ["A"]}, {"removed": [{"name": "Urza’s Saga"}], "added": [{"name": "B"}]}]},
        previous,
    )
    assert [s["removed"][0]["name"] for s in result["substitutions"]] == [
        "Delver of Secrets // Insectile Aberration",
        "Urza's Saga",
    ]
    assert result["substitutions"][0]["added"] == [{"name": "A", "count": 1}]


def test_multi_copy_cards_can_be_added_again():
    previous = [{"name": "Hare Apparent", "count": 5}, {"name": "Card A", "count": 1}, {"name": "Forest", "count": 93}]
    swap = {"substitutions": [{"removed": [{"name": "Card A"}], "added": [{"name": "Hare Apparent", "count": 1}]}], "decklist": [dict(c) for c in previous]}
    applied = _apply_listed_swaps(swap, previous, 99, multi_copy={"hare apparent"})
    counts = {e["name"]: e["count"] for e in applied["decklist"]}
    assert counts["Hare Apparent"] == 6 and "Card A" not in counts

    blocked = _apply_listed_swaps({**swap, "decklist": [dict(c) for c in previous]}, previous, 99)
    assert {e["name"]: e["count"] for e in blocked["decklist"]}["Hare Apparent"] == 5


def test_revision_feedback_explains_what_went_wrong():
    previous = [{"name": "Card A", "count": 1}]
    original = {"substitutions": [{"removed": [{"name": "Not Here"}], "added": [{"name": "X"}]}]}
    text = _revision_feedback(original, {"decklist": previous, "notes": ["Evened out 1 swap."]}, previous, wanted=3)
    assert "Not Here" in text and "Evened out 1 swap." in text and "Only 0 card(s) changed" in text
    assert "no swaps" in _revision_feedback({}, {"decklist": previous}, previous)


# --- deck builder: research, EDHREC themes, retries --------------------------------------


class _ThemeEDHRec(_StubEDHRec):
    async def commander_page(self, name):
        return {"panels": {"taglinks": [{"value": "Energy", "slug": "energy", "count": 12}]}, "container": {"json_dict": {"cardlists": []}}}

    async def commander_theme_page(self, name, slug):
        self.theme_slug = slug
        return {"container": {"json_dict": {"cardlists": [{"header": "Creatures", "cardviews": [{"name": "Card 75", "num_decks": 9, "potential_decks": 10}]}]}}}

    async def tag_page(self, slug):
        return {"container": {"json_dict": {"cardlists": [{"header": "Creatures", "cardviews": [{"name": "Card 76"}]}]}}}


class _ResearchLLM(_StubLLM):
    async def research_cards(self, **kwargs):
        self.research_kwargs = kwargs
        return {"cards": [{"name": "Card 77", "why": "energy payoff"}]}


@pytest.mark.asyncio
async def test_build_uses_the_concepts_edhrec_theme_and_web_research():
    edhrec = _ThemeEDHRec()
    llm = _ResearchLLM(payload={"decklist": [{"name": "Card 75"}, {"name": "Card 77"}], "explanation": "x"})
    result = await DeckBuilder(_StubScryfall(), edhrec, llm).build(
        BuildDeckRequest(commander="Atraxa", bracket=3, prompt="an energy deck")
    )
    assert edhrec.theme_slug == "energy"
    assert llm.research_kwargs["concept"] == "an energy deck"
    assert {"Card 75", "Card 77"} <= {c.name for c in result.decklist}
    assert result.plan.edhrec_themes == ["energy"] and result.plan.research_cards == ["Card 77"]
    assert any("built around: Energy" in n for n in result.notes)
    assert any("Web research suggested 1 card(s)" in n for n in result.notes)


class _RetryLLM(_StubLLM):
    """First answer removes a card the deck doesn't have; the retry gets it right."""

    def __init__(self):
        super().__init__(payload={})
        self.calls = []

    async def revamp_deck(self, **kwargs):
        self.calls.append(kwargs)
        removed = "Not In Deck" if len(self.calls) == 1 else "Deck Card 3"
        return {"explanation": "x", "substitutions": [{"removed": [{"name": removed}], "added": [{"name": "Card 70"}], "explanation": "y"}]}


@pytest.mark.asyncio
async def test_revamp_that_changes_nothing_is_retried_with_feedback():
    llm = _RetryLLM()
    result = await DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm).revamp(
        RevampDeckRequest(commander="Atraxa", bracket=3, previous_decklist=_own_deck(), change_request="swap in Card 70",
                          plan=DeckPlan(strategy="Artifacts."))
    )
    assert len(llm.calls) == 2
    assert "Not In Deck" in llm.calls[1]["feedback"]
    names = {c.name for c in result.decklist}
    assert "Card 70" in names and "Deck Card 3" not in names
    assert any("retried" in n for n in result.notes)


@pytest.mark.asyncio
async def test_revamp_prompt_offers_role_and_edhrec_candidates():
    llm = _RetryLLM()
    await DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm).revamp(
        RevampDeckRequest(commander="Atraxa", bracket=3, previous_decklist=_own_deck(), change_request="more ramp")
    )
    candidates = llm.calls[0]["theme_candidates"]
    assert "## Ramp" in candidates
    assert "Sol Ring" in candidates  # from the commander's EDHREC page


@pytest.mark.asyncio
async def test_research_uses_the_providers_web_search(monkeypatch):
    svc = _service_with_fake(monkeypatch, [])

    class _Researcher:
        name, label, model = "fake", "Fake", "m"

        async def generate_json_text(self, prompt):
            raise AssertionError("research must use web search")

        async def generate_research_text(self, prompt):
            self.prompt = prompt
            return 'Here you go: {"cards": [{"name": "Aetherworks Marvel", "why": "energy"}]}'

        def is_retryable(self, exc):
            return False

    svc._provider = _Researcher()
    result = await svc.research_cards(commander={"name": "Kenrith", "color_identity": ["W", "U", "B", "R", "G"]}, concept="energy")
    assert result["cards"][0]["name"] == "Aetherworks Marvel"
    assert "Deck concept: energy" in svc._provider.prompt


def test_revamp_prompt_puts_the_change_request_first(monkeypatch):
    import asyncio

    svc = _service_with_fake(monkeypatch, ['{"substitutions": []}'])
    captured = {}

    async def fake_generate(prompt, research=False):
        captured["prompt"] = prompt
        return {"substitutions": []}

    svc._generate_json = fake_generate
    asyncio.run(
        svc.revamp_deck(
            commander={"name": "Baylen"}, bracket=3, bracket_description="Clash", user_prompt="hares",
            previous_decklist=[{"name": "Card A", "count": 1}], change_request="make it more cohesive",
            plan_strategy="Go wide.", feedback="- You returned no swaps.",
        )
    )
    prompt = captured["prompt"]
    assert prompt.index("USER'S CHANGE REQUEST") < prompt.index("Deck's game plan")
    assert "more cohesive" in prompt and "8-15 swaps" in prompt
    assert "DID NOT CHANGE THE DECK" in prompt and "request_analysis" in prompt


def test_swap_target_for_vague_and_group_requests():
    from app.services.revision_rules import _swap_target

    assert _swap_target("cut Sol Ring", ["Sol Ring"]) == 1
    assert _swap_target("make the deck more cohesive", []) == 8
    assert _swap_target("swap the generic ramp for token cards", []) == 5
    assert _swap_target("cut A and B", ["A", "B"]) == 2
    assert _swap_target("more removal", [], planner={"change": "none", "swap_target": 5}) == 5
    assert _swap_target("switch to elves", [], direction={"swap_target": 25}) == 25


@pytest.mark.asyncio
async def test_current_cards_carry_their_edhrec_play_share():
    from app.services.card_pool import with_play_shares
    from app.services.llm import _compact_decklist_for_prompt

    pool = await _baylen_pool()
    entries = with_play_shares([{"name": "Hare Apparent", "count": 18}, {"name": "Unknown", "count": 1}], pool)
    compact = _compact_decklist_for_prompt(entries)
    assert compact[0]["played"] == "theme 92%" and "played" not in compact[1]
