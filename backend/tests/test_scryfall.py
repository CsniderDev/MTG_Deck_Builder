import httpx
import pytest
import respx

from app.services.scryfall import ScryfallClient, ScryfallError


def _atraxa():
    return {
        "name": "Atraxa, Praetors' Voice",
        "type_line": "Legendary Creature - Phyrexian Angel Horror",
        "oracle_text": "Flying, vigilance, deathtouch, lifelink",
        "legalities": {"commander": "legal"},
        "color_identity": ["W", "U", "B", "G"],
    }


@pytest.mark.asyncio
async def test_resolve_commander_accepts_legendary_creature():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(return_value=httpx.Response(200, json=_atraxa()))
        client = ScryfallClient()
        try:
            card = await client.resolve_commander("atraxa")
        finally:
            await client.aclose()
    assert card["name"] == "Atraxa, Praetors' Voice"


@pytest.mark.asyncio
async def test_resolve_commander_accepts_planeswalker_with_clause():
    card_payload = {
        "name": "Freyalise, Llanowar's Fury",
        "type_line": "Legendary Planeswalker - Freyalise",
        "oracle_text": "Freyalise, Llanowar's Fury can be your commander.",
        "legalities": {"commander": "legal"},
        "color_identity": ["G"],
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(return_value=httpx.Response(200, json=card_payload))
        client = ScryfallClient()
        try:
            card = await client.resolve_commander("freyalise")
        finally:
            await client.aclose()
    assert card["name"].startswith("Freyalise")


@pytest.mark.asyncio
async def test_resolve_commander_rejects_non_legendary():
    payload = {
        "name": "Llanowar Elves",
        "type_line": "Creature - Elf Druid",
        "oracle_text": "{T}: Add {G}.",
        "legalities": {"commander": "legal"},
        "color_identity": ["G"],
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(return_value=httpx.Response(200, json=payload))
        client = ScryfallClient()
        try:
            with pytest.raises(ScryfallError):
                await client.resolve_commander("llanowar elves")
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_resolve_commander_rejects_banned_commander():
    payload = {
        "name": "Golos, Tireless Pilgrim",
        "type_line": "Legendary Artifact Creature - Scout",
        "oracle_text": "...",
        "legalities": {"commander": "banned"},
        "color_identity": ["W", "U", "B", "R", "G"],
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(return_value=httpx.Response(200, json=payload))
        client = ScryfallClient()
        try:
            with pytest.raises(ScryfallError):
                await client.resolve_commander("golos")
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_named_404_raises():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(return_value=httpx.Response(404))
        client = ScryfallClient()
        try:
            with pytest.raises(ScryfallError):
                await client.named("doesnotexist")
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_autocomplete_commanders_returns_unique_names_in_order():
    payload = {
        "data": [
            {"name": "Atraxa, Praetors' Voice"},
            {"name": "Atraxa, Grand Unifier"},
            {"name": "Atraxa, Praetors' Voice"},  # duplicate, should be dropped
            {"name": "Atraxa, Praetors' Voice"},
        ]
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.get("/cards/search").mock(return_value=httpx.Response(200, json=payload))
        client = ScryfallClient()
        try:
            names = await client.autocomplete_commanders("atra")
        finally:
            await client.aclose()
    assert names == ["Atraxa, Praetors' Voice", "Atraxa, Grand Unifier"]
    call = route.calls.last.request
    assert "is%3Acommander" in str(call.url) or "is:commander" in str(call.url)


@pytest.mark.asyncio
async def test_autocomplete_commanders_returns_empty_on_404():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/search").mock(return_value=httpx.Response(404))
        client = ScryfallClient()
        try:
            names = await client.autocomplete_commanders("zzzzz")
        finally:
            await client.aclose()
    assert names == []


@pytest.mark.asyncio
async def test_autocomplete_commanders_empty_query_skips_request():
    with respx.mock(base_url="https://api.scryfall.com", assert_all_called=False) as router:
        route = router.get("/cards/search").mock(return_value=httpx.Response(200, json={"data": []}))
        client = ScryfallClient()
        try:
            assert await client.autocomplete_commanders("") == []
            assert await client.autocomplete_commanders("   ") == []
        finally:
            await client.aclose()
    assert route.call_count == 0


@pytest.mark.asyncio
async def test_autocomplete_commanders_broad_mode_uses_autocomplete_endpoint():
    payload = {"data": ["Lightning Bolt", "Lightning Strike", "Lightning Helix"]}
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.get("/cards/autocomplete").mock(return_value=httpx.Response(200, json=payload))
        client = ScryfallClient()
        try:
            names = await client.autocomplete_commanders("light", commander_only=False, limit=2)
        finally:
            await client.aclose()
    assert names == ["Lightning Bolt", "Lightning Strike"]
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_get_card_falls_back_to_fuzzy():
    call_count = {"n": 0}

    def handler(request):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx.Response(404)
        return httpx.Response(200, json=_atraxa())

    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(side_effect=handler)
        client = ScryfallClient()
        try:
            card = await client.get_card("atraxa")
        finally:
            await client.aclose()
    assert card is not None
    assert card["name"] == "Atraxa, Praetors' Voice"
    assert call_count["n"] == 2


@pytest.mark.asyncio
async def test_get_collection_caches_cards_across_calls():
    payload = {
        "data": [
            {"name": "Sol Ring", "legalities": {"commander": "legal"}},
            {"name": "Arcane Signet", "legalities": {"commander": "legal"}},
        ]
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.post("/cards/collection").mock(return_value=httpx.Response(200, json=payload))
        client = ScryfallClient()
        try:
            cards = await client.get_collection(["Sol Ring", "Arcane Signet"])
            again = await client.get_collection(["Sol Ring"])
        finally:
            await client.aclose()
    assert [card["name"] for card in cards] == ["Sol Ring", "Arcane Signet"]
    assert [card["name"] for card in again] == ["Sol Ring"]
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_get_collection_strips_trailing_set_code_and_collector_number():
    payload = {
        "data": [
            {"name": "Sol Ring", "legalities": {"commander": "legal"}},
            {"name": "Arcane Signet", "legalities": {"commander": "legal"}},
        ]
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.post("/cards/collection").mock(return_value=httpx.Response(200, json=payload))
        client = ScryfallClient()
        try:
            cards = await client.get_collection(["Sol Ring (OTJ) 251", "Arcane Signet [MKM]148*"])
        finally:
            await client.aclose()
    identifiers = route.calls.last.request.read().decode("utf-8")
    assert 'Sol Ring' in identifiers
    assert 'Arcane Signet' in identifiers
    assert 'OTJ' not in identifiers
    assert 'MKM' not in identifiers
    assert [card["name"] for card in cards] == ["Sol Ring", "Arcane Signet"]


@pytest.mark.asyncio
async def test_get_card_strips_trailing_set_code_and_collector_number():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.get("/cards/named").mock(return_value=httpx.Response(200, json=_atraxa()))
        client = ScryfallClient()
        try:
            card = await client.get_card("Atraxa, Praetors' Voice [MUL] 123★")
        finally:
            await client.aclose()
    assert card is not None
    assert card["name"] == "Atraxa, Praetors' Voice"
    assert "MUL" not in str(route.calls.last.request.url)


@pytest.mark.asyncio
async def test_get_commander_companion_options_returns_partner_choices():
    tymna = {
        "name": "Tymna the Weaver",
        "type_line": "Legendary Creature - Human Cleric",
        "oracle_text": "Partner (You can have two commanders if both have partner.)",
        "legalities": {"commander": "legal"},
        "color_identity": ["W", "B"],
    }
    partner_search = {
        "data": [
            tymna,
            {
                "name": "Thrasios, Triton Hero",
                "type_line": "Legendary Creature - Merfolk Wizard",
                "oracle_text": "Partner (You can have two commanders if both have partner.)",
                "legalities": {"commander": "legal"},
                "color_identity": ["G", "U"],
            },
            {
                "name": "Frodo, Adventurous Hobbit",
                "type_line": "Legendary Creature - Halfling Scout",
                "oracle_text": "Partner—Friends forever",
                "legalities": {"commander": "legal"},
                "color_identity": ["W"],
            },
        ]
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/named").mock(return_value=httpx.Response(200, json=tymna))
        router.get("/cards/search").mock(return_value=httpx.Response(200, json=partner_search))
        client = ScryfallClient()
        try:
            payload = await client.get_commander_companion_options("Tymna the Weaver")
        finally:
            await client.aclose()
    assert payload["relationship"] == "Partner"
    assert payload["secondary_kind"] == "commander"
    assert payload["options"] == ["Thrasios, Triton Hero"]


@pytest.mark.asyncio
async def test_rate_limited_request_is_retried_after_retry_after(monkeypatch):
    import app.services.scryfall as scryfall_module

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(scryfall_module.asyncio, "sleep", fake_sleep)
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.get("/cards/named").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "2"}, json={"object": "error"}),
                httpx.Response(200, json=_atraxa()),
            ]
        )
        client = ScryfallClient()
        try:
            card = await client.named("atraxa")
        finally:
            await client.aclose()
    assert card["name"] == "Atraxa, Praetors' Voice"
    assert route.call_count == 2
    assert 2.0 in sleeps


@pytest.mark.asyncio
async def test_search_returns_empty_list_when_nothing_matches():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/search").mock(return_value=httpx.Response(404, json={"object": "error"}))
        client = ScryfallClient()
        try:
            assert await client.search("o:nothingmatchesthis") == []
        finally:
            await client.aclose()


def _commander_page(names, has_more):
    return httpx.Response(200, json={"data": [{"name": n} for n in names], "has_more": has_more})


@pytest.mark.asyncio
async def test_commander_index_loads_every_page_and_answers_without_scryfall():
    pages = {
        "1": _commander_page(["Atraxa, Praetors' Voice", "Edgar Markov", "Caesar, Legion's Emperor"], True),
        "2": _commander_page(["Lim-Dûl the Necromancer", "Marchesa, the Black Rose"], False),
    }
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.get("/cards/search").mock(
            side_effect=lambda request: pages[request.url.params["page"]]
        )
        client = ScryfallClient()
        try:
            await client.load_commander_index()
            assert route.call_count == 2
            assert await client.autocomplete_commanders("caesar") == ["Caesar, Legion's Emperor"]
            # Apostrophes, accents and hyphens don't have to be typed.
            assert await client.autocomplete_commanders("legions emp") == ["Caesar, Legion's Emperor"]
            assert await client.autocomplete_commanders("lim dul") == ["Lim-Dûl the Necromancer"]
            assert route.call_count == 2  # no live searches
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_commander_index_ranks_name_starts_first_then_most_played():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/search").mock(
            return_value=_commander_page(["Edgar Markov", "Marchesa, the Black Rose", "Markov Baron"], False)
        )
        client = ScryfallClient()
        try:
            await client.load_commander_index()
            # Names starting with the query come first, then most played first.
            assert await client.autocomplete_commanders("mar") == [
                "Marchesa, the Black Rose", "Markov Baron", "Edgar Markov",
            ]
            assert await client.autocomplete_commanders("markov") == ["Markov Baron", "Edgar Markov"]
            assert await client.autocomplete_commanders("mar", limit=1) == ["Marchesa, the Black Rose"]
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_unknown_name_falls_back_to_a_cached_live_search():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        route = router.get("/cards/search").mock(
            side_effect=lambda request: (
                _commander_page(["Edgar Markov"], False)
                if "page" in request.url.params
                else _commander_page(["Brand New Commander"], False)
            )
        )
        client = ScryfallClient()
        try:
            await client.load_commander_index()
            assert await client.autocomplete_commanders("brand new") == ["Brand New Commander"]
            assert await client.autocomplete_commanders("Brand New") == ["Brand New Commander"]
            assert route.call_count == 2  # index page + one live search, then cached
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_failed_index_load_keeps_live_search_working():
    with respx.mock(base_url="https://api.scryfall.com") as router:
        router.get("/cards/search").mock(
            side_effect=[httpx.Response(500), _commander_page(["Atraxa, Praetors' Voice"], False)]
        )
        client = ScryfallClient()
        try:
            await client.load_commander_index()
            assert await client.autocomplete_commanders("atra") == ["Atraxa, Praetors' Voice"]
        finally:
            await client.aclose()
