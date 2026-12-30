"""FastAPI entry point for the MTG Commander deck builder."""
from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIASGIMiddleware
from starlette.datastructures import MutableHeaders

from .config import get_settings
from .guards import (
    BodySizeLimitMiddleware,
    BuildSlots,
    check_origin,
    client_ip,
    validate_production_settings,
    verify_turnstile,
)
from .models.schemas import (
    AdviseDeckRequest,
    AdviseDeckResponse,
    AutocompleteResponse,
    BannedListResponse,
    BuildDeckRequest,
    CommanderCompanionOptionsResponse,
    DeckResponse,
    GamechangersResponse,
    RevampDeckRequest,
    SuggestCommandersRequest,
    SuggestCommandersResponse,
)
from .services.deck_builder import DeckBuilder, DeckBuilderError
from .services.edhrec import EDHRecClient
from .services.llm import LLMService, llm_call_scope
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
# A production server without its guards would let anyone spend the LLM budget.
validate_production_settings(settings)


def _client_ip_key(request: Request) -> str:
    """Resolve the rate-limit identity for a request (see ``guards.client_ip``)."""
    return client_ip(request)


limiter = Limiter(key_func=_client_ip_key, default_limits=["60/minute"])
_BUILD_MINUTE_LIMIT = "5/minute"
_BUILD_DAILY_LIMIT = f"{settings.daily_ip_limit}/day"

# Production hides the interactive docs and schema: no need to advertise the API.
_docs = {} if not settings.is_production else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="MTG Commander Deck Builder", version="0.1.0", lifespan=lifespan, **_docs)
build_slots = BuildSlots()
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
    allow_headers=["Content-Type", "X-Access-Code"],
)
app.add_middleware(SecurityHeadersMiddleware)
# Outermost: refuse oversized bodies before anything else reads them.
app.add_middleware(BodySizeLimitMiddleware)


def _require_access_code(request: Request) -> None:
    """Reject LLM-triggering requests without the shared access code (when one is configured)."""
    expected = settings.access_code
    if not expected:
        return
    provided = request.headers.get("x-access-code", "")
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        logger.warning("Rejected request with a missing/wrong access code from %s", _client_ip_key(request))
        raise HTTPException(status_code=401, detail="Access code required. Ask the site owner for it.")




@app.get("/api/health")
async def health(request: Request) -> dict[str, object]:
    """Report whether the API is reachable and which LLM provider (if any) is configured.

    In production the usage counters (how close the daily limits are) are shown only to a
    request with the right ``X-Admin-Token``: they'd tell an attacker when to strike.
    """
    body: dict[str, object] = {
        "status": "ok",
        "llm_enabled": app.state.llm.enabled,
        "llm_provider": getattr(app.state.llm, "provider_label", None),
        "access_code_required": bool(settings.access_code),
    }
    provided = request.headers.get("x-admin-token", "")
    is_admin = bool(settings.admin_token) and hmac.compare_digest(
        provided.encode(), settings.admin_token.encode()
    )
    if not settings.is_production or is_admin:
        body.update(
            {
                "llm_calls_today": getattr(app.state.llm, "calls_today", None),
                "llm_daily_call_limit": getattr(app.state.llm, "daily_call_limit", None),
                "llm_tokens_today": getattr(app.state.llm, "tokens_today", None),
                "llm_daily_token_limit": getattr(app.state.llm, "daily_token_limit", None),
                "builds_running": build_slots.running,
            }
        )
    return body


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


async def _guarded_llm_work(
    request: Request,
    turnstile_token: Optional[str],
    action: str,
    work: Callable[[Any], Awaitable[Any]],
    payload: Any,
) -> Any:
    """Run a build/revision only after every guard passes (see app/guards.py).

    Rate limits already ran (decorators). Then: Origin, access code, Turnstile, a build
    slot, and an LLM call cap for this one request.
    """
    check_origin(request)
    _require_access_code(request)
    client = _client_ip_key(request)
    if not await verify_turnstile(turnstile_token, client, action):
        raise HTTPException(status_code=400, detail="Human verification failed. Please retry.")
    async with build_slots.acquire(client):
        # X-Forwarded-For is logged so you can check which entry is the real client
        # (see TRUSTED_PROXY_HOPS / CLIENT_IP_HEADER in SECURITY.md).
        logger.info(
            "Starting %s for %s (%d running; x-forwarded-for=%r)",
            action,
            client,
            build_slots.running,
            request.headers.get("x-forwarded-for"),
        )
        with llm_call_scope(settings.llm_max_calls_per_request):
            # The scope is set before the task starts, so the task's copied context sees it.
            try:
                return await _run_while_connected(request, work(payload))
            except ClientDisconnected:
                return Response(status_code=CLIENT_CLOSED_REQUEST)
            except DeckBuilderError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/decks/build", response_model=DeckResponse)
@limiter.limit(_BUILD_MINUTE_LIMIT)
@limiter.limit(_BUILD_DAILY_LIMIT)
async def build_deck(request: Request, payload: BuildDeckRequest) -> DeckResponse:
    """Build a brand-new commander deck from a commander and optional concept prompt."""
    return await _guarded_llm_work(request, payload.turnstile_token, "build", lambda p: app.state.builder.build(p), payload)


@app.post("/api/decks/revamp", response_model=DeckResponse)
@limiter.limit(_BUILD_MINUTE_LIMIT)
@limiter.limit(_BUILD_DAILY_LIMIT)
async def revamp_deck(request: Request, payload: RevampDeckRequest) -> DeckResponse:
    """Revise an existing decklist according to the user's requested changes."""
    return await _guarded_llm_work(request, payload.turnstile_token, "revamp", lambda p: app.state.builder.revamp(p), payload)


@app.post("/api/decks/advise", response_model=AdviseDeckResponse)
@limiter.limit(_BUILD_MINUTE_LIMIT)
@limiter.limit(_BUILD_DAILY_LIMIT)
async def advise_deck(request: Request, payload: AdviseDeckRequest) -> AdviseDeckResponse:
    """Suggest cards to add and cut for an existing deck (the deck itself is unchanged)."""
    return await _guarded_llm_work(request, payload.turnstile_token, "advise", lambda p: app.state.builder.advise(p), payload)


@app.post("/api/commanders/suggest", response_model=SuggestCommandersResponse)
@limiter.limit(_BUILD_MINUTE_LIMIT)
@limiter.limit(_BUILD_DAILY_LIMIT)
async def suggest_commanders(request: Request, payload: SuggestCommandersRequest) -> SuggestCommandersResponse:
    """Suggest five commanders for a deck idea that doesn't name one (one LLM call, two at most)."""
    return await _guarded_llm_work(
        request, payload.turnstile_token, "suggest", lambda p: app.state.builder.suggest_commanders(p), payload
    )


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