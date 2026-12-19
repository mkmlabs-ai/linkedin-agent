"""Telegram error notifications for LINKEDIN-AGENT.

Sends a short Polish alert to the owner on Telegram whenever a session or the
writing gate fails (humanizer exit 3, runner crash/timeout, checkpoint, STOP).
Credentials are read from environment variables or ``cfg.telegram_env_file``;
secrets are never hardcoded or logged.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .settings import Config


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
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 10.0,
) -> bool:
    """Send a concise error alert to Telegram. Returns True on HTTP 200 OK."""
    if not cfg.telegram_on_error:
        return False
    token, chat_id = resolve_telegram_credentials(cfg)
    if not token or not chat_id:
        return False

    clean_title = title.replace("\u2014", "-").replace("\u2013", "-").strip()
    clean_details = details.replace("\u2014", "-").replace("\u2013", "-").strip()
    if len(clean_details) > 3200:
        clean_details = clean_details[:3200] + "\n..."
    text = f"LINKEDIN-AGENT AWARIA: {clean_title}\n\n{clean_details}"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except (urllib.error.URLError, OSError, TimeoutError):
        return False
