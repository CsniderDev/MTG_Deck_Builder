"""FastAPI entry point for the MTG Commander deck builder."""
from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIASGIMiddleware
from starlette.datastructures import MutableHeaders
from slowapi.util import get_remote_address

from .config import get_settings
from .models.schemas import (
    AutocompleteResponse,
    BannedListResponse,
    BuildDeckRequest,
    CommanderCompanionOptionsResponse,
    DeckResponse,
    GamechangersResponse,
    RevampDeckRequest,
)
from .services.deck_builder import DeckBuilder, DeckBuilderError
from .services.edhrec import EDHRecClient
from .services.llm import LLMService
from .services.scryfall import ScryfallClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,
)
logging.getLogger("app").setLevel(logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create shared service clients for the app lifetime and close them on shutdown."""
    scryfall = ScryfallClient()
    edhrec = EDHRecClient()
    llm = LLMService()
    app.state.builder = DeckBuilder(scryfall=scryfall, edhrec=edhrec, llm=llm)
    app.state.scryfall = scryfall
    app.state.edhrec = edhrec
    app.state.llm = llm
    # Commander autocomplete answers from this list once it loads (~30s, in the background).
    scryfall.start_commander_index()
    try:
        yield
    finally:
        await scryfall.aclose()
        await edhrec.aclose()


settings = get_settings()


def _client_ip_key(request: Request) -> str:
    """Resolve the rate-limit identity for a request.

    Only trusts the client-supplied ``X-Forwarded-For`` header when
    ``TRUST_X_FORWARDED_FOR`` is explicitly enabled, which should only happen
    when this app sits behind a proxy/CDN that overwrites that header itself
    (Cloudflare, nginx, etc). Trusting it without a proxy in front would let
    any client spoof its rate-limit identity and bypass the limits below.
    """
    if settings.trust_x_forwarded_for:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return get_remote_address(request)


limiter = Limiter(key_func=_client_ip_key, default_limits=["60/minute"])
_BUILD_MINUTE_LIMIT = "5/minute"
_BUILD_DAILY_LIMIT = f"{settings.daily_ip_limit}/day"

app = FastAPI(title="MTG Commander Deck Builder", version="0.1.0", lifespan=lifespan)
app.state.limiter = limiter


async def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Return a JSON error matching the rest of the API's {"detail": ...} error shape."""
    logger.warning(
        "Rate limit exceeded for %s on %s: %s", _client_ip_key(request), request.url.path, exc.detail
    )
    return JSONResponse(
        status_code=429,
        content={"detail": f"Rate limit exceeded ({exc.detail}). Please slow down and try again later."},
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
}


class SecurityHeadersMiddleware:
    """Attach baseline hardening headers to every response.

    Plain ASGI rather than ``@app.middleware("http")``: Starlette's BaseHTTPMiddleware
    hides the client's disconnect from the route, so a closed tab couldn't cancel its
    build (see ``_run_while_connected``). Rate limiting uses slowapi's ASGI middleware
    for the same reason.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(SlowAPIASGIMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)
app.add_middleware(SecurityHeadersMiddleware)


def _require_access_code(request: Request) -> None:
    """Reject LLM-triggering requests without the shared access code (when one is configured)."""
    expected = settings.access_code
    if not expected:
        return
    provided = request.headers.get("x-access-code", "")
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        logger.warning("Rejected request with a missing/wrong access code from %s", _client_ip_key(request))
        raise HTTPException(status_code=401, detail="Access code required. Ask the site owner for it.")


_TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


async def _verify_turnstile_token(token: Optional[str], remote_ip: str) -> bool:
    """Verify a Cloudflare Turnstile token; a no-op that always passes when unconfigured."""
    secret = settings.turnstile_secret_key
    if not secret:
        return True
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                _TURNSTILE_VERIFY_URL,
                data={"secret": secret, "response": token, "remoteip": remote_ip},
            )
        result = response.json()
    except Exception as exc:  # noqa: BLE001 - verification failures must not crash the request
        logger.warning("Turnstile verification request failed: %s", exc)
        return False
    return bool(result.get("success"))


@app.get("/api/health")
async def health() -> dict[str, object]:
    """Report whether the API is reachable and which LLM provider (if any) is configured."""
    return {
        "status": "ok",
        "llm_enabled": app.state.llm.enabled,
        "llm_provider": getattr(app.state.llm, "provider_label", None),
        "llm_calls_today": getattr(app.state.llm, "calls_today", None),
        "llm_daily_call_limit": getattr(app.state.llm, "daily_call_limit", None),
        "access_code_required": bool(settings.access_code),
    }


# How often a running build/revision checks whether its browser is still connected.
DISCONNECT_POLL_SECONDS = 0.5
# Not sent to anyone (the client is gone); nginx's code for "client closed request".
CLIENT_CLOSED_REQUEST = 499


class ClientDisconnected(Exception):
    """The browser closed or reloaded the tab while its build/revision was running."""


async def _run_while_connected(request: Request, work: Awaitable[Any]) -> Any:
    """Run ``work`` but cancel it as soon as the client disconnects.

    Closing or refreshing the tab drops the HTTP connection; without this the server
    would finish the whole build (LLM calls included) for nobody. Cancelling the task
    also cancels the in-flight LLM/Scryfall/EDHREC request, since they're all async.
    """
    task = asyncio.ensure_future(work)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=DISCONNECT_POLL_SECONDS)
            if done:
                return task.result()
            if await request.is_disconnected():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                logger.info("Client disconnected from %s; cancelled its work.", request.url.path)
                raise ClientDisconnected()
    finally:
        if not task.done():  # this handler itself was cancelled
            task.cancel()


@app.post("/api/decks/build", response_model=DeckResponse)
@limiter.limit(_BUILD_MINUTE_LIMIT)
@limiter.limit(_BUILD_DAILY_LIMIT)
async def build_deck(request: Request, payload: BuildDeckRequest) -> DeckResponse:
    """Build a brand-new commander deck from a commander and optional concept prompt."""
    _require_access_code(request)
    if not await _verify_turnstile_token(payload.turnstile_token, _client_ip_key(request)):
        raise HTTPException(status_code=400, detail="Human verification failed. Please retry.")
    try:
        return await _run_while_connected(request, app.state.builder.build(payload))
    except ClientDisconnected:
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except DeckBuilderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/decks/revamp", response_model=DeckResponse)
@limiter.limit(_BUILD_MINUTE_LIMIT)
@limiter.limit(_BUILD_DAILY_LIMIT)
async def revamp_deck(request: Request, payload: RevampDeckRequest) -> DeckResponse:
    """Revise an existing decklist according to the user's requested changes."""
    _require_access_code(request)
    if not await _verify_turnstile_token(payload.turnstile_token, _client_ip_key(request)):
        raise HTTPException(status_code=400, detail="Human verification failed. Please retry.")
    try:
        return await _run_while_connected(request, app.state.builder.revamp(payload))
    except ClientDisconnected:
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except DeckBuilderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/cards/autocomplete", response_model=AutocompleteResponse)
async def autocomplete_cards(
    q: str = Query(..., min_length=1, max_length=100),
    commander_only: bool = Query(True),
) -> AutocompleteResponse:
    """Return commander-name suggestions for the autocomplete widget."""
    suggestions = await app.state.scryfall.autocomplete_commanders(
        q, commander_only=commander_only
    )
    return AutocompleteResponse(suggestions=suggestions)


@app.get("/api/cards/commander-options", response_model=CommanderCompanionOptionsResponse)
async def commander_companion_options(
    q: str = Query(..., min_length=1, max_length=200),
) -> CommanderCompanionOptionsResponse:
    """Return compatible partner/background-style options for a selected commander."""
    try:
        payload = await app.state.scryfall.get_commander_companion_options(q)
    except Exception:
        payload = {"primary_name": q, "relationship": None, "secondary_kind": None, "options": []}
    return CommanderCompanionOptionsResponse.model_validate(payload)

@app.get("/api/banned", response_model=BannedListResponse)
async def get_banned_list() -> BannedListResponse:
    """Return the cached Commander banned list used by the client and prompts."""
    return BannedListResponse(banned_list=await app.state.scryfall.getBannedList())

@app.get("/api/gamechangers", response_model=GamechangersResponse)
async def get_gamechangers() -> GamechangersResponse:
    """Return the current Commander game-changer list for bracket enforcement."""
    return GamechangersResponse(gamechangers=await app.state.scryfall.getGamechangers())