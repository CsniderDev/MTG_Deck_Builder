"""Card roles from rules text, double-duty counting, curve-based land counts and deck-shape prompts."""
import asyncio

from app.models.schemas import MagicCard
from app.services.card_pool import CardPool, _card_line, assemble_deck, clamp_targets, retheme, with_play_shares
from app.services.deck_builder import _role_summary
from app.services.deck_roles import (
    card_jobs,
    commander_jobs,
    credit_commander,
    deck_shape_note,
    default_targets,
    is_one_sided_wipe,
    mana_value,
    recommended_lands,
)
from app.services.llm import _compact_decklist_for_prompt
from tests.test_llm import _service_with_fake

SOLEMN = (
    "When Solemn Simulacrum enters, you may search your library for a basic land card, put that card "
    "onto the battlefield tapped, then shuffle. When Solemn Simulacrum dies, you may draw a card."
)
BAYLEN_TEXT = (
    "Tap two untapped tokens you control: Add one mana of any color. Tap three untapped tokens you "
    "control: Draw a card. Tap four untapped tokens you control: Put three +1/+1 counters on Baylen."
)


def _card(name, oracle="Does a thing.", type_line="Creature - Rabbit", cost="{1}{G}", cmc=None, rank=100):
    data = {
        "name": name,
        "type_line": type_line,
        "oracle_text": oracle,
        "mana_cost": cost,
        "legalities": {"commander": "legal"},
        "color_identity": ["G"],
        "edhrec_rank": rank,
    }
    if cmc is not None:
        data["cmc"] = cmc
    return data


# --- roles from rules text ------------------------------------------------------------------


def test_card_jobs_reads_each_role_from_rules_text():
    assert card_jobs(SOLEMN, "Artifact Creature - Golem") == {"ramp", "draw"}
    assert card_jobs("{T}: Add {C}{C}.", "Artifact") == {"ramp"}
    # An opponent drawing is a trigger, not card draw for you.
    assert card_jobs(
        "Whenever an opponent draws a card, that player may pay {2}. If they don't, you create a Treasure token.",
        "Enchantment",
    ) == {"ramp"}
    assert card_jobs(
        "The owner of target permanent shuffles it into their library, then reveals cards.", "Sorcery"
    ) == {"removal"}
    assert card_jobs("Counter target spell.", "Instant") == {"removal"}
    assert card_jobs("Destroy all nontoken creatures.", "Sorcery") == {"wipe"}
    assert card_jobs(
        "Put two +1/+1 counters on each creature you control. Permanents you control gain hexproof "
        "and indestructible until end of turn.",
        "Instant",
    ) == {"protection"}
    assert card_jobs("Equipped creature has shroud and haste. Equip {0}", "Artifact - Equipment") == {"protection"}
    assert "finisher" in card_jobs(
        "When this enters, creatures you control gain trample and get +X/+X until end of turn.", "Creature"
    )
    assert card_jobs("Whenever another creature you control dies, each opponent loses 1 life.", "Creature") == {
        "finisher"
    }


def test_card_jobs_ignores_lands_and_reminder_text():
    assert card_jobs("{T}: Add {G}.", "Land") == set()
    # Cycling's reminder text mentions drawing, but cycling isn't a draw engine.
    assert card_jobs("Flying\nCycling {2} ({2}, Discard this card: Draw a card.)", "Creature") == set()


def test_one_sided_wipes_are_recognized():
    assert is_one_sided_wipe("Destroy all creatures you don't control.")
    assert not is_one_sided_wipe("Destroy all creatures. They can't be regenerated.")


def test_mana_value_from_cmc_or_cost():
    assert mana_value({"cmc": 4.0}) == 4.0
    assert mana_value({"mana_cost": "{2}{G}{G}"}) == 4
    assert mana_value({"mana_cost": "{X}{R}{R}"}) == 2
    assert mana_value(MagicCard(name="A", mana_cost="{3}{W}")) == 4


# --- targets ----------------------------------------------------------------------------------


def test_recommended_lands_follows_colors_and_curve():
    assert recommended_lands(2, 3.0) == 35  # 28 + 4 + 3
    assert recommended_lands(3, 3.4) == 37  # 28 + 6 + 3.4
    assert recommended_lands(5, 4.0) == 40  # capped
    assert recommended_lands(1, 2.0) == 35  # the app's land floor
    assert recommended_lands(3, 3.4, bracket=4) == 36


def test_commander_that_draws_and_ramps_lowers_those_targets():
    jobs = commander_jobs([{"name": "Baylen", "oracle_text": BAYLEN_TEXT, "type_line": "Legendary Creature"}])
    assert jobs == {"ramp", "draw"}
    targets = clamp_targets(None, 99)
    changed = credit_commander(targets, jobs)
    retheme(targets, 99)
    assert targets["ramp"] == 8 and targets["draw"] == 7
    assert set(changed) == {"ramp", "card draw"}
    assert sum(targets[k] for k in ("ramp", "draw", "removal", "wipe", "protection", "finisher", "theme")) == 62

    # A plan that already lowered draw for the commander isn't lowered again.
    planned = clamp_targets({"draw": 6, "ramp": 10}, 99)
    credit_commander(planned, jobs, baseline=default_targets())
    assert planned["draw"] == 6 and planned["ramp"] == 8


# --- assembly -------------------------------------------------------------------------------


def _role_pool():
    pool = CardPool()
    pool.add(_card("Solemn Simulacrum", SOLEMN, "Artifact Creature - Golem", "{4}"), role="ramp")
    for i in range(6):
        pool.add(_card(f"Rock {i}", "{T}: Add {C}.", "Artifact", "{2}", rank=300 + i), role="ramp")
        pool.add(_card(f"Draw {i}", "Draw two cards.", "Sorcery", "{2}{G}", rank=400 + i), role="draw")
    for i in range(80):
        pool.add(_card(f"Theme {i}", rank=1000 + i), role="theme")
    return pool


def test_double_duty_card_fills_both_roles_and_frees_a_theme_slot():
    pool = _role_pool()
    targets = {"lands": 37, "ramp": 1, "draw": 1, "removal": 0, "wipe": 0, "protection": 0, "finisher": 0, "theme": 60}
    picks = {"ramp": ["Solemn Simulacrum"], "theme": [f"Theme {i}" for i in range(61)]}
    notes = []
    deck = assemble_deck(pool, picks, targets, 99, {"G"}, 0, notes)
    names = {c.name for c in deck}
    assert sum(c.count for c in deck) == 99
    # Solemn covers the one draw slot too: no generic draw card is added, and all 61
    # theme picks stay.
    assert not any(name.startswith("Draw ") for name in names)
    assert all(f"Theme {i}" in names for i in range(61))


def test_filling_roles_prefers_double_duty_cards():
    pool = _role_pool()
    targets = {"lands": 37, "ramp": 1, "draw": 1, "removal": 0, "wipe": 0, "protection": 0, "finisher": 0, "theme": 60}
    deck = assemble_deck(pool, {"theme": [f"Theme {i}" for i in range(55)]}, targets, 99, {"G"}, 0, [])
    names = {c.name for c in deck}
    assert "Solemn Simulacrum" in names


def test_high_curve_picks_raise_the_land_count():
    pool = CardPool()
    for i in range(70):
        pool.add(_card(f"Big {i}", cost="{5}{G}", cmc=6, rank=100 + i), role="theme")
    targets = clamp_targets({"lands": 35}, 99)
    notes = []
    deck = assemble_deck(pool, {"theme": [f"Big {i}" for i in range(64)]}, targets, 99, {"G", "U", "B"}, 0, notes)
    lands = sum(c.count for c in deck if c.category == "Land")
    assert sum(c.count for c in deck) == 99
    assert lands == 40  # 28 + 2x3 + 6 = 40
    assert any("Raised the land count from 35 to 40" in n for n in notes)
    assert any("average mana value" in n and "above" in n for n in notes)


def test_pool_lines_show_double_duty_and_one_sided_wipes():
    pool = CardPool()
    solemn = pool.add(_card("Solemn Simulacrum", SOLEMN, "Artifact Creature - Golem", "{4}"), role="ramp")
    wipe = pool.add(_card("Spare Mine", "Destroy all creatures you don't control.", "Sorcery", "{4}{G}"), role="wipe")
    rock = pool.add(_card("Rock", "{T}: Add {C}.", "Artifact", "{2}"), role="ramp")
    assert "ramp+draw" in _card_line(solemn)
    assert "one-sided" in _card_line(wipe)
    assert "[" not in _card_line(rock)  # a plain ramp card in the Ramp section needs no tag


# --- notes and revisions ------------------------------------------------------------------


def test_deck_shape_note_counts_roles_creatures_and_curve():
    deck = [
        MagicCard(name="Solemn Simulacrum", oracle_text=SOLEMN, type_line="Artifact Creature - Golem", mana_cost="{4}"),
        MagicCard(name="Rock", oracle_text="{T}: Add {C}.", type_line="Artifact", mana_cost="{2}"),
        MagicCard(name="Forest", type_line="Basic Land - Forest", count=36),
    ]
    note = deck_shape_note(deck, {"ramp": 10, "draw": 1, "removal": 0, "wipe": 0, "protection": 0, "finisher": 0})
    assert "ramp 2" in note and "card draw 1" in note
    assert "1 card(s) count for two or more roles" in note
    assert "1 creatures" in note and "average mana value 3.00" in note
    assert "Below target: ramp 2/10" in note


def test_revision_decklist_carries_roles_and_counts():
    pool = _role_pool()
    entries = with_play_shares(
        [
            {"name": "Solemn Simulacrum", "count": 1},
            {"name": "Imported Card", "count": 1, "oracle_text": "Destroy target creature.", "type_line": "Instant"},
        ],
        pool,
    )
    compact = _compact_decklist_for_prompt(entries)
    assert compact[0]["roles"] == "ramp+draw" and compact[1]["roles"] == "removal"
    summary = _role_summary(entries, [{"name": "Plain", "oracle_text": "Trample"}], 3)
    assert summary.startswith("Current counts: ramp 1, card draw 1, removal 1")
    assert "typical for this deck: ramp 10" in summary


def _prompt_of(monkeypatch, call):
    svc = _service_with_fake(monkeypatch, ['{"substitutions": []}'])
    captured = {}

    async def fake_generate(prompt, research=False):
        captured["prompt"] = prompt
        return {}

    svc._generate_json = fake_generate
    asyncio.run(call(svc))
    return captured["prompt"]


def test_selection_prompt_explains_double_duty_finishers_and_curve(monkeypatch):
    targets = clamp_targets(None, 99, bracket=4)
    prompt = _prompt_of(
        monkeypatch,
        lambda svc: svc.select_cards(
            commander={"name": "Baylen"}, bracket=4, bracket_description="High-Power", user_prompt="hares",
            plan={}, targets=targets, pool_text="#1 Card", deck_size=99,
        ),
    )
    assert '"protection": [' in prompt and '"finisher": [' in prompt
    assert "[ramp+draw]" in prompt and "toward EACH" in prompt
    assert "tutors" in prompt and "2.5-3.0" in prompt
    low = _prompt_of(
        monkeypatch,
        lambda svc: svc.select_cards(
            commander={"name": "Baylen"}, bracket=2, bracket_description="Battlecruiser", user_prompt="hares",
            plan={}, targets=clamp_targets(None, 99, bracket=2), pool_text="#1 Card", deck_size=99,
        ),
    )
    assert "not two-card combos" in low and "2.5-3.5" in low


def test_plan_prompt_names_what_the_commander_does(monkeypatch):
    prompt = _prompt_of(
        monkeypatch,
        lambda svc: svc.plan_deck(
            commander={"name": "Baylen", "oracle_text": BAYLEN_TEXT}, bracket=3, bracket_description="Clash",
            user_prompt="hares", commander_jobs={"ramp", "draw"},
        ),
    )
    assert "The commander itself provides ramp, card draw" in prompt
    assert '"protection": <int>' in prompt and "28 + 2 per color" in prompt


def test_revamp_prompt_keeps_roles_when_cutting(monkeypatch):
    prompt = _prompt_of(
        monkeypatch,
        lambda svc: svc.revamp_deck(
            commander={"name": "Baylen"}, bracket=3, bracket_description="Clash", user_prompt="hares",
            previous_decklist=[{"name": "Sol Ring", "count": 1, "roles": "ramp"}],
            change_request="swap the generic ramp for token cards",
            role_summary="Current counts: ramp 9. ",
        ),
    )
    assert "Current counts: ramp 9." in prompt and "on-theme RAMP" in prompt
    assert "roles: ramp" in prompt  # the decklist is sent as one line per card


def test_json_with_bare_pool_numbers_is_repaired():
    from app.services.llm import LLMService

    text = '{"picks": {"ramp": [#250, #17,], "theme": [{"card": #3, "count": 18}]}, "notes": ["keep #1"]}'
    assert LLMService._extract_json(text) == {"picks": {"ramp": [250, 17], "theme": [{"card": 3, "count": 18}]}, "notes": ["keep #1"]}


def test_creature_decks_get_no_symmetric_wipes_from_the_filler():
    pool = CardPool()
    pool.add(_card("Wrath", "Destroy all creatures.", "Sorcery", "{4}", rank=1), role="wipe")
    pool.add(_card("Spare Mine", "Destroy all creatures you don't control.", "Sorcery", "{5}", rank=900), role="wipe")
    for i in range(70):
        pool.add(_card(f"Bunny {i}", rank=1000 + i), role="theme")
    targets = {"lands": 37, "ramp": 0, "draw": 0, "removal": 0, "wipe": 2, "protection": 0, "finisher": 0, "theme": 60}
    deck = assemble_deck(pool, {"theme": [f"Bunny {i}" for i in range(30)]}, targets, 99, {"G"}, 0, [])
    names = {c.name for c in deck}
    assert "Spare Mine" in names and "Wrath" not in names


def test_deck_note_uses_role_targets_scaled_for_extra_copies():
    from app.services.deck_builder import _shape_targets

    deck = [MagicCard(name="Hare Apparent", count=20, type_line="Creature - Rabbit Noble")]
    targets = clamp_targets(None, 99)
    scaled = _shape_targets(deck, targets, 99)
    assert scaled["removal"] < targets["removal"] and scaled["ramp"] < targets["ramp"]
    assert _shape_targets([MagicCard(name="Forest", count=30, type_line="Basic Land")], targets, 99) is targets

# --- finishers that fit the deck --------------------------------------------------------------

HOOF = (
    "Flying, haste, trample. When Craterhoof Behemoth enters, creatures you control gain trample and "
    "get +X/+X until end of turn, where X is the number of creatures you control."
)
ZULAPORT = (
    "Whenever Zulaport Cutthroat or another creature you control dies, each opponent loses 1 life "
    "and you gain 1 life."
)
NARCI = (
    "Whenever you sacrifice an enchantment, draw a card. Whenever the final chapter ability of a Saga "
    "you control resolves, each opponent loses X life and you gain X life, where X is that Saga's mana value."
)
ASCENDANCY = (
    "Whenever one or more +1/+1 counters are put on a creature you control, put that many growth "
    "counters on Simic Ascendancy. At the beginning of your upkeep, if Simic Ascendancy has twenty or "
    "more growth counters on it, you win the game."
)


def test_finisher_fuels_name_what_a_finisher_runs_on():
    from app.services.deck_roles import finisher_fuels, finisher_needs

    def whats(text):
        return [fuel.what for fuel in finisher_fuels(text)]

    assert finisher_needs(HOOF) == "needs a wide board"
    assert whats(ZULAPORT) == ["sacrifice outlets", "creatures and creature-token makers"]
    assert finisher_needs("Whenever you create or sacrifice a token, each opponent loses 1 life.") == (
        "needs a sacrifice engine"
    )
    assert finisher_needs("Each opponent loses X life, where X is your devotion to black.") == "needs heavy devotion"
    # Sacrificing an enchantment is not a creature-sacrifice engine; Narci runs on Sagas.
    assert whats(NARCI) == ["Sagas"]
    assert whats(ASCENDANCY) == ["cards that put +1/+1 counters"]
    assert whats("Whenever you cast an instant or sorcery spell, this deals 1 damage to each opponent.") == [
        "instants and sorceries"
    ]
    # Thassa's Oracle checks devotion for a combo, not as the size of a drain.
    assert whats(
        "When this enters, look at the top X cards of your library, where X is your devotion to blue. "
        "If X is greater than or equal to the number of cards in your library, you win the game."
    ) == []
    assert whats("Each opponent loses X life.") == []


def test_fuel_report_counts_the_deck_and_says_what_is_missing():
    from app.services.deck_roles import COUNTERS, SAGAS, fuel_report

    deck = [("", "Enchantment - Saga", 1)] * 12 + [("Put a +1/+1 counter on target creature.", "Instant", 1)] * 3
    assert fuel_report([SAGAS], deck, 5) == (True, ["12 Sagas"])
    assert fuel_report([COUNTERS], deck, 5) == (False, ["3 cards that put +1/+1 counters (12+ needed)"])


def test_winning_clause_is_the_sentence_that_wins():
    from app.services.deck_roles import winning_clause

    assert winning_clause(NARCI).startswith("Whenever the final chapter ability of a Saga")
    assert winning_clause(ASCENDANCY).endswith("you win the game.")
    assert winning_clause("Draw a card.") == ""


def test_pool_lines_tag_what_a_finisher_needs_and_show_its_text():
    pool = CardPool()
    hoof = pool.add(_card("Craterhoof Behemoth", HOOF, cost="{5}{G}{G}{G}", rank=5), role="finisher")
    line = _card_line(hoof)
    assert "needs a wide board" in line
    assert ":: Flying, haste, trample" in line  # popular, but its text explains the win


def _saga_pool():
    pool = CardPool()
    pool.add(_card("Craterhoof Behemoth", HOOF, cost="{5}{G}{G}{G}", rank=1), role="finisher")
    pool.add(_card("Zulaport Cutthroat", ZULAPORT, cost="{1}{B}", rank=2), role="finisher")
    pool.add(_card("Simic Ascendancy", ASCENDANCY, "Enchantment", "{G}{U}", rank=3), role="finisher")
    pool.add(_card("Exsanguinate", "Each opponent loses X life.", "Sorcery", "{X}{B}{B}", rank=50), role="finisher")
    narci = pool.add(_card("Narci, Fable Singer", NARCI, "Legendary Enchantment Creature", rank=900), role="finisher")
    narci.roles.add("theme")
    for i in range(80):
        pool.add(_card(f"Saga {i}", type_line="Enchantment - Saga", rank=1000 + i), role="theme")
    return pool


_FINISHER_TARGETS = {"lands": 37, "ramp": 0, "draw": 0, "removal": 0, "wipe": 0, "protection": 0, "finisher": 2, "theme": 60}


def test_finisher_fill_skips_finishers_this_deck_cannot_feed():
    picks = {"theme": [f"Saga {i}" for i in range(55)]}  # no creatures at all
    deck = assemble_deck(_saga_pool(), picks, _FINISHER_TARGETS, 99, {"G", "B"}, 0, [])
    names = {c.name for c in deck}
    # The on-theme payoff and the self-contained drain fill the gap; the overrun, the
    # sacrifice payoff and the counters win - the most played - are left out.
    assert {"Narci, Fable Singer", "Exsanguinate"} <= names
    assert not {"Craterhoof Behemoth", "Zulaport Cutthroat", "Simic Ascendancy"} & names


def test_picked_finisher_the_deck_cannot_power_is_replaced():
    picks = {
        "finisher": ["Craterhoof Behemoth", "Simic Ascendancy", "Exsanguinate"],
        "theme": [f"Saga {i}" for i in range(55)],
    }
    notes = []
    deck = assemble_deck(_saga_pool(), picks, _FINISHER_TARGETS, 99, {"G", "B"}, 0, notes)
    names = {c.name for c in deck}
    assert sum(c.count for c in deck) == 99
    assert not {"Craterhoof Behemoth", "Simic Ascendancy"} & names
    assert {"Exsanguinate", "Narci, Fable Singer"} <= names
    note = next(n for n in notes if n.startswith("Left out finisher(s)"))
    assert "Craterhoof Behemoth (needs a wide board - the deck has 0 creatures and creature-token makers (25+ needed))" in note
    assert "Simic Ascendancy (needs +1/+1 counters - the deck has 0 cards that put +1/+1 counters (12+ needed))" in note


def _token_deck(outlets):
    pool = _saga_pool()
    for i in range(25):
        pool.add(_card(f"Maker {i}", "Create two 1/1 green Saproling creature tokens.", "Sorcery", rank=2000 + i), role="theme")
    for i in range(outlets):
        pool.add(_card(f"Altar {i}", "Sacrifice a creature: Add {C}{C}.", "Artifact", "{3}", rank=3000 + i), role="theme")
    picks = {
        "finisher": ["Craterhoof Behemoth", "Zulaport Cutthroat"],
        "theme": [f"Maker {i}" for i in range(25)] + [f"Altar {i}" for i in range(outlets)]
        + [f"Saga {i}" for i in range(40)],
    }
    notes = []
    deck = assemble_deck(pool, picks, _FINISHER_TARGETS, 99, {"G", "B"}, 0, notes)
    return {c.name for c in deck}, notes


def test_token_deck_keeps_its_overrun_and_needs_outlets_for_sacrifice_payoffs():
    names, notes = _token_deck(outlets=0)
    assert "Craterhoof Behemoth" in names  # 25 creature-token makers feed an overrun
    assert "Zulaport Cutthroat" not in names
    assert any("Zulaport Cutthroat (needs a sacrifice engine" in n and "0 sacrifice outlets (2+ needed)" in n for n in notes)
    names, _ = _token_deck(outlets=2)
    assert {"Craterhoof Behemoth", "Zulaport Cutthroat"} <= names


def _deck_card(name, text, type_line="Enchantment", count=1):
    return MagicCard(name=name, oracle_text=text, type_line=type_line, count=count)


def test_win_conditions_need_their_fuel_and_a_concrete_reason():
    from app.services.deck_builder import _win_conditions
    from app.models.schemas import WinCondition

    pool = _saga_pool()
    deck = [
        _deck_card("Narci, Fable Singer", NARCI, "Legendary Enchantment Creature"),
        _deck_card("Simic Ascendancy", ASCENDANCY),
        _deck_card("Exsanguinate", "Each opponent loses X life.", "Sorcery"),
        _deck_card("Torment", "Each opponent loses 3 life.", "Sorcery"),
        _deck_card("Boltwave", "Boltwave deals 3 damage to each opponent.", "Sorcery"),
        _deck_card("Saga", "", "Enchantment - Saga", count=14),
    ]
    raw = [
        {"card": pool.get("Narci, Fable Singer").id, "how": "Each finished Saga drains every opponent."},
        {"card": "Simic Ascendancy", "how": "Proliferate grows it to an alternate win."},
        {"card": "Exsanguinate", "how": "Overwhelms the table with a massive drain."},
        {"card": 9999, "how": "Unknown pool number."},
        {"card": "Boltwave", "how": "Burns everyone out."},
        "junk",
    ]
    wins, notes = _win_conditions(raw, pool, deck, colors=3)
    assert wins == [
        WinCondition(card="Narci, Fable Singer", how="Each finished Saga drains every opponent.", fuel="14 Sagas"),
        # A vague reason is replaced by the card's own rules text.
        WinCondition(card="Exsanguinate", quote="Each opponent loses X life."),
    ]  # 3 damage once (Torment, Boltwave) doesn't win a 40-life game, even when the model says so
    # Simic Ascendancy has no +1/+1 counter cards to feed it: not called a win condition.
    assert notes == [
        "Not counted as win conditions - the deck doesn't supply what they need: "
        "Simic Ascendancy (0 cards that put +1/+1 counters (12+ needed))."
    ]
    assert _win_conditions(None, pool, [_deck_card("Saga", "", "Enchantment - Saga")], 3) == ([], [])


def test_win_condition_text_is_cleaned_up():
    from app.services.deck_guide import find_win_conditions

    deck = [
        _deck_card(
            "Tinybones, Pocket Nuisance", "Whenever a player discards a card, each opponent loses 1 life.", "Legendary Creature"
        ),
        _deck_card(
            "Comet Storm",
            "Choose one or more\n\u2022 Comet Storm deals X damage to each opponent.",
            "Instant",
        ),
    ]
    reasons = {"tinybones, pocket nuisance": "tinybones, Pocket Nuisance deals direct damage each turn"}
    wins, _ = find_win_conditions(deck, 3, reasons)
    # The card's name is the heading, so a reason that starts with it reads "It ...".
    assert wins[0].how == "It deals direct damage each turn."
    # Modal bullets are dropped from quoted rules text.
    assert wins[1].quote == "Comet Storm deals X damage to each opponent."


def test_only_damage_that_can_end_a_40_life_game_is_a_finisher():
    from app.services.deck_roles import finishes_games

    chip = [
        "Boltwave deals 3 damage to each opponent.",
        "Draw two cards. If the discarded card wasn't a land card, Grab the Prize deals 2 damage to each opponent.",
        "{T}: Add {G}.\nWhenever you tap Zhur-Taa Druid for mana, it deals 1 damage to each opponent.",
        "At the beginning of your precombat main phase, exile target card from a graveyard. If it was a land "
        "card, add {R} or {G}. Otherwise, you gain 2 life and Klothys deals 2 damage to each opponent.",
        "Choose three. You may choose the same mode more than once.\n\u2022 Fiery Confluence deals 2 damage to each opponent.",
        "Creatures you control get +1/+0 until end of turn.",
        "At the beginning of your upkeep, this creature deals 1 damage to each opponent. You gain life equal "
        "to the damage dealt this way.",
    ]
    wins = [
        "Each opponent loses X life. You gain life equal to the life lost this way.",
        "{1}{B}{G}, Sacrifice another creature: Each opponent loses life equal to the sacrificed creature's power.",
        "Whenever Zulaport Cutthroat or another creature you control dies, each opponent loses 1 life.",
        "Whenever a creature you control enters, Impact Tremors deals 1 damage to each opponent.",
        "Whenever you cast an instant or sorcery spell, Guttersnipe deals 2 damage to each opponent.",
        "Whenever enchanted creature is dealt damage, it deals that much damage to each opponent.",
        "Each opponent loses 10 life.",
        "Creatures you control get +3/+3 and gain trample until end of turn.",
        "If X is greater than or equal to the number of cards in your library, you win the game.",
    ]
    assert [text for text in chip if finishes_games(text)] == []
    assert [text for text in wins if not finishes_games(text)] == []


def test_vague_game_plan_gets_the_real_win():
    from app.services.deck_builder import _concrete_strategy

    vague = (
        "Chain Sagas with Tom Bombadil and proliferate. It wins by overwhelming opponents through a "
        "relentless cascade of chapter triggers."
    )
    names = ["Narci, Fable Singer", "Exsanguinate"]
    good = "Narci drains each opponent whenever a Saga finishes, and Exsanguinate ends the game."
    assert _concrete_strategy(vague, good, names) == (
        "Chain Sagas with Tom Bombadil and proliferate. " + good
    )
    # A vague or unrelated summary is replaced by the win conditions' names.
    assert _concrete_strategy(vague, "It crushes everyone.", names) == (
        "Chain Sagas with Tom Bombadil and proliferate. It wins with Narci, Fable Singer and "
        "Exsanguinate (see How this deck wins)."
    )
    concrete = "Chain Sagas. Narci drains the table as they finish."
    assert _concrete_strategy(concrete, good, names) == concrete
    assert _concrete_strategy(vague, good, []) == vague


def test_prompts_ask_for_finishers_that_fit_the_plan(monkeypatch):
    select = _prompt_of(
        monkeypatch,
        lambda svc: svc.select_cards(
            commander={"name": "Tom Bombadil"}, bracket=3, bracket_description="Clash", user_prompt="sagas",
            plan={}, targets=clamp_targets(None, 99, bracket=3), pool_text="#1 Card", deck_size=99,
        ),
    )
    assert '"win_conditions"' in select and '"win_summary"' in select
    assert "win THROUGH this deck's plan" in select and "[needs a wide board]" in select
    assert "No vague words" in select
    plan = _prompt_of(
        monkeypatch,
        lambda svc: svc.plan_deck(
            commander={"name": "Tom Bombadil"}, bracket=3, bracket_description="Clash", user_prompt="sagas",
        ),
    )
    assert "concretely how the deck wins" in plan and "Never describe the win" in plan
    revamp = _prompt_of(
        monkeypatch,
        lambda svc: svc.revamp_deck(
            commander={"name": "Tom Bombadil"}, bracket=3, bracket_description="Clash", user_prompt="sagas",
            previous_decklist=[{"name": "Sol Ring", "count": 1}], change_request="add finishers",
        ),
    )
    assert "a finisher must win through this deck's plan" in revamp


def test_winning_clause_keeps_the_condition_an_otherwise_clause_depends_on():
    from app.services.deck_roles import winning_clause

    text = (
        "Whenever a creature token you control leaves the battlefield, draw a card if it was "
        "attacking. Otherwise, each opponent loses 1 life."
    )
    assert winning_clause(text) == (
        "Whenever a creature token you control leaves the battlefield, draw a card if it was "
        "attacking. Otherwise, each opponent loses 1 life."
    )


def test_finisher_search_tag_does_not_make_chip_damage_a_finisher():
    from app.services.card_pool import PoolCard

    boltwave = PoolCard(
        id=1, data={"name": "Boltwave", "oracle_text": "Boltwave deals 3 damage to each opponent.", "type_line": "Sorcery"}
    )
    boltwave.roles.add("finisher")
    assert "finisher" not in boltwave.jobs


def test_winning_clause_keeps_the_sentence_that_sets_the_amount():
    from app.services.deck_roles import winning_clause

    text = (
        "Repeat the following process X times. Each opponent loses 3 life unless that player "
        "sacrifices a nonland permanent of their choice or discards a card."
    )
    assert winning_clause(text) == text
