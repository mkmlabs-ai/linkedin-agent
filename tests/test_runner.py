import os
import subprocess
import sys
import time
from datetime import datetime

import pytest

from linkedin_agent.runner import (
    CHECKPOINT_RC,
    TIMEOUT_RC,
    SessionRunner,
    claude_command,
    exclusive_lock,
    notify_command,
    run_agent,
)
from linkedin_agent.settings import load_config
from linkedin_agent.state import Store, make_row

NOW = datetime(2026, 10, 30, 8, 30, 0)


class FakeRun:
    """Records commands; the claude call can write a report or misbehave."""

    def __init__(self, paths, claude=None):
        self.paths, self.claude, self.calls = paths, claude, []

    def agent(self, cmd, **kw):
        self.calls.append(cmd)
        if self.claude:
            return self.claude(cmd, **kw).returncode
        return 0

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[0] == "pgrep":
            return subprocess.CompletedProcess(cmd, 0)
        if cmd[0] == "claude" and self.claude:
            return self.claude(cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0)

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture(autouse=True)
def _no_real_claude(monkeypatch):
    monkeypatch.setattr("linkedin_agent.runner.find_cli", lambda name: None)


def runner(paths, fake, **kw):
    kw.setdefault("notify_error", lambda *a, **kw: False)
    kw.setdefault("run", fake)
    return SessionRunner(paths, load_config(paths), run_agent=fake.agent, sleep=lambda s: None, clock=lambda: NOW, **kw)


def test_stop_file_skips_everything(paths):
    paths.stop.touch()
    fake = FakeRun(paths)
    assert runner(paths, fake)("morning") == 0
    assert fake.calls == []
    assert "STOP" in (paths.logs / "2026-10-30-morning.log").read_text()


def test_stop_file_created_during_jitter(paths):
    fake = FakeRun(paths)
    r = SessionRunner(
        paths, load_config(paths), run=fake, run_agent=fake.agent, sleep=lambda s: paths.stop.touch(), clock=lambda: NOW
    )
    assert r("midday") == 0
    assert fake.calls == []


def test_busy_lock_skips(paths):
    fake = FakeRun(paths)
    with exclusive_lock(paths.lock) as got:
        assert got
        assert runner(paths, fake)("morning", now=True) == 0
    assert fake.calls == []
    assert "another session" in (paths.logs / "2026-10-30-morning.log").read_text()


def test_lock_is_released_after_run(paths):
    runner(paths, FakeRun(paths))("morning", now=True)
    with exclusive_lock(paths.lock) as got:
        assert got


def test_agent_report_is_used_and_html_lists_this_runs_actions(paths):
    store, cfg = Store(paths), load_config(paths)
    store.append(make_row(cfg, {}, "comment", "https://old", text="old", now=datetime(2026, 10, 29, 9)))

    def claude(cmd, **kw):
        prompt = cmd[cmd.index("-p") + 1]
        report = paths.root / prompt.split("report to ")[1].rstrip(".")
        report.write_text("Slot morning | mode dry_run\nSkipped: nothing fresh\n")
        store.append(make_row(cfg, {}, "comment", "https://new", author="Ann", text="new", now=NOW))
        return subprocess.CompletedProcess(cmd, 0)

    assert runner(paths, FakeRun(paths, claude))("morning", now=True) == 0
    html = (paths.reports / "2026-10-30-morning.html").read_text()
    assert "https://new" in html and "https://old" not in html
    assert "Skipped: nothing fresh" in html


@pytest.mark.parametrize("via", ["report", "stop", "stop without report"])
def test_checkpoint_session_is_not_a_success(paths, via):
    def claude(cmd, **kw):
        report = paths.reports / "2026-10-30-morning.txt"
        if via != "stop without report":
            report.write_text("Slot morning\n" + ("CHECKPOINT: login page\n" if via == "report" else ""))
        if via != "report":
            paths.stop.write_text("2026-10-30T08:31:00 checkpoint/soft-warning: login page\n")
        return subprocess.CompletedProcess(cmd, 0)

    alerts = []
    r = runner(paths, FakeRun(paths, claude), notify_error=lambda *a, **kw: alerts.append((*a[1:], kw)) or True)
    assert r("morning", now=True) == CHECKPOINT_RC
    assert f"=== end exit={CHECKPOINT_RC}" in (paths.logs / "2026-10-30-morning.log").read_text()
    if via == "stop without report":
        assert f"exit {CHECKPOINT_RC}" in (paths.reports / "2026-10-30-morning.txt").read_text()
    ((key, title, evidence, kw),) = alerts
    assert key == "session-checkpoint" and kw == {"needs_owner": False}
    assert f"slot=morning, exit={CHECKPOINT_RC}" in evidence and "morning" not in title


def test_owner_stop_during_session_stays_a_success(paths):
    def claude(cmd, **kw):
        (paths.reports / "2026-10-30-morning.txt").write_text("Slot morning\n")
        paths.stop.write_text("2026-10-30T08:31:00 stopped by the owner\n")
        return subprocess.CompletedProcess(cmd, 0)

    assert runner(paths, FakeRun(paths, claude))("morning", now=True) == 0


def test_timeout_writes_fallback_report(paths):
    def claude(cmd, **kw):
        assert kw["timeout"] == 120 * 60
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    assert runner(paths, FakeRun(paths, claude))("evening", now=True) == TIMEOUT_RC
    report = (paths.reports / "2026-10-30-evening.txt").read_text()
    assert report.startswith(f"Slot evening | exit {TIMEOUT_RC}")
    assert "timeout after 120 min" in report


def test_stale_report_from_earlier_run_is_replaced(paths):
    paths.reports.mkdir(parents=True)
    old = paths.reports / "2026-10-30-morning.txt"
    old.write_text("Slot morning | from the previous run\n")
    os.utime(old, (0, 0))
    runner(paths, FakeRun(paths))("morning", now=True)
    assert "exit 0" in old.read_text()


def test_missing_claude_binary(paths):
    def claude(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    assert runner(paths, FakeRun(paths, claude))("morning", now=True) == 127


def test_notify_command_gets_placeholders(paths, write_config):
    write_config(notify={"command": ["mailer", "--subject", "{subject}", "--html", "{html_file}"]})
    fake = FakeRun(paths)
    runner(paths, fake)("morning", now=True)
    mail = next(c for c in fake.calls if c[0] == "mailer")
    assert mail[2] == "LinkedIn agent: morning 2026-10-30 08:30"
    assert mail[4].endswith("2026-10-30-morning.html")


def test_no_notify_command_means_no_extra_process(paths):
    fake = FakeRun(paths)
    runner(paths, fake)("morning", now=True)
    assert set(fake.names()) <= {"pgrep", "open", "claude"}


def test_claude_command_shape(paths, monkeypatch):
    monkeypatch.setattr("linkedin_agent.runner.find_cli", lambda name: None)
    cmd = claude_command(load_config(paths), "do it")
    assert cmd[0] == "claude"
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-6"
    assert cmd[cmd.index("--effort") + 1] == "medium"
    assert cmd[cmd.index("--agent") + 1] == "linkedin-operator"
    assert cmd[cmd.index("-p") + 1] == "do it"


def test_non_claude_runner_is_rejected():
    from linkedin_agent.settings import ConfigError, parse_config

    with pytest.raises(ConfigError, match=r"runner\.claude_bin"):
        parse_config({"runner": {"claude_bin": "agy", "model": "gemini-4-neon-medium"}})


def test_notify_disabled(paths):
    assert notify_command(load_config(paths), "s", paths.root, paths.root) is None


@pytest.mark.parametrize("running, opened", [(True, False), (False, True)])
def test_browser_started_only_when_not_running(paths, running, opened, monkeypatch):
    monkeypatch.setattr("linkedin_agent.runner.sys.platform", "darwin")
    fake = FakeRun(paths)
    original = fake.__call__

    def call(cmd, **kw):
        if cmd[0] == "pgrep":
            fake.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0 if running else 1)
        return original(cmd, **kw)

    runner(paths, fake, run=call)("morning", now=True)
    assert ("open" in fake.names()) is opened


def test_browser_never_started_off_macos(paths, monkeypatch):
    monkeypatch.setattr("linkedin_agent.runner.sys.platform", "linux")
    fake = FakeRun(paths)
    runner(paths, fake)("morning", now=True)
    assert fake.names() == ["claude"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_timeout_kills_grandchildren(tmp_path):
    marker = tmp_path / "still-running"
    script = f"(sleep 2; touch {marker}) & sleep 30"
    with (tmp_path / "log").open("w") as log, pytest.raises(subprocess.TimeoutExpired):
        run_agent(["/bin/sh", "-c", script], cwd=tmp_path, stdout=log, timeout=0.5)
    time.sleep(2.5)
    assert not marker.exists()


def test_tools_left_behind_after_normal_exit_are_killed(tmp_path):
    marker = tmp_path / "orphan"
    with (tmp_path / "log").open("w") as log:
        assert run_agent(["/bin/sh", "-c", f"(sleep 1; touch {marker}) &"], cwd=tmp_path, stdout=log, timeout=5) == 0
    time.sleep(1.5)
    assert not marker.exists()


def test_grandchild_ignoring_sigterm_is_killed(tmp_path):
    marker = tmp_path / "survived"
    script = f"(trap '' TERM; sleep 1.5; touch {marker}) & exit 0"
    with (tmp_path / "log").open("w") as log:
        rc = run_agent(["/bin/sh", "-c", script], cwd=tmp_path, stdout=log, timeout=5, grace=0.3)
    assert rc == 0
    time.sleep(2)
    assert not marker.exists()


def test_claude_resolved_to_absolute_path(paths, monkeypatch):  # overrides the autouse stub
    monkeypatch.setattr("linkedin_agent.runner.find_cli", lambda name: f"/home/u/.local/bin/{name}")
    assert claude_command(load_config(paths), "x")[0] == "/home/u/.local/bin/claude"


def test_claude_login_env_uses_selected_orca_profile(tmp_path):
    from linkedin_agent.runner import claude_login_env

    assert claude_login_env({}, tmp_path) == {}
    profile = tmp_path / "profile"
    profile.mkdir()
    pointer = tmp_path / ".config/orca/claude-profiles/selected-host"
    pointer.parent.mkdir(parents=True)
    pointer.write_text(f"{profile}\n")
    assert claude_login_env({}, tmp_path) == {"CLAUDE_CONFIG_DIR": str(profile)}
    assert claude_login_env({"CLAUDE_CONFIG_DIR": "/x"}, tmp_path) == {}


def test_agent_gets_extended_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    out = tmp_path / "path.txt"
    with (tmp_path / "log").open("w") as log:
        run_agent(["/bin/sh", "-c", f'echo "$PATH" > {out}'], cwd=tmp_path, stdout=log, timeout=5)
    assert "/.local/bin" in out.read_text()


def test_default_notifier_cannot_alert_from_tests(paths, monkeypatch):
    """Regression: a runner built without notify_error sent real alerts on every pytest run."""
    monkeypatch.setattr("linkedin_agent.notify.find_cli", lambda name: name)
    fake = FakeRun(paths)
    r = SessionRunner(
        paths, load_config(paths), run=fake, run_agent=fake.agent, sleep=lambda s: None, clock=lambda: NOW
    )
    with pytest.raises(AssertionError, match="real alert"):
        r("morning", now=True)


def test_gate_failure_and_another_problem_are_two_alerts(paths):
    def claude(cmd, **kw):
        (paths.reports / "2026-10-30-evening.txt").write_text(
            "Problemy: HUMANIZER_ERROR [strip-watermarks] rc=2\nProblemy: pusty profil celu\n"
        )
        return subprocess.CompletedProcess(cmd, 0)

    alerts = {}
    r = runner(paths, FakeRun(paths, claude), notify_error=lambda *a, **kw: alerts.update({a[1]: a[3]}) or True)
    assert r("evening", now=True) == 0
    assert set(alerts) == {"strip-watermarks", "session-problems"}
    assert "pusty profil" not in alerts["strip-watermarks"] and "pusty profil" in alerts["session-problems"]


def test_owner_only_mark_counts_even_when_the_report_is_silent(paths):
    def claude(cmd, **kw):
        (paths.reports / "2026-10-30-evening.txt").write_text("Slot evening\n")
        paths.owner_verification.write_text("app\n")
        return subprocess.CompletedProcess(cmd, 0)

    assert runner(paths, FakeRun(paths, claude))("evening", now=True) == CHECKPOINT_RC


@pytest.mark.parametrize("fresh", [True, False])
def test_owner_is_asked_only_for_this_sessions_owner_only_verification(paths, fresh):
    paths.owner_verification.write_text("left by an earlier session\n")

    def claude(cmd, **kw):
        (paths.reports / "2026-10-30-morning.txt").write_text("CHECKPOINT: weryfikacja\n")
        if fresh:
            paths.owner_verification.write_text("app\n")
        return subprocess.CompletedProcess(cmd, 0)

    alerts = []
    r = runner(paths, FakeRun(paths, claude), notify_error=lambda *a, **kw: alerts.append((a[1], kw)) or True)
    assert r("morning", now=True) == CHECKPOINT_RC
    assert alerts == [("owner-verification" if fresh else "session-checkpoint", {"needs_owner": fresh})]


@pytest.mark.parametrize(
    ("rc", "report", "key"),
    [
        (TIMEOUT_RC, "Slot", "session-timeout"),
        (127, "Slot", "session-no-cli"),
        (1, "Slot", "session-failed"),
        (0, None, "session-no-report"),
        (0, "HUMANIZER_ERROR x", "humanizer"),
        (0, "Problemy: HUMANIZER_ERROR [copywriting-skill] x", "copywriting-skill"),
        (0, "Problemy: x", "session-problems"),
    ],
)
def test_each_kind_of_problem_has_its_own_key(paths, rc, report, key):
    def claude(cmd, **kw):
        if report:
            (paths.reports / "2026-10-30-evening.txt").write_text(report + "\n")
        return subprocess.CompletedProcess(cmd, rc)

    keys = []
    runner(paths, FakeRun(paths, claude), notify_error=lambda *a, **kw: keys.append(a[1]) or True)("evening", now=True)
    assert keys == [key]


def test_alert_quotes_only_this_runs_log(paths):
    paths.logs.mkdir(parents=True)
    (paths.logs / "2026-10-30-morning.log").write_text("OLD RUN LINE\n")
    alerts = []
    fake = FakeRun(paths)
    runner(paths, fake, notify_error=lambda c, k, t, d, **kw: alerts.append(d) or True)("morning", now=True)
    assert "=== end exit=0" in alerts[0] and "OLD RUN LINE" not in alerts[0]
    assert "OLD RUN LINE" not in (paths.reports / "2026-10-30-morning.txt").read_text()


def test_agent_env_drops_api_overrides_and_nested_session_marker(tmp_path):
    from linkedin_agent.runner import agent_env

    env = agent_env({"ANTHROPIC_API_KEY": "x", "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": str(tmp_path), "PATH": "/bin"})
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDECODE" not in env
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path)
