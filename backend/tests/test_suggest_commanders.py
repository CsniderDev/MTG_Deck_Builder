"""Commander suggestions for a deck idea that names no commander."""
import pytest

from app.models.schemas import SuggestCommandersRequest
from app.services.deck_builder import SUGGEST_COUNT, DeckBuilder, DeckBuilderError


def _card(name, type_line="Legendary Creature - Human", oracle="", price="1.00", legal="legal"):
    return {
        "name": name,
        "type_line": type_line,
        "oracle_text": oracle,
        "legalities": {"commander": legal},
        "prices": {"usd": price},
        "color_identity": ["B"],
        "image_uris": {"normal": f"{name}.jpg"},
    }


CARDS = {
    "Krenko, Mob Boss": _card("Krenko, Mob Boss", oracle="{T}: Create X 1/1 red Goblin creature tokens, where X is the number of Goblins you control."),
    "Teysa Karlov": _card("Teysa Karlov"),
    "Sol Ring": _card("Sol Ring", "Artifact"),  # can't be a commander
    "Grist, the Hunger Tide": _card("Grist, the Hunger Tide", "Legendary Planeswalker - Grist", "Grist, the Hunger Tide can be your commander."),
    "Golos, Tireless Pilgrim": _card("Golos, Tireless Pilgrim", legal="banned"),
    "Pricey Legend": _card("Pricey Legend", price="90.00"),
    "Edgar Markov": _card("Edgar Markov"),
    "Elas il-Kor, Sadistic Pilgrim": _card("Elas il-Kor, Sadistic Pilgrim"),
    "Brindle Shoat Lord": _card("Brindle Shoat Lord"),
    "Meren of Clan Nel Toth": _card("Meren of Clan Nel Toth"),
}


class _Scryfall:
    async def get_collection(self, names, recover=True):
        return [CARDS[name] for name in names if name in CARDS]


class _LLM:
    enabled = True
    last_failure_reason = None

    def __init__(self, answers, grounded=None):
        self.answers = list(answers)
        self.calls = []
        self.grounded = grounded  # reasons the grounding call returns, by name
        self.ground_calls = []

    async def suggest_commanders(self, **kwargs):
        self.calls.append(kwargs)
        names = self.answers.pop(0) if self.answers else []
        if names is None:  # a malformed reply
            return None
        return {"commanders": [{"name": n, "reason": f"{n} fits."} for n in names]}

    async def ground_commander_reasons(self, idea, commanders):
        self.ground_calls.append((idea, commanders))
        if self.grounded is None:
            return None
        return {"reasons": [
            {"name": n, "reason": r, "fits": not r.startswith("misfit")} for n, r in self.grounded.items()
        ]}


def _builder(llm):
    return DeckBuilder(_Scryfall(), object(), llm)


async def test_suggestions_are_checked_and_topped_up():
    llm = _LLM([
        # Made-up, not a commander, banned, already shown, too pricey for $200, and three good ones.
        ["Krenko, Mob Boss", "Imaginary Legend", "Sol Ring", "Golos, Tireless Pilgrim", "Teysa Karlov",
         "Pricey Legend", "Grist, the Hunger Tide", "Edgar Markov"],
        ["Elas il-Kor, Sadistic Pilgrim", "Edgar Markov", "Meren of Clan Nel Toth"],
    ])
    result = await _builder(llm).suggest_commanders(
        SuggestCommandersRequest(prompt="aristocrats that drain the table", bracket=3, budget=200, exclude=["Teysa Karlov"])
    )
    names = [s.card.name for s in result.suggestions]
    assert names == [
        "Krenko, Mob Boss", "Grist, the Hunger Tide", "Edgar Markov", "Elas il-Kor, Sadistic Pilgrim",
        "Meren of Clan Nel Toth",
    ]
    assert len(names) == SUGGEST_COUNT
    assert result.suggestions[0].reason == "Krenko, Mob Boss fits."
    assert result.suggestions[0].card.image_uris.normal == "Krenko, Mob Boss.jpg"
    # The second call asks only for the missing ones (plus spares) and excludes what was found.
    assert llm.calls[1]["count"] < llm.calls[0]["count"]
    assert {"Teysa Karlov", "Krenko, Mob Boss", "Edgar Markov"} <= set(llm.calls[1]["exclude"])


async def test_reasons_are_rewritten_from_the_real_rules_text():
    names = ["Krenko, Mob Boss", "Edgar Markov", "Teysa Karlov", "Meren of Clan Nel Toth", "Brindle Shoat Lord"]
    llm = _LLM([names], grounded={"krenko, mob boss": "Taps to make a Goblin for each Goblin you control."})
    result = await _builder(llm).suggest_commanders(SuggestCommandersRequest(prompt="goblins", bracket=2))
    idea, sent = llm.ground_calls[0]
    assert idea == "goblins"
    assert sent[0] == ("Krenko, Mob Boss", CARDS["Krenko, Mob Boss"]["oracle_text"])
    assert [n for n, _ in sent] == names
    # Matched by name (any case); a card the answer skips keeps its first reason.
    assert result.suggestions[0].reason == "Taps to make a Goblin for each Goblin you control."
    assert result.suggestions[1].reason == "Edgar Markov fits."


async def test_commanders_whose_text_misses_the_idea_give_way_to_spares():
    names = ["Krenko, Mob Boss", "Edgar Markov", "Teysa Karlov", "Meren of Clan Nel Toth", "Brindle Shoat Lord",
             "Elas il-Kor, Sadistic Pilgrim", "Grist, the Hunger Tide"]
    llm = _LLM([names], grounded={"Edgar Markov": "misfit: makes vampires.", "Teysa Karlov": "Doubles death triggers."})
    result = await _builder(llm).suggest_commanders(SuggestCommandersRequest(prompt="aristocrats", bracket=2))
    # Seven valid picks were sent to grounding (five plus two spares), one call only.
    assert len(llm.ground_calls[0][1]) == 7 and len(llm.calls) == 1
    assert [s.card.name for s in result.suggestions] == [
        "Krenko, Mob Boss", "Teysa Karlov", "Meren of Clan Nel Toth", "Brindle Shoat Lord",
        "Elas il-Kor, Sadistic Pilgrim",
    ]


async def test_misfits_are_dropped_even_if_fewer_remain():
    names = ["Krenko, Mob Boss", "Edgar Markov", "Teysa Karlov", "Meren of Clan Nel Toth", "Brindle Shoat Lord"]
    llm = _LLM([names], grounded={"Krenko, Mob Boss": "misfit: goblins."})
    result = await _builder(llm).suggest_commanders(SuggestCommandersRequest(prompt="aristocrats", bracket=2))
    assert [s.card.name for s in result.suggestions] == names[1:]
    # All misfits: still show them rather than nothing.
    llm = _LLM([names[:1]], grounded={"Krenko, Mob Boss": "misfit: goblins."})
    result = await _builder(llm).suggest_commanders(SuggestCommandersRequest(prompt="aristocrats", bracket=2))
    assert [s.card.name for s in result.suggestions] == ["Krenko, Mob Boss"]


async def test_a_malformed_first_reply_is_asked_again():
    names = ["Krenko, Mob Boss", "Edgar Markov", "Teysa Karlov", "Meren of Clan Nel Toth", "Brindle Shoat Lord"]
    llm = _LLM([None, names])
    result = await _builder(llm).suggest_commanders(SuggestCommandersRequest(prompt="goblins"))
    assert len(llm.calls) == 2 and len(result.suggestions) == 5
    with pytest.raises(DeckBuilderError, match="Couldn't get commander ideas"):
        await _builder(_LLM([None, None])).suggest_commanders(SuggestCommandersRequest(prompt="goblins"))


async def test_identical_idea_is_answered_from_cache():
    llm = _LLM([["Krenko, Mob Boss", "Edgar Markov", "Teysa Karlov", "Meren of Clan Nel Toth", "Brindle Shoat Lord"]])
    builder = _builder(llm)
    request = SuggestCommandersRequest(prompt="goblins", bracket=2)
    first = await builder.suggest_commanders(request)
    second = await builder.suggest_commanders(request)
    assert first == second and len(llm.calls) == 1


async def test_without_the_llm_suggestions_are_refused():
    llm = _LLM([])
    llm.enabled = False
    with pytest.raises(DeckBuilderError, match="needs the LLM"):
        await _builder(llm).suggest_commanders(SuggestCommandersRequest(prompt="goblins"))
