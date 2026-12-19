"""Verified proof-point library (`data/proof.json`).

Every numeric claim or production case study used in LinkedIn posts or comments
must come from a ``public: true`` card in ``data/proof.json``. Without a
matching card, the agent may only write conditional mechanism/effect analysis
and must never invent numbers or stories.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .settings import Paths

REQUIRED_FIELDS = (
    "id",
    "role",
    "stage",
    "claim",
    "date",
    "source",
    "public",
)
VALID_STAGES = ("production", "test")
_NUMBER_RE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)?%?(?!\w)")


@dataclass(frozen=True)
class ProofCard:
    id: str
    role: str
    stage: str
    claim: str
    number: str
    denominator: str
    failure_or_cost: str
    alternative: str
    date: str
    source: str
    public: bool
    topics: tuple[str, ...]


def load_proof_cards(paths: Paths) -> tuple[list[ProofCard], list[str]]:
    """Return ``(cards, errors)`` parsed from ``data/proof.json``."""
    if not paths.proof.exists():
        return [], []
    try:
        raw = json.loads(paths.proof.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [], [f"proof.json invalid JSON: {exc}"]

    items = raw.get("cards") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return [], ["proof.json must contain a list or {'cards': [...]}"]

    cards: list[ProofCard] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"card[{idx}] must be an object")
            continue
        missing = [f for f in REQUIRED_FIELDS if f not in item]
        if missing:
            errors.append(f"card[{idx}] missing fields: {', '.join(missing)}")
            continue
        cid = str(item["id"]).strip()
        if not cid or cid in seen_ids:
            errors.append(f"card[{idx}] invalid or duplicate id: {cid!r}")
            continue
        seen_ids.add(cid)
        stage = str(item["stage"]).strip()
        if stage not in VALID_STAGES:
            errors.append(f"card {cid}: stage must be one of {VALID_STAGES}, got {stage!r}")
            continue
        if not isinstance(item["public"], bool):
            errors.append(f"card {cid}: public must be a boolean (true/false), got {item['public']!r}")
            continue
        topics_raw = item.get("topics") or []
        topics = tuple(str(t).strip() for t in topics_raw if str(t).strip()) if isinstance(topics_raw, list) else ()
        cards.append(
            ProofCard(
                id=cid,
                role=str(item["role"]).strip(),
                stage=stage,
                claim=str(item["claim"]).strip(),
                number=str(item.get("number") or "").strip(),
                denominator=str(item.get("denominator") or "").strip(),
                failure_or_cost=str(item.get("failure_or_cost") or "").strip(),
                alternative=str(item.get("alternative") or "").strip(),
                date=str(item["date"]).strip(),
                source=str(item["source"]).strip(),
                public=item["public"],
                topics=topics,
            )
        )
    return cards, errors


def load_proof_numbers(paths: Paths) -> set[str]:
    """Return all numeric tokens present in ``public: true`` proof cards."""
    cards, _ = load_proof_cards(paths)
    nums: set[str] = set()
    for c in cards:
        if not c.public:
            continue
        for field in (c.claim, c.number, c.denominator, c.failure_or_cost):
            nums.update(_NUMBER_RE.findall(field))
    return nums
