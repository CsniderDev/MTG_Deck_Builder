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
    assert '"roles": "ramp"' in prompt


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
