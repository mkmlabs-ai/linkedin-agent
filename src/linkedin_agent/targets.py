"""Target list parser (`data/targets.md`) for expert positioning.

Organizes high-value LinkedIn contacts into four tiers:
- Tier A: Podcast hosts and producers (PL/EN)
- Tier B: Webinar, conference, meetup and community organizers
- Tier C: SaaS / agency founders and B2B partners
- Tier D: Tech editors, journalists and newsletter authors
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .settings import Paths
from .state import normalize_author, normalize_url

TIERS = ("A", "B", "C", "D")
_TIER_HEADER_RE = re.compile(r"^##\s+Tier\s+([ABCD])\b", re.IGNORECASE)
_ITEM_RE = re.compile(r"^\s*-\s+(.+?)\s*\|\s*(https?://\S+)(?:\s*\|\s*(.*))?$")


@dataclass(frozen=True)
class TargetPerson:
    tier: str
    name: str
    profile_url: str
    notes: str = ""


def load_targets(paths: Paths) -> list[TargetPerson]:
    if not paths.targets.exists():
        return []
    current_tier: str | None = None
    out: list[TargetPerson] = []
    for raw in paths.targets.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        m_hdr = _TIER_HEADER_RE.match(line)
        if m_hdr:
            current_tier = m_hdr.group(1).upper()
            continue
        if not current_tier or line.startswith("<!--") or not line.startswith("-"):
            continue
        m_item = _ITEM_RE.match(line)
        if not m_item:
            continue
        name = m_item.group(1).strip()
        url = m_item.group(2).strip()
        notes = (m_item.group(3) or "").strip()
        if "example" in url.lower() or name.startswith("<"):
            continue
        out.append(TargetPerson(tier=current_tier, name=name, profile_url=normalize_url(url), notes=notes))
    return out


def target_tier_for_author(paths: Paths, author: str | None) -> str | None:
    if not author:
        return None
    wanted = normalize_author(author)
    for person in load_targets(paths):
        if normalize_author(person.name) == wanted:
            return person.tier
    return None
