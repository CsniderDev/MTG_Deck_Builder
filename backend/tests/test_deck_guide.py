"""The play guide: facts read from the final deck, the code-written fallback, and the LLM's guide."""
import pytest

from app.models.schemas import BuildDeckRequest, MagicCard
from app.services.deck_guide import (
    clean_guide,
    commander_turn,
    deck_facts,
    facts_text,
    fallback_guide,
    hand_odds,
    keep_lands,
)

DRAWING_COMMANDER = {
    "name": "Tymna the Weaver",
    "cmc": 3,
    "type_line": "Legendary Creature",
    "oracle_text": "At the beginning of your postcombat main phase, you may pay X life, where X is the "
    "number of opponents that were dealt combat damage this turn. If you do, draw X cards.",
    "color_identity": ["W", "B"],
}


def _deck():
    return [
        MagicCard(name="Sol Ring", type_line="Artifact", mana_cost="{1}", oracle_text="{T}: Add {C}{C}."),
        MagicCard(name="Arcane Signet", type_line="Artifact", mana_cost="{2}", oracle_text="{T}: Add one mana of any color in your commander's color identity."),
        MagicCard(name="Swords to Plowshares", type_line="Instant", mana_cost="{W}", oracle_text="Exile target creature. Its controller gains life equal to its power."),
        MagicCard(name="Phyrexian Arena", type_line="Enchantment", mana_cost="{1}{B}{B}", oracle_text="At the beginning of your upkeep, you draw a card and you lose 1 life."),
        MagicCard(name="Grizzly Bears", count=59, type_line="Creature - Bear", mana_cost="{1}{G}"),
        MagicCard(name="Plains", count=18, type_line="Basic Land - Plains"),
        MagicCard(name="Swamp", count=18, type_line="Basic Land - Swamp"),
    ]


def test_facts_read_roles_lands_and_the_commander():
    facts = deck_facts(_deck(), [DRAWING_COMMANDER], ["Grizzly Bears"])
    assert facts.lands == 36 and facts.basics == 36 and facts.deck_size == 99
    assert facts.creatures == 59 and facts.colors == ["W", "B"]
    assert facts.cheap_ramp == ["Sol Ring", "Arcane Signet"]
    assert [name for name, _ in facts.by_role["removal"]] == ["Swords to Plowshares"]
    assert "draw" in facts.commander_jobs
    assert commander_turn(facts) == 2  # 3 mana, a turn early with cheap ramp
    odds = hand_odds(facts)
    assert odds["average_lands"] == pytest.approx(7 * 36 / 99)
    assert 0.7 < odds["two_to_four_lands"] < 0.9
    text = facts_text(facts)
    assert "Ramp (2): Sol Ring (1), Arcane Signet (2)" in text and "Checked win conditions: Grizzly Bears" in text


def test_fallback_guide_covers_each_stage_and_the_opening_hand():
    facts = deck_facts(_deck(), [DRAWING_COMMANDER])
    guide = fallback_guide(facts, "Attack with small creatures and draw off Tymna.")
    assert guide.source == "heuristic"
    assert guide.overview.startswith("Attack with small creatures")
    assert "Turns 1-3" in guide.early_game and "Sol Ring" in guide.early_game
    assert "Turns 4-6" in guide.mid_game and "Turn 7" in guide.late_game
    assert f"{keep_lands(facts)} lands that make white and black" in guide.opening_hand
    assert "the commander draws your cards" in guide.opening_hand
    assert "mulligan" in guide.opening_hand


def test_clean_guide_keeps_the_models_parts_and_fills_gaps():
    fallback = fallback_guide(deck_facts(_deck(), [DRAWING_COMMANDER]))
    guide = clean_guide({"overview": "A Tymna aggro deck.", "early_game": ["Play", "ramp."]}, fallback)
    assert guide.source == "llm"
    assert guide.overview == "A Tymna aggro deck." and guide.early_game == "Play ramp."
    assert guide.opening_hand == fallback.opening_hand
    assert clean_guide(None, fallback) is fallback


def test_clean_guide_drops_vague_sentences_and_cuts_long_parts_at_a_sentence():
    fallback = fallback_guide(deck_facts(_deck(), [DRAWING_COMMANDER]))
    guide = clean_guide(
        {
            "late_game": "Overwhelm opponents with a massive board. Impact Tremors deals 1 damage per token.",
            "mid_game": "Overwhelm them.",
            "overview": "A sentence. " * 400,
        },
        fallback,
    )
    assert guide.late_game == "Impact Tremors deals 1 damage per token."
    assert guide.mid_game == "Overwhelm them."  # nothing else to keep
    assert len(guide.overview) <= 2500 and guide.overview.endswith(".")


@pytest.mark.asyncio
async def test_build_explanation_is_the_guides_overview(monkeypatch):
    from tests.test_deck_builder import DeckBuilder, _StubEDHRec, _StubLLM, _StubScryfall

    class _GuideLLM(_StubLLM):
        async def write_guide(self, **kwargs):
            self.guide_kwargs = kwargs
            return {
                "overview": "Full-deck overview.",
                "early_game": "Early.",
                "mid_game": "Mid.",
                "late_game": "Late.",
                "opening_hand": "Keep three lands.",
            }

    llm = _GuideLLM({"decklist": [{"name": "Card 1"}], "explanation": "Selection explanation."})
    deck = await DeckBuilder(_StubScryfall(), _StubEDHRec(), llm).build(
        BuildDeckRequest(commander="Atraxa", bracket=3, prompt="counters")
    )
    assert deck.guide.source == "llm" and deck.guide.opening_hand == "Keep three lands."
    assert deck.explanation.startswith("Full-deck overview.")
    assert "lands" in llm.guide_kwargs["facts"] and llm.guide_kwargs["explain_wins"] is False
    assert deck.revision is False
