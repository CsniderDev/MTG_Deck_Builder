"""Revisions keep the deck's roles; precon upgrades get ~20 swaps and a bracket 3-4 mana base."""
import asyncio

from app.models.schemas import MagicCard, RevampDeckRequest
from app.services.card_pool import CardPool
from app.services.revision_rules import UPGRADE_SWAP_TARGET, _is_upgrade, _swap_target
from app.services.revision_upgrades import (
    always_enters_tapped,
    is_slow_land,
    mana_base_swaps,
    role_floor_swaps,
    upgrade_lands,
)

ROCK = "{T}: Add {C}."
DRAW = "Draw two cards."
KILL = "Destroy target creature."
TARGETS = {"ramp": 3, "draw": 2, "removal": 2, "wipe": 0, "protection": 0, "finisher": 0}


def _spell(name, text="Does a thing.", type_line="Sorcery", count=1):
    return MagicCard(name=name, oracle_text=text, type_line=type_line, count=count)


def _pool_card(name, text, type_line="Artifact", rank=100, theme=False):
    return {
        "name": name,
        "oracle_text": text,
        "type_line": type_line,
        "mana_cost": "{2}",
        "legalities": {"commander": "legal"},
        "color_identity": [],
        "edhrec_rank": rank,
    }


def _pool():
    pool = CardPool()
    for i in range(5):
        pool.add(_pool_card(f"Rock {i}", ROCK, rank=10 + i), role="ramp")
        pool.add(_pool_card(f"Kill {i}", KILL, "Instant", rank=20 + i), role="removal")
        pool.add(_pool_card(f"Draw {i}", DRAW, "Sorcery", rank=30 + i), role="draw")
    pool.add(_pool_card("Wrath", "Destroy all creatures.", "Sorcery", rank=1), role="wipe")
    pool.add(_pool_card("One-Sided", "Destroy all creatures you don't control.", "Sorcery", rank=900), role="wipe")
    return pool


def _deck(ramp=3, draw=2, removal=2, filler=10):
    deck = [_spell(f"My Rock {i}", ROCK, "Artifact") for i in range(ramp)]
    deck += [_spell(f"My Draw {i}", DRAW) for i in range(draw)]
    deck += [_spell(f"My Kill {i}", KILL, "Instant") for i in range(removal)]
    deck += [_spell(f"Filler {i}") for i in range(filler)]
    return deck + [MagicCard(name="Forest", count=36, type_line="Basic Land - Forest")]


def _swaps(deck, previous, fill=False, request="", protected=frozenset(), targets=TARGETS):
    notes = []
    swaps = role_floor_swaps(
        deck, previous, targets, _pool().cards, set(), set(protected),
        fill_to_target=fill, change_request=request, max_price=None, notes=notes,
    )
    return swaps, notes


# --- upgrade requests -----------------------------------------------------------------------


def test_upgrade_requests_are_deck_level_and_bracket_three_plus():
    assert _is_upgrade("Upgrade this precon to bracket 4", 4)
    assert _is_upgrade("make it a bracket 3 deck", 3)
    assert _is_upgrade("power up my deck", 3)
    assert not _is_upgrade("upgrade Sol Ring to Mana Crypt", 4)  # one card, not the deck
    assert not _is_upgrade("upgrade this precon", 2)  # bracket 2 stays casual
    assert _swap_target("upgrade this precon", [], upgrade=True) == UPGRADE_SWAP_TARGET == 20
    assert _swap_target("make it more cohesive", []) == 8


def test_upgrade_reaches_the_model_with_a_twenty_swap_target():
    from tests.test_deck_builder import _StubEDHRec, _StubLLM, _StubScryfall
    from app.services.deck_builder import DeckBuilder

    seen = {}

    class _Capture(_StubLLM):
        async def revamp_deck(self, **kwargs):
            seen.update(kwargs)
            return {"substitutions": [], "explanation": "ok"}

    previous = [MagicCard(name=f"Card {i}", count=1) for i in range(63)] + [MagicCard(name="Plains", count=36)]
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _Capture({}))
    asyncio.run(builder.revamp(RevampDeckRequest(
        commander="Atraxa", bracket=4, previous_decklist=previous,
        change_request="Upgrade this precon to bracket 4",
    )))
    assert seen["upgrade"] is True and seen["swap_target"] >= 20


def test_upgrade_prompt_asks_for_nonland_swaps_and_leaves_lands_to_the_server(monkeypatch):
    from tests.test_deck_roles import _prompt_of

    prompt = _prompt_of(
        monkeypatch,
        lambda svc: svc.revamp_deck(
            commander={"name": "Atraxa"}, bracket=4, bracket_description="High-Power", user_prompt="",
            previous_decklist=[{"name": "Sol Ring", "count": 1}], change_request="upgrade this precon",
            swap_target=20, upgrade=True,
        ),
    )
    assert "UPGRADE TO BRACKET 4" in prompt and "at least 20 NONLAND swaps" in prompt
    assert "Do NOT swap lands" in prompt


# --- roles ----------------------------------------------------------------------------------


def test_a_revision_that_cut_removal_gets_it_back():
    previous = _deck(removal=2)
    deck = _deck(removal=1)  # the model swapped a removal spell for a theme card
    swaps, notes = _swaps(deck, previous)
    assert len(swaps) == 1
    swap = swaps[0]
    assert swap.added[0].name.startswith("Kill ") and swap.removed[0].name.startswith("Filler ")
    assert "Keeps the deck's removal at 2 (it was at 1)" in swap.explanation
    assert sum(1 for c in deck if c.oracle_text == KILL or c.name.startswith("Kill ")) == 2
    assert any("Kept the deck's ramp, card draw and interaction" in n for n in notes)


def test_an_ordinary_revision_does_not_fill_roles_the_deck_never_had():
    previous = _deck(ramp=1)
    deck = _deck(ramp=1)
    assert _swaps(deck, previous)[0] == []  # floor = what it had
    # An upgrade (or quality request) brings every role up to the bracket's target.
    swaps, _ = _swaps(deck, previous, fill=True)
    assert [s.added[0].name for s in swaps] == ["Rock 0", "Rock 1"]


def test_role_floors_never_cut_needed_jobs_protected_cards_or_roles_the_request_names():
    previous = _deck(ramp=3, draw=2, removal=2, filler=1)
    deck = _deck(ramp=2, draw=2, removal=2, filler=1)
    # The only non-role card is protected (the user restored it): nothing can be cut.
    swaps, notes = _swaps(deck, previous, protected={"Filler 0"})
    assert swaps == [] and any("ramp 2/3" in n for n in notes)
    # "Cut some ramp" decides the ramp count itself.
    assert _swaps(_deck(ramp=2), _deck(ramp=3), request="cut some of the ramp")[0] == []


def test_creature_decks_only_get_one_sided_wipes():
    targets = {**TARGETS, "wipe": 1}
    previous = _deck() + [_spell(f"Bear {i}", type_line="Creature - Bear") for i in range(25)]
    deck = [c.model_copy() for c in previous]
    swaps, _ = _swaps(deck, previous, fill=True, targets=targets)
    assert [s.added[0].name for s in swaps] == ["One-Sided"]


# --- mana base ------------------------------------------------------------------------------

GUILDGATE = "This land enters tapped.\n{T}: Add {B} or {G}."
GAINLAND = "This land enters tapped.\nWhen this land enters, you gain 1 life.\n{T}: Add {B} or {G}."
WILDS = "{T}, Sacrifice this land: Search your library for a basic land card, put it onto the battlefield tapped, then shuffle."
SHOCK = "({T}: Add {B} or {G}.)\nAs this land enters, you may pay 2 life. If you don't, it enters tapped."
CHECK = "This land enters tapped unless you control a Swamp or a Forest.\n{T}: Add {B} or {G}."
PASSAGE = (
    "{T}, Sacrifice this land: Search your library for a basic land card, put it onto the battlefield "
    "tapped, then shuffle. Then if you control four or more lands, untap that land."
)


def _land(name, text, colors, type_line="Land", price="5.00"):
    return {
        "name": name, "oracle_text": text, "type_line": type_line, "produced_mana": colors,
        "color_identity": [c for c in colors if c in "WUBRG"], "legalities": {"commander": "legal"},
        "prices": {"usd": price},
    }


def test_lands_that_always_enter_tapped():
    assert always_enters_tapped(GUILDGATE) and always_enters_tapped(GAINLAND) and always_enters_tapped(WILDS)
    assert not always_enters_tapped(SHOCK) and not always_enters_tapped(CHECK)
    assert not always_enters_tapped(PASSAGE)
    triome = MagicCard(name="Zagoth Triome", type_line="Land - Swamp Forest Island", oracle_text="This land enters tapped.")
    assert not is_slow_land(triome)  # fetchable, three colors: worth it
    assert is_slow_land(MagicCard(name="Golgari Guildgate", type_line="Land - Gate", oracle_text=GUILDGATE))


def test_upgrade_lands_are_untapped_duals_in_the_deck_colors():
    results = [
        _land("Overgrown Tomb", SHOCK, ["B", "G"], "Land - Swamp Forest"),
        _land("Woodland Cemetery", CHECK, ["B", "G"]),
        _land("Golgari Guildgate", GUILDGATE, ["B", "G"], "Land - Gate"),
        _land("Sacred Foundry", SHOCK, ["R", "W"], "Land - Mountain Plains"),
        _land("Reliquary Tower", "You have no maximum hand size.\n{T}: Add {C}.", ["C"]),
        _land("Expensive Dual", CHECK, ["B", "G"], price="90.00"),
    ]
    names = [d["name"] for d in upgrade_lands(results, {"B", "G"}, {"woodland cemetery"}, max_price=20.0)]
    assert names == ["Overgrown Tomb"]


def test_mana_base_swaps_replace_tapped_lands_with_matching_colors():
    deck = [
        MagicCard(name="Golgari Guildgate", type_line="Land - Gate", oracle_text=GUILDGATE, produced_mana=["B", "G"]),
        MagicCard(name="Jungle Hollow", type_line="Land", oracle_text=GAINLAND, produced_mana=["B", "G"]),
        MagicCard(name="Kept Gate", type_line="Land - Gate", oracle_text=GUILDGATE, produced_mana=["B", "G"]),
        MagicCard(name="Forest", count=30, type_line="Basic Land - Forest"),
    ]
    upgrades = [
        _land("Command Tower", "{T}: Add one mana of any color in your commander's color identity.", ["W", "U", "B", "R", "G"]),
        _land("Overgrown Tomb", SHOCK, ["B", "G"], "Land - Swamp Forest"),
    ]
    notes = []
    swaps = mana_base_swaps(deck, upgrades, {"B", "G"}, {"Kept Gate"}, 4, notes)
    pairs = [(s.removed[0].name, s.added[0].name) for s in swaps]
    assert pairs == [("Golgari Guildgate", "Command Tower"), ("Jungle Hollow", "Overgrown Tomb")]
    assert all(s.added[0].category == "Land" for s in swaps)
    assert "always enters tapped" in swaps[0].explanation
    assert any("Upgraded the mana base for bracket 4: replaced 2 land(s)" in n for n in notes)
    assert any("Still entering tapped" in n and "Kept Gate" in n for n in notes)
    assert sum(1 for c in deck if c.name in {"Command Tower", "Overgrown Tomb"}) == 2
    # Mono-colored decks keep their lands.
    assert mana_base_swaps(deck, upgrades, {"G"}, set(), 4, []) == []


# --- the build's other rules on revisions ---------------------------------------------------


def test_role_search_tags_do_not_override_rules_text():
    pool = CardPool()
    path = pool.add(
        _pool_card(
            "Path to Exile",
            "Exile target creature. Its controller may search their library for a basic land card, "
            "put that card onto the battlefield tapped, then shuffle.",
            "Instant",
        ),
        role="ramp",  # Scryfall's otag:ramp includes it
    )
    assert path.jobs == {"removal"}
    odd = pool.add(_pool_card("Odd Wording", "Something the patterns miss."), role="ramp")
    assert odd.jobs == {"ramp"}  # no job in the text: the search's role stands


HOOF = (
    "When this creature enters, creatures you control gain trample and get +X/+X until end of turn, "
    "where X is the number of creatures you control."
)


def test_revision_swap_that_adds_an_unpowered_finisher_is_undone():
    from app.models.schemas import DeckSubstitution
    from app.services.revision_upgrades import undo_unpowered_finishers

    previous = _deck()
    deck = [c.model_copy() for c in previous]
    hoof = _spell("Craterhoof Behemoth", HOOF, "Creature - Beast")
    deck[deck.index(next(c for c in deck if c.name == "Filler 0"))] = hoof
    subs = [
        DeckSubstitution(removed=[MagicCard(name="Filler 0")], added=[MagicCard(name="Craterhoof Behemoth")], explanation="win"),
        DeckSubstitution(removed=[MagicCard(name="Filler 1")], added=[MagicCard(name="Filler 1b")], explanation="other"),
    ]
    notes = []
    kept = undo_unpowered_finishers(deck, subs, previous, set(), 1, "", notes)
    assert [s.explanation for s in kept] == ["other"]
    names = {c.name for c in deck}
    assert "Craterhoof Behemoth" not in names and "Filler 0" in names
    assert any("Craterhoof Behemoth (0 creatures and creature-token makers (25+ needed); kept Filler 0)" in n for n in notes)
    # Asked for by name, or on-theme: it stays.
    deck2 = [c.model_copy() for c in previous]
    deck2[deck2.index(next(c for c in deck2 if c.name == "Filler 0"))] = hoof
    assert len(undo_unpowered_finishers(deck2, subs, previous, set(), 1, "add Craterhoof Behemoth", [])) == 2
    assert len(undo_unpowered_finishers(deck2, subs, previous, {"craterhoof behemoth"}, 1, "", [])) == 2


def test_role_refill_never_cuts_game_changers_and_prefers_expensive_cuts():
    previous = _deck(removal=2, filler=0) + [
        _spell("Orcish Bowmasters", "Flash. Whenever an opponent draws a card except the first one they draw in each of their draw steps, amass Orcs 1.", "Creature - Orc"),
        MagicCard(name="Cheap Filler", oracle_text="Does a thing.", type_line="Sorcery", mana_cost="{B}"),
        MagicCard(name="Clunky Filler", oracle_text="Does a thing.", type_line="Sorcery", mana_cost="{5}{B}{B}"),
    ]
    deck = [c for c in previous if c.name != "My Kill 1"] + [_spell("New Theme Card")]
    # Bowmasters has no play data and no core job, but it's a Game Changer; of the two
    # fillers, the 7-mana one goes.
    swaps2 = role_floor_swaps(
        [c.model_copy() for c in deck], previous, TARGETS, _pool().cards, set(), {"New Theme Card"},
        fill_to_target=False, change_request="", max_price=None, notes=[], strong={"orcish bowmasters"},
    )
    assert [s.removed[0].name for s in swaps2] == ["Clunky Filler"]


def test_a_server_fix_of_a_card_the_model_just_added_merges_into_its_swap():
    from app.models.schemas import DeckSubstitution
    from app.services.revision_upgrades import merge_chained_swaps

    model = [DeckSubstitution(removed=[MagicCard(name="Boros Guildgate")], added=[MagicCard(name="Temple of Triumph")], explanation="Better land.")]
    server = [
        DeckSubstitution(removed=[MagicCard(name="Temple of Triumph")], added=[MagicCard(name="Sacred Foundry")], explanation="Temple of Triumph enters tapped; Sacred Foundry doesn't."),
        DeckSubstitution(removed=[MagicCard(name="Scoured Barrens")], added=[MagicCard(name="Godless Shrine")], explanation="Untapped."),
    ]
    merged = merge_chained_swaps(model, server)
    assert [(s.removed[0].name, s.added[0].name) for s in merged] == [
        ("Boros Guildgate", "Sacred Foundry"),
        ("Scoured Barrens", "Godless Shrine"),
    ]
    # The server's reason, about the card that actually left the deck.
    assert merged[0].explanation == "Boros Guildgate enters tapped; Sacred Foundry doesn't."


def test_mana_value_of_a_double_faced_decklist_card():
    from app.models.schemas import MagicCardFace
    from app.services.deck_roles import mana_value

    faces = [MagicCardFace(name="Wear"), MagicCardFace(name="Tear")]
    # Faces carry no cost (it used to crash on them); the entry's own cost is the front face's.
    assert mana_value(MagicCard(name="Wear // Tear", card_faces=faces)) == 0
    assert mana_value(MagicCard(name="Wear // Tear", mana_cost="{1}{R} // {W}", card_faces=faces)) == 2


# --- basics to duals ------------------------------------------------------------------------


def _basics_deck(plains=10, swamps=8, extra=()):
    return [
        MagicCard(name="Plains", count=plains, type_line="Basic Land - Plains"),
        MagicCard(name="Swamp", count=swamps, type_line="Basic Land - Swamp"),
        *extra,
    ]


def _duals(n):
    return [_land(f"Dual {i}", SHOCK, ["W", "B"], "Land - Plains Swamp") for i in range(n)]


def _mardu_basics(each=9, extra=()):
    return [
        MagicCard(name="Plains", count=each, type_line="Basic Land - Plains"),
        MagicCard(name="Swamp", count=each, type_line="Basic Land - Swamp"),
        MagicCard(name="Mountain", count=each, type_line="Basic Land - Mountain"),
        *extra,
    ]


def _mardu_duals(n):
    return [_land(f"Mardu Dual {i}", SHOCK, ["W", "B", "R"][:2] if i % 2 else ["B", "R"]) for i in range(n)]


def test_three_color_decks_come_down_to_about_three_of_each_basic():
    from app.services.revision_upgrades import MAX_BASICS, basics_to_duals

    deck = _mardu_basics(each=9)  # a precon-style 27 basics
    notes = []
    swaps = basics_to_duals(deck, _mardu_duals(30), {"W", "B", "R"}, 3, notes)
    counts = {c.name: c.count for c in deck if c.name in {"Plains", "Swamp", "Mountain"}}
    assert sum(counts.values()) == MAX_BASICS[3] == 9 and len(swaps) == 18
    assert all(n == 3 for n in counts.values())  # the most plentiful basic goes first
    assert sum(c.count for c in deck) == 27  # land count unchanged
    assert any("a 3-color deck runs about 9 basics at most; this one now has 9" in n for n in notes)


def test_basic_cap_by_colors_and_none_for_mono_color():
    from app.services.revision_upgrades import basics_to_duals, max_basics

    assert [max_basics(n) for n in (1, 2, 3, 4, 5)] == [None, 16, 9, 7, 5]
    deck = _basics_deck(plains=10, swamps=8)
    assert len(basics_to_duals(deck, _duals(20), {"W", "B"}, 3, [])) == 2  # 18 -> 16
    assert basics_to_duals(_basics_deck(), _duals(5), {"W"}, 4, []) == []


def test_basic_conversion_keeps_basics_for_ramp_that_fetches_them():
    from app.services.revision_upgrades import basics_to_duals

    cultivate = "Search your library for up to two basic land cards, reveal those cards, put one onto the battlefield tapped and the other into your hand."
    ramp = [_spell(f"Cultivate {i}", cultivate) for i in range(8)]
    deck = _mardu_basics(each=6, extra=ramp)
    basics_to_duals(deck, _mardu_duals(30), {"W", "B", "R"}, 3, [])
    left = sum(c.count for c in deck if c.name in {"Plains", "Swamp", "Mountain"})
    assert left == 11  # 8 basic searchers + 3 colors stay basic, above the cap of 9


def test_basic_conversion_stops_when_no_duals_are_left():
    from app.services.revision_upgrades import basics_to_duals

    deck = _mardu_basics(each=9)
    assert len(basics_to_duals(deck, _mardu_duals(4), {"W", "B", "R"}, 3, [])) == 4


def test_basic_conversion_prefers_a_dual_that_makes_the_basics_color_and_drops_empty_basics():
    from app.services.revision_upgrades import basics_to_duals

    deck = _basics_deck(plains=3, swamps=10)
    upgrades = [_land("Boros Thing", SHOCK, ["R", "W"]), _land("Orzhov Thing", SHOCK, ["W", "B"])]
    swaps = basics_to_duals(deck, upgrades, {"W", "B", "R"}, 4, [])
    assert [(s.removed[0].name, s.added[0].name) for s in swaps][0] == ("Swamp", "Orzhov Thing")
    one = [MagicCard(name="Plains", count=3, type_line="Basic Land - Plains"), MagicCard(name="Swamp", count=3, type_line="Basic Land - Swamp")]
    basics_to_duals(one, _duals(5), {"W", "B"}, 4, [])
    assert all(c.count > 0 for c in one)


def test_reconcile_shows_the_basic_that_actually_left():
    from app.models.schemas import DeckSubstitution
    from app.services.swaps import _reconcile_substitutions

    previous = [{"name": "Plains", "count": 5}, {"name": "Swamp", "count": 5}]
    # Plains became a dual, then balancing turned a Swamp into a Plains.
    final = [MagicCard(name="Plains", count=5), MagicCard(name="Swamp", count=4), MagicCard(name="Godless Shrine")]
    subs = [DeckSubstitution(removed=[MagicCard(name="Plains")], added=[MagicCard(name="Godless Shrine")], explanation="dual")]
    shown = _reconcile_substitutions(subs, previous, final)
    assert [(s.removed[0].name, s.added[0].name) for s in shown] == [("Swamp", "Godless Shrine")]


def test_basic_conversion_explains_the_colors_not_which_basic():
    from app.services.revision_upgrades import basics_to_duals

    swaps = basics_to_duals(_basics_deck(plains=10, swamps=10), _duals(1), {"W", "B"}, 4, [])
    assert swaps[0].explanation == (
        "Mana base for bracket 4: Dual 0 takes a basic land's place and makes white or "
        "black, so the deck finds its colors on time."
    )


def test_selection_prompt_states_the_basic_cap(monkeypatch):
    from app.services.card_pool import clamp_targets
    from tests.test_deck_roles import _prompt_of

    def prompt(ci, bracket):
        return _prompt_of(
            monkeypatch,
            lambda svc: svc.select_cards(
                commander={"name": "Caesar", "color_identity": list(ci)}, bracket=bracket,
                bracket_description="", user_prompt="tokens", plan={},
                targets=clamp_targets(None, 99, bracket=bracket), pool_text="#1 Card", deck_size=99,
            ),
        )

    assert "a 3-color deck runs at most about 9 basics, so pick about 28 nonbasic lands of the 37" in prompt("WBR", 3)
    assert "at most about" not in prompt("G", 3) and "at most about" not in prompt("WBR", 1)


def test_utility_lands_that_enter_tapped_are_kept():
    memorial = MagicCard(
        name="Memorial to Glory", type_line="Land",
        oracle_text="This land enters tapped.\n{T}: Add {W}.\n{3}{W}, {T}, Sacrifice this land: Create two 1/1 white Soldier creature tokens.",
    )
    temple = MagicCard(name="Temple of Malice", type_line="Land", oracle_text="This land enters tapped.\nWhen this land enters, scry 1.\n{T}: Add {B} or {R}.")
    thriving = MagicCard(
        name="Thriving Bluff", type_line="Land",
        oracle_text="This land enters tapped. As it enters, choose a color other than red.\n{T}: Add {R} or one mana of the chosen color.",
    )
    assert not is_slow_land(memorial)
    assert is_slow_land(temple) and is_slow_land(thriving)
