"""Mandatory outbound text gate (`bin/li finalize`).

Every outbound text (post, comment, reply, first_comment, dm, connection_note,
followup) must pass through:
1. Metadata stripping (``---SOURCES---``) and pre-lint (no placeholders, length,
   hashtag and URL rules).
2. Global humanizer ``/usr/local/bin/humanizer`` (Gemini 4 Neon Medium with
   the tool's own Claude Opus 5.6 medium fallback; hard stop on exit 3 /
   timeout / SSH error with a repair task via alert-to-worker).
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
from urllib.parse import urlsplit

from .notify import report_problem
from .proof import load_proof_numbers
from .settings import WRITING_ENGINES, Config, Paths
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
# Models the humanizer may name on stderr -> engine label in the gate log.
_ENGINE_BY_MODEL = {"gemini-4-neon-medium": "gemini", "claude-opus-5-6": "opus"}
_ENGINE_RE = re.compile(r"^humanizer: engine=(\S+)", re.MULTILINE)
_NUMBER_RE = re.compile(r"(?<!\w)\d+(?:[.,]\d+)?%?(?!\w)")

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


def split_sources(text: str) -> tuple[str, list[str]]:
    """Split draft body from URLs listed after ``---SOURCES---``."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() == "---SOURCES---":
            body = "\n".join(lines[:idx]).strip()
            sources = _URL_RE.findall("\n".join(lines[idx + 1 :]))
            return body, sources
    return text.strip(), []


def strip_sources(text: str) -> str:
    """Drop metadata after a ``---SOURCES---`` separator line."""
    return split_sources(text)[0]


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
    base = [w.humanizer_bin, "--engine", w.engine, "--verbose"]
    if w.humanizer_host:
        return ["ssh", "-o", "BatchMode=yes", w.humanizer_host, *base]
    return base


def _answered_engine(stderr: str | None) -> str | None:
    """Engine that really wrote the text: the humanizer names it on stderr (last line wins, fallback included).

    None = not named or not an allowed model, the text must not pass."""
    names = _ENGINE_RE.findall(stderr or "")
    return _ENGINE_BY_MODEL.get(names[-1]) if names else None


def _append_gate_log(paths: Paths, record: dict[str, Any]) -> None:
    paths.data.mkdir(parents=True, exist_ok=True)
    with paths.textgate.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def distinct_source_domains(urls: list[str]) -> set[str]:
    """Extract normalized independent domains from ``https://`` URLs."""
    domains: set[str] = set()
    for url in urls:
        parts = urlsplit(url.strip())
        if parts.scheme.lower() != "https" or not parts.netloc:
            continue
        host = parts.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host:
            domains.add(host)
    return domains


def _check_verified_numbers(
    draft: str,
    final: str,
    proof_numbers: set[str],
    *,
    has_verified_sources: bool = False,
) -> list[str]:
    """Every number in final text must come from a public:true proof.json card,
    or (ONLY for posts with >=2 independent HTTPS domains under ---SOURCES---) from the draft."""
    allowed = set(proof_numbers)
    if has_verified_sources:
        allowed |= set(_NUMBER_RE.findall(draft))
    unverified = [n for n in _NUMBER_RE.findall(final) if n not in allowed]
    if unverified:
        return [
            "unverified numbers not in public proof.json (or post with >=2 independent ---SOURCES--- domains): "
            + ", ".join(sorted(set(unverified)))
        ]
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
    body, source_urls = split_sources(raw_draft)
    has_verified_sources = kind == "post" and len(distinct_source_domains(source_urls)) >= 2

    copywriting_path = Path(cfg.writing.copywriting_skill)
    if not copywriting_path.exists():
        msg = f"copywriting skill not found at {copywriting_path}"
        report_problem(cfg, "copywriting-skill", "Brak skilla copywriting (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [copywriting-skill] {msg}")

    pre_errors = lint_text(body, kind, check_dashes=False)
    if pre_errors:
        return GateResult(EXIT_LINT, "LINT pre-check failed: " + "; ".join(pre_errors))

    # 1. Humanizer (Gemini 4 Neon Medium, built-in Claude Opus 5.6 medium fallback)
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
        report_problem(cfg, "humanizer", "Humanizer timeout (twardy STOP)", msg)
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
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [humanizer] {msg}")
    except OSError as exc:
        msg = f"humanizer exec failed: {exc}"
        report_problem(cfg, "humanizer", "Humanizer niedostępny (twardy STOP)", msg)
        _append_gate_log(
            paths,
            {"ts": now_iso(), "kind": kind, "draft": str(draft_path), "status": "os_error", "error": str(exc)},
        )
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [humanizer] {msg}")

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
        report_problem(cfg, "humanizer", "Humanizer error (twardy STOP)", msg)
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
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [humanizer] {msg}")

    answered = _answered_engine(res.stderr)
    if answered is None:
        err_detail = f"engine not confirmed: {(res.stderr or 'empty stderr').strip()[:300]}"
        msg = f"humanizer {err_detail} ({draft_path.name})"
        report_problem(cfg, "humanizer", "Humanizer error (twardy STOP)", msg)
        _append_gate_log(
            paths,
            {
                "ts": now_iso(),
                "kind": kind,
                "draft": str(draft_path),
                "status": "error",
                "humanizer_rc": res.returncode,
                "humanizer_ms": humanizer_ms,
                "error": err_detail,
            },
        )
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [humanizer] {msg}")

    human_path = draft_path.with_suffix(".human.txt")
    human_path.write_text(res.stdout.strip() + "\n", encoding="utf-8")

    # 2. Global strip-watermarks.py (--in-place + --check)
    strip_counts: dict[str, Any] = {}
    strip_bin = Path(cfg.writing.strip_bin)
    if not strip_bin.exists():
        msg = f"strip-watermarks.py not found at {strip_bin}"
        report_problem(cfg, "strip-watermarks", "Brak strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [strip-watermarks] {msg}")

    try:
        strip_res = run(
            [sys.executable, str(strip_bin), "--in-place", "--json-report", str(human_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        msg = f"strip-watermarks exec failed: {exc}"
        report_problem(cfg, "strip-watermarks", "Błąd strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [strip-watermarks] {msg}")
    if strip_res.returncode != 0:
        msg = f"strip-watermarks failed rc={strip_res.returncode}: {(strip_res.stderr or strip_res.stdout).strip()}"
        report_problem(cfg, "strip-watermarks", "Błąd strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [strip-watermarks] {msg}")
    try:
        strip_counts = json.loads(strip_res.stdout) if strip_res.stdout.strip() else {}
    except json.JSONDecodeError:
        strip_counts = {"raw": strip_res.stdout.strip()[:200]}

    try:
        check_res = run(
            [sys.executable, str(strip_bin), "--check", str(human_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        msg = f"strip-watermarks --check exec failed: {exc}"
        report_problem(cfg, "strip-watermarks", "Błąd strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [strip-watermarks] {msg}")
    if check_res.returncode not in (0, 1):  # 1 = artifacts found, anything else = the tool itself failed
        msg = f"strip-watermarks --check rc={check_res.returncode}: {(check_res.stderr or check_res.stdout).strip()}"
        report_problem(cfg, "strip-watermarks", "Błąd strip-watermarks.py (twardy STOP)", msg)
        return GateResult(EXIT_HUMANIZER_ERROR, f"HUMANIZER_ERROR [strip-watermarks] {msg}")
    if check_res.returncode != 0:
        msg = f"strip-watermarks --check failed: {(check_res.stderr or check_res.stdout).strip()}"
        return GateResult(EXIT_LINT, f"LINT {msg}")

    final_text = human_path.read_text(encoding="utf-8").strip()

    # 3. Post-lint + verified number check against public proof.json
    post_errors = lint_text(final_text, kind, check_dashes=True)
    post_errors.extend(
        _check_verified_numbers(body, final_text, load_proof_numbers(paths), has_verified_sources=has_verified_sources)
    )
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
            "engine": answered,
            "humanizer_rc": 0,
            "humanizer_ms": humanizer_ms,
            "strip_counts": strip_counts,
            "status": "ok",
        },
    )
    return GateResult(EXIT_OK, f"FINAL OK {digest}", final_path=final_path, sha256=digest)


def _gated_row(paths: Paths, digest: str, kind: str | None) -> dict[str, Any] | None:
    """Approved gate entry for this text (and kind) written by an allowed engine."""
    for line in paths.textgate.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("status") != "ok" or row.get("sha256") != digest:
            continue
        if (kind and row.get("kind") != kind) or row.get("engine") not in WRITING_ENGINES:
            continue
        return row
    return None


def gated_engine(paths: Paths, digest: str, kind: str) -> str | None:
    """Engine from the same gate entry that ``verify_gated_file`` accepts."""
    row = _gated_row(paths, digest, kind)
    return row["engine"] if row else None


def verify_gated_file(
    paths: Paths,
    text_file: str | None,
    *,
    expected_kind: str | None = None,
) -> tuple[bool, str, str]:
    """Verify ``text_file`` matches an approved ``status=ok`` entry in ``data/textgate.jsonl``
    with matching ``kind`` (when ``expected_kind`` is specified), produced by one of ``WRITING_ENGINES``.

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

    if _gated_row(paths, digest, expected_kind):
        return True, digest, "OK"

    kind_note = f" for kind={expected_kind}" if expected_kind else ""
    return False, "", f"UNGATED: sha256 {digest[:12]}{kind_note} not found in textgate.jsonl (run `bin/li finalize`)"
