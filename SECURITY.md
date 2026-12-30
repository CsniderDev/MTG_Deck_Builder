# Security & cost-abuse protections

Only four endpoints spend LLM tokens: `POST /api/decks/build`, `POST /api/decks/revamp`, `POST /api/decks/advise`
and `POST /api/commanders/suggest`, and all four run through the same guards below.
Everything below exists to make sure those run only for real deck requests from the
site, and that even a request that gets through can only spend a bounded amount.

**Be clear about one limit:** no server can prove a request came from its own web page.
Anything the browser sends (headers, cookies, tokens the page fetched) a script can send
too. What ties a request to a real visit is **Cloudflare Turnstile**: each build needs a
fresh, single-use token that Cloudflare only issues after its challenge runs on your
site's hostname. The caps then limit what any request that gets through can spend, and the
provider-side spending limit (step 2 of the setup) is the hard ceiling on your card.

## The checks, in order (`backend/app/guards.py`, `backend/app/main.py`)

| # | Check | Stops | Kind |
|---|-------|-------|------|
| 1 | Body size (`MAX_BODY_BYTES`, 1 MB) | huge payloads | hard limit |
| 2 | Per-IP rate limits: 60/min on every route, 5/min and `DAILY_IP_LIMIT`/day (50) on build/revamp | one client hammering the API | as good as the client IP (see below) |
| 3 | Origin check: `Origin` must be one of `FRONTEND_ORIGIN` (always on in production) | other websites using visitors' browsers; careless scripts | best effort (scripts can forge `Origin`) |
| 4 | Access code (optional, `ACCESS_CODE`) | anyone without the code | hard limit for a private site |
| 5 | Turnstile: token must be valid, unused, issued on your site's hostname, for this action (`build`/`revamp`/`advise`) | bots and scripts | strong: every request costs a solved challenge |
| 6 | Build slots: 1 running build per client, `MAX_CONCURRENT_BUILDS` (3) overall; extra requests get 429/503 at once | bursts, parallel floods | hard limit |
| 7 | Per-request LLM call cap (`LLM_MAX_CALLS_PER_REQUEST`, 8; a build makes ~5) | a bug or crafted request looping LLM calls | hard limit |
| 8 | Daily LLM call budget (`LLM_DAILY_CALL_LIMIT`, 300) and token budget (`LLM_DAILY_TOKEN_LIMIT`, 2M) shared by everyone. A call reserves its prompt (~4 characters per token) before it's sent, then is charged what the vendor reports billing - thinking tokens included, which never show in the reply text | total daily spend | hard limit, per server process |
| 9 | Prompt size cap (`LLM_MAX_PROMPT_TOKENS`, 60k estimated; real prompts are 2k-25k) and reply length cap (`LLM_MAX_OUTPUT_TOKENS`, 8192; Claude `ANTHROPIC_MAX_OUTPUT_TOKENS`, 16000, as its thinking counts toward it) | padded requests, runaway outputs | hard limit |
| 10 | Circuit breaker: 3 failures in a row pause LLM calls for 60s | hammering a failing provider | hard limit |
| 11 | Response cache: identical requests within 120s are answered from memory | double-clicks, naive replay scripts | free |

Checks 1-5 run before any work, so a rejected request costs nothing. When a budget is
used up, builds without a concept fall back to the heuristic builder and concept builds
get a clear error; nothing spends past the limit.

Prompt inputs are capped too (concept/change request 4000 characters, commander names 200,
decklist 300 cards, lists 500 entries), and the prompt size cap catches whatever adds up past
that, so one request can't inflate a prompt. A closed tab cancels its build
and the LLM calls in it.

### Production mode (`APP_ENV=production`)

- The server **refuses to start** without `TURNSTILE_SECRET_KEY`, unless
  `ALLOW_WITHOUT_TURNSTILE=true` together with an `ACCESS_CODE` (for a private,
  friends-only site), or when `FRONTEND_ORIGIN` is empty or contains localhost.
- The Origin check is always on.
- `/docs`, `/redoc` and `/openapi.json` are switched off.

`render.yaml` sets `APP_ENV=production`.

### The client IP behind a proxy

Per-IP limits and the one-build-per-client slot need the visitor's real IP. Behind
Render's proxy, `request.client.host` is the proxy, so **every visitor looks like the same
client** until you configure this. That fails safe (the limits apply to everyone together)
but it means one heavy user can lock everyone out.

- `X-Forwarded-For`: proxies append to it, and the left end is whatever the client sent,
  so it can be forged. With `TRUST_X_FORWARDED_FOR=true` the app reads the entry
  `TRUSTED_PROXY_HOPS` (default 1) places from the **right**.
- `CLIENT_IP_HEADER`: a single-value header that a proxy you control overwrites, e.g.
  `CF-Connecting-IP` when your own Cloudflare zone sits in front of the API.

`render.yaml` sets `TRUST_X_FORWARDED_FOR=true` and `TRUSTED_PROXY_HOPS=1`: Render appends
the address it saw, so the right-most entry is the visitor and can't be forged. Even if
that turned out wrong it is never worse than no setting (it would point at a Render proxy).

To check the setting, deploy and build a deck from the site. Each build logs
`Starting build for <ip> (... x-forwarded-for='...')`. Compare that header with your
real IP (search "what is my IP"), then pick the hop count from the right that lands on
it. A forged entry added by the client always sits to the left. Reports from Render users say Render appends to
the header without clearing it, but Render doesn't document this, so check it yourself.

### Turnstile details

- Backend `TURNSTILE_SECRET_KEY`, frontend `VITE_TURNSTILE_SITE_KEY` (a GitHub repository
  variable for the Pages build). The two must come from the same Turnstile widget.
- In the Cloudflare dashboard, set the widget's hostnames to your site's host (e.g.
  `csniderdev.github.io`). The server also checks that the token's hostname is one of
  `FRONTEND_ORIGIN`'s.
- Tokens are single-use and expire after 5 minutes; the site resets the widget after
  every submit.

### Other protections

- **Security headers** on every response: `nosniff`, `X-Frame-Options: DENY`, a `default-src 'none'`
  CSP, HSTS.
- **CORS** only allows `FRONTEND_ORIGIN` and only the `Content-Type` and `X-Access-Code`
  headers. CORS only restrains browsers, which is why the Origin check and Turnstile run
  on the server.
- **Pinned dependencies**: `backend/requirements-lock.txt` is hash-checked on Render;
  Dependabot opens weekly update PRs.
- **Monitoring**: `GET /api/health` shows `llm_calls_today`, `llm_tokens_today`, their
  limits and `builds_running` - in production only to a request with the `X-Admin-Token`
  header matching `ADMIN_TOKEN` (they'd tell an attacker when the budget is nearly used up);
  everyone else sees just status, provider and whether an access code is needed. `ALERT_WEBHOOK_URL` (any endpoint accepting `{"text": ...}`, e.g.
  a Slack webhook) is notified at 80% and 100% of the daily call budget.

### What the in-app budgets don't cover

The counters live in the server's memory. They reset when the process restarts, and
Render's free tier sleeps after ~15 idle minutes, so a determined attacker who also
gets past Turnstile could spend up to the daily budget again after each restart. Running
more than one process or instance would also give each one its own budget. That is why
the provider-side limit below matters.

## Setup before going live

1. **Rotate the LLM API key** used during development, and keep the new one only in
   Render's environment (never in git).
2. **Put a hard limit on spending at the provider.** This is the only guarantee about your card.
   - Gemini: the free tier (an API key in a project with no billing) can't charge
     anything; requests over its quota simply fail and the app falls back. Note that on the free tier
     Google may use prompts to improve its products. If you enable billing, lower the
     Generative Language API's request quotas (Google Cloud console > IAM & Admin >
     Quotas, e.g. requests per day) to what the app should ever need, and add a billing budget
     alert. Google's budgets only alert by default, so the quota is what actually stops
     requests.
   - OpenAI: use a dedicated project with its own key, set the project's monthly budget
     and usage limits (platform.openai.com > Settings > Limits), and load only a small
     prepaid credit balance. With auto-recharge off, the balance is the hard ceiling.
   - Claude: use a dedicated workspace and key in the Claude Console, set the workspace's
     monthly spend limit, and keep auto-reload off on prepaid credits.
   - Restrict every key to the one API it's for (Google Cloud > Credentials > API
     restrictions: Generative Language API only).
3. **Create the Turnstile widget** (Cloudflare dashboard > Turnstile, free) with your site's
   hostname. Set `TURNSTILE_SECRET_KEY` on Render and `VITE_TURNSTILE_SITE_KEY` as a GitHub
   repository variable, then redeploy both.
4. **Set `FRONTEND_ORIGIN`** on Render to exactly your site's origin (scheme + host, no
   path), e.g. `https://csniderdev.github.io`.
5. **Check the client IP** setting as described above (`render.yaml` sets
   `TRUST_X_FORWARDED_FOR` + `TRUSTED_PROXY_HOPS=1`).
6. **Set `ADMIN_TOKEN`** on Render to a long random string (e.g. from a password manager) to
   read the usage counters: `curl -H "X-Admin-Token: <it>" https://<api>/api/health`.
7. **Pick budgets you're comfortable with.** `render.yaml` starts at 100 calls and 1M
   estimated tokens a day, about 20-30 builds. At Gemini 2.5 Flash's paid rates that's
   well under a dollar a day; check current pricing for your model.
8. **Optional:** `ACCESS_CODE` for a friends-only site; `ALERT_WEBHOOK_URL` for usage
   alerts; Cloudflare in front of the API for edge rate limiting (and then
   `CLIENT_IP_HEADER=CF-Connecting-IP`).

See `backend/.env.example` and `frontend/.env.example` for every setting and its default.
