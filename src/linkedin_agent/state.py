"""Action log, pre-publish intents, session state and rate limits.

Every public action is one JSON line in ``data/log.jsonl``. Pre-publish intents
live in ``data/intents.jsonl`` so a crash between Submit and ``bin/li log``
never causes a duplicate comment on the same post.

In ``live`` mode, dry-run rows never count against limits. In ``dry_run`` mode,
dry-run rows DO count against session/day/week limits and cooldowns so a dry
run genuinely validates real behavior before switching to live.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .settings import ACTIONS, Config, Paths

ENGAGEMENTS = ("comment", "reply")


def now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


TRACKING_PARAMS = frozenset({"trk", "trackingid", "refid", "lipi", "rcm", "originalsubdomain", "original_referer"})


def _is_tracking(key: str) -> bool:
    key = key.lower()
    return key.startswith("utm_") or key in TRACKING_PARAMS


def normalize_url(url: str) -> str:
    """Canonical key for a post or comment URL.

    LinkedIn adds ``utm_*``, ``trk`` and similar to shared URLs, so the same
    post shows up under many spellings. Those are dropped; meaningful
    parameters such as ``commentUrn`` stay (sorted), so two comments under one
    post remain different targets. The fragment is kept because replies may
    be keyed as ``<post-url>#<commenter>``.
    """
    url = url.strip()
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    path = parts.path.rstrip("/") or "/"
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)))
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, parts.fragment))


def normalize_author(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


def _read_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                print(f"warning: {path}:{lineno} is not valid JSON, skipped", file=sys.stderr)
                continue
            if isinstance(row, dict) and "ts" in row and "action" in row:
                rows.append(row)
    return rows


@dataclass(frozen=True)
class Store:
    paths: Paths

    def entries(self) -> list[dict[str, Any]]:
        return _read_jsonl_rows(self.paths.log)

    def intents(self) -> list[dict[str, Any]]:
        return _read_jsonl_rows(self.paths.intents)

    def append(self, row: dict[str, Any]) -> None:
        self.paths.data.mkdir(parents=True, exist_ok=True)
        with self.paths.log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def record_intent(
        self,
        action: str,
        url: str,
        author: str | None = None,
        *,
        dry: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        row = {
            "ts": now_iso(now),
            "action": action,
            "url": url,
            "author": author,
            "dry": dry,
        }
        self.paths.data.mkdir(parents=True, exist_ok=True)
        with self.paths.intents.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    def record_submit(self, action: str, target: str, sha: str = "") -> None:
        """Remember a public click before it happens (see ``was_submitted``)."""
        row = {"ts": now_iso(), "action": action, "target": target, "sha256": sha}
        with self.paths.submits.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def was_submitted(self, action: str, target: str, sha: str = "") -> bool:
        """Whether this action was already clicked on this post (like, comment) or comment (reply); posts go by text."""
        rows = [row for row in _read_jsonl_rows(self.paths.submits) if row["action"] == action]
        if action == "post":
            return any(row.get("sha256") == sha for row in rows)
        return any(normalize_url(row.get("target") or "") == normalize_url(target) for row in rows)

    def session(self) -> dict[str, Any]:
        try:
            data = json.loads(self.paths.session.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def start_session(self, slot: str, now: datetime | None = None) -> dict[str, Any]:
        session = {"slot": slot, "started": now_iso(now)}
        self.paths.data.mkdir(parents=True, exist_ok=True)
        tmp = self.paths.session.with_suffix(".tmp")
        tmp.write_text(json.dumps(session), encoding="utf-8")
        tmp.replace(self.paths.session)
        return session


def counts(
    rows: list[dict[str, Any]],
    day: str | None = None,
    since: str | None = None,
    *,
    include_dry: bool = False,
) -> dict[str, int]:
    """Actions per type, filtered to ``day`` (YYYY-MM-DD) and/or from ``since`` on."""
    out = dict.fromkeys(ACTIONS, 0)
    for r in rows:
        if (not include_dry and r.get("dry")) or r["action"] not in out:
            continue
        ts = str(r["ts"])
        if (day is None or ts[:10] == day) and (since is None or ts >= since):
            out[r["action"]] += 1
    return out


@dataclass(frozen=True)
class Usage:
    today: dict[str, int]
    session: dict[str, int]
    remaining: dict[str, int]
    post_day: bool = True
    week: dict[str, int] | None = None

    def allows(self, action: str) -> bool:
        if action == "post" and not self.post_day:
            return False
        return self.remaining[action] > 0


def _merge_unlogged_intents(
    rows: list[dict[str, Any]],
    intents: list[dict[str, Any]] | None,
    *,
    include_dry: bool,
) -> list[dict[str, Any]]:
    """Combine logged rows with uncommitted intents so a crash between Submit
    and `bin/li log` still consumes quota and prevents duplicate posts."""
    merged = [r for r in rows if include_dry or not r.get("dry")]
    if not intents:
        return merged

    logged_keys = {
        (r["action"], str(r["ts"])[:10] if r["action"] == "post" else normalize_url(r.get("url") or ""))
        for r in merged
    }
    for intent in intents:
        if not include_dry and intent.get("dry"):
            continue
        key = (
            intent["action"],
            str(intent["ts"])[:10] if intent["action"] == "post" else normalize_url(intent.get("url") or ""),
        )
        if key not in logged_keys:
            merged.append(intent)
            logged_keys.add(key)
    return merged


def usage(
    cfg: Config,
    rows: list[dict[str, Any]],
    session: dict[str, Any],
    now: datetime | None = None,
    *,
    intents: list[dict[str, Any]] | None = None,
) -> Usage:
    ref = now or datetime.now()
    today_date = ref.date()
    day = today_date.isoformat()
    include_dry = not cfg.live
    effective = _merge_unlogged_intents(rows, intents, include_dry=include_dry)
    today = counts(effective, day, include_dry=include_dry)
    week_since = now_iso(ref - timedelta(days=7))
    week = counts(effective, since=week_since, include_dry=include_dry)
    # A session that crosses midnight keeps its count; without a session
    # window, fall back to today's actions.
    started = session.get("started")
    ses = counts(effective, since=started, include_dry=include_dry) if started else today
    remaining = {
        a: max(
            0,
            min(
                cfg.limits_per_session[a] - ses[a],
                cfg.limits_per_day[a] - today[a],
                cfg.limits_per_week[a] - week[a],
            ),
        )
        for a in ACTIONS
    }
    return Usage(today, ses, remaining, cfg.is_post_day(today_date), week=week)


def check_target(
    cfg: Config,
    rows: list[dict[str, Any]],
    url: str,
    author: str | None,
    now: datetime | None = None,
    action: str = "comment",
    *,
    intents: list[dict[str, Any]] | None = None,
    target_tier: str | None = None,
) -> tuple[bool, str]:
    """Return (ok, reason). A target is refused when we already did (or recorded
    a pre-publish intent for) this kind of thing on that URL. The author
    cooldown limits new comments only: it must not stop a reply to someone who
    answered the owner, or a reaction."""
    include_dry = not cfg.live
    relevant = [r for r in rows if include_dry or not r.get("dry")]
    if intents:
        relevant.extend(i for i in intents if include_dry or not i.get("dry"))

    key = normalize_url(url)
    same_kind = ("like",) if action == "like" else ENGAGEMENTS
    if any(r["action"] in same_kind and normalize_url(r.get("url") or "") == key for r in relevant):
        return False, "already engaged"
    name = normalize_author(author)
    if name and action == "comment":
        cooldown_days = (
            cfg.target_author_cooldown_days
            if target_tier and target_tier.upper() in ("A", "B")
            else cfg.author_cooldown_days
        )
        cut = now_iso((now or datetime.now()) - timedelta(days=cooldown_days))
        if any(
            r["action"] == "comment" and normalize_author(r.get("author")) == name and str(r["ts"]) >= cut
            for r in relevant
        ):
            return False, "author cooldown"
    return True, "OK"


def make_row(
    cfg: Config,
    session: dict[str, Any],
    action: str,
    url: str,
    author: str | None = None,
    text: str = "",
    dry: bool = False,
    now: datetime | None = None,
    *,
    archetype: str | None = None,
    target_tier: str | None = None,
    proof_id: str | None = None,
    textgate_sha256: str | None = None,
    engine: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ts": now_iso(now),
        "action": action,
        "url": url,
        "author": author,
        "text": text,
        "dry": dry or not cfg.live,
        "slot": session.get("slot"),
    }
    if archetype:
        row["archetype"] = archetype
    if target_tier:
        row["target_tier"] = target_tier
    if proof_id:
        row["proof_id"] = proof_id
    if textgate_sha256:
        row["textgate_sha256"] = textgate_sha256
    if engine:
        row["engine"] = engine
    return row


def read_text(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8").strip() if path else ""
