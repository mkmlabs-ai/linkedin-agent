import plistlib
import sys

from linkedin_agent import scheduler
from linkedin_agent.settings import load_config


def test_plist_runs_the_cli_with_the_configured_time(paths):
    cfg = load_config(paths)
    plist = plistlib.loads(scheduler.build_plist(paths, cfg, "midday", "/opt/bin:/usr/bin"))
    assert plist["Label"] == "com.linkedin-agent.midday"
    assert plist["ProgramArguments"] == [sys.executable, str(paths.root / "bin" / "li"), "run", "midday"]
    assert plist["StartCalendarInterval"] == {"Hour": 12, "Minute": 35}
    path = plist["EnvironmentVariables"]["PATH"].split(":")
    assert path[:2] == ["/opt/bin", "/usr/bin"]
    assert any(p.endswith("/.local/bin") for p in path)
    assert plist["WorkingDirectory"] == str(paths.root)


def test_install_and_uninstall_write_and_remove_files_macos(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler.sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(scheduler, "_launchctl", lambda *a: calls.append(a) or type("R", (), {"returncode": 0})())
    cfg = load_config(paths)
    agents = tmp_path / "LaunchAgents"
    names = scheduler.install(paths, cfg, agents)
    assert len(names) == 3 and len(list(agents.glob("*.plist"))) == 3
    assert any(c[0] == "bootstrap" for c in calls)
    scheduler.uninstall(cfg, agents)
    assert list(agents.glob("*.plist")) == []


def test_systemd_service_and_timer_format(paths):
    cfg = load_config(paths)
    svc = scheduler.build_systemd_service(paths, cfg, "midday", "/opt/bin:/usr/bin")
    tmr = scheduler.build_systemd_timer(cfg, "midday")
    assert "Type=oneshot" in svc
    assert f"WorkingDirectory={paths.root}" in svc
    assert f'"{paths.root / "bin" / "li"}" "run" "midday"' in svc
    assert "/.local/bin" in svc
    assert "OnCalendar=*-*-* 12:35:00" in tmr
    assert "Persistent=false" in tmr
    assert "Unit=com.linkedin-agent-midday.service" in tmr


def test_install_uninstall_and_loaded_systemd_linux(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler.sys, "platform", "linux")
    calls = []

    def fake_systemctl(*args):
        calls.append(args)
        if args[:1] == ("list-timers",):
            stdout = (
                "Mon 2026-12-21 12:35:00 CET 1h left n/a n/a "
                "com.linkedin-agent-midday.timer com.linkedin-agent-midday.service\n"
                "Mon 2026-12-21 18:15:00 CET 6h left n/a n/a "
                "com.linkedin-agent-evening.timer com.linkedin-agent-evening.service\n"
            )
            return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(scheduler, "_systemctl", fake_systemctl)
    cfg = load_config(paths)
    units_dir = tmp_path / "systemd-user"
    names = scheduler.install(paths, cfg, units_dir)
    assert len(names) == 3
    assert len(list(units_dir.glob("*.service"))) == 3
    assert len(list(units_dir.glob("*.timer"))) == 3
    assert ("daemon-reload",) in calls
    assert any(c[:2] == ("enable", "--now") for c in calls)

    active = scheduler.loaded(cfg)
    assert active == ["com.linkedin-agent-evening.timer", "com.linkedin-agent-midday.timer"]

    scheduler.uninstall(cfg, units_dir)
    assert list(units_dir.glob("*.service")) == []
    assert list(units_dir.glob("*.timer")) == []
    assert any(c[:1] == ("stop",) and c[1].endswith(".service") for c in calls)


def test_systemd_escapes_special_characters_in_paths(tmp_path):
    from linkedin_agent.settings import Paths, parse_config

    special_root = tmp_path / 'dir with spaces $100 %i "quoted"'
    p = Paths(special_root)
    cfg = parse_config({})
    svc = scheduler.build_systemd_service(p, cfg, "morning", "/opt/bin:/usr/bin")
    assert "$$100" in svc
    assert "%%i" in svc
    assert '\\"quoted\\"' in svc
