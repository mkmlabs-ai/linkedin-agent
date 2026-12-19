"""Mandatory outbound text gate (`bin/li finalize`).

Every outbound text (post, comment, reply, first_comment, dm, connection_note,
followup) must pass through:
1. Metadata stripping (``---SOURCES---``) and pre-lint (no placeholders, length,
   hashtag and URL rules).
2. Global humanizer ``/usr/local/bin/humanizer --engine gemini`` (exclusively
   Gemini 4 Neon Medium via ``agy``; hard stop on exit 3 / timeout / SSH error
   with Telegram alert).
3. Global ``strip-watermarks.py --in-place`` + ``--check`` (must exit 0) plus
   typographic check (zero em/en-dashes and zero ``" - "`` between clauses).
4. Post-lint (length, placeholders, and number/claim check against draft +
   public ``data/proof.json``).
5. Immutable SHA-256 audit log in ``data/textgate.jsonl`` verified by
   ``bin/li log``.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .notify import send_telegram_error
from .proof import load_proof_numbers
from .settings import Config, Paths
from .state import now_iso

OUTBOUND_KINDS = ("post", "comment", "reply", "first_comment", "dm", "connection_note", "followup")

CHAR_LIMITS: dict[str, tuple[int, int]] = {
    "post": (200, 1800),
    "comment": (10, 650),
    "reply": (3, 550),
    "first_comment": (5, 600),
    "connection_note": (10, 300),
    "dm": (10, 750),
    "followup": (10, 750),
}

MAX_HASHTAGS: dict[str, int] = {
    "post": 2,
    "comment": 0,
    "reply": 0,
    "first_comment": 0,
    "connection_note": 0,
    "dm": 0,
    "followup": 0,
}

_PLACEHOLDER_PATTERNS = (
    re.compile(r"\{\{[^}]*\}\}"),
    re.compile(r"\[UZUPE[ŁL]NIJ[^\]]*\]", re.IGNORECASE),
    re.compile(r"\bTODO\b"),
    re.compile(r"\bXXX\b"),
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"(?<!\w)#[\wąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+")
_DASH_CLAUSE_RE = re.compile(r"(?:\u2014|\u2013| - )")
_NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?%?\b")

EXIT_OK = 0
EXIT_FACT_SAFETY = 1
EXIT_HUMANIZER_ERROR = 3
EXIT_LINT = 4


@dataclass(frozen=True)
class GateResult:
    rc: int
    message: str
    final_path: Path | None = None
    sha256: str | None = None


def strip_sources(text: str) -> str:
    """Drop metadata after a ``---SOURCES---`` separator line."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() == "---SOURCES---":
            return "\n".join(lines[:idx]).strip()
    return text.strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def lint_text(text: str, kind: str, *, check_dashes: bool = False) -> list[str]:
    errors: list[str] = []
    cleaned = text.strip()
    lo, hi = CHAR_LIMITS[kind]
    if len(cleaned) < lo:
        errors.append(f"too short for {kind}: {len(cleaned)} chars (min {lo})")
    if len(cleaned) > hi:
        errors.append(f"too long for {kind}: {len(cleaned)} chars (max {hi})")

    for pat in _PLACEHOLDER_PATTERNS:
        m = pat.search(cleaned)
        if m:
            errors.append(f"placeholder found: {m.group(0)!r}")

    if kind == "post" and _URL_RE.search(cleaned):
        errors.append("raw URL in post body is forbidden (put links in first_comment)")

    tags = _HASHTAG_RE.findall(cleaned)
    max_tags = MAX_HASHTAGS[kind]
    if len(tags) > max_tags:
        errors.append(f"too many hashtags for {kind}: {len(tags)} (max {max_tags})")

    if check_dashes and _DASH_CLAUSE_RE.search(cleaned):
        errors.append("forbidden dash pause found (em-dash, en-dash, or ' - ')")

    return errors


def _humanizer_cmd(cfg: Config) -> list[str]:
    w = cfg.writing
    base = [w.humanizer_bin, "--engine", w.engine]
    if w.humanizer_host:
        return ["ssh", "-o", "BatchMode=yes", w.humanizer_host, *base]
    return base


def _append_gate_log(paths: Paths, record: dict[str, Any]) -> None:
    paths.data.mkdir(parents=True, exist_ok=True)
    with paths.textgate.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _check_new_numbers(draft: str, final: str, proof_numbers: set[str]) -> list[str]:
    allowed = set(_NUMBER_RE.findall(draft)) | proof_numbers
    introduced = [n for n in _NUMBER_RE.findall(final) if n not in allowed]
    if introduced:
        return [f"humanizer introduced unverified numbers: {', '.join(sorted(set(introduced)))}"]
    return []


def finalize_draft(
    paths: Paths,
    cfg: Config,
    kind: str,
    draft_path: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> GateResult:
    """Run the full mandatory writing gate on ``draft_path``."""
    if kind not in OUTBOUND_KINDS:
        return GateResult(EXIT_LINT, f"LINT unknown kind: {kind}")
    if not draft_path.exists():
        return GateResult(EXIT_LINT, f"LINT draft not found: {draft_path}")

    raw_draft = draft_path.read_text(encoding="utf-8")
    body = strip_sources(raw_draft)

    pre_errors = lint_text(body, kind, check_dashes=False)
    if pre_errors:
        return GateResult(EXIT_LINT, "LINT pre-check failed: " + "; ".join(pre_errors))

    # 1. Humanizer (exclusively Gemini 4 Neon Medium via --engine gemini)
    t0 = time.monotonic()
    cmd = _humanizer_cmd(cfg)
    try:
        res = run(
            cmd,
            input=body,
            capture_output=True,
            text=True,
            timeout=cfg.writing.humanizer_timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        msg = f"humanizer timeout after {cfg.writing.humanizer_timeout_s:g}s ({draft_path.name})"
        send_telegram_error(cfg, "Humanizer timeout (twardy STOP)", msg)
        _append_gate_log(
            paths,
            {
                "ts": now_iso(),
                "kind": kind,
                "draft": str(draft_path),
                "status": "timeout",
                "engine": cfg.writing.engine,
            },
        )
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR {msg}")
    except OSError as exc:
        msg = f"humanizer exec failed: {exc}"
        send_telegram_error(cfg, "Humanizer niedostępny (twardy STOP)", msg)
        _append_gate_log(
            paths,
            {"ts": now_iso(), "kind": kind, "draft": str(draft_path), "status": "os_error", "error": str(exc)},
        )
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR {msg}")

    humanizer_ms = int((time.monotonic() - t0) * 1000)

    if res.returncode == EXIT_FACT_SAFETY:
        fs_path = draft_path.with_suffix(".factsafety.txt")
        fs_path.write_text((res.stderr or res.stdout or "FACT_SAFETY_BLOCKED").strip() + "\n", encoding="utf-8")
        _append_gate_log(
            paths,
            {
                "ts": now_iso(),
                "kind": kind,
                "draft": str(draft_path),
                "status": "fact_safety",
                "engine": cfg.writing.engine,
                "humanizer_rc": res.returncode,
                "humanizer_ms": humanizer_ms,
            },
        )
        return GateResult(EXIT_FACT_SAFETY, f"FACT_SAFETY_BLOCKED details saved to {fs_path}")

    if res.returncode != 0 or not (res.stdout or "").strip():
        err_detail = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
        msg = f"humanizer failed rc={res.returncode} ({draft_path.name}): {err_detail}"
        send_telegram_error(cfg, "Humanizer error (twardy STOP)", msg)
        _append_gate_log(
            paths,
            {
                "ts": now_iso(),
                "kind": kind,
                "draft": str(draft_path),
                "status": "error",
                "engine": cfg.writing.engine,
                "humanizer_rc": res.returncode,
                "humanizer_ms": humanizer_ms,
                "error": err_detail[:400],
            },
        )
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR {msg}")

    human_path = draft_path.with_suffix(".human.txt")
    human_path.write_text(res.stdout.strip() + "\n", encoding="utf-8")

    # 2. Global strip-watermarks.py (--in-place + --check)
    strip_counts: dict[str, Any] = {}
    strip_bin = Path(cfg.writing.strip_bin)
    if not strip_bin.exists():
        msg = f"strip-watermarks.py not found at {strip_bin}"
        send_telegram_error(cfg, "Brak strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR {msg}")

    strip_res = run(
        [sys.executable, str(strip_bin), "--in-place", "--json-report", str(human_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if strip_res.returncode != 0:
        msg = f"strip-watermarks failed rc={strip_res.returncode}: {(strip_res.stderr or strip_res.stdout).strip()}"
        send_telegram_error(cfg, "Błąd strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR {msg}")
    try:
        strip_counts = json.loads(strip_res.stdout) if strip_res.stdout.strip() else {}
    except json.JSONDecodeError:
        strip_counts = {"raw": strip_res.stdout.strip()[:200]}

    check_res = run(
        [sys.executable, str(strip_bin), "--check", str(human_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if check_res.returncode != 0:
        msg = f"strip-watermarks --check failed: {(check_res.stderr or check_res.stdout).strip()}"
        return GateResult(EXIT_LINT, f"LINT {msg}")

    final_text = human_path.read_text(encoding="utf-8").strip()

    # 3. Post-lint + unverified number diff check
    post_errors = lint_text(final_text, kind, check_dashes=True)
    post_errors.extend(_check_new_numbers(body, final_text, load_proof_numbers(paths)))
    if post_errors:
        return GateResult(EXIT_LINT, "LINT post-check failed: " + "; ".join(post_errors))

    final_path = draft_path.with_suffix(".final.txt")
    final_path.write_text(final_text + "\n", encoding="utf-8")
    digest = sha256_text(final_text)

    _append_gate_log(
        paths,
        {
            "ts": now_iso(),
            "kind": kind,
            "draft": str(draft_path),
            "final": str(final_path),
            "sha256": digest,
            "engine": cfg.writing.engine,
            "humanizer_rc": 0,
            "humanizer_ms": humanizer_ms,
            "strip_counts": strip_counts,
            "status": "ok",
        },
    )
    return GateResult(EXIT_OK, f"FINAL OK {digest}", final_path=final_path, sha256=digest)


def verify_gated_file(paths: Paths, text_file: str | None) -> tuple[bool, str, str]:
    """Verify ``text_file`` matches an approved ``status=ok`` entry in ``data/textgate.jsonl``.

    Returns ``(ok, sha256_or_empty, reason)``.
    """
    if not text_file:
        return False, "", "UNGATED: outbound text action requires --text-file finalized via `bin/li finalize`"
    path = Path(text_file)
    if not path.exists():
        return False, "", f"UNGATED: text file not found: {text_file}"
    content = path.read_text(encoding="utf-8").strip()
    if not content:
        return False, "", f"UNGATED: text file is empty: {text_file}"
    digest = sha256_text(content)
    if not paths.textgate.exists():
        return False, "", "UNGATED: no textgate.jsonl entries found (run `bin/li finalize` first)"

    for line in paths.textgate.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("status") == "ok" and row.get("sha256") == digest:
            return True, digest, "OK"

    return False, "", f"UNGATED: sha256 {digest[:12]} not found in textgate.jsonl (run `bin/li finalize` first)"
