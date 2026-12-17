"""Client for the public EDHREC JSON endpoints.

EDHREC exposes the same data its website consumes:

* ``/pages/commanders/<slug>.json`` - a commander's page.
* ``/pages/commanders/<slug>/<theme>.json`` - the same page restricted to decks of
  one theme (e.g. ``baylen-the-haymaker/hare-apparent``, ``.../energy``).
* ``/pages/tags/<theme>.json`` - a theme across every commander.

The slug is the commander name lower-cased with spaces replaced by hyphens and
apostrophes stripped. Each payload contains ``container.json_dict.cardlists``: a
list of groups (Top Cards, High Synergy, Lands, Creatures, Ramp, etc.), each with
``cardviews`` holding card metadata. A commander page also lists its themes in
``panels.taglinks`` (name, slug and number of decks).
"""
from __future__ import annotations

import re
from typing import Any, Optional

import httpx

from ..config import get_settings

# Groups on tag pages that list commanders rather than cards for the 99.
_COMMANDER_GROUPS = {"topcommanders", "newcommanders", "top commanders", "new commanders"}


class EDHRecError(RuntimeError):
    pass


def commander_to_slug(name: str) -> str:
    """Convert a commander name into the EDHREC slug used by commander pages."""
    slug = name.lower().split(" //")[0]
    slug = re.sub(r"[\u2019']", "", slug)
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    return slug.strip("-")


def theme_to_slug(name: str) -> str:
    """Convert a theme name ("+1/+1 Counters", "Hare Apparent") into an EDHREC slug."""
    text = name.lower().replace("+1/+1", "plus-1-plus-1").replace("-1/-1", "minus-1-minus-1")
    text = re.sub(r"[\u2019']", "", text)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


class EDHRecClient:
    def __init__(self, client: Optional[httpx.AsyncClient] = None) -> None:
        """Initialize the EDHREC client and an optional in-memory page cache."""
        settings = get_settings()
        self._base = settings.edhrec_base_url
        self._client = client or httpx.AsyncClient(
            timeout=settings.http_timeout_seconds,
            headers={"User-Agent": "MTG-Deck-Builder/0.1", "Accept": "application/json"},
        )
        self._own_client = client is None
        self._page_cache: dict[str, dict[str, Any]] = {}

    async def aclose(self) -> None:
        """Close the shared HTTP client when this instance created it."""
        if self._own_client:
            await self._client.aclose()

    async def _page(self, path: str, what: str) -> dict[str, Any]:
        if path in self._page_cache:
            return self._page_cache[path]
        response = await self._client.get(f"{self._base}/pages/{path}.json")
        if response.status_code == 404:
            raise EDHRecError(f"EDHREC has no page for {what}.")
        if response.status_code >= 400:
            raise EDHRecError(f"EDHREC {response.status_code} for {what}")
        page = response.json()
        self._page_cache[path] = page
        return page

    async def commander_page(self, commander_name: str) -> dict[str, Any]:
        """Fetch and cache the EDHREC commander page JSON for a commander name."""
        slug = commander_to_slug(commander_name)
        return await self._page(f"commanders/{slug}", f"commander slug {slug!r}")

    async def commander_theme_page(self, commander_name: str, theme_slug: str) -> dict[str, Any]:
        """The commander's page restricted to decks of one theme (e.g. ``energy``)."""
        slug = commander_to_slug(commander_name)
        return await self._page(f"commanders/{slug}/{theme_slug}", f"{slug!r} theme {theme_slug!r}")

    async def tag_page(self, theme_slug: str) -> dict[str, Any]:
        """A theme's page across every commander (e.g. ``tags/energy``)."""
        return await self._page(f"tags/{theme_slug}", f"theme {theme_slug!r}")

    @staticmethod
    def extract_themes(page: dict[str, Any]) -> list[dict[str, Any]]:
        """The commander's themes from ``panels.taglinks``, most played first."""
        links = ((page or {}).get("panels") or {}).get("taglinks") or []
        themes = [
            {"name": str(link.get("value") or ""), "slug": str(link.get("slug") or ""), "count": int(link.get("count") or 0)}
            for link in links
            if isinstance(link, dict) and link.get("slug") and link.get("value")
        ]
        return sorted(themes, key=lambda t: t["count"], reverse=True)

    @staticmethod
    def extract_recommendations(page: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """Extract card recommendation groups from an EDHREC page payload.

        Tag pages also list commanders ("Top Commanders"); those groups are skipped.
        """
        container = page.get("container") or {}
        json_dict = container.get("json_dict") or {}
        cardlists = json_dict.get("cardlists") or []
        result: dict[str, list[dict[str, Any]]] = {}
        for group in cardlists:
            header = group.get("header") or group.get("tag") or "Other"
            if str(group.get("tag") or "").lower() in _COMMANDER_GROUPS or str(header).lower() in _COMMANDER_GROUPS:
                continue
            cards: list[dict[str, Any]] = []
            for view in group.get("cardviews", []) or []:
                cards.append(
                    {
                        "name": view.get("name"),
                        "sanitized": view.get("sanitized"),
                        "num_decks": view.get("num_decks"),
                        "potential_decks": view.get("potential_decks"),
                        "synergy": view.get("synergy"),
                        "lift": view.get("lift"),
                        "trend_zscore": view.get("trend_zscore"),
                        "salt": view.get("salt"),
                        "label": view.get("label"),
                    }
                )
            if cards:
                result[header] = cards
        return result
