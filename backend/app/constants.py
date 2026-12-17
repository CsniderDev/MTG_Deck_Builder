"""Commander bracket rules and the bundled Game Changers list.

Source: the Commander Brackets Beta update of December 14, 2026
(magic.wizards.com/en/news/announcements/commander-brackets-beta-update-december-14-2026).
The app fetches the live Game Changers list from Scryfall; ``GAMECHANGERS`` is the
fallback when that fetch fails. Next official check-ins: March 8, June 21, October 4
and December 13, 2027 - revisit this file after each.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class BracketRules:
    """What a bracket allows. ``None`` means no limit."""

    name: str
    summary: str
    max_gamechangers: Optional[int]
    # Game Changers from the "Permanent Fast Mana" category (a subset of the above).
    max_fast_mana: Optional[int]
    two_card_combos: bool
    mass_land_denial: bool
    # Brackets 1-3 expect no intent to take multiple extra turns (at most one such card).
    max_extra_turn_cards: Optional[int]


BRACKET_RULES: dict[int, BracketRules] = {
    1: BracketRules(
        name="Exhibition",
        summary="Theme and flavor over power - the rule of cool. Around nine turns of setup before losing.",
        max_gamechangers=0,
        max_fast_mana=0,
        two_card_combos=False,
        mass_land_denial=False,
        max_extra_turn_cards=1,
    ),
    2: BracketRules(
        name="Battlecruiser",
        summary=(
            "Low early pressure; games are won incrementally over several turns. Around eight "
            "turns of setup before losing."
        ),
        max_gamechangers=0,
        max_fast_mana=0,
        two_card_combos=False,
        mass_land_denial=False,
        max_extra_turn_cards=1,
    ),
    3: BracketRules(
        name="Clash",
        summary=(
            "More disruption, consistency and power; a strong board can win in a turn or two. "
            "Around seven turns of setup before losing."
        ),
        max_gamechangers=3,
        max_fast_mana=0,
        two_card_combos=False,
        mass_land_denial=False,
        max_extra_turn_cards=1,
    ),
    4: BracketRules(
        name="High-Power",
        summary=(
            "Explosive, well-tuned decks that aren't trying to be the strongest possible (not "
            "cEDH). Around five turns of setup before losing."
        ),
        max_gamechangers=6,
        max_fast_mana=3,
        two_card_combos=True,
        mass_land_denial=False,
        max_extra_turn_cards=None,
    ),
    5: BracketRules(
        name="Unlimited",
        summary="Build the strongest deck you can and play to win; includes cEDH.",
        max_gamechangers=None,
        max_fast_mana=None,
        two_card_combos=True,
        mass_land_denial=True,
        max_extra_turn_cards=None,
    ),
}


def bracket_rules(bracket: int) -> BracketRules:
    """The rules for a bracket (1-5)."""
    return BRACKET_RULES[bracket]


def gamechanger_limit(bracket: int) -> int | None:
    """Return the maximum number of game-changers allowed for a bracket."""
    rules = BRACKET_RULES.get(bracket)
    return rules.max_gamechangers if rules else None


def describe_bracket(bracket: int) -> str:
    """One paragraph for prompts and the UI: the bracket's name, intent and deck limits."""
    rules = bracket_rules(bracket)
    if rules.max_gamechangers == 0:
        gc = "No Game Changers."
    elif rules.max_gamechangers is None:
        gc = "Any number of Game Changers."
    else:
        gc = f"Up to {rules.max_gamechangers} Game Changers"
        if rules.max_fast_mana == 0:
            gc += ", none of them fast mana."
        elif rules.max_fast_mana is not None:
            gc += f", at most {rules.max_fast_mana} of them fast mana."
        else:
            gc += "."
    limits = [gc]
    limits.append("Two-card combos allowed." if rules.two_card_combos else "No two-card combos.")
    if not rules.mass_land_denial:
        limits.append("No mass land denial.")
    if rules.max_extra_turn_cards is not None:
        limits.append("No chaining extra turns (at most one extra-turn card).")
    if bracket == 5:
        limits = ["No deck restrictions."]
    return f"{rules.name}: {rules.summary} {' '.join(limits)}"


# Game Changers, by the official categories. Only Permanent Fast Mana has its own
# per-bracket limit; the others only count toward the overall Game Changer cap.
GAMECHANGER_CATEGORIES: dict[str, frozenset[str]] = {
    "Disruption": frozenset(
        {
            "Aura Shards",
            "Braids, Cabal Minion",
            "Cyclonic Rift",
            "Drannith Magistrate",
            "Farewell",
            "Fierce Guardianship",
            "Force of Will",
            "Glacial Chasm",
            "Grand Arbiter Augustin IV",
            "Humility",
            "Narset, Parter of Veils",
            "Notion Thief",
            "Opposition Agent",
            "Orcish Bowmasters",
            "Teferi's Protection",
            "Tergrid, God of Fright",
            "The Tabernacle at Pendrell Vale",
        }
    ),
    "Tutors": frozenset(
        {
            "Crop Rotation",
            "Demonic Consultation",
            "Demonic Tutor",
            "Enlightened Tutor",
            "Entomb",
            "Gamble",
            "Gifts Ungiven",
            "Imperial Seal",
            "Intuition",
            "Mystical Tutor",
            "Natural Order",
            "Survival of the Fittest",
            "Tainted Pact",
            "Vampiric Tutor",
            "Worldly Tutor",
        }
    ),
    "Resource Advantage": frozenset(
        {
            "Bolas's Citadel",
            "Field of the Dead",
            "Griselbrand",
            "Jeska's Will",
            "Mana Drain",
            "Necropotence",
            "Rhystic Study",
            "Seedborn Muse",
            "Smothering Tithe",
            "Sylvan Primordial",
            "The One Ring",
        }
    ),
    "Permanent Fast Mana": frozenset(
        {
            "Ancient Tomb",
            "Chrome Mox",
            "Gaea's Cradle",
            "Gemstone Caverns",
            "Grim Monolith",
            "Lion's Eye Diamond",
            "Mana Vault",
            "Mishra's Workshop",
            "Mox Amber",
            "Mox Diamond",
            "Mox Opal",
            "Serra's Sanctum",
        }
    ),
    "Combo Pieces": frozenset(
        {
            "Ad Nauseam",
            "Displacer Kitten",
            "Thassa's Oracle",
            "Underworld Breach",
        }
    ),
}

GAMECHANGERS: frozenset[str] = frozenset().union(*GAMECHANGER_CATEGORIES.values())
FAST_MANA_GAMECHANGERS: frozenset[str] = frozenset(
    name.lower() for name in GAMECHANGER_CATEGORIES["Permanent Fast Mana"]
)


# Rules-text checks for bracket limits that aren't on the Game Changers list.
_EXTRA_TURN_RE = re.compile(r"\btakes? (?:an|two|\w+) extra turns?\b", re.I)
_MASS_LAND_DENIAL_RE = re.compile(
    r"\b(?:destroy|exile) all (?:[\w,]+ ){0,3}lands\b"  # Armageddon, Jokulhaups, Ruination
    r"|\breturn all lands\b"  # Sunder
    r"|\beach player sacrifices (?:all|\w+) lands\b"  # Ravages-style
    r"|\blands don't untap\b|\bplayers skip their untap steps\b"  # Rising Waters, Stasis
    r"|\bplayers can't untap more than\b",  # Winter Orb, Static Orb
    re.I,
)


def takes_extra_turn(oracle_text: Optional[str]) -> bool:
    """Whether a card's rules text gives a player an extra turn."""
    return bool(oracle_text and _EXTRA_TURN_RE.search(oracle_text))


def is_mass_land_denial(oracle_text: Optional[str]) -> bool:
    """Whether a card's rules text destroys/bounces all lands or keeps lands from untapping."""
    return bool(oracle_text and _MASS_LAND_DENIAL_RE.search(oracle_text))
