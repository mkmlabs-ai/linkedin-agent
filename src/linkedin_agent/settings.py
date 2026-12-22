"""Project paths and validated configuration.

The project root is the repository checkout (``LINKEDIN_AGENT_HOME`` overrides
it with another full checkout, used by the tests). All private, per-account files live in ``<root>/data`` and
are never committed; ``<root>/templates`` holds the public examples.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

ACTIONS = ("comment", "like", "reply", "post")
OUTBOUND_TEXT_ACTIONS = ("post", "comment", "reply")
SLOTS = ("morning", "midday", "evening")
MODES = ("dry_run", "live")
BROWSER_BACKENDS = ("auto", "camoufox", "ego")
SLOT_TASKS = ("post", "comments", "reactions", "replies")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DEFAULTS: dict[str, Any] = {
    "mode": "dry_run",
    "language": "pl",
    "ego_task_space": "linkedin-agent",
    "slots": {
        "morning": ["post", "comments", "reactions", "replies"],
        "midday": ["comments", "reactions", "replies"],
        "evening": ["replies", "comments", "reactions"],
    },
    "weekend_slots": ["morning"],
    "session_skip_probability": 0.15,
    "limits_per_session": {"comment": 6, "like": 15, "reply": 15, "post": 1},
    "limits_per_day": {"comment": 12, "like": 30, "reply": 40, "post": 1},
    "limits_per_week": {"comment": 60, "like": 150, "reply": 200, "post": 4},
    "author_cooldown_days": 5,
    "target_author_cooldown_days": 3,
    "post_days": ["mon", "wed", "fri"],
    "pause_seconds": {"min": 45, "max": 190},
    "typing_delay_ms": {"min": 35, "max": 110},
    "feed_search_queries": [
        "agenci AI",
        "automatyzacja AI w firmie",
        "wdrożenie AI",
        "LLM na produkcji",
    ],
    "opportunity_queries": [
        "szukamy gości podcast AI",
        "call for speakers AI",
        "webinar AI biznes",
        "panel AI prelegenci",
    ],
    "min_post_reactions_to_comment": 10,
    "max_post_age_hours": 36,
    "runner": {
        "claude_bin": "claude",
        "agent": "linkedin-operator",
        "model": "claude-opus-5-6",
        "effort": "medium",
        "timeout_minutes": 120,
        "jitter_minutes": 35,
        "browser_app": "/Applications/ego lite.app",
        "browser_process": "ego lite",
    },
    "browser": {
        "backend": "auto",
        "camoufox_bin": "camoufox-python",
        "profile_dir": "~/.camoufox/linkedin",
        "proxy_server": "socks5://127.0.0.1:1080",
        "locale": "pl-PL",
        "headless": True,
    },
    "writing": {
        "engine": "opus",
        "humanizer_bin": "/usr/local/bin/humanizer",
        "humanizer_host": None,
        "strip_bin": "/home/ubuntu/orca/projects/BRAIN/claude/skills/copywriting/scripts/strip-watermarks.py",
        "copywriting_skill": "/home/ubuntu/orca/projects/BRAIN/claude/skills/copywriting/SKILL.md",
        "humanizer_timeout_s": 600,
    },
    "schedule": {
        "label_prefix": "com.mkmlabs.linkedin-agent",
        "times": {"morning": "08:05", "midday": "12:35", "evening": "18:15"},
    },
    "notify": {
        "command": None,
        "telegram_on_error": True,
        "telegram_env_file": "~/.config/mkm/secrets.env",
        "telegram_min_interval_minutes": 60,
    },
}

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# Installers put CLIs here; a fresh shell or launchd may not have them on PATH.
EXTRA_BIN_DIRS = (str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin")


def find_cli(cmd: str) -> str | None:
    """Absolute path of ``cmd`` from PATH or the usual install locations."""
    return shutil.which(cmd) or shutil.which(cmd, path=os.pathsep.join(EXTRA_BIN_DIRS))


def with_extra_bin_dirs(path: str) -> str:
    parts = [p for p in path.split(os.pathsep) if p]
    return os.pathsep.join(parts + [d for d in EXTRA_BIN_DIRS if d not in parts])


class ConfigError(ValueError):
    """Raised when data/config.json is missing or invalid."""


def project_root() -> Path:
    env = os.environ.get("LINKEDIN_AGENT_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def templates(self) -> Path:
        return self.root / "templates"

    @property
    def config(self) -> Path:
        return self.data / "config.json"

    @property
    def log(self) -> Path:
        return self.data / "log.jsonl"

    @property
    def intents(self) -> Path:
        return self.data / "intents.jsonl"

    @property
    def submits(self) -> Path:
        return self.data / "submits.jsonl"

    @property
    def textgate(self) -> Path:
        return self.data / "textgate.jsonl"

    @property
    def proof(self) -> Path:
        return self.data / "proof.json"

    @property
    def targets(self) -> Path:
        return self.data / "targets.md"

    @property
    def relationships(self) -> Path:
        return self.data / "relationships.jsonl"

    @property
    def inbound(self) -> Path:
        return self.data / "inbound.jsonl"

    @property
    def session(self) -> Path:
        return self.data / "session.json"

    @property
    def stop(self) -> Path:
        return self.data / "STOP"

    @property
    def lock(self) -> Path:
        return self.data / ".session.lock"

    @property
    def drafts(self) -> Path:
        return self.data / "drafts"

    @property
    def reports(self) -> Path:
        return self.data / "reports"

    @property
    def logs(self) -> Path:
        return self.data / "logs"


@dataclass(frozen=True)
class Range:
    min: float
    max: float


@dataclass(frozen=True)
class Runner:
    claude_bin: str
    agent: str
    model: str
    effort: str
    timeout_minutes: float
    jitter_minutes: float
    browser_app: str | None
    browser_process: str | None


@dataclass(frozen=True)
class BrowserConfig:
    backend: str
    camoufox_bin: str
    profile_dir: str
    proxy_server: str
    locale: str
    headless: bool

    @property
    def resolved_profile_dir(self) -> Path:
        return Path(self.profile_dir).expanduser()


@dataclass(frozen=True)
class Writing:
    engine: str
    humanizer_bin: str
    humanizer_host: str | None
    strip_bin: str
    copywriting_skill: str
    humanizer_timeout_s: float


@dataclass(frozen=True)
class Config:
    mode: str
    language: str
    slots: dict[str, list[str]]
    weekend_slots: tuple[str, ...]
    session_skip_probability: float
    limits_per_session: dict[str, int]
    limits_per_day: dict[str, int]
    limits_per_week: dict[str, int]
    author_cooldown_days: int
    target_author_cooldown_days: int
    post_days: tuple[str, ...]
    pause_seconds: Range
    typing_delay_ms: Range
    runner: Runner
    browser: BrowserConfig
    writing: Writing
    schedule_times: dict[str, tuple[int, int]]
    label_prefix: str
    notify_command: list[str] | None
    telegram_on_error: bool
    telegram_env_file: str
    telegram_min_interval_minutes: float
    raw: dict[str, Any]

    @property
    def live(self) -> bool:
        return self.mode == "live"

    def is_post_day(self, day: date) -> bool:
        return WEEKDAYS[day.weekday()] in self.post_days

    def is_slot_allowed_on_day(self, slot: str, day: date) -> bool:
        if day.weekday() >= 5:  # Saturday / Sunday
            return slot in self.weekend_slots
        return slot in self.slots

    def effective_browser_backend(self, platform: str | None = None) -> str:
        if self.browser.backend != "auto":
            return self.browser.backend
        plat = platform or os.sys.platform
        return "ego" if plat == "darwin" else "camoufox"


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _range(raw: dict[str, Any], key: str) -> Range:
    r = raw[key]
    try:
        lo, hi = float(r["min"]), float(r["max"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"{key}: needs numeric 'min' and 'max'") from exc
    if lo < 0 or hi < lo:
        raise ConfigError(f"{key}: need 0 <= min <= max, got {lo}..{hi}")
    return Range(lo, hi)


def _limits(raw: dict[str, Any], key: str) -> dict[str, int]:
    limits = raw[key]
    out = {}
    for action in ACTIONS:
        value = limits.get(action)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(f"{key}.{action}: must be a non-negative integer")
        out[action] = value
    return out


def parse_config(data: dict[str, Any]) -> Config:
    raw = _merge(DEFAULTS, data)
    if raw["mode"] not in MODES:
        raise ConfigError(f"mode: must be one of {MODES}, got {raw['mode']!r}")

    slots = raw["slots"]
    for slot, tasks in slots.items():
        if slot not in SLOTS:
            raise ConfigError(f"slots: unknown slot {slot!r}")
        bad = [t for t in tasks if t not in SLOT_TASKS]
        if bad:
            raise ConfigError(f"slots.{slot}: unknown tasks {bad}")

    weekend_slots = raw["weekend_slots"]
    if not isinstance(weekend_slots, list) or any(s not in SLOTS for s in weekend_slots):
        raise ConfigError(f"weekend_slots: must be a list of {SLOTS}")

    skip_prob = raw["session_skip_probability"]
    if isinstance(skip_prob, bool) or not isinstance(skip_prob, (int, float)) or not (0.0 <= float(skip_prob) <= 1.0):
        raise ConfigError("session_skip_probability: must be a float between 0 and 1")

    # The user's own schedule replaces the default one instead of merging
    # into it, so leaving a slot out really means "no session at that time".
    user_times = (data.get("schedule") or {}).get("times")
    if user_times is not None:
        raw["schedule"]["times"] = user_times
    if not raw["schedule"]["times"]:
        raise ConfigError("schedule.times: needs at least one session")
    times: dict[str, tuple[int, int]] = {}
    for slot, value in raw["schedule"]["times"].items():
        m = _TIME_RE.match(str(value))
        if slot not in SLOTS or not m:
            raise ConfigError(f"schedule.times.{slot}: expected a known slot and HH:MM")
        times[slot] = (int(m.group(1)), int(m.group(2)))

    cooldown = raw["author_cooldown_days"]
    if isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 0:
        raise ConfigError("author_cooldown_days: must be a non-negative integer")

    target_cooldown = raw["target_author_cooldown_days"]
    if isinstance(target_cooldown, bool) or not isinstance(target_cooldown, int) or target_cooldown < 0:
        raise ConfigError("target_author_cooldown_days: must be a non-negative integer")

    post_days = raw["post_days"]
    if not isinstance(post_days, list) or any(d not in WEEKDAYS for d in post_days):
        raise ConfigError(f"post_days: must be a list of {WEEKDAYS}")

    notify = raw["notify"]
    command = notify.get("command")
    if command is not None and (
        not isinstance(command, list) or not command or not all(isinstance(a, str) for a in command)
    ):
        raise ConfigError("notify.command: must be null or a non-empty list of strings")
    telegram_on_error = bool(notify.get("telegram_on_error", True))
    telegram_env_file = str(notify.get("telegram_env_file") or "~/.config/mkm/secrets.env")
    min_interval = notify.get("telegram_min_interval_minutes", 60)
    if isinstance(min_interval, bool) or not isinstance(min_interval, (int, float)) or not 0 <= min_interval <= 525600:
        raise ConfigError("notify.telegram_min_interval_minutes: must be a number between 0 and 525600")

    r = raw["runner"]
    runner = Runner(
        claude_bin=str(r["claude_bin"]),
        agent=str(r["agent"]),
        model=str(r["model"]),
        effort=str(r["effort"]),
        timeout_minutes=float(r["timeout_minutes"]),
        jitter_minutes=float(r["jitter_minutes"]),
        browser_app=r.get("browser_app") or None,
        browser_process=r.get("browser_process") or None,
    )
    if runner.timeout_minutes <= 0 or runner.jitter_minutes < 0:
        raise ConfigError("runner: timeout_minutes must be > 0 and jitter_minutes >= 0")
    if os.path.basename(runner.claude_bin) != "claude":
        raise ConfigError(f"runner.claude_bin: must be 'claude' (Antigravity is banned), got {runner.claude_bin!r}")
    if runner.model != "claude-opus-5-6":
        raise ConfigError(f"runner.model: must be 'claude-opus-5-6', got {runner.model!r}")
    if runner.agent != "linkedin-operator":
        raise ConfigError(f"runner.agent: must be 'linkedin-operator', got {runner.agent!r}")
    if runner.effort != "medium":
        raise ConfigError(f"runner.effort: must be 'medium', got {runner.effort!r}")

    b = raw["browser"]
    backend = str(b.get("backend", "auto"))
    if backend not in BROWSER_BACKENDS:
        raise ConfigError(f"browser.backend: must be one of {BROWSER_BACKENDS}, got {backend!r}")
    proxy_server = str(b.get("proxy_server") or "").strip()
    if backend in ("auto", "camoufox") and not proxy_server:
        raise ConfigError("browser.proxy_server: must be set (e.g. socks5://127.0.0.1:1080) for Camoufox")
    profile_dir = str(b.get("profile_dir") or "~/.camoufox/linkedin").strip()
    if not profile_dir:
        raise ConfigError("browser.profile_dir: must be non-empty")
    browser = BrowserConfig(
        backend=backend,
        camoufox_bin=str(b.get("camoufox_bin") or "camoufox-python"),
        profile_dir=profile_dir,
        proxy_server=proxy_server,
        locale=str(b.get("locale") or "pl-PL"),
        headless=bool(b.get("headless", True)),
    )

    w = raw["writing"]
    engine = str(w["engine"])
    if engine != "opus":
        raise ConfigError(f"writing.engine: must be 'opus' (Claude Opus 5.6 medium only), got {engine!r}")
    writing = Writing(
        engine=engine,
        humanizer_bin=str(w["humanizer_bin"]),
        humanizer_host=str(w["humanizer_host"]) if w.get("humanizer_host") else None,
        strip_bin=str(w["strip_bin"]),
        copywriting_skill=str(w["copywriting_skill"]),
        humanizer_timeout_s=float(w["humanizer_timeout_s"]),
    )
    if writing.humanizer_timeout_s <= 0:
        raise ConfigError("writing.humanizer_timeout_s: must be > 0")

    limits_session = _limits(raw, "limits_per_session")
    limits_day = _limits(raw, "limits_per_day")
    limits_week = _limits(raw, "limits_per_week")
    if limits_session["comment"] > 6:
        raise ConfigError(f"limits_per_session.comment: max 6 allowed (anti-ban cap), got {limits_session['comment']}")
    if limits_day["comment"] > 12:
        raise ConfigError(f"limits_per_day.comment: max 12 allowed (anti-ban cap), got {limits_day['comment']}")
    if limits_week["comment"] > 60:
        raise ConfigError(f"limits_per_week.comment: max 60 allowed (anti-ban cap), got {limits_week['comment']}")
    if limits_day["like"] > 30:
        raise ConfigError(f"limits_per_day.like: max 30 allowed (anti-ban cap), got {limits_day['like']}")

    return Config(
        mode=raw["mode"],
        language=str(raw["language"]),
        slots=slots,
        weekend_slots=tuple(weekend_slots),
        session_skip_probability=float(skip_prob),
        limits_per_session=limits_session,
        limits_per_day=limits_day,
        limits_per_week=limits_week,
        author_cooldown_days=cooldown,
        target_author_cooldown_days=target_cooldown,
        post_days=tuple(post_days),
        pause_seconds=_range(raw, "pause_seconds"),
        typing_delay_ms=_range(raw, "typing_delay_ms"),
        runner=runner,
        browser=browser,
        writing=writing,
        schedule_times=times,
        label_prefix=str(raw["schedule"]["label_prefix"]),
        notify_command=command,
        telegram_on_error=telegram_on_error,
        telegram_env_file=telegram_env_file,
        telegram_min_interval_minutes=float(min_interval),
        raw=raw,
    )


def load_config(paths: Paths) -> Config:
    try:
        text = paths.config.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"{paths.config} not found. Run `bin/li init` first.") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{paths.config}: invalid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{paths.config}: top level must be an object")
    return parse_config(data)
