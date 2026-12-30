"""Guards that decide whether a request may spend LLM calls.

Only ``/api/decks/build`` and ``/api/decks/revamp`` call the LLM. Before either does any
work, ``main.py`` runs these checks (cheapest first):

1. ``BodySizeLimitMiddleware`` - oversized bodies are refused before they're parsed.
2. Per-IP rate limits (slowapi, in ``main.py``).
3. ``check_origin`` - the browser's ``Origin`` must be one of ``FRONTEND_ORIGIN``.
4. The optional shared access code.
5. ``verify_turnstile`` - a single-use Cloudflare Turnstile token, issued to a person who
   loaded the site on one of the allowed hostnames, for this action (build/revamp/advise).
6. ``BuildSlots`` - one running build per client and ``MAX_CONCURRENT_BUILDS`` overall.

Inside the build, ``LLMService`` adds a per-request call cap and daily call and token
budgets. ``validate_production_settings`` refuses to start a production server that is
missing the settings the guards depend on.

No server can prove a request came from its own web page: a script can copy any header.
Turnstile is what ties a request to a real visit (a script must solve a challenge per
request); the caps limit what gets through anyway.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from slowapi.util import get_remote_address

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


# --- Client identity ---------------------------------------------------------------


def client_ip(request: Request) -> str:
    """Resolve the client's IP for rate limits and per-client concurrency.

    ``CLIENT_IP_HEADER`` names a single-value header a trusted proxy sets (e.g.
    ``CF-Connecting-IP`` behind your own Cloudflare zone). ``TRUST_X_FORWARDED_FOR``
    reads ``X-Forwarded-For`` counting ``TRUSTED_PROXY_HOPS`` entries from the RIGHT:
    proxies append, so the left end is whatever the client sent and can be forged.
    """
    settings = get_settings()
    if settings.client_ip_header:
        value = request.headers.get(settings.client_ip_header, "").strip()
        if value:
            return value
    if settings.trust_x_forwarded_for:
        forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",")]
        forwarded = [part for part in forwarded if part]
        if forwarded:
            hops = max(1, settings.trusted_proxy_hops)
            return forwarded[-hops] if len(forwarded) >= hops else forwarded[0]
    return get_remote_address(request)


# --- Body size -----------------------------------------------------------------------


class BodySizeLimitMiddleware:
    """Refuse request bodies over ``MAX_BODY_BYTES`` with a 413, before they're parsed.

    Pure ASGI (like the other middleware) so a closed tab still cancels its build.
    Checks ``Content-Length`` up front and counts streamed (chunked) bodies as they arrive.
    """

    def __init__(self, app: Any, max_bytes: Optional[int] = None) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _limit(self) -> int:
        return self.max_bytes if self.max_bytes is not None else get_settings().max_body_bytes

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit()
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    too_big = int(value) > limit
                except ValueError:
                    too_big = True
                if too_big:
                    await _send_json(send, 413, "Request body is too large.")
                    return

        received = 0

        async def limited_receive() -> dict:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail="Request body is too large.")
            return message

        await self.app(scope, limited_receive, send)


async def _send_json(send: Any, status: int, detail: str) -> None:
    body = ('{"detail": "%s"}' % detail).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


# --- Origin ------------------------------------------------------------------------


def _hostname(origin: str) -> str:
    return (urlsplit(origin).hostname or "").lower()


def check_origin(request: Request) -> None:
    """Require the request's ``Origin`` to be an allowed frontend (when enforced).

    Browsers always send ``Origin`` on these cross-site POSTs and pages can't fake it, so
    this stops other websites from using a visitor's browser against the API. A script can
    send any ``Origin`` it likes, so on its own this only filters careless bots.
    """
    settings = get_settings()
    if not settings.enforce_origin_check:
        return
    origin = (request.headers.get("origin") or "").rstrip("/").lower()
    allowed = {o.rstrip("/").lower() for o in settings.frontend_origins}
    if origin not in allowed:
        logger.warning("Rejected %s from origin %r (%s)", request.url.path, origin, client_ip(request))
        raise HTTPException(status_code=403, detail="Requests must come from the deck builder site.")


# --- Turnstile -----------------------------------------------------------------------


async def verify_turnstile(token: Optional[str], remote_ip: str, action: str) -> bool:
    """Check a Turnstile token with Cloudflare; always passes when no secret is configured.

    Beyond ``success``, the token must have been issued on one of ``FRONTEND_ORIGIN``'s
    hostnames (so a token farmed on another site doesn't work) and, when the widget set
    one, for this ``action``. Cloudflare accepts each token once, within 5 minutes.
    """
    settings = get_settings()
    secret = settings.turnstile_secret_key
    if not secret:
        return True
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                TURNSTILE_VERIFY_URL,
                data={"secret": secret, "response": token, "remoteip": remote_ip},
            )
        result = response.json()
    except Exception as exc:  # noqa: BLE001 - a failed check must refuse, not crash
        logger.warning("Turnstile verification request failed: %s", exc)
        return False
    if not result.get("success"):
        logger.warning("Turnstile rejected a token: %s", result.get("error-codes"))
        return False
    hostnames = {_hostname(origin) for origin in settings.frontend_origins} - {""}
    hostname = str(result.get("hostname") or "").lower()
    if hostnames and hostname not in hostnames:
        logger.warning("Turnstile token was issued for %r, not %s", hostname, sorted(hostnames))
        return False
    token_action = result.get("action")
    if token_action and token_action != action:
        logger.warning("Turnstile token was for action %r, not %r", token_action, action)
        return False
    return True


# --- Concurrency ---------------------------------------------------------------------


class BuildSlots:
    """At most one running build per client and ``MAX_CONCURRENT_BUILDS`` in total.

    A request over either limit is refused at once rather than queued, so a burst of
    requests can't pile up LLM calls behind each other. One process, one event loop:
    plain counters are enough.
    """

    def __init__(self) -> None:
        self._active: dict[str, int] = {}

    @property
    def running(self) -> int:
        return sum(self._active.values())

    @asynccontextmanager
    async def acquire(self, client: str) -> AsyncIterator[None]:
        settings = get_settings()
        if self._active.get(client, 0) >= max(1, settings.max_builds_per_client):
            raise HTTPException(
                status_code=429,
                detail="You already have a deck being built. Wait for it to finish, then try again.",
            )
        if self.running >= max(1, settings.max_concurrent_builds):
            raise HTTPException(
                status_code=503,
                detail="The deck builder is busy right now. Please try again in a minute.",
            )
        self._active[client] = self._active.get(client, 0) + 1
        try:
            yield
        finally:
            self._active[client] -= 1
            if not self._active[client]:
                del self._active[client]

    def reset(self) -> None:
        self._active.clear()


# --- Production checks -----------------------------------------------------------------


def validate_production_settings(settings: Settings) -> None:
    """Refuse to start a production server whose LLM endpoints would be unguarded."""
    if not settings.is_production:
        return
    problems = []
    if not settings.turnstile_secret_key and not settings.allow_without_turnstile:
        problems.append(
            "TURNSTILE_SECRET_KEY is empty (set it, or ALLOW_WITHOUT_TURNSTILE=true together "
            "with ACCESS_CODE for a private site)"
        )
    if settings.allow_without_turnstile and not settings.turnstile_secret_key and not settings.access_code:
        problems.append("ALLOW_WITHOUT_TURNSTILE=true needs an ACCESS_CODE")
    local = [o for o in settings.frontend_origins if _hostname(o) in {"localhost", "127.0.0.1"}]
    if not settings.frontend_origins or local:
        problems.append("FRONTEND_ORIGIN must list only your real site's origin(s)")
    if settings.trust_x_forwarded_for and settings.client_ip_header:
        problems.append("set CLIENT_IP_HEADER or TRUST_X_FORWARDED_FOR, not both")
    if problems:
        raise RuntimeError("Unsafe production settings: " + "; ".join(problems))
