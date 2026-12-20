import pytest

from app.models.schemas import BuildDeckRequest, MagicCard, RevampDeckRequest
from app.services.deck_builder import DeckBuilder, DeckBuilderError
from app.services.decklist import _enforce_gamechanger_limit, _normalize_decklist, DECK_SIZE


ATRAXA = {
    "id": "abc-123",
    "name": "Atraxa, Praetors' Voice",
    "type_line": "Legendary Creature - Phyrexian Angel Horror",
    "oracle_text": "Flying, vigilance, deathtouch, lifelink",
    "legalities": {"commander": "legal"},
    "color_identity": ["W", "U", "B", "G"],
    "colors": ["W", "U", "B", "G"],
    "mana_cost": "{G}{W}{U}{B}",
    "image_uris": {"normal": "https://img.test/atraxa-normal.jpg"},
}

MONOR = {
    "id": "def-456",
    "name": "Krenko, Mob Boss",
    "type_line": "Legendary Creature - Goblin Warrior",
    "oracle_text": "Tap: Create X 1/1 red Goblin tokens.",
    "legalities": {"commander": "legal"},
    "color_identity": ["R"],
    "image_uris": {"normal": "https://img.test/krenko-normal.jpg"},
}

TYMNA = {
    "id": "tymna-1",
    "name": "Tymna the Weaver",
    "type_line": "Legendary Creature - Human Cleric",
    "oracle_text": "Lifelink\nAt the beginning of your postcombat main phase...\nPartner (You can have two commanders if both have partner.)",
    "legalities": {"commander": "legal"},
    "color_identity": ["W", "B"],
    "image_uris": {"normal": "https://img.test/tymna.jpg"},
}

THRASIOS = {
    "id": "thrasios-1",
    "name": "Thrasios, Triton Hero",
    "type_line": "Legendary Creature - Merfolk Wizard",
    "oracle_text": "Partner (You can have two commanders if both have partner.)",
    "legalities": {"commander": "legal"},
    "color_identity": ["G", "U"],
    "image_uris": {"normal": "https://img.test/thrasios.jpg"},
}


def test_normalize_pads_to_99_with_basics_for_atraxa():
    raw = [{"name": "Sol Ring", "count": 1, "category": "Ramp"}]
    notes: list[str] = []
    deck = _normalize_decklist(raw, ATRAXA, notes)
    total = sum(c.count for c in deck)
    assert total == DECK_SIZE
    basic_names = {"Plains", "Island", "Swamp", "Forest"}
    found_basics = {c.name for c in deck if c.name in basic_names}
    # All four mono-color basics should appear in WUBG identity.
    assert found_basics == basic_names
    assert any("Padded" in n for n in notes)


def test_normalize_pads_with_wastes_for_colorless():
    colorless = dict(MONOR, name="Karn, Silver Golem", color_identity=[])
    deck = _normalize_decklist([{"name": "Sol Ring"}], colorless, [])
    assert sum(c.count for c in deck) == DECK_SIZE
    assert any(c.name == "Wastes" for c in deck)


def test_normalize_trims_when_over_99():
    raw = [{"name": f"Card {i}"} for i in range(120)]
    notes: list[str] = []
    deck = _normalize_decklist(raw, ATRAXA, notes)
    assert sum(c.count for c in deck) == DECK_SIZE
    assert any("Trimmed" in n for n in notes)


def test_normalize_enforces_singleton_for_nonbasics():
    raw = [{"name": "Sol Ring", "count": 4}, {"name": "Sol Ring", "count": 2}]
    deck = _normalize_decklist(raw, ATRAXA, [])
    sols = [c for c in deck if c.name == "Sol Ring"]
    assert len(sols) == 1 and sols[0].count == 1


def test_normalize_merges_basic_duplicates():
    raw = [{"name": "Island", "count": 5}, {"name": "Island", "count": 3}, {"name": "Sol Ring"}]
    deck = _normalize_decklist(raw, ATRAXA, [])
    islands = [c for c in deck if c.name == "Island"]
    assert len(islands) == 1 and islands[0].count >= 8


def test_normalize_drops_commander_from_list():
    raw = [{"name": "Atraxa, Praetors' Voice"}, {"name": "Sol Ring"}]
    deck = _normalize_decklist(raw, ATRAXA, [])
    assert all(c.name != "Atraxa, Praetors' Voice" for c in deck)


# --- Integration-style tests with stubs ----------------------------------


class _StubScryfall:
    """Scryfall stub. ``search`` serves a catalog of generic legal cards ("Card 0".."Card 79")."""

    def __init__(self):
        self.collection_calls = 0
        self.collection_requests: list[list[str]] = []
        self.searches: list[str] = []

    async def search(self, query, order="edhrec", direction="auto", limit=175):
        self.searches.append(query)
        if "new:card" in query:
            return []
        return (await self.get_collection([f"Card {i}" for i in range(80)], count=False))[:limit]

    async def resolve_commander(self, name):
        if "tymna" in name.lower():
            return TYMNA
        return ATRAXA

    async def get_card(self, name):
        lowered = name.lower()
        if "thrasios" in lowered:
            return THRASIOS
        if "cloudsea djinn" in lowered:
            return {
                "id": "nyxbloom-1",
                "name": "Nyxbloom Ancient",
                "printed_name": "The Cloudsea Djinn",
                "type_line": "Creature - Elemental",
                "oracle_text": "If you tap a permanent for mana, it produces three times as much of that mana instead.",
                "legalities": {"commander": "legal"},
                "color_identity": ["G"],
                "image_uris": {"normal": "https://img.test/nyxbloom.jpg"},
            }
        return {
            "id": f"id-{lowered.replace(' ', '-')}",
            "name": name,
            "type_line": "Artifact",
            "oracle_text": f"Rules text for {name}",
            "mana_cost": "{1}",
            "colors": [],
            "color_identity": [],
            "legalities": {"commander": "legal"},
            "image_uris": {"normal": f"https://img.test/{lowered.replace(' ', '-')}.jpg"},
        }

    async def get_commander_companion_options(self, name):
        if "tymna" in name.lower():
            return {
                "primary_name": "Tymna the Weaver",
                "relationship": "Partner",
                "secondary_kind": "commander",
                "options": ["Thrasios, Triton Hero"],
            }
        return {
            "primary_name": name,
            "relationship": None,
            "secondary_kind": None,
            "options": [],
        }

    async def get_collection(self, names, count=True, **_):
        if count:
            self.collection_calls += 1
            self.collection_requests.append(list(names))
        return [
            {
                "id": f"id-{name.lower().replace(' ', '-')}",
                "name": name,
                "type_line": "Artifact",
                "oracle_text": f"Rules text for {name}",
                "mana_cost": "{1}",
                "colors": [],
                "color_identity": [],
                "legalities": {"commander": "legal"},
                "image_uris": {"normal": f"https://img.test/{name.lower().replace(' ', '-')}.jpg"},
            }
            for name in names
            if "cloudsea djinn" not in name.lower()
        ]

    async def aclose(self):
        pass


class _StubEDHRec:
    async def commander_page(self, name):
        return {"container": {"json_dict": {"cardlists": []}}}

    @staticmethod
    def extract_recommendations(page):
        return {
            "Top Cards": [
                {"name": "Sol Ring"},
                {"name": "Arcane Signet"},
                {"name": "Command Tower"},
            ]
        }

    async def aclose(self):
        pass


class _StubLLM:
    """LLM stub: plan/select answer from ``payload`` (picks are the payload's card names)."""

    provider_label = "Stub"
    last_failure_reason = None

    def __init__(self, payload=None, enabled=True):
        self._payload = payload
        self.enabled = enabled

    async def write_guide(self, **kwargs):
        return None  # the code-written guide

    async def plan_deck(self, **kwargs):
        if self._payload is None:
            return None
        return {"strategy": "Stub plan.", "targets": {}, "theme_queries": ["o:test"]}

    async def select_cards(self, **kwargs):
        if self._payload is None:
            return None
        return {
            "picks": [entry["name"] for entry in self._payload.get("decklist", [])],
            "explanation": self._payload.get("explanation"),
            "notes": self._payload.get("notes", []),
        }

    async def revamp_deck(self, **kwargs):
        return self._payload

    async def research_cards(self, **kwargs):
        return None


@pytest.mark.asyncio
async def test_build_with_llm_returns_llm_source():
    payload = {
        "decklist": [{"name": f"Card {i}", "count": 1, "category": "Misc"} for i in range(60)]
        + [{"name": "Sol Ring", "count": 1, "category": "Ramp"}],
        "explanation": "Test plan.",
        "notes": ["Test note."],
        "substitutions": [],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    result = await builder.build(BuildDeckRequest(commander="Atraxa", bracket=3, prompt="combo"))
    assert result.source == "llm"
    assert result.version == 1
    assert result.bracket == 3
    assert sum(c.count for c in result.decklist) == DECK_SIZE
    assert result.explanation == "Test plan."
    assert "Test note." in result.notes
    assert result.substitutions == []


@pytest.mark.asyncio
async def test_build_without_llm_uses_heuristic():
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload=None, enabled=False))
    result = await builder.build(BuildDeckRequest(commander="Atraxa", bracket=2, prompt=""))
    assert result.source == "heuristic"
    assert sum(c.count for c in result.decklist) == DECK_SIZE
    names = {c.name for c in result.decklist}
    assert "Sol Ring" in names or "Command Tower" in names
    sol_ring = next(card for card in result.decklist if card.name == "Sol Ring")
    assert sol_ring.image_uris is not None
    assert sol_ring.image_uris.normal == "https://img.test/sol-ring.jpg"


@pytest.mark.asyncio
async def test_build_hydrates_from_pool_data_without_refetching_picked_cards():
    payload = {
        "decklist": [{"name": f"Card {i}", "count": 1, "category": "Misc"} for i in range(63)],
        "explanation": "Fast plan.",
    }
    scryfall = _StubScryfall()
    builder = DeckBuilder(scryfall, _StubEDHRec(), _StubLLM(payload))
    result = await builder.build(BuildDeckRequest(commander="Atraxa", bracket=3, prompt="combo"))
    assert result.source == "llm"
    assert sum(c.count for c in result.decklist) == DECK_SIZE
    # The first lookup is the EDHREC names for the pool; after that only basics (which
    # are not pool cards) may be fetched - never the picked cards again.
    later_requests = {name for request in scryfall.collection_requests[1:] for name in request}
    assert later_requests <= {"Plains", "Island", "Swamp", "Forest", "Mountain", "Wastes"}


@pytest.mark.asyncio
async def test_build_accepts_valid_secondary_commander_and_unions_color_identity():
    payload = {
        "decklist": [{"name": "Growth Spiral", "count": 1, "category": "Draw"}],
        "explanation": "Partner plan.",
        "substitutions": [],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    result = await builder.build(
        BuildDeckRequest(
            commander="Tymna the Weaver",
            secondary_commander="Thrasios, Triton Hero",
            bracket=3,
            prompt="value",
        )
    )
    assert result.secondary_commander is not None
    assert result.secondary_commander.name == "Thrasios, Triton Hero"


@pytest.mark.asyncio
async def test_validate_decklist_accepts_alternate_printed_name_via_fuzzy_lookup():
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM())
    valid_cards, invalid_cards = await builder.validate_decklist([{"name": "The Cloudsea Djinn"}], ["G"])
    assert invalid_cards == []
    assert "the cloudsea djinn" in valid_cards
    assert valid_cards["the cloudsea djinn"]["name"] == "Nyxbloom Ancient"


@pytest.mark.asyncio
async def test_revamp_increments_version():
    payload = {
        "decklist": [{"name": "Sol Ring", "count": 1}],
        "explanation": "Revised.",
        "substitutions": [
            {
                "removed": [{"name": "Old Card", "count": 1}],
                "added": [{"name": "Sol Ring", "count": 1}],
                "explanation": "Adds faster mana to accelerate the new game plan.",
            }
        ],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    prev = [MagicCard(name="Old Card", count=1)]
    request = RevampDeckRequest(
        commander="Atraxa",
        bracket=3,
        prompt="",
        previous_version=2,
        previous_decklist=prev,
        change_request="add more removal",
    )
    result = await builder.revamp(request)
    assert result.version == 3
    assert result.source == "llm"
    assert result.substitutions[0].removed[0].name == "Old Card"
    assert result.substitutions[0].added[0].name == "Sol Ring"
    assert "faster mana" in result.substitutions[0].explanation


@pytest.mark.asyncio
async def test_revamp_without_llm_falls_back_with_note():
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload=None, enabled=False))
    request = RevampDeckRequest(
        commander="Atraxa",
        bracket=3,
        prompt="",
        previous_version=1,
        previous_decklist=[MagicCard(name="X")],
        change_request="anything",
    )
    result = await builder.revamp(request)
    assert result.source == "heuristic"
    assert result.version == 1
    assert any("LLM unavailable" in n for n in result.notes)


@pytest.mark.asyncio
async def test_revamp_with_unchanged_llm_deck_does_not_increment_version():
    payload = {
        "decklist": [{"name": "Sol Ring", "count": 1}],
        "explanation": "No changes needed.",
        "substitutions": [],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    request = RevampDeckRequest(
        commander="Atraxa",
        bracket=3,
        prompt="",
        previous_version=4,
        previous_decklist=[MagicCard(name="Sol Ring", count=1)],
        change_request="do basically the same thing",
    )
    result = await builder.revamp(request)
    assert result.version == 4


# --- Game-changer enforcement -------------------------------------------


@pytest.mark.asyncio
async def test_build_rejects_prompt_when_llm_disabled():
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload=None, enabled=False))
    with pytest.raises(DeckBuilderError, match="no LLM API key"):
        await builder.build(BuildDeckRequest(commander="Atraxa", bracket=3, prompt="combo"))


@pytest.mark.asyncio
async def test_build_raises_when_llm_fails_with_prompt():
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload=None, enabled=True))
    with pytest.raises(DeckBuilderError, match="failed to produce"):
        await builder.build(BuildDeckRequest(commander="Atraxa", bracket=3, prompt="combo"))


@pytest.mark.asyncio
async def test_build_without_prompt_skips_llm_even_when_enabled():
    # If the LLM stub is "enabled" but no prompt is given, we should still take the
    # heuristic path without calling it.
    class _RecordingLLM(_StubLLM):
        def __init__(self):
            super().__init__(payload=None, enabled=True)
            self.calls = 0

        async def plan_deck(self, **kwargs):
            self.calls += 1
            return None

        async def select_cards(self, **kwargs):
            self.calls += 1
            return None

    llm = _RecordingLLM()
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), llm)
    result = await builder.build(BuildDeckRequest(commander="Atraxa", bracket=2, prompt=""))
    assert llm.calls == 0
    assert result.source == "heuristic"


def test_enforce_gamechanger_limit_drops_excess_for_bracket_3():
    raw = [
        {"name": "Sol Ring"},
        {"name": "Rhystic Study"},
        {"name": "Smothering Tithe"},
        {"name": "Mana Drain"},
        {"name": "The One Ring"},
        {"name": "Arcane Signet"},
    ]
    notes: list[str] = []
    kept = _enforce_gamechanger_limit(raw, bracket=3, notes=notes)
    kept_names = [c["name"] for c in kept]
    # Sol Ring and Arcane Signet are not on the list; both should survive.
    assert "Sol Ring" in kept_names
    assert "Arcane Signet" in kept_names
    # Only the first three game-changers (in original order) should remain.
    gc_kept = [n for n in kept_names if n in {
        "Rhystic Study", "Smothering Tithe", "Mana Drain", "The One Ring"
    }]
    assert gc_kept == ["Rhystic Study", "Smothering Tithe", "Mana Drain"]
    assert any("game changer" in n.lower() for n in notes)


def test_enforce_gamechanger_limit_drops_all_for_bracket_2():
    raw = [{"name": "Rhystic Study"}, {"name": "Sol Ring"}, {"name": "Mana Drain"}]
    notes: list[str] = []
    kept = _enforce_gamechanger_limit(raw, bracket=2, notes=notes)
    assert [c["name"] for c in kept] == ["Sol Ring"]
    assert any("game changer" in n.lower() for n in notes)


# --- December 2026 bracket rules ---------------------------------------------------------

_SEVEN_GCS = ["Rhystic Study", "Mana Drain", "The One Ring", "Necropotence", "Demonic Tutor", "Cyclonic Rift", "Force of Will"]


def test_bracket_4_allows_six_game_changers():
    notes: list[str] = []
    kept = _enforce_gamechanger_limit([{"name": n} for n in _SEVEN_GCS], bracket=4, notes=notes)
    assert [c["name"] for c in kept] == _SEVEN_GCS[:6]
    assert any("limit of 6 Game Changers" in n for n in notes)


def test_bracket_5_has_no_limits():
    raw = [{"name": n} for n in _SEVEN_GCS + ["Mox Opal", "Mox Amber", "Chrome Mox", "Mana Vault"]]
    raw.append({"name": "Armageddon", "oracle_text": "Destroy all lands."})
    notes: list[str] = []
    assert len(_enforce_gamechanger_limit(raw, bracket=5, notes=notes)) == len(raw) and notes == []


def test_fast_mana_game_changers_are_capped_by_bracket():
    raw = [{"name": n} for n in ["Mox Opal", "Mox Amber", "Chrome Mox", "Mana Vault", "Rhystic Study"]]
    notes: list[str] = []
    # Bracket 3 (Clash): no fast-mana Game Changers at all.
    assert [c["name"] for c in _enforce_gamechanger_limit(raw, bracket=3, notes=notes)] == ["Rhystic Study"]
    # Bracket 4 (High-Power): at most three.
    kept = _enforce_gamechanger_limit(raw, bracket=4, notes=[])
    assert [c["name"] for c in kept] == ["Mox Opal", "Mox Amber", "Chrome Mox", "Rhystic Study"]


def test_mass_land_denial_and_extra_turns_follow_the_bracket():
    raw = [
        {"name": "Armageddon", "oracle_text": "Destroy all lands."},
        {"name": "Time Warp", "oracle_text": "Target player takes an extra turn after this one."},
        {"name": "Temporal Manipulation", "oracle_text": "Take an extra turn after this one."},
        {"name": "Sol Ring", "oracle_text": "{T}: Add {C}{C}."},
    ]
    notes: list[str] = []
    kept = [c["name"] for c in _enforce_gamechanger_limit(raw, bracket=3, notes=notes)]
    assert kept == ["Time Warp", "Sol Ring"]  # no mass land denial; one extra-turn card
    assert any("mass land denial" in n for n in notes) and any("extra-turn" in n for n in notes)
    # Bracket 4 allows extra turns but still not mass land denial.
    kept = [c["name"] for c in _enforce_gamechanger_limit(raw, bracket=4, notes=[])]
    assert kept == ["Time Warp", "Temporal Manipulation", "Sol Ring"]


def test_bracket_descriptions_use_the_new_names():
    from app.models.schemas import BRACKET_DESCRIPTIONS

    names = [BRACKET_DESCRIPTIONS[b].split(":")[0] for b in range(1, 6)]
    assert names == ["Exhibition", "Battlecruiser", "Clash", "High-Power", "Unlimited"]
    assert "No two-card combos" in BRACKET_DESCRIPTIONS[3] and "none of them fast mana" in BRACKET_DESCRIPTIONS[3]
    assert "Up to 6 Game Changers, at most 3 of them fast mana" in BRACKET_DESCRIPTIONS[4]


def test_bundled_game_changer_list_matches_the_december_2026_update():
    from app.constants import GAMECHANGER_CATEGORIES, GAMECHANGERS

    assert len(GAMECHANGERS) == 59 and sum(len(c) for c in GAMECHANGER_CATEGORIES.values()) == 59
    assert {"Griselbrand", "Sylvan Primordial", "Entomb", "Mox Opal", "Displacer Kitten"} <= GAMECHANGERS
    assert not {"Biorhythm", "Coalition Victory", "Consecrated Sphinx", "Panoptic Mirror"} & GAMECHANGERS


@pytest.mark.asyncio
async def test_revamp_drops_off_color_cards_instead_of_keeping_them():
    class _OffColorScryfall(_StubScryfall):
        async def get_collection(self, names, count=True, **_):
            cards = await super().get_collection(names, count)
            for card in cards:
                if card["name"] == "Lightning Bolt":
                    card["color_identity"] = ["R"]
            return cards

    payload = {
        "decklist": [{"name": "Sol Ring", "count": 1}, {"name": "Lightning Bolt", "count": 1}],
        "explanation": "Revised.",
        "substitutions": [],
    }
    builder = DeckBuilder(_OffColorScryfall(), _StubEDHRec(), _StubLLM(payload))
    request = RevampDeckRequest(
        commander="Atraxa",
        bracket=3,
        previous_decklist=[MagicCard(name="Old Card", count=1)],
        change_request="add burn",
    )
    result = await builder.revamp(request)
    names = {c.name for c in result.decklist}
    assert "Sol Ring" in names
    assert "Lightning Bolt" not in names
    # The full list (no swaps) is turned into swaps; the off-color one is reverted.
    assert any("Reverted swap(s)" in note and "Lightning Bolt (Color Mismatch)" in note for note in result.notes)
    assert all(card.name != "Lightning Bolt" for sub in result.substitutions for card in sub.added)


class _OffColorBoltScryfall(_StubScryfall):
    async def get_collection(self, names, count=True, **_):
        cards = await super().get_collection(names, count)
        for card in cards:
            if card["name"] == "Lightning Bolt":
                card["color_identity"] = ["R"]
        return cards


@pytest.mark.asyncio
async def test_revamp_reverts_swaps_that_add_off_color_cards():
    payload = {
        # The LLM swapped Old Card -> Lightning Bolt (off-color for Atraxa) and
        # Other Card -> Sol Ring (fine). Lightning Bolt is not even in its decklist.
        "decklist": [{"name": "Sol Ring", "count": 1}, {"name": "Keeper", "count": 1}],
        "explanation": "Revised.",
        "substitutions": [
            {
                "removed": [{"name": "Old Card", "count": 1}],
                "added": [{"name": "Lightning Bolt", "count": 1}],
                "explanation": "Burn.",
            },
            {
                "removed": [{"name": "Other Card", "count": 1}],
                "added": [{"name": "Sol Ring", "count": 1}],
                "explanation": "Ramp.",
            },
        ],
    }
    builder = DeckBuilder(_OffColorBoltScryfall(), _StubEDHRec(), _StubLLM(payload))
    request = RevampDeckRequest(
        commander="Atraxa",
        bracket=3,
        previous_decklist=[
            MagicCard(name="Old Card", count=1, category="Utility"),
            MagicCard(name="Other Card", count=1),
            MagicCard(name="Keeper", count=1),
        ],
        change_request="add burn and ramp",
    )
    result = await builder.revamp(request)
    names = {c.name for c in result.decklist}
    # The illegal swap is gone from the suggestions and its removed card is back.
    assert [s.added[0].name for s in result.substitutions] == ["Sol Ring"]
    assert "Old Card" in names and "Lightning Bolt" not in names
    assert "Other Card" not in names  # the valid swap still happened
    assert any("Reverted swap(s)" in n and "Old Card -> Lightning Bolt (Color Mismatch)" in n for n in result.notes)


@pytest.mark.asyncio
async def test_revamp_enforces_35_land_floor_without_cutting_just_added_cards():
    # The user's deck is already short on lands (29); one swap adds New Addition.
    previous = (
        [MagicCard(name=f"Card {i}", count=1) for i in range(69)]
        + [MagicCard(name="Card 99", count=1)]
        + [MagicCard(name="Plains", count=29)]
    )
    payload = {
        "explanation": "Revised.",
        "substitutions": [
            {"removed": [{"name": "Card 99", "count": 1}], "added": [{"name": "New Addition", "count": 1}], "explanation": "x"}
        ],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    request = RevampDeckRequest(
        commander="Atraxa",
        bracket=3,
        previous_decklist=previous,
        change_request="swap one card",
    )
    result = await builder.revamp(request)
    names = {c.name for c in result.decklist}
    basics = sum(c.count for c in result.decklist if c.name in {"Plains", "Island", "Swamp", "Forest"})
    assert sum(c.count for c in result.decklist) == DECK_SIZE
    assert basics == 35
    assert "New Addition" in names  # listed last, but protected as a just-added card
    assert any("Deck had only 29 lands" in n for n in result.notes)


# --- keeping the game plan across revisions ---------------------------------------------


def test_next_plan_keeps_prior_plan_unless_explicitly_changed():
    from app.models.schemas import DeckPlan
    from app.services.revision_rules import _next_plan

    prior = DeckPlan(strategy="Proliferate experience counters.", theme_queries=['o:"experience counter"'])
    notes = []
    # The LLM restating (or drifting) the plan without "changed" keeps the original.
    assert _next_plan(prior, {"plan": {"changed": False, "strategy": "Generic goodstuff."}}, notes) == prior
    assert _next_plan(prior, {}, notes) == prior
    assert _next_plan(prior, None, notes) == prior
    assert notes == []
    # An explicit change is adopted and reported.
    changed = _next_plan(prior, {"plan": {"changed": True, "strategy": "Superfriends.", "theme_queries": ["t:planeswalker"]}}, notes)
    assert changed.strategy == "Superfriends." and changed.theme_queries == ["t:planeswalker"]
    assert any("Game plan updated" in n for n in notes)
    # Imported decks (no prior plan) adopt the inferred one.
    inferred = _next_plan(None, {"plan": {"changed": False, "strategy": "Infect.", "theme_queries": ["kw:infect"]}}, [])
    assert inferred.strategy == "Infect." and inferred.theme_queries == ["kw:infect"]


@pytest.mark.asyncio
async def test_build_returns_its_plan_and_revamp_sends_it_back_with_theme_candidates():
    from app.models.schemas import DeckPlan

    class _RecordingLLM(_StubLLM):
        async def plan_deck(self, **kwargs):
            return {"strategy": "Proliferate experience counters.", "targets": {}, "theme_queries": ['o:"experience counter"']}

        async def revamp_deck(self, **kwargs):
            self.revamp_kwargs = kwargs
            return {
                "decklist": [{"name": "Sol Ring", "count": 1}],
                "explanation": "Added removal.",
                "substitutions": [],
                "plan": {"changed": False, "strategy": "Now a generic deck."},
            }

    llm = _RecordingLLM(payload={"decklist": [{"name": "Card 1"}], "explanation": "x"})
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), llm)
    built = await builder.build(BuildDeckRequest(commander="Atraxa", bracket=3, prompt="experience counters"))
    assert built.plan == DeckPlan(strategy="Proliferate experience counters.", theme_queries=['o:"experience counter"'])

    revised = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            prompt="experience counters",
            previous_decklist=[MagicCard(name="Card 1", count=1)],
            change_request="more removal",
            plan=built.plan,
        )
    )
    assert llm.revamp_kwargs["plan_strategy"] == "Proliferate experience counters."
    # Theme candidates come from the plan's searches and skip cards already in the deck.
    assert "Card 2" in llm.revamp_kwargs["theme_candidates"]
    assert "Card 1 " not in llm.revamp_kwargs["theme_candidates"]
    # Not explicitly changed, so the plan is kept; the swapped-out card is recorded as cut.
    assert revised.plan.model_copy(update={"cut_cards": []}) == built.plan
    assert revised.plan.cut_cards == ["Card 1"]


# --- swaps must match the deck ------------------------------------------------------------


@pytest.mark.asyncio
async def test_revamp_applies_listed_swaps_the_decklist_missed():
    # The LLM says "Old Card -> Sol Ring" but returns a decklist that still has Old Card
    # and never added Sol Ring - the bug where the UI showed a replacement that didn't happen.
    previous = [MagicCard(name="Old Card", count=1), MagicCard(name="Keeper", count=1)]
    payload = {
        "decklist": [{"name": "Old Card", "count": 1}, {"name": "Keeper", "count": 1}],
        "explanation": "Revised.",
        "substitutions": [
            {"removed": [{"name": "Old Card", "count": 1}], "added": [{"name": "Sol Ring", "count": 1}], "explanation": "Ramp."}
        ],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    result = await builder.revamp(
        RevampDeckRequest(commander="Atraxa", bracket=3, previous_decklist=previous, change_request="more ramp")
    )
    names = {c.name for c in result.decklist}
    assert "Old Card" not in names
    assert "Sol Ring" in names
    assert [(s.removed[0].name, s.added[0].name) for s in result.substitutions] == [("Old Card", "Sol Ring")]


def test_reconcile_only_shows_swap_parts_that_happened():
    from app.models.schemas import DeckSubstitution
    from app.services.swaps import _reconcile_substitutions

    previous = [{"name": "Old Card", "count": 1}, {"name": "Still Here", "count": 1}, {"name": "Forest", "count": 10}]
    final = [MagicCard(name="Still Here", count=1), MagicCard(name="New Card", count=1), MagicCard(name="Forest", count=9)]
    subs = [
        DeckSubstitution(removed=[MagicCard(name="Old Card")], added=[MagicCard(name="New Card")], explanation="ok"),
        DeckSubstitution(removed=[MagicCard(name="Still Here")], added=[MagicCard(name="Never Added")], explanation="didn't happen"),
        DeckSubstitution(removed=[MagicCard(name="Forest")], added=[MagicCard(name="Ghost")], explanation="half happened"),
    ]
    kept = _reconcile_substitutions(subs, previous, final)
    assert [[c.name for c in s.removed] for s in kept] == [["Old Card"], ["Forest"]]
    assert [[c.name for c in s.added] for s in kept] == [["New Card"], []]


def test_swaps_removing_cards_not_in_the_deck_are_skipped_when_they_overfill_it():
    from app.services.swaps import _apply_listed_swaps

    previous = [{"name": f"Card {i}", "count": 1} for i in range(4)]
    llm_result = {
        # 4-card "deck": Card 0 was swapped for New A (fine); "Ghost" was never in the
        # deck, so swapping it for New B would make 5 cards.
        "decklist": [{"name": "New A"}, {"name": "Card 1"}, {"name": "Card 2"}, {"name": "Card 3"}, {"name": "New B"}],
        "substitutions": [
            {"removed": [{"name": "Card 0"}], "added": [{"name": "New A"}], "explanation": "real"},
            {"removed": [{"name": "Ghost"}], "added": [{"name": "New B"}], "explanation": "hallucinated"},
        ],
    }
    result = _apply_listed_swaps(llm_result, previous, deck_size=4)
    names = [e["name"] for e in result["decklist"]]
    assert "New B" not in names and "New A" in names and len(names) == 4
    assert [s["explanation"] for s in result["substitutions"]] == ["real"]
    assert any("Evened out 1 uneven swap" in n and "Ghost" in n for n in result["notes"])


@pytest.mark.asyncio
async def test_revamp_applies_only_listed_swaps_ignoring_a_drifting_full_list():
    # The LLM returns swaps AND a full list that silently drops a land and adds a
    # stowaway. Only the swap may change the deck.
    previous = [MagicCard(name=f"Card {i}", count=1) for i in range(63)] + [MagicCard(name="Plains", count=36)]
    payload = {
        "decklist": [{"name": f"Card {i}", "count": 1} for i in range(1, 63)]
        + [{"name": "New Card", "count": 1}, {"name": "Stowaway", "count": 1}, {"name": "Plains", "count": 35}],
        "explanation": "Revised.",
        "substitutions": [{"removed": [{"name": "Card 0"}], "added": [{"name": "New Card"}], "explanation": "upgrade"}],
    }
    builder = DeckBuilder(_StubScryfall(), _StubEDHRec(), _StubLLM(payload))
    result = await builder.revamp(
        RevampDeckRequest(commander="Atraxa", bracket=3, previous_decklist=previous, change_request="one upgrade")
    )
    counts = {c.name: c.count for c in result.decklist}
    assert "New Card" in counts and "Card 0" not in counts
    assert "Stowaway" not in counts  # not part of any swap
    assert sum(c.count for c in result.decklist if c.name in {"Plains", "Island", "Swamp", "Forest"}) == 36
    assert not any("Trimmed" in n for n in result.notes)


def test_land_cutting_swaps_are_undone_before_cutting_unrelated_spells():
    from app.models.schemas import DeckSubstitution
    from app.services.swaps import _revert_land_cutting_swaps

    deck = [MagicCard(name=f"Spell {i}", count=1, type_line="Sorcery") for i in range(64)]
    deck += [MagicCard(name="Mountain", count=33, type_line="Basic Land - Mountain"), MagicCard(name="Draw Spell", count=1, type_line="Sorcery"), MagicCard(name="Other New", count=1, type_line="Sorcery")]
    subs = [
        DeckSubstitution(removed=[MagicCard(name="Spell 99")], added=[MagicCard(name="Other New")], explanation="spell for spell"),
        DeckSubstitution(removed=[MagicCard(name="Rugged Highlands")], added=[MagicCard(name="Draw Spell")], explanation="land for spell"),
        DeckSubstitution(removed=[MagicCard(name="Mountain")], added=[MagicCard(name="Ghost Draw")], explanation="basic for spell"),
    ]
    data = {"rugged highlands": {"name": "Rugged Highlands", "type_line": "Land", "id": "rh"}}
    notes = []
    # 33 lands; two land->spell swaps exist, the later (Mountain) one is undone first,
    # then Rugged Highlands - stopping as soon as the deck is back at 35.
    deck, kept = _revert_land_cutting_swaps(deck, subs, data, notes)
    names = {c.name: c.count for c in deck}
    assert names["Mountain"] == 34 and names.get("Rugged Highlands") == 1
    assert "Draw Spell" not in names
    assert [s.explanation for s in kept] == ["spell for spell"]
    assert any("Undid 2 swap(s)" in n for n in notes)


def test_uneven_swap_drops_its_extra_addition_instead_of_trimming_other_cards():
    from app.services.swaps import _apply_listed_swaps

    previous = [{"name": f"Card {i}", "count": 1} for i in range(4)]
    llm_result = {
        "decklist": [dict(c) for c in previous],
        "substitutions": [
            {"removed": [{"name": "Card 0"}], "added": [{"name": "New A"}, {"name": "New B"}], "explanation": "2 for 1"},
        ],
    }
    result = _apply_listed_swaps(llm_result, previous, deck_size=4)
    names = sorted(e["name"] for e in result["decklist"])
    assert names == ["Card 1", "Card 2", "Card 3", "New A"]
    assert [c["name"] for c in result["substitutions"][0]["added"]] == ["New A"]
    assert any("New B (it added more cards than it removed)" in n for n in result["notes"])


def test_fit_deck_size_trims_basics_above_the_floor_and_pads_when_short():
    from app.services.land_base import _fit_deck_size

    deck = [MagicCard(name=f"S{i}", type_line="Sorcery") for i in range(63)] + [MagicCard(name="Mountain", count=37, type_line="Basic Land - Mountain")]
    deck = _fit_deck_size(deck, 99, {"R"}, [])
    assert sum(c.count for c in deck) == 99 and next(c for c in deck if c.name == "Mountain").count == 36
    short = [MagicCard(name=f"S{i}", type_line="Sorcery") for i in range(60)]
    short = _fit_deck_size(short, 99, {"R"}, [])
    assert sum(c.count for c in short) == 99 and next(c for c in short if c.name == "Mountain").count == 39


def test_swap_removing_more_than_it_adds_keeps_the_extra_card():
    from app.services.swaps import _apply_listed_swaps

    previous = [{"name": f"Card {i}", "count": 1} for i in range(4)]
    llm_result = {
        "decklist": [dict(c) for c in previous],
        "substitutions": [
            {"removed": [{"name": "Card 0"}, {"name": "Card 1"}], "added": [{"name": "New A"}], "explanation": "1 for 2"},
        ],
    }
    result = _apply_listed_swaps(llm_result, previous, deck_size=4)
    # The last-listed removal (Card 1) is put back; the swap becomes Card 0 -> New A.
    assert sorted(e["name"] for e in result["decklist"]) == ["Card 1", "Card 2", "Card 3", "New A"]
    assert [c["name"] for c in result["substitutions"][0]["removed"]] == ["Card 0"]
    assert any("Evened out 1 uneven swap" in n and "kept Card 1" in n for n in result["notes"])


# --- budgets and concept adherence --------------------------------------------------------


class _PricedScryfall(_StubScryfall):
    """Stub with prices: everything $0.10, basics $0.25, plus a few named pricey cards."""

    PRICES = {"Pricey": "80.00", "Pricey Ramp": "30.00"}

    async def get_collection(self, names, count=True, **_):
        cards = await super().get_collection(names, count)
        for card in cards:
            if card["name"] in _BASICS:
                card["type_line"] = f"Basic Land - {card['name']}"
                card["prices"] = {"usd": "0.25"}
            else:
                card["prices"] = {"usd": self.PRICES.get(card["name"], "0.10")}
        return cards


_BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"}


def _priced_deck(extra):
    """A 99-card Atraxa deck: Card 0..N cheap spells, the extra cards, and Forests."""
    spells = [MagicCard(name=f"Card {i}", count=1, category="Theme", price="0.10") for i in range(60 - len(extra))]
    return spells + extra + [MagicCard(name="Forest", count=39, category="Land", price="0.25")]


@pytest.mark.asyncio
async def test_build_with_budget_passes_it_on_and_reports_the_real_total():
    from app.services.budget import deck_total

    class _BudgetLLM(_StubLLM):
        async def plan_deck(self, **kwargs):
            self.plan_kwargs = kwargs
            return {"strategy": "Clones.", "targets": {}, "theme_queries": ["otag:clone"], "avoid_queries": ["t:god", "otag:clone"]}

        async def select_cards(self, **kwargs):
            self.select_kwargs = kwargs
            return {"picks": ["Card 1"], "explanation": "x", "notes": ["Total is $12, under budget.", "Clones!"]}

    llm = _BudgetLLM(payload={})
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    deck = await builder.build(BuildDeckRequest(commander="Atraxa", bracket=3, prompt="clones only, budget around $60"))
    assert llm.plan_kwargs["budget"] == 60.0 and llm.select_kwargs["budget"] == 60.0
    assert "$0.10" in llm.select_kwargs["pool_text"]  # prices shown to the model
    assert deck_total(deck.decklist) <= 60.0
    assert deck.plan.budget == 60.0
    assert deck.plan.avoid_queries == ["t:god"]  # an avoid query equal to a theme query is dropped
    assert "Clones!" in deck.notes and not any("$12" in n for n in deck.notes)
    assert any(n.startswith("Budget: the 99 cost $") for n in deck.notes)


@pytest.mark.asyncio
async def test_budget_box_covers_the_whole_deck_and_overrides_the_concept():
    from app.services.budget import deck_total

    class _PricedCommander(_PricedScryfall):
        async def resolve_commander(self, name):
            return {**(await super().resolve_commander(name)), "prices": {"usd": "20.00"}}

    class _BudgetLLM(_StubLLM):
        async def plan_deck(self, **kwargs):
            self.plan_kwargs = kwargs
            return {"strategy": "Clones.", "targets": {}, "theme_queries": ["otag:clone"]}

        async def select_cards(self, **kwargs):
            self.select_kwargs = kwargs
            return {"picks": ["Card 1"], "explanation": "x"}

    llm = _BudgetLLM(payload={})
    builder = DeckBuilder(_PricedCommander(), _StubEDHRec(), llm)
    deck = await builder.build(
        BuildDeckRequest(commander="Atraxa", bracket=3, prompt="clones, budget around $500", budget=80)
    )
    # $80 for everything: the $20 commander leaves $60 for the 99.
    assert llm.plan_kwargs["budget"] == 60.0 and llm.plan_kwargs["commander_cost"] == 20.0
    assert llm.select_kwargs["budget"] == 60.0
    assert deck_total(deck.decklist) <= 60.0
    assert any(n.startswith("Budget: the deck costs $") and "of your $80.00 budget" in n for n in deck.notes)


@pytest.mark.asyncio
async def test_upgrade_budget_caps_what_is_added_and_cuts_free_up_nothing():
    from app.models.schemas import DeckPlan

    class _RecordingLLM(_StubLLM):
        async def revamp_deck(self, **kwargs):
            self.kwargs = kwargs
            return {
                "explanation": "Upgraded.",
                "substitutions": [
                    # Net +$50 - but the $80 card alone is over the $60 for new cards.
                    {"removed": [{"name": "Pricey Ramp"}], "added": [{"name": "Pricey"}], "explanation": "Stronger."},
                    {"removed": [{"name": "Card 0"}], "added": [{"name": "Card 70"}], "explanation": "Cheap."},
                ],
            }

    previous = _priced_deck([MagicCard(name="Pricey Ramp", count=1, category="Ramp", price="30.00")])
    llm = _RecordingLLM(payload={})
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=previous,
            change_request="make it stronger",
            upgrade_budget=60,
            plan=DeckPlan(strategy="Clones.", budget=600.0),
        )
    )
    assert llm.kwargs["add_budget"] == 60 and llm.kwargs["budget"] is None
    names = {c.name for c in result.decklist}
    assert "Pricey" not in names and "Pricey Ramp" in names
    assert "Card 70" in names
    assert any("Upgrade budget: undid 1 swap" in n and "Pricey Ramp -> Pricey" in n for n in result.notes)
    spent = next(n for n in result.notes if n.startswith("Upgrade budget: the cards added cost $"))
    assert "of your $60.00" in spent  # role refills count too, all within the cap
    assert result.plan.budget == 600.0  # the deck's own cap waits for later revisions


def test_upgrade_budget_undoes_a_pricey_land_swap_instead_of_a_worse_land():
    from app.models.schemas import DeckSubstitution
    from app.services.card_pool import PoolCard
    from app.services.swaps import _enforce_add_budget

    previous = [{"name": "Swamp", "count": 10}, {"name": "Sol Ring", "count": 1}]
    deck = [
        MagicCard(name="Swamp", count=9, type_line="Basic Land - Swamp", price="0.25"),
        MagicCard(name="Marsh Flats", type_line="Land", price="33.00"),
        MagicCard(name="Sol Ring", type_line="Artifact", price="2.00"),
    ]
    swap = DeckSubstitution(
        removed=[MagicCard(name="Swamp", count=1)], added=[MagicCard(name="Marsh Flats", count=1)], explanation="Fixing."
    )
    cheap_land = PoolCard(
        id=1, data={"name": "Windbrisk Heights", "type_line": "Land", "prices": {"usd": "0.24"}}, roles={"land"}
    )
    notes = []
    deck, kept, stand_ins = _enforce_add_budget(deck, [swap], previous, {}, 10.0, notes, candidates=[cheap_land])
    counts = {c.name: c.count for c in deck}
    assert counts == {"Swamp": 10, "Sol Ring": 1}  # the basic came back; no one-color utility land
    assert kept == [] and stand_ins == []
    assert any("undid 1 swap" in n for n in notes)


def test_added_cost_counts_only_new_copies():
    from app.services.swaps import added_cost

    previous = [{"name": "Sol Ring", "count": 1}, {"name": "Forest", "count": 10}]
    final = [
        MagicCard(name="Sol Ring", price="2.00"),
        MagicCard(name="Forest", count=11, price="0.25"),
        MagicCard(name="Rhystic Study", price="40.00"),
    ]
    assert added_cost(previous, final) == 40.25


@pytest.mark.asyncio
async def test_revamp_undoes_swaps_that_break_the_budget():
    from app.models.schemas import DeckPlan

    previous = _priced_deck([MagicCard(name="Old Card", count=1, category="Theme", price="0.10")])
    payload = {
        "explanation": "Upgraded.",
        "substitutions": [
            {"removed": [{"name": "Old Card"}], "added": [{"name": "Pricey"}], "explanation": "Stronger."},
            {"removed": [{"name": "Card 0"}], "added": [{"name": "Card 70"}], "explanation": "Cheap and fine."},
        ],
    }
    llm = _StubLLM(payload)
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=previous,
            change_request="make it stronger",
            plan=DeckPlan(strategy="Clones.", budget=40.0),
        )
    )
    names = {c.name for c in result.decklist}
    assert "Pricey" not in names and "Old Card" in names  # costly swap undone
    assert "Card 70" in names and "Card 0" not in names  # cheap swap kept
    assert [(s.removed[0].name, s.added[0].name) for s in result.substitutions] == [("Card 0", "Card 70")]
    assert any("undid 1 swap" in n and "Pricey" in n for n in result.notes)
    assert result.plan.budget == 40.0  # carried to the next revision
    # A revision explains its changes and comes with a guide to the whole deck.
    assert result.revision is True and result.guide is not None and result.guide.opening_hand


@pytest.mark.asyncio
async def test_revamp_gets_an_over_budget_deck_under_a_new_budget_with_visible_swaps():
    from app.services.budget import deck_total

    class _RecordingLLM(_StubLLM):
        async def revamp_deck(self, **kwargs):
            self.kwargs = kwargs
            return {"explanation": "No changes.", "substitutions": []}

    previous = _priced_deck([MagicCard(name="Pricey Ramp", count=1, category="Ramp")])
    llm = _RecordingLLM(payload={})
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa", bracket=3, previous_decklist=previous, change_request="get it under $25"
        )
    )
    # Prices were looked up for the prompt (Pricey Ramp had none in the request).
    assert llm.kwargs["budget"] == 25.0 and llm.kwargs["current_total"] > 25.0
    assert deck_total(result.decklist) <= 25.0
    assert "Pricey Ramp" not in {c.name for c in result.decklist}
    budget_swaps = [s for s in result.substitutions if s.explanation.startswith("Budget:")]
    assert [s.removed[0].name for s in budget_swaps] == ["Pricey Ramp"]
    assert result.plan.budget == 25.0


@pytest.mark.asyncio
async def test_revamp_lowers_an_existing_budget_when_asked_to_drop_it_to_an_amount():
    from app.models.schemas import DeckPlan
    from app.services.budget import deck_total

    previous = _priced_deck([MagicCard(name="Pricey Ramp", count=1, category="Ramp")])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), _StubLLM({"explanation": "x", "substitutions": []}))
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=previous,
            change_request="drop the budget to around 25 dollars",
            plan=DeckPlan(strategy="Clones.", budget=600.0),
        )
    )
    assert result.plan.budget == 25.0
    assert deck_total(result.decklist) <= 25.0


@pytest.mark.asyncio
async def test_revamp_can_lift_the_budget():
    from app.models.schemas import DeckPlan

    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), _StubLLM({"explanation": "x", "substitutions": []}))
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_priced_deck([]),
            change_request="ignore the budget, make it stronger",
            plan=DeckPlan(strategy="Clones.", budget=40.0),
        )
    )
    assert result.plan.budget is None


def test_a_card_added_by_several_swaps_is_only_added_once():
    from app.services.swaps import _apply_listed_swaps

    previous = [{"name": f"Card {i}", "count": 1} for i in range(4)]
    llm_result = {
        "decklist": [dict(c) for c in previous],
        "substitutions": [
            {"removed": [{"name": "Card 0"}], "added": [{"name": "New A"}], "explanation": "a"},
            {"removed": [{"name": "Card 1"}], "added": [{"name": "New A"}], "explanation": "again"},
            {"removed": [{"name": "Card 2"}], "added": [{"name": "Card 3"}], "explanation": "already in"},
        ],
    }
    result = _apply_listed_swaps(llm_result, previous, deck_size=4)
    assert sorted(e["name"] for e in result["decklist"]) == ["Card 1", "Card 2", "Card 3", "New A"]
    assert any("already has or another swap already adds: New A, Card 3" in n for n in result["notes"])


def test_reconcile_credits_each_added_copy_to_one_swap_only():
    from app.models.schemas import DeckSubstitution
    from app.services.swaps import _reconcile_substitutions

    previous = [{"name": "A", "count": 1}, {"name": "B", "count": 1}]
    final = [MagicCard(name="B"), MagicCard(name="New")]
    subs = [
        DeckSubstitution(removed=[MagicCard(name="A")], added=[MagicCard(name="New")], explanation="1"),
        DeckSubstitution(removed=[MagicCard(name="B")], added=[MagicCard(name="New")], explanation="2"),
    ]
    kept = _reconcile_substitutions(subs, previous, final)
    assert [(len(s.removed), len(s.added)) for s in kept] == [(1, 1)]


def test_costly_swap_keeps_its_job_with_a_cheaper_card_before_being_undone():
    from app.models.schemas import DeckSubstitution
    from app.services.card_pool import CardPool
    from app.services.swaps import _revert_costly_swaps

    deck = [
        MagicCard(name="Keeper", type_line="Creature", price="1.00"),
        MagicCard(name="Pricey Removal", category="Swap", type_line="Instant", price="9.00",
                  oracle_text="Destroy target artifact."),
        MagicCard(name="Forest", count=10, type_line="Basic Land - Forest", price="0.25"),
    ]
    sub = DeckSubstitution(
        removed=[MagicCard(name="Old Spell")], added=[MagicCard(name="Pricey Removal")], explanation="More removal."
    )
    pool = CardPool()
    pool.add({"name": "Cheap Removal", "type_line": "Instant", "prices": {"usd": "0.30"}}, "removal")
    pool.add({"name": "Cheap Draw", "type_line": "Sorcery", "prices": {"usd": "0.10"}}, "draw")
    card_data = {  # as validated during the revamp: the old deck plus every swap addition
        "old spell": {"name": "Old Spell", "type_line": "Sorcery", "prices": {"usd": "0.50"}},
        "pricey removal": {"name": "Pricey Removal", "type_line": "Instant", "prices": {"usd": "9.00"}},
    }
    notes = []
    deck, subs, stand_ins = _revert_costly_swaps(deck, [sub], card_data, 5.0, notes, candidates=pool.cards)
    assert [c.name for c in stand_ins] == ["Cheap Removal"]  # same job (role read from rules text)
    assert "Cheap Removal" in {c.name for c in deck} and "Pricey Removal" not in {c.name for c in deck}
    assert [c.name for c in subs[0].added] == ["Cheap Removal"] and "didn't fit" in subs[0].explanation
    assert any("used cheaper cards that do the same job" in n for n in notes)


# --- cards the user kept by reverting a swap ----------------------------------------------


class _KeepLLM(_StubLLM):
    async def revamp_deck(self, **kwargs):
        self.kwargs = kwargs
        return {
            "explanation": "Swapped.",
            "substitutions": [
                {"removed": [{"name": "Kept Card"}], "added": [{"name": "Card 70"}], "explanation": "Cut it."},
                {"removed": [{"name": "Card 0"}], "added": [{"name": "Card 71"}], "explanation": "Fine."},
            ],
        }


def _keep_deck():
    return _priced_deck([MagicCard(name="Kept Card", count=1, category="Theme", price="0.10")])


@pytest.mark.asyncio
async def test_revamp_never_removes_a_card_the_user_reverted_back_in():
    from app.models.schemas import DeckPlan

    llm = _KeepLLM(payload={})
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_keep_deck(),
            change_request="more draw",
            plan=DeckPlan(strategy="Clones.", kept_cards=["kept card", "Gone Card"]),
        )
    )
    assert llm.kwargs["locked_cards"] == ["Kept Card"]  # told to the model, in deck spelling
    names = {c.name for c in result.decklist}
    assert "Kept Card" in names and "Card 70" not in names  # that swap was refused
    assert "Card 71" in names and "Card 0" not in names  # other swaps still happen
    assert sum(c.count for c in result.decklist) == 99
    assert [(s.removed[0].name, s.added[0].name) for s in result.substitutions] == [("Card 0", "Card 71")]
    assert any("Kept card(s) you restored" in n for n in result.notes)
    assert result.plan.kept_cards == ["Kept Card"]  # still protected next time; cards gone from the deck drop off


@pytest.mark.asyncio
async def test_naming_a_kept_card_in_the_request_lets_it_be_swapped():
    from app.models.schemas import DeckPlan

    llm = _KeepLLM(payload={})
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_keep_deck(),
            change_request="Actually, cut Kept Card",
            plan=DeckPlan(strategy="Clones.", kept_cards=["Kept Card"]),
        )
    )
    assert llm.kwargs["locked_cards"] == []
    assert "Kept Card" not in {c.name for c in result.decklist}
    assert result.plan.kept_cards == []


@pytest.mark.asyncio
async def test_budget_enforcement_skips_kept_cards():
    from app.models.schemas import DeckPlan

    previous = _priced_deck([MagicCard(name="Pricey Ramp", count=1, category="Ramp")])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), _StubLLM({"explanation": "x", "substitutions": []}))
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=previous,
            change_request="tighten it up",
            plan=DeckPlan(strategy="Ramp.", budget=25.0, kept_cards=["Pricey Ramp"]),
        )
    )
    assert "Pricey Ramp" in {c.name for c in result.decklist}
    assert any("still over your $25.00 cap" in n for n in result.notes)


def test_fit_deck_size_never_trims_a_kept_card():
    from app.services.land_base import _fit_deck_size

    deck = [MagicCard(name=f"S{i}", type_line="Sorcery") for i in range(64)] + [
        MagicCard(name="Kept", type_line="Sorcery"),
        MagicCard(name="Mountain", count=35, type_line="Basic Land - Mountain"),
    ]
    deck = _fit_deck_size(deck, 99, {"R"}, [], protected={"Kept"})
    assert sum(c.count for c in deck) == 99 and "Kept" in {c.name for c in deck} and "S63" not in {c.name for c in deck}


def test_plan_with_only_kept_cards_adopts_the_inferred_strategy():
    from app.models.schemas import DeckPlan
    from app.services.revision_rules import _next_plan

    prior = DeckPlan(kept_cards=["Kept Card"])
    plan = _next_plan(prior, {"plan": {"changed": False, "strategy": "Go wide.", "theme_queries": ["t:goblin"]}}, [])
    assert plan.strategy == "Go wide." and plan.theme_queries == ["t:goblin"] and plan.kept_cards == ["Kept Card"]


# --- cards the user removed stay out; theme changes in revisions --------------------------


class _SwapLLM(_StubLLM):
    """Revamp stub returning fixed swaps; ``direction`` answers the revision-planning step."""

    def __init__(self, swaps, direction=None):
        super().__init__(payload={})
        self._swaps = swaps
        self._direction = direction
        self.plan_revision_calls = 0

    async def plan_revision(self, **kwargs):
        self.plan_revision_calls += 1
        self.plan_revision_kwargs = kwargs
        return self._direction

    async def revamp_deck(self, **kwargs):
        self.kwargs = kwargs
        return {"explanation": "Swapped.", "substitutions": [dict(s) for s in self._swaps]}


def _own_deck():
    """A 99-card deck whose spells aren't in the stub's search results (so stand-ins exist)."""
    spells = [MagicCard(name=f"Deck Card {i}", count=1, category="Theme", price="0.10") for i in range(60)]
    return spells + [MagicCard(name="Forest", count=39, category="Land", price="0.25")]


def _swap(removed, added):
    return {"removed": [{"name": removed}], "added": [{"name": added}], "explanation": "x"}


@pytest.mark.asyncio
async def test_revamp_never_re_adds_a_card_the_user_removed_earlier():
    from app.models.schemas import DeckPlan

    llm = _SwapLLM([_swap("Deck Card 0", "Card 70")])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_own_deck(),
            change_request="more draw",
            plan=DeckPlan(strategy="Artifacts.", cut_cards=["Card 70"]),
        )
    )
    assert llm.kwargs["cut_cards"] == ["Card 70"]  # the model is told
    names = {c.name for c in result.decklist}
    assert "Card 70" not in names and "Deck Card 0" not in names  # the swap still happens...
    assert len(result.substitutions) == 1 and result.substitutions[0].added[0].name != "Card 70"
    assert sum(c.count for c in result.decklist) == 99
    assert any("Kept out card(s) you removed" in n for n in result.notes)
    assert result.plan.cut_cards == ["Card 70", "Deck Card 0"]  # ...and its removal is remembered too


@pytest.mark.asyncio
async def test_naming_a_cut_card_lets_it_come_back():
    from app.models.schemas import DeckPlan

    llm = _SwapLLM([_swap("Deck Card 0", "Card 70")])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_own_deck(),
            change_request="bring back Card 70",
            plan=DeckPlan(strategy="Artifacts.", cut_cards=["Card 70"]),
        )
    )
    assert llm.kwargs["cut_cards"] == []
    assert "Card 70" in {c.name for c in result.decklist}
    assert result.plan.cut_cards == ["Deck Card 0"]


@pytest.mark.asyncio
async def test_revamp_removes_cards_the_user_asked_to_cut_even_if_the_model_kept_them():
    llm = _SwapLLM([_swap("Deck Card 9", "Card 71")])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_own_deck(),
            change_request="Please cut Deck Card 5 and Deck Card 6, and add more draw",
        )
    )
    assert llm.kwargs["requested_cuts"] == ["Deck Card 5", "Deck Card 6"]
    names = {c.name for c in result.decklist}
    assert {"Deck Card 5", "Deck Card 6", "Deck Card 9"}.isdisjoint(names)
    assert sum(c.count for c in result.decklist) == 99
    removed = sorted(s.removed[0].name for s in result.substitutions)
    assert removed == ["Deck Card 5", "Deck Card 6", "Deck Card 9"]
    assert set(result.plan.cut_cards) == {"Deck Card 5", "Deck Card 6", "Deck Card 9"}


@pytest.mark.asyncio
async def test_cards_picked_in_the_deck_view_are_cut_like_named_cuts():
    from app.models.schemas import DeckPlan

    llm = _SwapLLM([_swap("Deck Card 9", "Card 71")])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_own_deck(),
            change_request="add more draw",
            # Any spelling of a deck card; names not in the deck are ignored. A kept
            # (reverted-in) card the user picks is no longer locked.
            selected_cuts=["deck card 5", "Deck Card 6", "Not In Deck"],
            plan=DeckPlan(strategy="Artifacts.", kept_cards=["Deck Card 6"]),
        )
    )
    assert llm.kwargs["requested_cuts"] == ["Deck Card 5", "Deck Card 6"]
    names = {c.name for c in result.decklist}
    assert {"Deck Card 5", "Deck Card 6"}.isdisjoint(names)
    assert sum(c.count for c in result.decklist) == 99
    assert {"Deck Card 5", "Deck Card 6"} <= set(result.plan.cut_cards)


def test_requested_cuts_reads_removal_wording():
    from app.services.revision_rules import _requested_cuts

    deck = ["Sol Ring", "Arcane Signet", "Cultivate", "Mana Crypt", "Rhystic Study", "Opt", "Forest"]
    text = (
        "Replace Sol Ring with Arcane Signet, keep Cultivate. Mana Crypt has to go; "
        "I don't want Rhystic Study. Add Opt. Cut a Forest."
    )
    assert _requested_cuts(text, deck) == ["Sol Ring", "Mana Crypt", "Rhystic Study"]
    assert _requested_cuts("more removal please", deck) == []


@pytest.mark.asyncio
async def test_revamp_adds_a_subtheme_with_new_candidates_and_an_updated_plan():
    from app.models.schemas import DeckPlan

    direction = {
        "change": "subtheme",
        "concept": "Clones, plus a treasure subtheme.",
        "strategy": "Copy the commander; make treasure to ramp.",
        "theme_queries": ['o:"create a treasure"'],
        "avoid_queries": ["t:god"],
        "swap_target": 10,
    }
    llm = _SwapLLM([_swap("Deck Card 0", "Card 70")], direction=direction)
    scryfall = _PricedScryfall()
    builder = DeckBuilder(scryfall, _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            prompt="clones",
            previous_decklist=_own_deck(),
            change_request="add a small treasure subtheme",
            plan=DeckPlan(strategy="Copy the commander.", theme_queries=["otag:clone"], avoid_queries=["t:god"]),
        )
    )
    assert llm.plan_revision_calls == 1
    assert llm.kwargs["direction"]["change"] == "subtheme"
    assert llm.kwargs["plan_strategy"] == "Copy the commander; make treasure to ramp."
    assert llm.kwargs["user_prompt"] == "Clones, plus a treasure subtheme."
    assert any('o:"create a treasure"' in q for q in scryfall.searches)  # candidates for the subtheme
    assert llm.kwargs["theme_candidates"]
    assert result.plan.strategy == "Copy the commander; make treasure to ramp."
    assert result.plan.theme_queries == ['o:"create a treasure"', "otag:clone"]
    assert result.plan.concept == "Clones, plus a treasure subtheme."
    assert any("Added a subtheme" in n for n in result.notes)


@pytest.mark.asyncio
async def test_revamp_replaces_the_plan_when_asked():
    from app.models.schemas import DeckPlan

    direction = {
        "change": "new_plan",
        "concept": "Go-wide tokens.",
        "strategy": "Make lots of tokens and pump them.",
        "theme_queries": ['o:"create" o:"token"'],
        "avoid_queries": ["otag:clone"],
    }
    llm = _SwapLLM([_swap("Deck Card 0", "Card 70")], direction=direction)
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            prompt="clones",
            previous_decklist=_own_deck(),
            change_request="switch it to a tokens deck instead",
            plan=DeckPlan(strategy="Copy the commander.", theme_queries=["otag:clone"], budget=200.0),
        )
    )
    assert result.plan.theme_queries == ['o:"create" o:"token"']
    assert result.plan.avoid_queries == ["otag:clone"] and result.plan.budget == 200.0
    assert any("Game plan changed" in n for n in result.notes)


@pytest.mark.asyncio
async def test_plain_requests_skip_the_planning_step_and_keep_the_plan():
    from app.models.schemas import DeckPlan

    plan = DeckPlan(strategy="Copy the commander.", theme_queries=["otag:clone"])
    llm = _SwapLLM([], direction={"change": "none", "strategy": "x"})
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa", bracket=3, previous_decklist=_own_deck(), change_request="more removal", plan=plan
        )
    )
    assert llm.plan_revision_calls == 0
    # A theme-ish request that the planner says changes nothing keeps the plan too.
    result = await builder.revamp(
        RevampDeckRequest(
            commander="Atraxa",
            bracket=3,
            previous_decklist=_own_deck(),
            change_request="more synergy with the commander",
            plan=plan,
        )
    )
    assert llm.plan_revision_calls == 1 and llm.kwargs["direction"] is None
    assert result.plan.strategy == "Copy the commander." and result.plan.theme_queries == ["otag:clone"]


@pytest.mark.asyncio
async def test_revamp_falls_back_to_the_bundled_gamechanger_list():
    from app.constants import GAMECHANGERS

    llm = _SwapLLM([])
    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), llm)
    await builder.revamp(
        RevampDeckRequest(commander="Atraxa", bracket=2, previous_decklist=_own_deck(), change_request="tune it")
    )
    # The frontend couldn't fetch the live list: the prompt still names the game-changers.
    assert llm.kwargs["gamechangers"] == {name.lower() for name in GAMECHANGERS}


@pytest.mark.asyncio
async def test_revamp_logs_how_long_each_stage_took(caplog):
    import logging

    builder = DeckBuilder(_PricedScryfall(), _StubEDHRec(), _StubLLM({"explanation": "x", "substitutions": []}))
    with caplog.at_level(logging.INFO, logger="app.services.deck_builder"):
        await builder.revamp(
            RevampDeckRequest(
                commander="Atraxa", bracket=3, previous_decklist=_priced_deck([]), change_request="more removal"
            )
        )
    timing = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Revamp timing:")]
    assert len(timing) == 1
    assert all(stage in timing[0] for stage in ("context ", "llm ", "swaps ", "finish ", "total "))
