"""One scheduled session: guard rails around a headless Claude Code run.

Order: STOP file -> weekend/random-skip check -> random jitter -> STOP again ->
exclusive lock -> start the browser -> run the operator agent with a hard
timeout -> make sure a report exists -> render HTML -> optional notification
command -> repair task (alert-to-worker) on any failure.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import random
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import IO

from . import notify
from .report import fallback_text, parse_notes, render_html
from .settings import Config, Paths, find_cli, with_extra_bin_dirs
from .state import Store, now_iso

TIMEOUT_RC = 124
CHECKPOINT_RC = 3  # same code as `bin/li browser` on a checkpoint
_ALERT_PREFIXES = ("checkpoint", "problemy:", "problems:", "humanizer_error")


@contextmanager
def exclusive_lock(path: Path) -> Iterator[bool]:
    """Non-blocking flock. The kernel drops it when the process dies, so a
    crashed or killed run can never leave a stale lock behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def build_prompt(slot: str, report_path: Path, paths: Paths) -> str:
    return (
        f"Run the linkedin-session skill for slot={slot}. "
        f"Write the end-of-session report to {report_path.relative_to(paths.root)}."
    )


def claude_command(cfg: Config, prompt: str) -> list[str]:
    r = cfg.runner
    resolved = find_cli(r.claude_bin) or r.claude_bin
    return [
        resolved,
        "-p",
        prompt,
        "--agent",
        r.agent,
        "--model",
        r.model,
        "--effort",
        r.effort,
        # Unattended run: the agent's own rules (skill + agent file) are the
        # guard rails. Never point this at a checkout you do not trust.
        "--dangerously-skip-permissions",
    ]


def notify_command(cfg: Config, subject: str, body_file: Path, html_file: Path) -> list[str] | None:
    if not cfg.notify_command:
        return None
    values = {"subject": subject, "body_file": str(body_file), "html_file": str(html_file)}
    return [arg.format(**values) for arg in cfg.notify_command]


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_group(proc: subprocess.Popen, grace: float = 10.0) -> None:
    """SIGTERM the whole group, wait until every member is gone (not just the
    leader), then SIGKILL whatever is left."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()  # reap the leader so its zombie does not keep the group "alive"
        if not _group_alive(pgid):
            return
        time.sleep(0.1)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)
    proc.wait()


def claude_login_env(environ: Mapping[str, str], home: Path | None = None) -> dict[str, str]:
    """On the Orca server the live Claude login is the selected Orca profile, not
    ``~/.claude``. An explicit CLAUDE_CONFIG_DIR always wins."""
    if environ.get("CLAUDE_CONFIG_DIR"):
        return {}
    pointer = (home or Path.home()) / ".config/orca/claude-profiles/selected-host"
    try:
        profile = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    return {"CLAUDE_CONFIG_DIR": profile} if profile and Path(profile).is_dir() else {}


# These would override the subscription login of the selected profile, or make the
# CLI think it is nested inside another Claude session.
_DROP_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
    }
)


def agent_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = {k: v for k, v in environ.items() if k not in _DROP_ENV}
    return {**env, **claude_login_env(environ), "PATH": with_extra_bin_dirs(environ.get("PATH", ""))}


def run_agent(cmd: list[str], *, cwd: Path, stdout: IO[str], timeout: float, grace: float = 10.0) -> int:
    """Run the agent in its own process group and, whatever happens, kill the
    whole group before returning, so no browser or shell tool it spawned can
    keep acting after the session lock is released."""
    # The agent shells out to `ego-browser` and friends: give it the same
    # extended PATH that `bin/li doctor` checks against.
    env = agent_env(os.environ)
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=stdout, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    finally:
        _kill_group(proc, grace)


def _tail(path: Path, lines: int = 25, offset: int = 0) -> str:
    """Last ``lines`` lines of the log, read from byte ``offset`` on, so a
    report or alert never quotes an earlier run that shares the day's log file."""
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _report_error_lines(report_text: str) -> list[str]:
    return [ln.strip() for ln in report_text.splitlines() if ln.strip().lower().startswith(_ALERT_PREFIXES)]


_GATE_ERROR = re.compile(r"HUMANIZER_ERROR(?:\s*\[(humanizer|copywriting-skill|strip-watermarks)\])?", re.IGNORECASE)


def _problem(rc: int, no_report: bool, error_lines: list[str], owner_only: bool) -> tuple[str, str]:
    """Stable alert key and title for the kind of problem; the run's details go to the evidence."""
    if owner_only:
        return "owner-verification", "LinkedIn: weryfikacja, którą może przejść tylko właściciel"
    if rc == CHECKPOINT_RC:
        return "session-checkpoint", "LinkedIn: sesja zatrzymana na checkpoincie"
    if rc == TIMEOUT_RC:
        return "session-timeout", "LinkedIn: sesja przekroczyła limit czasu"
    if rc == 127:
        return "session-no-cli", "LinkedIn: brak programu claude, sesja nie ruszyła"
    if rc != 0:
        return "session-failed", "LinkedIn: sesja zakończyła się błędem"
    gate = next((m for m in map(_GATE_ERROR.search, error_lines) if m), None)
    if gate:
        # Same key as the text gate's own alert, so one failure is one repair task.
        return (gate.group(1) or "humanizer").lower(), "LinkedIn: błąd bramki tekstu"
    if no_report:
        return "session-no-report", "LinkedIn: sesja nie zapisała raportu"
    return "session-problems", "LinkedIn: sesja zgłosiła problemy"


class SessionRunner:
    def __init__(
        self,
        paths: Paths,
        cfg: Config,
        *,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        run_agent: Callable[..., int] = run_agent,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = datetime.now,
        rand: Callable[[], float] = random.random,
        notify_error: Callable[..., bool] | None = None,
    ) -> None:
        self.paths, self.cfg = paths, cfg
        self._run, self._run_agent, self._sleep, self._clock = run, run_agent, sleep, clock
        self._rand = rand
        self._notify_error = notify_error or notify.report_problem

    def _log(self, fh: IO[str], msg: str) -> None:
        fh.write(f"{self._clock().isoformat(timespec='seconds')} {msg}\n")
        fh.flush()

    def __call__(self, slot: str, now: bool = False) -> int:
        started = self._clock()
        day = started.date().isoformat()
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        logfile = self.paths.logs / f"{day}-{slot}.log"
        with logfile.open("a", encoding="utf-8") as log:
            if self.paths.stop.exists():
                self._log(log, "STOP file present, skipping")
                return 0
            if not now and not self.cfg.is_slot_allowed_on_day(slot, started.date()):
                self._log(log, f"slot={slot} disabled on weekend (weekend_slots={self.cfg.weekend_slots}), skipping")
                return 0
            if not now and self.cfg.session_skip_probability > 0 and self._rand() < self.cfg.session_skip_probability:
                self._log(log, f"random human-like skip (p={self.cfg.session_skip_probability:.2f})")
                return 0
            if not now and self.cfg.runner.jitter_minutes:
                self._sleep(random.uniform(0, self.cfg.runner.jitter_minutes * 60))
                if self.paths.stop.exists():
                    self._log(log, "STOP file appeared during jitter, skipping")
                    return 0
            with exclusive_lock(self.paths.lock) as acquired:
                if not acquired:
                    self._log(log, "another session is running, skipping")
                    return 0
                try:
                    return self._session(slot, day, log, logfile)
                except Exception as exc:
                    self._log(log, f"unhandled session exception: {exc!r}")
                    self._notify_error(
                        self.cfg, "session-crash", "LinkedIn: nieoczekiwany wyjątek sesji", f"slot={slot}\n{exc!r}"
                    )
                    raise

    def _ensure_browser(self, log: IO[str]) -> None:
        r = self.cfg.runner
        # `open -g -j -a` is macOS-only; elsewhere start the browser yourself.
        if not r.browser_app or sys.platform != "darwin":
            return
        if r.browser_process:
            running = self._run(["pgrep", "-qf", r.browser_process], check=False).returncode == 0
            if running:
                return
        # -g -j: launch hidden in the background, never steal focus.
        self._run(["open", "-g", "-j", "-a", r.browser_app], check=False)
        self._log(log, f"started {r.browser_app}")

    def _stopped_at_checkpoint(self, report_text: str) -> bool:
        if self.paths.owner_verification.exists():
            return True
        if any(ln.strip().lower().startswith("checkpoint") for ln in report_text.splitlines()):
            return True
        # STOP did not exist when the session started, so this one was written during it.
        try:
            return "checkpoint" in self.paths.stop.read_text(encoding="utf-8").lower()
        except OSError:
            return False

    def _session(self, slot: str, day: str, log: IO[str], logfile: Path) -> int:
        self.paths.reports.mkdir(parents=True, exist_ok=True)
        report = self.paths.reports / f"{day}-{slot}.txt"
        html = report.with_suffix(".html")
        log.flush()
        log_start = logfile.stat().st_size
        self._ensure_browser(log)

        self.paths.owner_verification.unlink(missing_ok=True)
        self._log(log, f"=== start slot={slot} mode={self.cfg.mode}")
        since = now_iso(self._clock())
        begin = time.time()
        try:
            rc = self._run_agent(
                claude_command(self.cfg, build_prompt(slot, report, self.paths)),
                cwd=self.paths.root,
                stdout=log,
                timeout=self.cfg.runner.timeout_minutes * 60,
            )
        except subprocess.TimeoutExpired:
            rc = TIMEOUT_RC
            self._log(log, f"timeout after {self.cfg.runner.timeout_minutes:g} min, agent and its tools killed")
        except FileNotFoundError:
            rc = 127
            self._log(log, f"{self.cfg.runner.claude_bin!r} not found on PATH")

        # A report from an earlier run of the same slot does not count.
        # Allow 2s tolerance for filesystem timestamp resolution
        stale_or_empty = (
            not report.exists()
            or report.stat().st_mtime < (begin - 2.0)
            or not report.read_text(encoding="utf-8").strip()
        )
        tail = _tail(logfile, offset=log_start)
        # The agent itself ends cleanly after a checkpoint; the session still failed.
        if rc == 0 and self._stopped_at_checkpoint(tail if stale_or_empty else report.read_text(encoding="utf-8")):
            rc = CHECKPOINT_RC
            self._log(log, "session stopped at a LinkedIn checkpoint")
        self._log(log, f"=== end exit={rc}")
        if stale_or_empty:
            tail = _tail(logfile, offset=log_start)
            report.write_text(fallback_text(slot, rc, tail, self.cfg.language), encoding="utf-8")

        report_text = report.read_text(encoding="utf-8")
        rows = [r for r in Store(self.paths).entries() if str(r["ts"]) >= since]
        notes = parse_notes(report_text, self.cfg.language)
        html.write_text(render_html(slot, self.cfg.mode, since, rows, notes, self.cfg.language), encoding="utf-8")

        subject = f"LinkedIn agent: {slot} {self._clock().strftime('%Y-%m-%d %H:%M')}"
        cmd = notify_command(self.cfg, subject, report, html)
        if cmd:
            try:
                res = self._run(cmd, cwd=self.paths.root, stdout=log, stderr=subprocess.STDOUT, check=False)
                if res.returncode != 0:
                    self._log(log, f"notify failed exit={res.returncode}")
            except OSError as exc:
                self._log(log, f"notify failed: {exc}")

        error_lines = _report_error_lines(report_text)
        if rc != 0 or stale_or_empty or error_lines:
            log_tail = _tail(logfile, 15, log_start)
            if stale_or_empty and rc == 0 and not error_lines:
                details = "Agent zakończył z kodem 0, ale nie zapisał świeżego raportu.\n" + log_tail
            else:
                details = "\n".join(error_lines) if error_lines else log_tail
            owner_only = self.paths.owner_verification.exists()
            head = f"slot={slot}, exit={rc}\nlog: {logfile}\nreport: {report}\n\n"
            problems: dict[tuple[str, str], str] = {}
            if rc == 0 and error_lines:  # the report may name several different problems
                for line in error_lines:
                    kind = _problem(rc, stale_or_empty, [line], False)
                    problems[kind] = f"{problems[kind]}\n{line}" if kind in problems else line
            else:
                problems[_problem(rc, stale_or_empty, error_lines, owner_only)] = details or report_text[:800]
            for (key, title), text in problems.items():
                self._notify_error(self.cfg, key, title, head + text, needs_owner=owner_only)

        return rc
