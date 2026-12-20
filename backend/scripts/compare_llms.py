"""Build the same deck with several LLMs and compare cost, speed and the decks.

Run from backend/ (API keys come from backend/.env):

    .venv/Scripts/python scripts/compare_llms.py \\
        --commander "Krenko, Mob Boss" --prompt "goblin tokens that win with Purphoros" \\
        --bracket 3 --budget 150 \\
        --models gemini:gemini-2.5-flash openai:gpt-4.1-mini \\
                 anthropic:claude-haiku-5-5 anthropic:claude-sonnet-5-5@low

A model is ``provider:model``, optionally ``@setting``: Claude's effort
(low/medium/high/xhigh/max) or Gemini's thinking budget in tokens (0 = off).
``--runs 2`` builds each twice (one build is noisy).

Every build makes real, billed LLM calls (about 5 each, one with web search). The
builds run one after another and share Scryfall/EDHREC caches, so later builds are
faster on the card lookups - compare the LLM columns, not total time alone.

Writes reports/compare-<time>/: report.md (side by side), results.json, and each
deck as a plain-text list you can paste into the app's "existing decklist" tab.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.config import get_settings  # noqa: E402
from app.models.schemas import BuildDeckRequest, DeckResponse  # noqa: E402
from app.services.budget import price_of  # noqa: E402
from app.services.deck_builder import DeckBuilder  # noqa: E402
from app.services.deck_guide import deck_facts  # noqa: E402
from app.services.deck_roles import JOB_ROLES  # noqa: E402
from app.services.edhrec import EDHRecClient  # noqa: E402
from app.services.llm import LLMService  # noqa: E402
from app.services.llm_providers import PROVIDER_ALIASES, create_provider  # noqa: E402
from app.services.scryfall import ScryfallClient  # noqa: E402

PRICES = json.loads((Path(__file__).with_name("llm_prices.json")).read_text(encoding="utf-8"))


# --- Models ------------------------------------------------------------------------


def parse_model(spec: str) -> dict[str, Any]:
    """``anthropic:claude-haiku-5-5@low`` -> provider, model, setting, label."""
    if ":" not in spec:
        raise SystemExit(f"Model {spec!r} needs a provider: gemini:..., openai:... or anthropic:...")
    provider, rest = spec.split(":", 1)
    provider = PROVIDER_ALIASES.get(provider.strip().lower(), provider.strip().lower())
    model, _, setting = rest.partition("@")
    if provider not in {"gemini", "openai", "anthropic"}:
        raise SystemExit(f"Unknown provider {provider!r} in {spec!r}")
    if setting and provider == "openai":
        raise SystemExit(f"{spec!r}: OpenAI models take no @setting")
    return {"provider": provider, "model": model.strip(), "setting": setting.strip(), "label": spec}


def make_llm(spec: dict[str, Any]) -> LLMService:
    """An LLMService for one model; the rest of the settings come from backend/.env."""
    settings = get_settings()
    update: dict[str, Any] = {"llm_provider": spec["provider"], f"{spec['provider']}_model": spec["model"]}
    if spec["setting"] and spec["provider"] == "anthropic":
        update["anthropic_effort"] = spec["setting"]
    if spec["setting"] and spec["provider"] == "gemini":
        update["gemini_thinking_budget"] = int(spec["setting"])
    provider = create_provider(settings.model_copy(update=update))
    if provider is None:
        key = f"{spec['provider'].upper()}_API_KEY"
        raise SystemExit(f"{spec['label']}: {key} isn't set in backend/.env")
    llm = LLMService()
    llm._provider = provider
    return llm


# --- Cost --------------------------------------------------------------------------


def search_price(provider: str, model: str) -> float:
    table = PRICES["searches_per_1000"]
    if provider == "gemini" and model.startswith("gemini-2.5"):
        return table["gemini-2.5"]
    return table.get(provider, 0.0)


def cost_of(spec: dict[str, Any], usage: list[dict[str, Any]]) -> dict[str, Any]:
    tokens_in = sum(u["input_tokens"] for u in usage)
    tokens_out = sum(u["output_tokens"] for u in usage)
    searches = sum(u["searches"] for u in usage)
    price = PRICES["models"].get(spec["model"])
    result: dict[str, Any] = {
        "calls": len(usage),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "searches": searches,
        "cost": None,
        "price_note": "",
    }
    if price is None:
        result["price_note"] = f"no price for {spec['model']} in llm_prices.json"
        return result
    search_tokens = searches * price.get("search_input_tokens", 0)
    tokens_cost = ((tokens_in + search_tokens) * price["input"] + tokens_out * price["output"]) / 1_000_000
    result["search_cost"] = searches * search_price(spec["provider"], spec["model"]) / 1000
    result["cost"] = tokens_cost + result["search_cost"]
    if price.get("unverified"):
        result["price_note"] = "price unverified"
    return result


# --- Deck metrics ------------------------------------------------------------------


def deck_metrics(deck: DeckResponse) -> dict[str, Any]:
    facts = deck_facts(deck.decklist, [deck.commander.model_dump()])
    # The app's own price rule (a foil-only card counts at its foil price).
    price = sum((price_of(card) or 0) * card.count for card in deck.decklist)
    wins = [w.card for w in (deck.guide.win_conditions if deck.guide else [])]
    notes = deck.notes or []
    return {
        "source": deck.source,
        "deck_price_99": round(price, 2),
        "lands": facts.lands,
        "basics": facts.basics,
        "creatures": facts.creatures,
        "average_mv": round(facts.average_mv, 2),
        "roles": {role: len(facts.by_role.get(role, [])) for role in JOB_ROLES},
        "win_conditions": wins,
        "strategy": deck.plan.strategy if deck.plan else "",
        "overview": deck.guide.overview if deck.guide else "",
        "shape_note": next((n for n in notes if n.startswith("Deck roles")), ""),
        "flags": [n for n in notes if n.startswith(("Left out finisher", "Not counted", "Budget", "Removed", "Dropped"))],
        "nonland_cards": sorted(
            card.name for card in deck.decklist if "Land" not in (card.type_line or "").split("//")[0]
        ),
        "decklist_text": "\n".join(
            [f"1 {deck.commander.name}"] + [f"{card.count} {card.name}" for card in deck.decklist]
        ),
    }


def overlap(a: list[str], b: list[str]) -> int:
    """Share of nonland cards the two decks have in common, in percent."""
    sa, sb = set(a), set(b)
    return round(100 * len(sa & sb) / max(1, len(sa | sb)))


# --- Run ---------------------------------------------------------------------------


async def run_one(
    spec: dict[str, Any], request: BuildDeckRequest, scryfall: ScryfallClient, edhrec: EDHRecClient
) -> dict[str, Any]:
    llm = make_llm(spec)
    builder = DeckBuilder(scryfall=scryfall, edhrec=edhrec, llm=llm)
    started = time.monotonic()
    row: dict[str, Any] = {"model": spec["label"]}
    try:
        deck = await builder.build(request)
        row.update(deck_metrics(deck))
        if deck.source != "llm":
            row["error"] = f"fell back to the heuristic build: {llm.last_failure_reason or 'LLM failed'}"
    except Exception as exc:  # noqa: BLE001 - report it and go on to the next model
        row["error"] = f"{type(exc).__name__}: {exc}"
    row["seconds"] = round(time.monotonic() - started, 1)
    row.update(cost_of(spec, list(llm._provider.usage)))
    row["usage"] = list(llm._provider.usage)
    return row


def money(value: Optional[float]) -> str:
    return "?" if value is None else f"${value:.4f}"


def write_report(out: Path, args: argparse.Namespace, rows: list[dict[str, Any]]) -> None:
    lines = [
        f"# LLM comparison: {args.commander}",
        "",
        f"Concept: {args.prompt or '(none)'}  ",
        f"Bracket {args.bracket}" + (f", budget ${args.budget:g}" if args.budget else "") + f"  ",
        f"Run {datetime.now():%Y-%m-%d %H:%M}. Costs are list prices from llm_prices.json.",
        "",
        "## Cost and speed",
        "",
        "| Model | Time | LLM calls | Input tok | Output tok | Searches | Cost | Note |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        note = r.get("error") or r.get("price_note") or ""
        note = note if len(note) <= 140 else note[:137] + "..."
        lines.append(
            f"| {r['model']} | {r['seconds']}s | {r['calls']} | {r['input_tokens']:,} | {r['output_tokens']:,} "
            f"| {r['searches']} | {money(r['cost'])} | {note} |"
        )
    built = [r for r in rows if "lands" in r]
    if built:
        roles = list(JOB_ROLES)
        lines += [
            "",
            "## The decks",
            "",
            "| Model | Price (99) | Lands | Creatures | Avg MV | " + " | ".join(r.capitalize() for r in roles) + " | Win conditions |",
            "|---|---|---|---|---|" + "---|" * len(roles) + "---|",
        ]
        for r in built:
            lines.append(
                f"| {r['model']} | ${r['deck_price_99']:.2f} | {r['lands']} ({r['basics']} basic) | {r['creatures']} "
                f"| {r['average_mv']} | " + " | ".join(str(r["roles"][x]) for x in roles)
                + f" | {len(r['win_conditions'])} |"
            )
        if len(built) > 1:
            lines += ["", "## Shared nonland cards", "", "| | " + " | ".join(r["model"] for r in built) + " |",
                      "|---|" + "---|" * len(built)]
            for a in built:
                lines.append(
                    f"| {a['model']} | "
                    + " | ".join("-" if a is b else f"{overlap(a['nonland_cards'], b['nonland_cards'])}%" for b in built)
                    + " |"
                )
        for r in built:
            lines += [
                "",
                f"## {r['model']}",
                "",
                f"**Strategy:** {r['strategy'] or '(none)'}",
                "",
                f"**Overview:** {r['overview'] or '(none)'}",
                "",
                f"**Win conditions:** {', '.join(r['win_conditions']) or '(none counted)'}",
                "",
                f"{r['shape_note']}",
            ]
            lines += [f"- {flag}" for flag in r["flags"]]
            lines += ["", "<details><summary>Decklist</summary>", "", "```", r["decklist_text"], "```", "", "</details>"]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--commander", required=True)
    parser.add_argument("--partner", default=None, help="secondary commander or background")
    parser.add_argument("--prompt", default="", help="the deck concept (without one, the LLM is barely used)")
    parser.add_argument("--bracket", type=int, default=3, choices=range(1, 6))
    parser.add_argument("--budget", type=float, default=None, help="whole-deck budget in dollars")
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--out", default=None, help="output folder (default reports/compare-<time>)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    specs = [parse_model(s) for s in args.models]
    for spec in specs:
        make_llm(spec)  # fail fast on a missing key before any build runs
    out = Path(args.out) if args.out else BACKEND / "reports" / f"compare-{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)

    scryfall, edhrec = ScryfallClient(), EDHRecClient()
    try:
        request = BuildDeckRequest(
            commander=args.commander,
            secondary_commander=args.partner,
            bracket=args.bracket,
            prompt=args.prompt,
            budget=args.budget,
            banned_list=await scryfall.getBannedList(),
            gamechangers=await scryfall.getGamechangers(),
        )
        rows = []
        for run in range(1, args.runs + 1):
            for spec in specs:
                label = spec["label"] + (f" #{run}" if args.runs > 1 else "")
                print(f"Building with {label}...", flush=True)
                row = await run_one(spec, request, scryfall, edhrec)
                row["model"] = label
                rows.append(row)
                print(
                    f"  {row['seconds']}s, {row['calls']} calls, {money(row['cost'])}"
                    + (f" - {row['error']}" if row.get("error") else ""),
                    flush=True,
                )
                if "decklist_text" in row:
                    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in label)
                    (out / f"deck-{safe}.txt").write_text(row["decklist_text"] + "\n", encoding="utf-8")
    finally:
        await scryfall.aclose()
        await edhrec.aclose()

    (out / "results.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    write_report(out, args, rows)
    total = sum(r["cost"] or 0 for r in rows)
    print(f"\nReport: {out / 'report.md'}  (total LLM cost about ${total:.3f})")


if __name__ == "__main__":
    asyncio.run(main())
