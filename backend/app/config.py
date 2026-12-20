from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


class Settings(BaseSettings):
    # Which LLM backs deck generation: "gemini" or "openai". Only the matching API
    # key needs to be set; with no key the app falls back to heuristic builds.
    llm_provider: str = "gemini"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    # Tokens Gemini may spend "thinking" before answering. 0 turns thinking off:
    # on 2.5 Flash a full build drops from ~60s to ~20s with similar decks. Set -1
    # for the model's default (some newer models can't disable thinking).
    gemini_thinking_budget: int = 0

    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"

    # Claude (LLM_PROVIDER=anthropic or claude).
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-opus-5-5"
    # How hard Claude thinks: low / medium / high / xhigh / max. Empty = the model's
    # default (medium on Opus 5.5 and Haiku 5.5, high on Sonnet 5.5).
    anthropic_effort: str = ""
    # Claude's thinking counts toward this, so it needs more room than llm_max_output_tokens.
    anthropic_max_output_tokens: int = 16000
    # Web searches per research call ($10 per 1,000 searches).
    anthropic_max_searches: int = 5
    frontend_origin: str = "http://localhost:5173"

    scryfall_base_url: str = "https://api.scryfall.com"
    edhrec_base_url: str = "https://json.edhrec.com"

    http_timeout_seconds: float = 20.0

    # Let the LLM search the web (Gemini: Google Search grounding; OpenAI: the
    # web_search tool) for cards that fit a build's concept. Costs one extra LLM call
    # per concept build and per revision that changes the theme.
    llm_web_research: bool = True

    # "production" turns on the deployment guards (see app/guards.py): the server
    # refuses to start without Turnstile, checks Origin, and hides /docs.
    app_env: str = "development"

    # --- Abuse / cost protection -------------------------------------------------
    # Requests per IP allowed per day on the LLM-triggering build/revamp endpoints.
    daily_ip_limit: int = 50
    # Hard ceiling on actual LLM API calls per UTC day, shared across all callers.
    llm_daily_call_limit: int = 300
    # Ceiling on estimated LLM tokens (prompt + reply, ~4 characters each) per UTC
    # day, shared across all callers. A build uses roughly 30-50k.
    llm_daily_token_limit: int = 2_000_000
    # LLM calls one build/revision may make (a build makes ~5: plan, research,
    # selection, maybe a retry, the play guide).
    llm_max_calls_per_request: int = 8
    # Largest prompt (estimated tokens, ~4 characters each) sent to the LLM. Real
    # prompts are 2k-25k; anything bigger came from a padded request and is refused.
    llm_max_prompt_tokens: int = 60_000
    # Longest reply the model may write per call, in tokens.
    llm_max_output_tokens: int = 8192
    # Builds/revisions running at once: overall and per client. Extra requests are
    # refused (503/429), not queued.
    max_concurrent_builds: int = 3
    max_builds_per_client: int = 1
    # Largest request body accepted, in bytes.
    max_body_bytes: int = 1_000_000
    # Require an allowed Origin header on build/revamp. Always on in production.
    enforce_origin: bool = False
    # Production normally refuses to start without TURNSTILE_SECRET_KEY. Set this
    # (with ACCESS_CODE) only for a private, friends-only deployment.
    allow_without_turnstile: bool = False
    # Consecutive LLM failures before the circuit breaker opens and calls are
    # short-circuited to the heuristic path for a cooldown period.
    llm_circuit_failure_threshold: int = 3
    llm_circuit_cooldown_seconds: float = 60.0
    # How long an identical build/revamp response is served from cache before a
    # repeat request is allowed to hit the LLM/Scryfall/EDHREC again.
    response_cache_ttl_seconds: float = 120.0
    # Cloudflare Turnstile secret key. Leave empty to disable bot verification
    # entirely (the default, safe for local development).
    turnstile_secret_key: str = ""
    # Shared access code for a friends-only deployment. When set, build/revamp
    # requests must send it in the X-Access-Code header. Empty disables the check.
    access_code: str = ""
    # In production /api/health hides LLM usage counters unless the request sends this
    # in the X-Admin-Token header (a long random string only you know). Empty = hidden.
    admin_token: str = ""
    # Set to true only when deployed behind a trusted reverse proxy/CDN (e.g.
    # Cloudflare, nginx) that overwrites X-Forwarded-For itself. If the app is
    # ever directly internet-facing, leave this false - X-Forwarded-For is a
    # client-supplied header and trusting it without a proxy in front lets
    # anyone spoof their rate-limit identity.
    trust_x_forwarded_for: bool = False
    # How many proxies append to X-Forwarded-For; the client IP is read this many
    # entries from the right (the left end is client-controlled).
    trusted_proxy_hops: int = 1
    # A single-value header a trusted proxy sets to the client IP, e.g.
    # CF-Connecting-IP behind your own Cloudflare zone. Empty = not used.
    client_ip_header: str = ""
    # Optional webhook (e.g. a Slack incoming webhook URL) notified when the
    # daily LLM call budget crosses 80% and 100% usage. Empty disables it.
    alert_webhook_url: str = ""

    model_config = SettingsConfigDict(env_file=ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() == "production"

    @property
    def enforce_origin_check(self) -> bool:
        return self.enforce_origin or self.is_production

    @property
    def frontend_origins(self) -> list[str]:
        """Parse the comma-separated FRONTEND_ORIGIN setting into a CORS origin list."""
        return [origin.strip() for origin in self.frontend_origin.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    """Return the cached application settings loaded from environment variables."""
    return Settings()
