"""Where a deck concept's cards come from, beyond the commander's EDHREC page.

* EDHREC themes: a concept like "energy" or "hare apparent" usually matches one of the
  commander's EDHREC themes, whose page lists what players run in exactly that version
  of the deck (and whose cross-commander tag page has cards this commander's players
  haven't found yet).
* Web research: the LLM's search results, cleaned up before Scryfall checks them.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

MAX_EDHREC_THEMES = 2
MAX_RESEARCH_CARDS = 50

# Themes too generic to infer from a concept's wording alone (the plan can still pick them).
_GENERIC_THEMES = {"good-stuff", "midrange", "control", "aggro", "combo", "ramp", "politics", "stax"}


def _words(text: str) -> str:
    return " " + " ".join(re.findall(r"[a-z0-9+/]+", (text or "").lower())) + " "


def match_edhrec_themes(
    concept: str, themes: list[dict[str, Any]], picked: Iterable[Any] = ()
) -> list[str]:
    """EDHREC theme slugs for a concept: the plan's picks first, then themes the concept names.

    Only slugs this commander actually has are returned, at most ``MAX_EDHREC_THEMES``.
    "hare apparents" matches "Hare Apparent", "energy counters" matches "Energy".
    """
    by_slug = {t["slug"]: t for t in themes if t.get("slug")}
    chosen: list[str] = []
    for slug in picked or []:
        slug = str(slug or "").strip().lower()
        if slug in by_slug and slug not in chosen:
            chosen.append(slug)
    text = _words(concept)
    named = []
    for theme in themes:
        slug, name = theme.get("slug") or "", theme.get("name") or ""
        if slug in chosen or slug in _GENERIC_THEMES or len(name) < 4:
            continue
        phrase = _words(name).strip()
        singular = phrase[:-1] if phrase.endswith("s") else phrase
        if f" {phrase} " in text or f" {singular} " in text or f" {singular}s " in text:
            named.append(theme)
    named.sort(key=lambda t: (len(t.get("name") or ""), t.get("count") or 0), reverse=True)
    chosen.extend(t["slug"] for t in named if t["slug"] not in chosen)
    return chosen[:MAX_EDHREC_THEMES]


def theme_names(themes: list[dict[str, Any]], slugs: Iterable[str]) -> list[str]:
    by_slug = {t["slug"]: t.get("name") or t["slug"] for t in themes if t.get("slug")}
    return [by_slug.get(slug, slug) for slug in slugs]


def merge_groups(pages: Iterable[dict[str, list[dict[str, Any]]]]) -> dict[str, list[dict[str, Any]]]:
    """Merge several pages' card groups (headers repeat across pages, so lists are joined)."""
    merged: dict[str, list[dict[str, Any]]] = {}
    for groups in pages:
        for header, cards in (groups or {}).items():
            merged.setdefault(header, []).extend(cards)
    return merged


def research_entries(raw: Any) -> list[dict[str, str]]:
    """The research answer's cards as ``{"name", "why"}``, deduplicated."""
    cards = raw.get("cards") if isinstance(raw, dict) else raw
    if not isinstance(cards, list):
        return []
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in cards:
        if isinstance(item, str):
            name, why = item, ""
        elif isinstance(item, dict):
            name, why = str(item.get("name") or ""), str(item.get("why") or item.get("reason") or "")
        else:
            continue
        name = " ".join(name.split())[:150]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        entries.append({"name": name, "why": " ".join(why.split())[:150]})
        if len(entries) >= MAX_RESEARCH_CARDS:
            break
    return entries
