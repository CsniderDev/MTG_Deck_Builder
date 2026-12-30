"""End-to-end API tests using FastAPI's TestClient with stubbed services."""
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.services.deck_builder import DeckBuilder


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


class _StubScryfall:
    async def resolve_commander(self, name: str) -> dict[str, Any]:
        if "atraxa" not in name.lower():
            from app.services.scryfall import ScryfallError
            raise ScryfallError("not legal")
        return ATRAXA

    async def autocomplete_commanders(
        self, query: str, commander_only: bool = True, limit: int = 15
    ) -> list[str]:
        if not (query or "").strip():
            return []
        if "atra" in query.lower():
            return ["Atraxa, Praetors' Voice", "Atraxa, Grand Unifier"]
        return []

    async def get_collection(self, names: list[str], **_) -> list[dict[str, Any]]:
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
        ]

    async def getBannedList(self) -> list[str]:
        return ["Black Lotus"]

    async def getGamechangers(self) -> list[str]:
        return ["Rhystic Study", "Smothering Tithe"]

    async def get_card(self, name: str) -> dict[str, Any]:
        return {
            "id": f"id-{name.lower().replace(' ', '-')}",
            "name": name,
            "type_line": "Legendary Creature - Test",
            "oracle_text": "Partner (You can have two commanders if both have partner.)",
            "legalities": {"commander": "legal"},
            "color_identity": ["W", "U"],
            "image_uris": {"normal": f"https://img.test/{name.lower().replace(' ', '-')}.jpg"},
        }

    async def get_commander_companion_options(self, name: str) -> dict[str, Any]:
        if "tymna" in name.lower():
            return {
                "primary_name": "Tymna the Weaver",
                "relationship": "Partner",
                "secondary_kind": "commander",
                "options": ["Thrasios, Triton Hero", "Kraum, Ludevic's Opus"],
            }
        return {"primary_name": name, "relationship": None, "secondary_kind": None, "options": []}

    async def aclose(self):
        pass


class _StubEDHRec:
    async def commander_page(self, name: str) -> dict[str, Any]:
        return {}

    @staticmethod
    def extract_recommendations(page):
        return {"Top Cards": [{"name": "Sol Ring"}, {"name": "Arcane Signet"}]}

    async def aclose(self):
        pass


class _StubLLM:
    def __init__(self, payload=None, enabled=False):
        self._payload = payload
        self.enabled = enabled

    async def build_deck(self, **_):
        return self._payload

    async def revamp_deck(self, **_):
        return self._payload

    async def write_guide(self, **_):
        return None

    async def research_cards(self, **_):
        return None


@pytest.fixture
def client(monkeypatch):
    # Build the app with stubbed services, bypassing the real lifespan.
    app = main_module.app
    scryfall = _StubScryfall()
    builder = DeckBuilder(scryfall, _StubEDHRec(), _StubLLM())
    app.state.builder = builder
    app.state.scryfall = scryfall
    app.state.llm = builder._llm  # type: ignore[attr-defined]
    # Rate-limit storage is process-wide on the shared `limiter`; reset it so one
    # test's requests never count against another test's limit.
    main_module.limiter.reset()
    return TestClient(app)


def test_health_endpoint(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["llm_enabled"] is False
    assert "llm_calls_today" in body
    assert "llm_daily_call_limit" in body


def test_build_endpoint_rate_limited_after_five_per_minute(client):
    payload = {"commander": "Atraxa", "bracket": 3, "prompt": ""}
    for _ in range(5):
        response = client.post("/api/decks/build", json=payload)
        assert response.status_code == 200, response.text
    limited = client.post("/api/decks/build", json=payload)
    assert limited.status_code == 429
    assert "rate limit" in limited.json()["detail"].lower()


def test_build_endpoint_success(client):
    response = client.post(
        "/api/decks/build",
        json={"commander": "Atraxa", "bracket": 3, "prompt": ""},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == 1
    assert body["bracket"] == 3
    assert body["commander"]["name"] == "Atraxa, Praetors' Voice"
    assert body["commander"]["image_uris"]["normal"] == "https://img.test/atraxa-normal.jpg"
    assert body["source"] == "heuristic"
    assert body["substitutions"] == []
    total = sum(c["count"] for c in body["decklist"])
    assert total == 99
    sol_ring = next(card for card in body["decklist"] if card["name"] == "Sol Ring")
    assert sol_ring["image_uris"]["normal"] == "https://img.test/sol-ring.jpg"


def test_banned_list_endpoint_returns_named_payload(client):
    response = client.get("/api/banned")
    assert response.status_code == 200
    assert response.json() == {"banned_list": ["Black Lotus"]}


def test_gamechangers_endpoint_returns_named_payload(client):
    response = client.get("/api/gamechangers")
    assert response.status_code == 200
    assert response.json() == {"gamechangers": ["Rhystic Study", "Smothering Tithe"]}


def test_build_endpoint_rejects_prompt_without_llm(client):
    response = client.post(
        "/api/decks/build",
        json={"commander": "Atraxa", "bracket": 3, "prompt": "go infinite with combos"},
    )
    assert response.status_code == 400
    assert "gemini" in response.json()["detail"].lower()


def test_build_endpoint_rejects_unknown_commander(client):
    response = client.post(
        "/api/decks/build",
        json={"commander": "Not A Commander", "bracket": 2, "prompt": ""},
    )
    assert response.status_code == 400
    assert "not legal" in response.json()["detail"].lower()


def test_build_endpoint_validates_bracket(client):
    response = client.post(
        "/api/decks/build",
        json={"commander": "Atraxa", "bracket": 7, "prompt": ""},
    )
    assert response.status_code == 422


def test_build_endpoint_requires_commander(client):
    response = client.post(
        "/api/decks/build",
        json={"commander": "", "bracket": 2, "prompt": ""},
    )
    assert response.status_code == 422


def test_autocomplete_endpoint_returns_suggestions(client):
    response = client.get("/api/cards/autocomplete", params={"q": "atra"})
    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == [
        "Atraxa, Praetors' Voice",
        "Atraxa, Grand Unifier",
    ]


def test_autocomplete_endpoint_returns_empty_when_no_matches(client):
    response = client.get("/api/cards/autocomplete", params={"q": "zzzzzz"})
    assert response.status_code == 200
    assert response.json() == {"suggestions": []}


def test_autocomplete_endpoint_requires_query(client):
    response = client.get("/api/cards/autocomplete", params={"q": ""})
    assert response.status_code == 422


def test_commander_options_endpoint_returns_partner_choices(client):
    response = client.get("/api/cards/commander-options", params={"q": "Tymna the Weaver"})
    assert response.status_code == 200
    assert response.json() == {
        "primary_name": "Tymna the Weaver",
        "relationship": "Partner",
        "secondary_kind": "commander",
        "options": ["Thrasios, Triton Hero", "Kraum, Ludevic's Opus"],
    }


def test_revamp_endpoint_success(client):
    response = client.post(
        "/api/decks/revamp",
        json={
            "commander": "Atraxa",
            "bracket": 3,
            "prompt": "",
            "previous_version": 1,
            "previous_decklist": [{"name": "Sol Ring", "count": 1}],
            "change_request": "swap some cards",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == 1
    assert body["substitutions"] == []
    assert sum(c["count"] for c in body["decklist"]) == 99


def test_production_health_hides_usage_counters_except_from_the_admin(client, monkeypatch):
    monkeypatch.setattr(main_module.settings, "app_env", "production")
    monkeypatch.setattr(main_module.settings, "admin_token", "a-long-random-admin-token")
    public = client.get("/api/health").json()
    assert public["status"] == "ok" and "llm_enabled" in public
    assert "llm_calls_today" not in public and "builds_running" not in public
    wrong = client.get("/api/health", headers={"X-Admin-Token": "guess"}).json()
    assert "llm_calls_today" not in wrong
    admin = client.get("/api/health", headers={"X-Admin-Token": "a-long-random-admin-token"}).json()
    assert "llm_calls_today" in admin and "llm_daily_token_limit" in admin


def test_revamp_text_fields_are_size_limited(client):
    deck = [{"name": "Sol Ring", "count": 1}]
    base = {"bracket": 3, "previous_decklist": deck, "change_request": "more ramp"}
    assert client.post("/api/decks/revamp", json={**base, "commander": "A" * 201}).status_code == 422
    assert client.post("/api/decks/revamp", json={**base, "commander": "Atraxa", "prompt": "x" * 4001}).status_code == 422


def test_access_code_required_when_configured(client, monkeypatch):
    monkeypatch.setattr(main_module.settings, "access_code", "friends-only")
    payload = {"commander": "Atraxa", "bracket": 3, "prompt": ""}

    assert client.get("/api/health").json()["access_code_required"] is True
    missing = client.post("/api/decks/build", json=payload)
    assert missing.status_code == 401
    assert "access code" in missing.json()["detail"].lower()
    wrong = client.post("/api/decks/build", json=payload, headers={"X-Access-Code": "nope"})
    assert wrong.status_code == 401
    ok = client.post("/api/decks/build", json=payload, headers={"X-Access-Code": "friends-only"})
    assert ok.status_code == 200, ok.text


def test_access_code_not_required_by_default(client):
    assert client.get("/api/health").json()["access_code_required"] is False
    response = client.post("/api/decks/build", json={"commander": "Atraxa", "bracket": 3, "prompt": ""})
    assert response.status_code == 200


async def test_work_is_cancelled_when_the_client_disconnects():
    import asyncio

    from app.main import ClientDisconnected, _run_while_connected

    cancelled = asyncio.Event()

    async def slow_build():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class _GoneRequest:
        url = type("U", (), {"path": "/api/decks/build"})()

        async def is_disconnected(self):
            return True

    with pytest.raises(ClientDisconnected):
        await _run_while_connected(_GoneRequest(), slow_build())
    assert cancelled.is_set()


async def test_work_finishes_while_the_client_stays_connected():
    import asyncio

    from app.main import _run_while_connected

    class _HereRequest:
        async def is_disconnected(self):
            return False

    async def quick_build():
        await asyncio.sleep(0.01)
        return "deck"

    assert await _run_while_connected(_HereRequest(), quick_build()) == "deck"


def test_suggest_commanders_route_needs_the_llm(client):
    response = client.post("/api/commanders/suggest", json={"prompt": "goblin tokens", "bracket": 2})
    assert response.status_code == 400
    assert "needs the LLM" in response.json()["detail"]
    assert client.post("/api/commanders/suggest", json={"prompt": ""}).status_code == 422


def test_advise_route_needs_the_llm_and_limits_fields(client):
    deck = [{"name": "Sol Ring", "count": 1}]
    response = client.post(
        "/api/decks/advise", json={"commander": "Tatyova, Benthic Druid", "bracket": 3, "decklist": deck}
    )
    assert response.status_code == 400
    assert "need the LLM" in response.json()["detail"]
    assert client.post("/api/decks/advise", json={"commander": "x", "bracket": 3, "decklist": []}).status_code == 422
    too_long = {"commander": "x", "bracket": 3, "decklist": deck, "alteration": "a" * 1001}
    assert client.post("/api/decks/advise", json=too_long).status_code == 422
    bad_mode = {"commander": "x", "bracket": 3, "decklist": deck, "mode": "edit"}
    assert client.post("/api/decks/advise", json=bad_mode).status_code == 422
