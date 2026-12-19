"""Deployment guards: client IP, body size, Origin, Turnstile, build slots, LLM caps."""
import asyncio

import httpx
import pytest
import respx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import guards
from app import main as main_module
from app.config import Settings
from app.services.llm import LLMService, llm_call_scope

from .test_api import client  # noqa: F401 - the stubbed-app fixture
from .test_llm import _service_with_fake

_OK = '{"ok": true}'


@pytest.fixture
def settings(monkeypatch):
    """Settings the guards read, isolated from backend/.env and other tests."""
    value = Settings(_env_file=None, frontend_origin="https://decks.example.com")
    monkeypatch.setattr(guards, "get_settings", lambda: value)
    main_module.build_slots.reset()
    return value


def _request(headers=None, client_host="10.0.0.1"):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw, "client": (client_host, 1234), "path": "/api/decks/build"})


# --- Client IP ---------------------------------------------------------------------


def test_client_ip_ignores_forwarded_headers_by_default(settings):
    assert guards.client_ip(_request({"X-Forwarded-For": "1.2.3.4"})) == "10.0.0.1"


def test_client_ip_reads_x_forwarded_for_from_the_right(settings):
    settings.trust_x_forwarded_for = True
    # The client forged "6.6.6.6"; the proxy appended the real address.
    assert guards.client_ip(_request({"X-Forwarded-For": "6.6.6.6, 1.2.3.4"})) == "1.2.3.4"
    settings.trusted_proxy_hops = 2
    assert guards.client_ip(_request({"X-Forwarded-For": "6.6.6.6, 1.2.3.4, 10.1.1.1"})) == "1.2.3.4"


def test_client_ip_header(settings):
    settings.client_ip_header = "CF-Connecting-IP"
    assert guards.client_ip(_request({"CF-Connecting-IP": "5.5.5.5"})) == "5.5.5.5"


# --- Body size / Origin ------------------------------------------------------------


def test_oversized_body_is_refused(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(guards.get_settings(), "max_body_bytes", 100)
    response = client.post("/api/decks/build", content=b"x" * 500, headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_origin_check(settings):
    guards.check_origin(_request())  # not enforced outside production
    settings.app_env = "production"
    with pytest.raises(HTTPException) as exc:
        guards.check_origin(_request({"Origin": "https://evil.example"}))
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException):
        guards.check_origin(_request())
    guards.check_origin(_request({"Origin": "https://decks.example.com"}))


def test_build_route_checks_origin_before_any_work(client, settings):  # noqa: F811
    settings.enforce_origin = True
    response = client.post("/api/decks/build", json={"commander": "Atraxa", "bracket": 3})
    assert response.status_code == 403


# --- Turnstile -----------------------------------------------------------------------


async def _verify(settings, reply, action="build"):
    settings.turnstile_secret_key = "secret"
    with respx.mock() as router:
        router.post(guards.TURNSTILE_VERIFY_URL).mock(return_value=httpx.Response(200, json=reply))
        return await guards.verify_turnstile("token", "1.2.3.4", action)


async def test_turnstile_checks_hostname_and_action(settings):
    good = {"success": True, "hostname": "decks.example.com", "action": "build"}
    assert await _verify(settings, good)
    assert not await _verify(settings, {**good, "hostname": "elsewhere.example"})
    assert not await _verify(settings, good, action="revamp")
    assert not await _verify(settings, {"success": False, "error-codes": ["timeout-or-duplicate"]})


async def test_turnstile_requires_a_token_when_configured(settings):
    settings.turnstile_secret_key = "secret"
    assert not await guards.verify_turnstile(None, "1.2.3.4", "build")
    settings.turnstile_secret_key = ""
    assert await guards.verify_turnstile(None, "1.2.3.4", "build")


# --- Build slots -------------------------------------------------------------------


async def test_build_slots_limit_per_client_and_overall(settings):
    settings.max_concurrent_builds = 2
    slots = guards.BuildSlots()
    async with slots.acquire("a"):
        with pytest.raises(HTTPException) as same_client:
            async with slots.acquire("a"):
                pass
        assert same_client.value.status_code == 429
        async with slots.acquire("b"):
            with pytest.raises(HTTPException) as full:
                async with slots.acquire("c"):
                    pass
            assert full.value.status_code == 503
    assert slots.running == 0


# --- Production settings ----------------------------------------------------------


def test_production_needs_turnstile_and_a_real_origin():
    guards.validate_production_settings(Settings(_env_file=None))  # development: anything goes
    with pytest.raises(RuntimeError, match="TURNSTILE_SECRET_KEY"):
        guards.validate_production_settings(
            Settings(_env_file=None, app_env="production", frontend_origin="https://decks.example.com")
        )
    with pytest.raises(RuntimeError, match="FRONTEND_ORIGIN"):
        guards.validate_production_settings(Settings(_env_file=None, app_env="production", turnstile_secret_key="s"))
    with pytest.raises(RuntimeError, match="ACCESS_CODE"):
        guards.validate_production_settings(
            Settings(
                _env_file=None,
                app_env="production",
                frontend_origin="https://decks.example.com",
                allow_without_turnstile=True,
            )
        )
    guards.validate_production_settings(
        Settings(_env_file=None, app_env="production", frontend_origin="https://decks.example.com", turnstile_secret_key="s")
    )


# --- LLM caps ------------------------------------------------------------------------


async def test_llm_call_cap_per_request(monkeypatch):
    svc = _service_with_fake(monkeypatch, [_OK, _OK, _OK])
    with llm_call_scope(2):
        assert await svc._generate_json("a") == {"ok": True}
        # Tasks started inside the scope share its count.
        assert await asyncio.ensure_future(svc._generate_json("b")) == {"ok": True}
        assert await svc._generate_json("c") is None
        assert "2 LLM calls" in svc.last_failure_reason
    assert await svc._generate_json("d") == {"ok": True}  # outside any request: no cap


async def test_daily_token_budget(monkeypatch):
    svc = _service_with_fake(monkeypatch, [_OK, _OK], _daily_token_limit=50)
    assert await svc._generate_json("x" * 100) == {"ok": True}  # ~25 + reply tokens
    assert svc.tokens_today > 25
    assert await svc._generate_json("x" * 100) is None
    assert svc._provider.calls == 1
    assert "daily LLM limit" in svc.last_failure_reason


def test_health_reports_token_usage(client):  # noqa: F811
    body = client.get("/api/health").json()
    assert "llm_tokens_today" in body and "builds_running" in body


def test_llm_service_type_still_exposes_limits():
    assert hasattr(LLMService, "tokens_today") and hasattr(LLMService, "daily_token_limit")


def test_oversized_streamed_body_is_refused(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(guards.get_settings(), "max_body_bytes", 100)

    def chunks():
        for _ in range(10):
            yield b"x" * 50

    response = client.post("/api/decks/build", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
