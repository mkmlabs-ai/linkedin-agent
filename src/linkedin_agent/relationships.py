"""Relationship funnel and outcome metrics (`data/relationships.jsonl`, `data/inbound.jsonl`).

Tracks real profile URLs, thread URLs, comment IDs (never placeholder URLs),
target tiers, author replies/reactions, and weekly outcomes (material requests,
podcast/webinar invites, inbound collaborations).
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from .settings import Paths
from .state import Store, normalize_author, normalize_url, now_iso

RELATION_EVENTS = (
    "commented",
    "author_replied",
    "author_reacted",
    "followed_back",
    "material_request",
    "podcast_invite",
    "webinar_invite",
    "collab_inquiry",
    "followup_drafted",
)


def _read_jsonl(path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                print(f"warning: {path}:{lineno} is not valid JSON, skipped", file=sys.stderr)
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def record_relation(
    paths: Paths,
    *,
    author: str,
    profile_url: str,
    event: str,
    tier: str | None = None,
    thread_url: str | None = None,
    comment_id: str | None = None,
    archetype: str | None = None,
    proof_id: str | None = None,
    note: str = "",
    dry: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    if event not in RELATION_EVENTS:
        raise ValueError(f"unknown relation event: {event!r}")
    if not profile_url.startswith("https://"):
        raise ValueError("profile_url must be a real https:// LinkedIn profile URL")
    row: dict[str, Any] = {
        "ts": now_iso(now),
        "author": author.strip(),
        "author_key": normalize_author(author),
        "profile_url": normalize_url(profile_url),
        "event": event,
        "tier": tier,
        "thread_url": normalize_url(thread_url) if thread_url else None,
        "comment_id": comment_id.strip() if comment_id else None,
        "archetype": archetype,
        "proof_id": proof_id,
        "note": note.strip(),
        "dry": dry,
    }
    paths.data.mkdir(parents=True, exist_ok=True)
    with paths.relationships.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def compute_metrics(paths: Paths, *, days: int = 7, now: datetime | None = None) -> dict[str, Any]:
    ref = now or datetime.now()
    cutoff = now_iso(ref - timedelta(days=days))

    log_rows = [r for r in Store(paths).entries() if not r.get("dry") and str(r.get("ts") or "") >= cutoff]
    raw_rel = [r for r in _read_jsonl(paths.relationships) if not r.get("dry") and str(r.get("ts") or "") >= cutoff]
    # Deduplicate repeated scan records for the same author/event/thread/comment.
    seen_rel: set[tuple[Any, ...]] = set()
    rel_rows: list[dict[str, Any]] = []
    for r in raw_rel:
        key = (r.get("author_key"), r.get("event"), r.get("thread_url"), r.get("comment_id"))
        if key not in seen_rel:
            seen_rel.add(key)
            rel_rows.append(r)

    actions = Counter(r.get("action") for r in log_rows)
    archetypes = Counter(r.get("archetype") for r in log_rows if r.get("archetype"))
    tiers = Counter(r.get("target_tier") for r in log_rows if r.get("action") == "comment" and r.get("target_tier"))
    proof_ids = Counter(r.get("proof_id") for r in log_rows if r.get("proof_id"))

    rel_events = Counter(r.get("event") for r in rel_rows)
    tier_ab_threads = {
        normalize_url(str(r.get("url") or ""))
        for r in log_rows
        if r.get("action") == "comment" and str(r.get("target_tier") or "").upper() in ("A", "B") and r.get("url")
    }
    replied_ab_threads = {
        normalize_url(str(r.get("thread_url") or ""))
        for r in rel_rows
        if r.get("event") == "author_replied"
        and str(r.get("tier") or "").upper() in ("A", "B")
        and r.get("thread_url")
    }
    matched_ab = len(tier_ab_threads & replied_ab_threads)
    reply_rate_ab = round(matched_ab / len(tier_ab_threads), 3) if tier_ab_threads else 0.0

    return {
        "window_days": days,
        "since": cutoff,
        "actions": dict(actions),
        "comments_by_tier": dict(tiers),
        "top_archetypes": archetypes.most_common(5),
        "top_proof_ids": proof_ids.most_common(5),
        "tier_ab_reply_rate": reply_rate_ab,
        "outcomes": {
            "author_replied": rel_events.get("author_replied", 0),
            "author_reacted": rel_events.get("author_reacted", 0),
            "material_request": rel_events.get("material_request", 0),
            "podcast_invite": rel_events.get("podcast_invite", 0),
            "webinar_invite": rel_events.get("webinar_invite", 0),
            "collab_inquiry": rel_events.get("collab_inquiry", 0),
            "followup_drafted": rel_events.get("followup_drafted", 0),
        },
    }
