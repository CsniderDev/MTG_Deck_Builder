# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A web app that builds Magic: The Gathering Commander (EDH) decks from a commander name, an optional secondary
commander/background, a bracket (power level 1-5), and an optional natural-language deck concept. A FastAPI
backend combines Scryfall (card data/legality/prices), EDHREC (community synergy data), and an LLM — Google Gemini or
OpenAI/ChatGPT, chosen by `LLM_PROVIDER` — (LLM-guided card selection) behind a React + TypeScript (Vite) frontend.

- **Backend**: Python 3.11+, FastAPI, httpx, pydantic v2, `google-genai` and `openai` SDKs.
- **Frontend**: React 18 + TypeScript, Vite, Vitest, Recharts (mana pie charts).
- **External APIs**: Scryfall (`https://api.scryfall.com`), EDHREC JSON (`https://json.edhrec.com`), Google
  Gemini (`gemini-2.5-flash` by default) or OpenAI (`gpt-4.1-mini` by default) — see "LLM providers" below.

`README.md` documents the original single-commander build/revamp flow in detail (API shapes, bracket table,
per-file reference) and is still broadly accurate, but the code has since grown partner/background commanders,
a live banned-list/game-changers fetch, an "existing decklist" suggestions workflow, LLM substitution tracking, and
(most recently) a layer of abuse/cost protection — none of which are in the README yet. Treat the README as a
good primer and this file plus the source as the source of truth for anything that conflicts. See `SECURITY.md`
for the full rundown of the protections below plus the manual deployment steps they don't cover (Cloudflare,
Gemini budget alerts, HTTPS).

## Commands

### Backend (run from `backend/`, or prefix with `backend\.venv\Scripts\python.exe -m ... --app-dir backend`)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# also install dev-only test deps manually: pip install pytest pytest-asyncio respx
uvicorn app.main:app --reload --port 8000
```

Run tests:

```powershell
backend\.venv\Scripts\python.exe -m pytest -q
backend\.venv\Scripts\python.exe -m pytest tests/test_deck_builder.py -q          # one file
backend\.venv\Scripts\python.exe -m pytest tests/test_llm.py::test_name -q        # one test
```

`pytest.ini` sets `asyncio_mode = auto`, so async tests need no extra markers. `tests/conftest.py` clears any
leaked `GEMINI_API_KEY`/`OPENAI_API_KEY` so the LLM is disabled by default in tests; external HTTP is mocked with `respx`
(backend) — no network is touched during tests.

Requires an optional `backend/.env` with `GEMINI_API_KEY=...` (or `LLM_PROVIDER=openai` +
`OPENAI_API_KEY=...`) for LLM-guided builds; without it, prompt-driven
builds return HTTP 400 and prompt-less builds fall back to the heuristic.

### Frontend (run from `frontend/`)

```powershell
npm install
npm run dev         # Vite dev server on :5173, proxies /api/* to :8000
npm run build
npm test            # one-shot Vitest run
npm run test:watch
npm run typecheck   # tsc --noEmit, strict mode
```

To run a single frontend test file/case, use Vitest's own filters, e.g. `npx vitest run tests/DeckResult.test.jsx`
or `npx vitest run -t "test name"`.

Vitest tests use `.jsx` file extensions but import the TS modules directly (`tsconfig.json` has `allowJs: true`
so they coexist). All app source is TypeScript.

### VS Code

A `dev: run all` task launches both servers in parallel terminals (Ctrl+Shift+P → Tasks: Run Task).

## Architecture

```
React + TS (Vite, 5173)              FastAPI (uvicorn, 8000)
  App.tsx                              app/main.py routes
   +- workflow switch: build vs         +- /api/health
   |  existing-decklist vs inspiration  +- /api/decks/build
   +- InspirationForm                   +- /api/commanders/suggest
   +- DeckForm                          +- /api/decks/revamp
   |   +- CommanderAutocomplete         +- /api/decks/advise
   +- DeckAdvisor (existing tab)        +- /api/cards/autocomplete
   +- DeckResult                        +- /api/cards/commander-options
       +- DeckStats (recharts)          +- /api/banned
       +- DeckDiff (substitutions)      +- /api/gamechangers
  api.ts -- fetch /api/*              DeckBuilder service
                                         +- ScryfallClient
                                         +- EDHRecClient
                                         +- LLMService -> provider (Gemini | OpenAI)
                     |
        Scryfall API | EDHREC JSON | Gemini / OpenAI API
```

### Two build entry points

- **`POST /api/decks/build`** — build from scratch given a commander (+ optional secondary commander/background)
  and bracket. If a `prompt` (deck concept) is present, the LLM is required (400 if disabled/fails); otherwise
  the heuristic path runs.
- **`POST /api/decks/revamp`** — takes a `previous_decklist` plus a `change_request` and asks Gemini to edit it,
  returning `previous_version + 1` (or the same version if the decklist didn't actually change, per
  `_decklist_signature`). The frontend uses it only for the revamp panel under a built deck.
- **`POST /api/decks/advise`** — suggestions for a pasted deck, which is never changed (below).

### Starting from an existing decklist (suggestions, not edits)

The "Start from existing decklist" tab (`DeckForm` mode `'existing'`, Turnstile action `advise`) sends the
pasted list (`parseDecklistText`), an optional request, a "budget for new cards" and an "Optimize the mana
base" box to **`POST /api/decks/advise`** (same guards and limits as build). `DeckBuilder.advise` (helpers in
`services/deck_advice.py`) makes one LLM call (`LLMService.advise_deck`) that returns:
- `scryfall_query` + `query_description`: search terms for the request and the same in plain words (shown
  with the terms and an "Open on Scryfall" link). `strip_scope_terms` removes id/format/legality terms the
  model adds anyway, `search_query` scopes it (`(terms) -t:basic id<=.. f:commander`); results are checked
  (`check_addition`: legal, in colors, not banned or in the deck, under `add_card_cap`, no mass land denial
  below bracket 5, no Game Changers at a 0 cap) and paged `SCRYFALL_PAGE` (10) at a time. `AdviceQuery.status`
  says when the search found few (`few`), nothing (`none`), was unusable (`invalid`) or ran out (`exhausted`);
  the model's picks then fill the gap;
- `adds`: the model's picks (checked the same way), enough to make `ADD_COUNT` (20) with the search's;
- `cuts` (first request only): ranked by `rank_cuts` - cards that can't stay (unknown to Scryfall, banned,
  off-color) first, then the model's cuts, then the least-played cards on EDHREC (`edhrec_shares`); a model
  cut of a card `PROVEN_SHARE` (50%+) of the commander's decks play goes last (models call Sol Ring generic).
  `CUT_COUNT` + `CUT_SPARES` (40) come back.
- With the mana box: `mana_advice` runs the build's `mana_base_swaps`/`basics_to_duals` on a copy and returns
  the land cuts (with counts for basics) and adds; land-fetching lands stay in landfall decks.
`mode: "more"` reuses the query at `query_offset` and asks only for new picks; `"alter"` sends the old query
and the player's change for a new one. `exclude` lists every card shown so far. The frontend (`advice.ts`,
`DeckAdvisor.tsx`, state `AdviceState` saved by `persist.ts`) keeps picked additions across refreshes, shows
`max(CUT_COUNT, picked additions)` cuts (`visibleCuts`), and builds a live preview, stats and the copied list
from the picks (`finalDecklist`, `advisedDeckText`), with deck-size, budget and Game Changer warnings.

### Starting from an idea (no commander)

The third tab, "Start from inspiration" (`InspirationForm.tsx`, workflow `'inspiration'`), takes an idea,
bracket and budget and calls **`POST /api/commanders/suggest`** (same guards and rate limits as build; the
Turnstile widget has no action). `DeckBuilder.suggest_commanders`:
1. `LLMService.suggest_commanders` names `SUGGEST_COUNT` (5) + `SUGGEST_EXTRA` commanders from memory (varied
   colors, a less obvious pick, no partner/background pairs, an `exclude` list for "Show 5 different");
2. every name is checked through `get_collection`: real, able to lead (`_can_lead`: legendary creature or "can
   be your commander"), not banned or excluded, at most `SUGGEST_MAX_BUDGET_SHARE` of the budget; up to
   `SUGGEST_SPARES` extra valid picks are kept, and a second call fills a shortfall (or a malformed reply);
3. `_ground_reasons` (`LLMService.ground_commander_reasons`) rewrites each reason from the card's real rules
   text - the first call misremembers abilities (upkeep vs end step, a tribal clause that isn't there) - and
   drops picks it marks `fits: false` (fewer than five beats a reason that says it doesn't fit).
Answers are cached like builds. Picking one and pressing "Build deck with X" calls the normal build with
the idea as the concept. The draft (idea, bracket, budget, suggestions, pick) persists as `inspiration`.

### Backend service modules (`backend/app/services/`)

`deck_builder.py` holds only the `DeckBuilder` orchestration (build, revamp, hydration, commander
resolution). Its helpers live in focused modules, imported in this order (no module imports a later one,
and none imports `deck_builder`):

- `land_base.py` — land floor/ceiling (`_MIN_LANDS`/`_MAX_LANDS`), pip counting, basic balancing,
  `_pad_with_basics`, `_fit_deck_size`.
- `decklist.py` — `DECK_SIZE`, `_to_card`, `_normalize_decklist`, `_normalize_substitutions`,
  `_decklist_signature`, `_enforce_gamechanger_limit`.
- `revision_rules.py` — plan carry-over and theme changes, requested cuts, kept and cut cards.
- `swaps.py` — applying, reconciling and undoing revision swaps (land-cutting, over-budget, invalid cards),
  plus the name resolution and feedback used by the revision retry.
- `concept_sources.py` — matches a concept to the commander's EDHREC themes and cleans up web-research
  results (no dependencies on the other modules).
- `deck_roles.py` — the jobs a card does, read from rules text (ramp, draw, removal, wipe, protection,
  finisher), role-target defaults per bracket, the commander credit, the curve-based land count and the
  deck-shape note (no dependencies on the other modules; `card_pool` and `deck_builder` use it).

`revamp()` runs in stages that share a `_RevisionContext`: `_revision_context` (plan, direction, budget,
kept/cut cards), the LLM call, `_apply_revision_swaps`, then `_finish_revision` (requested cuts, land floor,
size, basics, `_enforce_revision_budget`). `_revision_pool` builds the candidate pool lazily, once per
revision. Tests import helpers from the module that defines them.

Builds are assembled from the card pool (see "Deck building pipeline"); revisions go through
`DeckBuilder._materialize`, which normalizes the LLM's list via `_normalize_decklist` — enforcing singleton rules, exactly 99 cards (98 when a secondary
commander/partner occupies a second command-zone slot: `DECK_SIZE_WITH_PARTNER`), and mana-weighted basic-land
padding (`_pad_with_basics` tallies colored pips across the deck's `mana_cost` strings, then fills basics
proportionally instead of an even WUBRG split).

### Partner / background commanders

`ScryfallClient.get_commander_companion_options` inspects a commander's oracle text (`_commander_pairing_mode`)
to classify it as `partner_with` (named partner), `background` (Choose a Background), `doctor` (Doctor's
companion), `partner` (plain Partner keyword), or a partner variant (e.g. "Partner — Father & Son"), then
searches Scryfall for the legal companion set. `DeckBuilder._resolve_secondary_commander` validates a requested
secondary against that option list before `_combine_command_zone` merges both cards into a single synthetic
`command_zone` dict (merged name/type/oracle text/color identity) that gets passed to EDHREC and the LLM prompt
as if it were one commander.

### Banned list / game-changers are fetched live, not just static

`backend/app/constants.py` still holds a static `GAMECHANGERS` frozenset and `GAMECHANGER_LIMITS` used as a
fallback, but the frontend now calls `GET /api/banned` and `GET /api/gamechangers` on load
(`fetchBannedListAndGamechangers` in `api.ts`, called from `App.tsx`), which hit `ScryfallClient.getBannedList`
/ `getGamechangers` — live Scryfall searches (`banned:commander`, `is:gamechanger`) cached in-memory on the
client instance for the process lifetime. `App.tsx` holds them and adds them to every
build/revamp request; the server's `_rules_lists` falls back to the bundled `GAMECHANGERS` when the
request has none. They are round-tripped back to the backend on every
build/revamp request (`gamechangers`, `banned_list` fields on `BuildDeckRequest`/`RevampDeckRequest`) and used
by `_enforce_gamechanger_limit` and the LLM prompt (`_gamechanger_block` in `services/llm.py`) in preference to
the static constants.

### Bracket rules (December 14, 2026 update)

`constants.BRACKET_RULES` holds each bracket's limits: Exhibition / Battlecruiser / Clash / High-Power /
Unlimited, with Game Changer caps 0/0/3/6/none, Permanent Fast Mana Game Changer caps 0/0/0/3/none
(`FAST_MANA_GAMECHANGERS`), no two-card combos in 1-3, mass land denial only in 5, and at most one
extra-turn card in 1-3. `BRACKET_DESCRIPTIONS` and the prompt text (`_bracket_extra_rules` in
`llm.py`) are generated from it. Code enforcement: `build_card_pool(bracket=...)` drops fast mana
(where the cap is 0) and mass land denial; `assemble_deck(bracket=...)` caps fast mana and extra
turns; `_enforce_gamechanger_limit` applies all of it to revisions. Mass land denial and extra turns
are detected from rules text (`is_mass_land_denial`, `takes_extra_turn`); two-card combos are
prompt-only. The bundled `GAMECHANGERS` list (59 cards, by category) is the fallback for the live
Scryfall list - revisit `constants.py` after each official update.

### LLM output validation and retry

After an LLM build/revamp, `DeckBuilder.validate_decklist` batch-fetches every proposed card via
`ScryfallClient.get_collection` and checks Commander legality plus color-identity legality against the command
zone. In `build()` (not `revamp()`), if any cards come back invalid the LLM is called a **second time** with
the same prompt before falling through to materialization — there's no feedback loop telling the LLM which
cards were rejected, it's a blind retry. Valid cards resolved this way are threaded through as `prefetched_cards`
so `_hydrate_cards` doesn't re-fetch them.

### Substitutions (revamp diff)

When Gemini revamps a deck it can return a `substitutions` array (`removed`/`added` card lists + explanation)
alongside the new decklist; `_normalize_substitutions` parses this and `DeckDiff.tsx` renders each swap with
card art and a "Revert this swap" button. Reverting is purely client-side: `App.tsx`'s
`applySubstitutionRevert` mutates the local `decklist` (restoring removed cards from
`previousLibraryForCurrentDeck`, decrementing/removing added ones) without another network call — it does not
ask the LLM to redo anything, so it can drift from what the server would produce if asked to revamp again.

### Deck building pipeline (build only)

`DeckBuilder.build` no longer lets the LLM write card names from memory:

1. **Plan** (`LLMService.plan_deck`, skipped without a concept): strategy, role targets
   (lands/ramp/draw/removal/wipe), 2-4 Scryfall theme queries, and `edhrec_themes` - the slugs of
   the commander's EDHREC themes (from `panels.taglinks`, given in the prompt) that match the concept.
   The EDHREC commander page is fetched first (the plan needs its themes); the plan then runs
   concurrently with web research and `prefetch_base_searches`.
2. **Research** (`LLMService.research_cards`, concept builds only, `LLM_WEB_RESEARCH`): the model
   searches the web (Gemini: Google Search grounding; OpenAI: Responses API `web_search`) for 25-40
   cards that make the concept work. Search tools can't run in JSON mode, so the provider's
   `generate_research_text` returns text and `_extract_json` parses it. Names are only suggestions:
   the pool checks each on Scryfall (made-up names are dropped).
3. **Pool** (`services/card_pool.py: build_card_pool`): numbered candidates from
   - the commander's EDHREC theme pages for the matched themes (`concept_sources.match_edhrec_themes`
     merges the plan's picks with themes the concept names, e.g. "hare apparents" -> `hare-apparent`;
     at most 2), tagged `[theme NN%]` = share of those decks running the card;
   - the EDHREC commander page (`[edh NN%]`);
   - the themes' cross-commander tag pages (`tags/<slug>`), whose cards this commander's page doesn't
     list are tagged `gem`;
   - web-research results (tag `researched`, with the model's reason);
   - Scryfall role searches (`otag:ramp` etc., by EDHREC rank), the plan's theme queries (popular +
     `new:card` newest-first), and the newest cards in the identity.
   Every card is checked for Commander legality, identity, the banned list and game-changer status;
   tags `new` (first printed in the last ~18 months) and `gem` (theme card not on the EDHREC page,
   rarely played). Ranking (`PoolCard.score`) is theme-page inclusion, then commander-page inclusion,
   then global EDHREC rank. `render_pool` caps each section (best first) but always shows
   new/gem/researched cards. Theme queries are sanitized (`sanitize_theme_queries`) so they can't
   widen identity/format.
4. **Select** (`LLMService.select_cards`): the model returns pool numbers grouped by role - the core
   from high-inclusion EDHREC cards, about 10-15 exploration slots for `[new]`/`[gem]`/`[researched]`.
   Cards whose rules text allows any number of copies (Hare Apparent, Relentless Rats; tag
   `[any number]`/`[up to N]`, `PoolCard.max_copies`) can be picked as `{"card": n, "count": k}`.
5. **Assemble** (`assemble_deck`): exact deck size (extra copies use up nonland slots), role targets
   protected when the model over-picks (up to `EXPLORE_KEEP` exploration picks survive), gaps filled
   from the best-ranked pool cards, game-changer limit enforced, basics added; then
   `_enforce_land_count` and `_balance_basic_lands` run as before.

**Deck shape (roles, double duty, curve).** Targets follow common Commander guidance (MTG Agents'
deck-building guide, EDHREC's "The Art of Balance"): `deck_roles.default_targets` is 37 lands, 10 ramp,
9 draw, 7 removal, 2 wipes, 2 protection, 6 finishers and the rest (25-35) for the theme; brackets 4-5
use 36 lands, 8 removal, 3 protection, 3 finishers, and the pool adds a tutor search. The plan may set
every count plus a `creatures` guide (`clamp_targets` keeps at least `MIN_THEME_SLOTS` for the theme).
Every card's jobs are read from its rules text (`card_jobs`; `PoolCard.jobs` adds the role searches
that found it), so EDHREC and theme cards count too and a double-duty card counts for each job
(Solemn Simulacrum = ramp + draw): `_keep_with_roles` and the gap fill count jobs, the pool shows
`[ramp+draw]`, `[one-sided]` and `[symmetric]` tags, and the selection prompt says to give the saved
slots to the theme. A commander that draws/ramps itself lowers those targets (`credit_commander`, by 2;
skipped when the plan already went below the defaults). Lands follow `28 + 2 x colors + average mana
value` (`recommended_lands`, 35-40, one fewer at bracket 4+): `assemble_deck` raises the land count when
the picks' curve needs it, and when the curve runs above `curve_cap` (3.5, or 3.0 at bracket 4+) the
filler prefers cards under 5 mana. Fills rank proven, on-theme, double-duty and cheap (ramp at 2 or
less) cards first, and a deck with `CREATURE_DECK` (25) creatures gets no symmetric wipes from the
filler. Builds and revisions end with a "Deck roles: ..." note (counts, double-duty cards, creatures,
average mana value, roles below target). Revisions send each current card's `roles` and the deck's
role counts and ask that a cut card be replaced by one doing the same job.

**A finisher has to be able to end a 40-life game** (`deck_roles.finishes_games`, per ability): alternate
wins, extra combats, team double strike, overruns of +2 or more (or X), and damage/life loss to each opponent
only when the amount scales (X, "equal to", "for each", "that much" - in or before the damage sentence), is
`BIG_FIXED_HIT` (10)+, or is a trigger on repeated events ("whenever a creature dies / enters / you cast...";
not "this"/enchanted/equipped, not "at the beginning of"). Boltwave, Grab the Prize, Fiery Confluence, Zhur-Taa
Druid and Klothys are `chip_damage_only`: never win conditions, even when the model names them, and the
finisher role search's tag doesn't make them finishers (`PoolCard.jobs`).

**Finishers must fit the deck, and every win condition has a checked reason.** `deck_roles.finisher_fuels`
reads what a finisher runs on (`Fuel`: a wide board of creatures and creature-token makers, sacrifice outlets,
Sagas, +1/+1 counter sources, life gain, instants/sorceries, enchantments, artifacts, or few colors for a devotion
drain) and `fuel_report` counts it in the rest of the deck against a minimum (`WIDE_BOARD` 25, 2 outlets, 10
Sagas, 12 counter cards...). The pool tags it (`[needs Sagas]`) and always shows finishers' rules text. After the
picks are trimmed, `assemble_deck` drops a finisher that isn't on-theme when its fuel falls short (a "Left out
finisher(s)" note with the counts) and the filler puts on-theme finishers first. The selection returns
`win_conditions` (card + how) and a `win_summary`; `_win_conditions` (via `deck_guide.find_win_conditions`)
keeps only finishers whose fuel the final deck supplies (others get a "Not counted as win conditions" note) as
`DeckGuide.win_conditions` (`WinCondition`: card, `how` = the model's reason unless missing or vague
(`VAGUE_WIN_RE`: overwhelm, massive, relentless...; a leading card name becomes "It"), else `quote` = the card's
`winning_clause` (bullets stripped; an "Otherwise..." sentence keeps the one before it), and `fuel`, e.g.
"15 Sagas"). Revisions fill it the same way without model reasons. The frontend shows them as cards under "How
this deck wins" (first 6, then "Show all"); the explanation no longer carries them as text, and `DeckGuide.tsx`
(`splitLegacyWins`) turns the old text list of decks saved before this into cards. Card names in the guide's
text (overview, stages, opening hand, win reasons) are highlighted by `CardMentions.tsx` (`buildCardIndex`:
full names, DFC front faces and legendary short names of 5+ letters like "Caesar", whole words only); hover,
focus or tap shows the card with `MagicCard`'s `PreviewImage`. `_concrete_strategy` replaces a
vague win sentence in the game plan with the win summary (or the win conditions' names). The model's prose
leaves finishers out. Without this the model picked famous generic finishers (Craterhoof in a 15-creature Saga
deck) and explained them as "overwhelming opponents".

The matched themes and the researched cards that made the pool are stored on the plan
(`DeckPlan.edhrec_themes`, `research_cards`), so revisions reuse them without another web search.

Without a concept the same pool is assembled with default targets (`source="heuristic"`).
If the plan has no usable theme queries, `fallback_theme_queries` derives them from the concept text.

**Concepts are hard requirements.** The plan prompt makes every theme query implement the user's
concept and returns `avoid_queries` - searches for the commander's usual archetypes the concept rules
out (e.g. `t:god` for a clone deck). `build_card_pool` drops cards those searches find unless a theme
or role search also found them. The selection prompt labels pool sections (Theme = concept searches,
Synergy = generally popular with the commander) and tags `[on-theme]` role cards.

**Budgets are enforced in code** (`services/budget.py`). `parse_budget` reads a cap from the concept
("around the 100 dollar budget range" -> 100), or from a change request ("get it under $75"; "ignore
the budget" lifts it); it is stored on `DeckPlan.budget` and kept across revisions. The cap covers the
99 only (commanders excluded). Builds drop pool cards above 10% of the
budget and show prices; after assembly `enforce_budget` swaps the priciest cards for cheaper ones that
share a role (on-theme first; lands fall back to basics). Revamps send the current total and headroom,
then `_revert_costly_swaps` replaces an over-budget addition with a cheaper same-role card (or undoes the
swap), and remaining overage is fixed by `enforce_budget`, shown as "Budget:" swaps. LLM notes that
state budget totals are dropped; the server reports the real total.

**The budget box overrides that** (`BuildDeckRequest.budget`, `RevampDeckRequest.upgrade_budget`; empty =
the rules above, and the placeholder says so). A build's box covers the WHOLE deck: the 99's cap is the box
minus the commanders' prices (at least `MIN_BUDGET`), the prompts get `commander_cost`, and the note reports
"the deck costs $X of your $Y budget". A revision's box (the revamp panel)
caps only what the revision ADDS - LLM swaps, role refills, mana-base and basics-to-duals lands, land-floor
basics - and cuts free up nothing: a $50 cut leaves a $200 upgrade budget at $200. `ctx.budget` is then None
(the deck's own cap waits on the plan, `ctx.plan_budget`), candidates use `add_card_cap` (25% of it per
card), and `swaps._enforce_add_budget` (run last in `_finish_revision`) turns the priciest addition into a
cheaper same-job card or undoes its swap until `added_cost` fits; swaps for requested cuts are only made
cheaper. The UI's "Deck price" includes the commanders ("$X for the 99" below it).

**Reverted cards are kept.** "Revert this swap" (client-side, `applySubstitutionRevert`) adds the
restored nonbasic cards to `DeckPlan.kept_cards`. Revamp treats them as locked unless the change
request names the card: the prompt lists them, `_protect_locked_cards` strips them from every swap's
"removed" list (the now-uneven swap's additions are dropped), and the land floor, `_fit_deck_size` and
budget enforcement skip them. The returned plan keeps only kept cards still in the deck.

**Picking cuts in the deck view.** Each nonbasic card in `DeckResult` has a cut toggle (always shown on touch
screens, on hover with a mouse); picks are listed in the revamp panel, saved by `persist.ts`
(`selectedCuts`), dropped when the card leaves the deck, and sent as `RevampDeckRequest.selected_cuts`.
`_revision_context` maps them to the deck's spelling and puts them first in `requested_cuts`, so they are
cut exactly like "cut X" wording (prompt line, swap target, `_force_requested_cuts`, `cut_cards`), and a
picked kept card is unlocked. With an empty request box the frontend sends `CUT_ONLY_REQUEST`.
On screens up to 768px the deck result reorders with CSS (`order`): compact header, a sticky
`.deck-jump` bar (Cards / Revamp / Guide / Stats), then the deck list and revamp panel, then the diff,
guide and stats. Grid columns there are `minmax(0, 1fr)`: a plain `1fr` grows to the longest card name.

**Removed cards stay out.** `DeckPlan.cut_cards` collects every card a revision swapped out, every
card the change request asked to cut, and (client-side, in `applySubstitutionRevert`) the cards a
reverted swap had added. Revamp lists them as NEVER ADD in the prompt; `_replace_blocked_additions`
swaps any re-suggested one for a same-role pool card (`budget.replacement_for`), and land/budget fills
exclude them. Naming a cut card in a change request lifts the block. `_requested_cuts` reads removal
wording ("cut X", "replace X with Y", "X has to go"); cuts the model ignored are forced in code by
`_force_requested_cuts`.

**Theme changes in revisions.** A change request that matches `_DIRECTION_WORDS` (theme, subtheme,
switch, lean into, tribal...) first goes through `LLMService.plan_revision`, which answers
`none` / `subtheme` / `new_plan` with a new strategy, concept, theme and avoid queries, and a swap
target. On a change, the candidate pool uses the new queries, the revamp prompt presents the
UPDATED plan and asks for a real number of swaps, and `_direction_plan` stores the new plan (a
subtheme's queries are added to the old ones, up to 6; `DeckPlan.concept` replaces the original
prompt in later revisions).

A theme change also re-matches EDHREC themes and runs fresh web research for the new concept
(added to the old results for a subtheme, replacing them for a new plan).

**Plans persist across revisions.** Builds return `DeckResponse.plan` (`DeckPlan`: strategy, theme
queries, EDHREC themes, researched cards...); the frontend sends it back as `RevampDeckRequest.plan`.
Revamp re-runs the plan's sources to offer candidates and keeps the plan unless the LLM reports
`plan.changed` (only for requests that explicitly change the game plan; `_next_plan`). Imported decks
with no plan adopt the one the first revision infers.

**Revisions follow the request first.** The revamp prompt leads with the change request ("do
everything it asks"); the game plan only guides what to add where the request is silent, and cutting
theme cards is allowed when asked. Vague quality requests ("more cohesive", "feels weak") mean 8-15
swaps of the weakest, least on-plan cards. The model fills `request_analysis` (asks, cuts,
swap_count) before its swaps. Every revision has a swap target (`revision_rules._swap_target`: the
planner's estimate even when the theme doesn't change, one per named cut, a floor of 8 for quality
wording and 5 for group wording like "the generic ramp"), stated in the prompt ("make at least N").
Each current card is sent with its EDHREC `played` share (`card_pool.with_play_shares`, e.g. "theme 78%,
edh 64%") so "cut the generic cards" doesn't cut proven pieces like Skullclamp in a token deck. Candidates (`render_revision_candidates`) always include on-theme,
fresh (new/gem/researched), EDHREC-proven and per-role sections, so "more removal" has real options.
The revamp prompt sends the current deck one line per card (`llm._decklist_lines`: "1 Sol Ring (Ramp;
roles: ramp; played: edh 85%)") rather than JSON, and no banned list - every addition is checked on
Scryfall anyway. Prompts are kept short on purpose: each rule is stated once (tests assert key phrases).
Revamp uses the name-based single-call flow and drops cards that fail validation;
`_resolve_removed_names` first maps the model's "removed" names onto the deck's spelling (front face
of DFCs, curly quotes, case) - an unmatched removal used to silently void the swap. If the applied
swaps changed fewer than half the swap target's cards,
`_apply_revision_with_retry` calls the model once more with `feedback` (`swaps._revision_feedback`:
no swaps, removals not in the deck, notes from the failed attempt) and keeps the better result.
Additional copies of multi-copy cards are allowed through `_apply_listed_swaps(multi_copy=...)`.

**Revisions keep the build's deck-shape rules** (`services/revision_upgrades.py`, run from
`_finish_revision` via `_keep_revision_shape`): a swap that added a finisher the deck can't power
(`undo_unpowered_finishers`, same fuel check as builds) is undone unless the card is on-theme or named in
the request; then `role_floor_swaps` holds ramp, draw, removal, wipes and protection at a floor - the
bracket's targets (`_revision_targets`) for upgrade and quality requests, otherwise no lower than the deck
was before - swapping the least-played card that does no needed job (never a locked card, a Game Changer,
or a card this revision added; the most expensive among equals) for a pool card doing the job (on-theme
first; one-sided wipes only in creature decks). A role the request talks about ("cut some ramp") has no floor.
`PoolCard.jobs` reads rules text first; a role search's tag counts only when the text shows no job (Scryfall
tags Path to Exile as ramp).

**Precon upgrades.** `revision_rules._is_upgrade` (bracket 3+ and deck-level wording: "precon", "upgrade
this deck/it", "bracket 4", "b4" - not "upgrade Sol Ring") sets `ctx.upgrade`: a swap target of
`UPGRADE_SWAP_TARGET` (20) nonland swaps, an upgrade block in the revamp prompt (cut clunky/vanilla/slow
cards, don't swap lands), roles filled to the bracket targets, and `_upgrade_mana_base`: lands that always
enter tapped (`is_slow_land`: guildgates, gain lands, Evolving Wilds; not triomes or other lands with two
basic types) are replaced by `upgrade_lands` - untapped or conditionally tapped lands for 2+ of the deck's
colors from a Scryfall `t:land -t:basic id<=` search, most played first, within the budget's per-card cap.
`merge_chained_swaps` folds a server fix of a card the model just added into the model's swap. Then
`basics_to_duals` converts basics (most plentiful first) to the remaining fixing lands until the deck is at
`deck_roles.MAX_BASICS` (2 colors: 16, 3: 9, 4: 7, 5: 5 - a 3-color deck runs about 3 of each basic), keeping
at least 1 per color and one per card that searches for basics (Cultivate, fetches). `_balance_basic_lands`
also gives every identity color at least one basic, even one no spell's cost needs.
`_reconcile_substitutions` shows whichever basic actually left, since basic balancing runs afterwards.
`is_slow_land` only counts plain mana lands (enters tapped, taps for mana, a life/scry/chosen-color rider, or
fetching basics); utility lands that enter tapped (Memorial to Glory, Windbrisk Heights, bounce lands) stay.

**Builds use the same mana base rules.** The selection prompt asks for about `lands - MAX_BASICS` nonbasic
lands (`llm._land_mix_rule`, bracket 2+, 2+ colors). After `_enforce_land_count`, builds at bracket 2+ convert
basics above the cap (`basics_to_duals`), and at bracket 3+ first replace plain lands that always enter
tapped (`mana_base_swaps`; on-theme lands stay). Candidates come from `_fixing_lands`: the pool's lands (what
this commander's decks play) first, then a `t:land -t:basic id<=` Scryfall search, filtered by
`upgrade_lands` and the budget's per-card cap.

Scryfall requests are spaced 500ms apart for search/named/collection endpoints (100ms for others)
with 429 retry/backoff - bursts above that earned 16-60s penalties. `get_collection` retries a failed
batch once, retries split/room cards ("Dusk // Dawn") in one batch by front face, and stops
one-by-one `get_card` recovery after `_MAX_INDIVIDUAL_RECOVERY` names: with pools of ~500 EDHREC
names, per-name recovery took minutes and triggered 60s rate-limit penalties. The pool treats network
errors (`httpx.HTTPError`) like failed searches, and EDHREC failures just leave that source empty.

**Every build and revision ends with a play guide** (`services/deck_guide.py`, `DeckResponse.guide`). `deck_facts` counts the final deck (lands, basics, creatures, curve, average mana value, cards per role, the commander's own jobs) and `hand_odds` gives opening-hand odds (hypergeometric: 2-4 lands, cheap ramp, interaction); `LLMService.write_guide` (one extra LLM call, ~3s) turns those facts and the powered win conditions into `overview`, `early_game` (turns 1-3), `mid_game` (4-6), `late_game` (7+) and `opening_hand` (what to look for, not exact cards). `clean_guide` drops vague sentences (`VAGUE_WIN_RE`), trims each field at a sentence end (`MAX_GUIDE_FIELD`) and fills gaps from `fallback_guide`, which is also the whole guide when the LLM is off (`source="heuristic"`). A build's explanation is the guide's overview (plus "How this deck wins"); a revision keeps its change notes as the explanation and sets `revision=True`, so `DeckGuide.tsx` shows the overview under "About this deck" and the aside says "What changed in vN".

**Commander autocomplete is answered from memory.** At startup (`lifespan`) `ScryfallClient.start_commander_index`
loads every commander name (`is:commander`, EDHREC order, ~3,900 names, ~23 pages, ~25s) in the background and
refreshes it daily; `autocomplete_commanders` then matches locally (`_name_key` ignores accents, apostrophes and
hyphens; name starts first, then most played). Before it loads, or for a name it doesn't know, it falls back to a
live search whose results are cached. A live search per keystroke returned ~1MB and queued behind builds on the
500ms search spacing. The input also caches answers per box and debounces 150ms.

### LLM providers

`LLMService` (`backend/app/services/llm.py`) owns the prompts, retries, JSON extraction, daily call budget and
circuit breaker; the vendor call itself is delegated to an adapter in `backend/app/services/llm_providers.py`
(`GeminiProvider` / `OpenAIProvider` / `AnthropicProvider`, built by `create_provider` from `LLM_PROVIDER`:
`gemini`, `openai`/`chatgpt`, `anthropic`/`claude`). An adapter only has to
implement `generate_json_text(prompt)` (JSON mode, raise `LLMEmptyResponseError` on an empty reply) and
`is_retryable(exc)`; `generate_research_text(prompt)` (web search on, no JSON mode) is optional - without
it, research falls back to the model's own knowledge. If the selected provider has no API key — or `LLM_PROVIDER` is unrecognised — the
service is disabled and the app behaves exactly as it does with no key. Adding another vendor means one new
adapter class plus a branch in `create_provider`. `GET /api/health` reports the active `llm_provider` label,
which the frontend header displays.

**Claude** (`AnthropicProvider`, `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` default `claude-opus-5-5`): no JSON mode, so
a system line asks for only the JSON object (`_extract_json` tolerates fences); `ANTHROPIC_EFFORT` sets
`output_config.effort` (blank = the model's default); thinking counts toward `ANTHROPIC_MAX_OUTPUT_TOKENS`
(16000). Opus/Sonnet 5.5 requests go through the beta endpoint with the server-side refusal fallback
(`fallbacks: "default"`); Haiku has none. Research uses `web_search_20260318` (`ANTHROPIC_MAX_SEARCHES`, $10 per
1,000) and sends a `pause_turn` reply back unchanged up to 3 times.

**Usage and comparing models.** Every adapter appends what its vendor reported per call (input/output tokens -
thinking counted as output - and web searches) to `provider.usage`. `backend/scripts/compare_llms.py` builds
one deck with several `provider:model[@effort or thinking budget]` specs, one after another, and writes
`backend/reports/compare-<time>/` (gitignored): `report.md` (time, calls, tokens, searches, cost from
`scripts/llm_prices.json`; deck price, lands, curve, roles, win conditions; shared-card overlap; strategy,
overview, decklists), `results.json`, and each deck as a pasteable list. Prices in the JSON are list prices
checked 2026-12-20 - update them there.

### Abuse / cost protection layer

`backend/app/main.py` wraps `build_deck`/`revamp_deck` in two independent layers of defense against
someone scripting requests against the Gemini-calling endpoints (full detail in `SECURITY.md`):

- **Per-IP rate limiting** via `slowapi` — a `Limiter` on `app.state.limiter` with a global
  `60/minute` default, plus `5/minute` and `{settings.daily_ip_limit}/day` (default 50) specifically on
  build/revamp. Both route functions take a `request: Request` parameter (required by `slowapi`'s
  decorator) alongside the pydantic body, which is now named `payload` rather than `request` to avoid
  the name clash.
- **A shared daily LLM call budget and circuit breaker**, both live inside `LLMService`
  (`_check_and_increment_budget`, `_circuit_open`) and gate every real call in `_generate_json` — once
  either trips, `_generate_json` returns `None` without hitting the network, and the deck builder falls
  back to the heuristic path exactly as it does when the LLM is simply disabled. `GET /api/health` exposes
  `llm_calls_today`/`llm_daily_call_limit` so usage is visible without reading logs (in production only with
  the `X-Admin-Token` header matching `ADMIN_TOKEN`). The token budget charges each call what the vendor
  reports billing (`CALL_USAGE` in `llm_providers.py`, thinking included) and `LLM_MAX_PROMPT_TOKENS` refuses
  oversized prompts before any call.

`DeckBuilder` also caches full `build()`/`revamp()` responses for `settings.response_cache_ttl_seconds`
(default 120s) keyed by a hash of the request's meaningful fields (`_build_cache_key`/`_revamp_cache_key`),
so identical repeat requests — double-clicks, naive retry scripts — don't re-hit Gemini/Scryfall/EDHREC at
all. `BuildDeckRequest`/`RevampDeckRequest` also carry an optional `turnstile_token` field; when
`TURNSTILE_SECRET_KEY` is set, both routes verify it against Cloudflare's siteverify endpoint before doing
any work, and reject with 400 if it's missing/invalid. All of this is off by default (rate limiting aside)
and safe for local dev — nothing here requires configuration to keep working.

**Deployment guards** (`backend/app/guards.py`; table and setup in `SECURITY.md`). Both LLM routes go
through `main._guarded_llm_work`: `check_origin` (allowed `FRONTEND_ORIGIN` only; on with
`APP_ENV=production` or `ENFORCE_ORIGIN`), the access code, `verify_turnstile` (also checks the token's
hostname against `FRONTEND_ORIGIN` and its action, `build`/`revamp`/`advise`), then `build_slots.acquire`
(`BuildSlots`: one running build per client, `MAX_CONCURRENT_BUILDS` overall; refused, never queued) and
`llm.llm_call_scope(LLM_MAX_CALLS_PER_REQUEST)`, a ContextVar count that `_generate_json` checks; it is set
before `_run_while_connected` starts the task so the task's copied context shares it. `LLMService` also
keeps an estimated daily token budget (`LLM_DAILY_TOKEN_LIMIT`, `estimate_tokens` = chars/4, the prompt
reserved before the call), and the providers pass `LLM_MAX_OUTPUT_TOKENS`. `BodySizeLimitMiddleware`
(outermost, pure ASGI) refuses bodies over `MAX_BODY_BYTES`. `guards.client_ip` reads `CLIENT_IP_HEADER`,
or `X-Forwarded-For` `TRUSTED_PROXY_HOPS` from the right (the left end can be forged).
`validate_production_settings` stops a production server from starting without Turnstile (or
`ALLOW_WITHOUT_TURNSTILE` + `ACCESS_CODE`) or with a localhost origin; production also hides `/docs`. The
frontend's `TurnstileWidget` takes `action` and a `resetKey` that the forms bump after each submit (tokens
are single-use). Tests that need other guard settings patch `guards.get_settings` (`tests/test_guards.py`).

### Card hydration

Deck cards start as bare `{name, count, category}` from the LLM/heuristic. `DeckBuilder._hydrate_cards` fills
in `scryfall_id`, `mana_cost`, `produced_mana`, `type_line`, `oracle_text`, `price` (USD), `colors`,
`color_identity`, `image_uris`, and `card_faces` (for DFCs) via `ScryfallClient.get_collection`, with per-name
fuzzy fallback for anything the bulk collection endpoint misses. `DeckStats.tsx` and `MagicCard.tsx` on the
frontend depend on these hydrated fields (mana pie charts, price total, hover card preview via
`createPortal`).

### Frontend state shape

`App.tsx` is the single source of truth: it tracks the current `DeckResponse`, which of the two workflows is
active (`build` vs `existing`), the form values used for the last request (so a revamp can resubmit the same
commander/bracket/prompt), and `previousLibraryForCurrentDeck` (a snapshot of the decklist before the last
revamp, used only for substitution reverts). `types.ts` mirrors `backend/app/models/schemas.py` — keep them in
sync when the API contract changes.

**Saved across refreshes, cancelled on close.** `persist.ts` saves the working state in `localStorage` (both forms including unsubmitted text and budgets, the current deck, `previousLibraryForCurrentDeck`, the draft change request and upgrade budget; never a Turnstile token) and `App.tsx` restores it on load. Build/revision requests carry an `AbortSignal` that a `pagehide` listener aborts, and the server's `_run_while_connected` (`main.py`) polls `request.is_disconnected()` and cancels the build - LLM calls included - when the client goes away. That only works with pure-ASGI middleware: keep `SecurityHeadersMiddleware` and `SlowAPIASGIMiddleware`, never `@app.middleware("http")`/`BaseHTTPMiddleware`, which hide the disconnect from the route.

## Notes for future changes

- Server-side singleton/deck-size enforcement is the last line of defense regardless of what the LLM/heuristic
  produces — don't rely on prompt instructions alone.
- Scryfall requests are serialized through an `asyncio.Lock` with a ~75ms delay per call
  (`ScryfallClient._get`/`_post`); batch through `get_collection` instead of looping `get_card` when fetching
  many cards.
- The banned-list/game-changers Scryfall caches live on the `ScryfallClient` instance, which is constructed
  once in `main.py`'s `lifespan` and shared for the process lifetime — restart the backend to pick up changes
  to either list.
- `main.py`'s `limiter` is a module-level singleton, so its rate-limit storage persists across requests within
  one process (as intended) but also across `TestClient` instances within one pytest run. `tests/test_api.py`'s
  `client` fixture calls `main_module.limiter.reset()` before each test for this reason — keep that if you add
  more API tests that hit `build`/`revamp` repeatedly.
- See `TODO.md` for known gaps (e.g., revamp not yet persisting the true previous decklist across turns, mana
  base heuristic still being refined).
