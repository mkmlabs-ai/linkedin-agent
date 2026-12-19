"""Telegram error notifications for LINKEDIN-AGENT.

Sends a short Polish alert to the owner on Telegram whenever a session or the
writing gate fails (humanizer exit 3, runner crash/timeout, checkpoint, STOP).
Credentials are read from environment variables or ``cfg.telegram_env_file``;
secrets are never hardcoded or logged.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .settings import Config, Paths, project_root

# Looked up at call time (never bound as a default argument) so the test suite
# can block real network calls in one place: tests/conftest.py.
_urlopen: Callable[..., Any] = urllib.request.urlopen


def _state_file() -> Path:
    return Paths(project_root()).data / ".alert-state.json"


def _load_state(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    state: dict[str, float] = {}
    for key, value in data.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            ts = float(value)
        except OverflowError:
            continue
        if math.isfinite(ts):
            state[str(key)] = ts
    return state


@contextlib.contextmanager
def _state_lock(path: Path):
    """Serialise check + send + update across processes (`li finalize` runs
    outside the session lock). Best effort: an unwritable data dir never blocks an alert."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.with_suffix(".lock").open("w")
    except OSError:
        yield
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        fh.close()


def _save_state(path: Path, state: dict[str, float]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def resolve_telegram_credentials(cfg: Config) -> tuple[str | None, str | None]:
    env_file = Path(cfg.telegram_env_file).expanduser()
    file_vars = _read_env_file(env_file)

    def pick(*names: str) -> str | None:
        for name in names:
            val = os.environ.get(name) or file_vars.get(name)
            if val:
                return val.strip()
        return None

    token = pick("LINKEDIN_TELEGRAM_BOT_TOKEN", "TELEGRAM_NOTIFY_BOT_TOKEN", "TELEGRAM_BOT_TOKEN")
    chat_id = pick("LINKEDIN_TELEGRAM_CHAT_ID", "TELEGRAM_NOTIFY_CHAT_ID", "TELEGRAM_CHAT_ID")
    return token, chat_id


def send_telegram_error(
    cfg: Config,
    title: str,
    details: str,
    *,
    urlopen: Callable[..., Any] | None = None,
    timeout: float = 10.0,
    now: Callable[[], float] = time.time,
) -> bool:
    """Send a concise error alert to Telegram. Returns True on HTTP 200 OK.

    The same alert title is sent at most once per
    ``notify.telegram_min_interval_minutes``, so a failure that repeats (a retry
    loop, a broken schedule) can never flood the owner.
    """
    if not cfg.telegram_on_error:
        return False
    token, chat_id = resolve_telegram_credentials(cfg)
    if not token or not chat_id:
        return False

    clean_title = title.replace("\u2014", "-").replace("\u2013", "-").strip()
    with _state_lock(_state_file()):
        return _send_rate_limited(cfg, clean_title, details, token, chat_id, urlopen, timeout, now())


def _send_rate_limited(
    cfg: Config,
    clean_title: str,
    details: str,
    token: str,
    chat_id: str,
    urlopen: Callable[..., Any] | None,
    timeout: float,
    ts: float,
) -> bool:
    window = cfg.telegram_min_interval_minutes * 60
    state_path = _state_file()
    state = _load_state(state_path)
    last = state.get(clean_title, float("-inf"))
    if window > 0 and ts - last < window:
        if last > ts:
            # The clock was set back: keep one full cooldown from now, never an open-ended one.
            state[clean_title] = ts
            _save_state(state_path, state)
        return False
    clean_details = details.replace("\u2014", "-").replace("\u2013", "-").strip()
    if len(clean_details) > 3200:
        clean_details = clean_details[:3200] + "\n..."
    text = f"LINKEDIN-AGENT AWARIA: {clean_title}\n\n{clean_details}"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with (urlopen or _urlopen)(req, timeout=timeout) as resp:
            ok = getattr(resp, "status", 200) == 200
    except (urllib.error.URLError, OSError, TimeoutError):
        return False
    if ok and window > 0:
        state = {k: min(v, ts) for k, v in state.items() if ts - v < window}
        state[clean_title] = ts
        _save_state(state_path, state)
    return ok
