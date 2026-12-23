"""Problem alerts: every session or writing-gate failure becomes a repair task.

``alert-to-worker`` (owner rule 2026-12-14) hands the problem to a repair worker and
deduplicates it by source and key. The owner gets a card only for a verification that
nobody else can pass (``needs_owner=True``). Nothing here talks to Telegram.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from typing import Any

from .settings import Config, find_cli

SOURCE = "linkedin-agent"
PROJECT = "LINKEDIN-AGENT"
OWNER_QUESTION = (
    "LinkedIn chce potwierdzenia, które możesz zrobić tylko Ty (aplikacja, SMS albo dokument). Potwierdzisz je?"
)

# Looked up at call time so the test suite can block real alerts in one place: tests/conftest.py.
_run: Callable[..., Any] = subprocess.run


def report_problem(cfg: Config, key: str, title: str, details: str, *, needs_owner: bool = False) -> bool:
    """Report one problem. ``key`` names the kind of problem, never the run (no slot, no date).

    Returns True when alert-to-worker accepted it. Never raises: a broken alert must not hide
    the session's own result.
    """
    if not cfg.alert_on_error:
        return False
    tool = find_cli("alert-to-worker")
    if not tool:
        print(f"alert not sent, alert-to-worker not found: {title}", file=sys.stderr)
        return False
    cmd = [tool, "report", "--source", SOURCE, "--key", key, "--project", PROJECT, "--title", title]
    if needs_owner:
        cmd += ["--needs-owner", "access", "--question", OWNER_QUESTION]
    try:
        res = _run(cmd, input=details[:3900], capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"alert-to-worker failed: {exc!r}", file=sys.stderr)
        return False
    if res.returncode != 0:
        print(f"alert-to-worker failed rc={res.returncode}: {(res.stderr or '').strip()[:300]}", file=sys.stderr)
        return False
    return True
