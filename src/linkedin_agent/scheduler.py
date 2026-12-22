"""Scheduled jobs: systemd --user timers on Linux, launchd LaunchAgents on macOS."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from .settings import SLOTS, Config, Paths, with_extra_bin_dirs

LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"


def label(cfg: Config, slot: str) -> str:
    return f"{cfg.label_prefix}.{slot}"


def systemd_unit_name(cfg: Config, slot: str) -> str:
    """Systemd unit stem for ``slot`` (e.g. ``com.mkmlabs.linkedin-agent-morning``)."""
    safe_prefix = cfg.label_prefix.replace(" ", "-")
    return f"{safe_prefix}-{slot}"


def _systemd_escape_value(value: str) -> str:
    """Escape a raw systemd unit-file value (specifiers `%` -> `%%`, reject newlines)."""
    if "\n" in value or "\r" in value:
        raise ValueError(f"systemd unit value cannot contain newlines: {value!r}")
    return value.replace("%", "%%")


def _systemd_quote_arg(arg: str) -> str:
    """Quote and escape one ExecStart/Environment argument for systemd syntax."""
    if "\n" in arg or "\r" in arg:
        raise ValueError(f"systemd argument cannot contain newlines: {arg!r}")
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def build_plist(paths: Paths, cfg: Config, slot: str, env_path: str) -> bytes:
    hour, minute = cfg.schedule_times[slot]
    return plistlib.dumps(
        {
            "Label": label(cfg, slot),
            "ProgramArguments": [sys.executable, str(paths.root / "bin" / "li"), "run", slot],
            "WorkingDirectory": str(paths.root),
            # launchd starts jobs with a bare PATH; keep the installer's PATH so
            # `claude`, the browser CLI and the notify command resolve.
            "EnvironmentVariables": {"PATH": with_extra_bin_dirs(env_path)},
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "StandardOutPath": str(paths.logs / f"launchd-{slot}.out"),
            "StandardErrorPath": str(paths.logs / f"launchd-{slot}.err"),
        }
    )


def build_systemd_service(paths: Paths, cfg: Config, slot: str, env_path: str) -> str:
    exec_cmd = " ".join(_systemd_quote_arg(p) for p in (sys.executable, str(paths.root / "bin" / "li"), "run", slot))
    full_path = _systemd_quote_arg(f"PATH={with_extra_bin_dirs(env_path)}")
    work_dir = _systemd_escape_value(str(paths.root))
    out_log = _systemd_escape_value(str(paths.logs / f"systemd-{slot}.out"))
    err_log = _systemd_escape_value(str(paths.logs / f"systemd-{slot}.err"))
    return (
        "[Unit]\n"
        f"Description=LinkedIn agent session ({slot})\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={work_dir}\n"
        f"Environment={full_path}\n"
        f"ExecStart={exec_cmd}\n"
        f"StandardOutput=append:{out_log}\n"
        f"StandardError=append:{err_log}\n"
    )


def build_systemd_timer(cfg: Config, slot: str) -> str:
    hour, minute = cfg.schedule_times[slot]
    unit = systemd_unit_name(cfg, slot)
    return (
        "[Unit]\n"
        f"Description=Schedule LinkedIn agent session ({slot})\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00\n"
        "Persistent=false\n"
        f"Unit={unit}.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=False)


def _use_systemd(platform: str | None = None) -> bool:
    plat = platform or sys.platform
    return plat.startswith("linux")


def systemd_available() -> tuple[bool, str]:
    """Check whether ``systemctl --user`` is available on this Linux host."""
    try:
        res = _systemctl("is-system-running")
    except OSError as exc:
        return False, f"systemctl unavailable: {exc}"
    state = (res.stdout or res.stderr).strip() or f"exit={res.returncode}"
    ok = res.returncode == 0 or state in ("running", "degraded")
    return ok, f"systemd --user ({state})"


def _is_missing_unit_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        needle in low
        for needle in ("not loaded", "does not exist", "no such file", "unit file", "not found")
    )


def uninstall(cfg: Config, agents_dir: Path | None = None) -> None:
    if _use_systemd():
        units_dir = agents_dir or SYSTEMD_USER_DIR
        for slot in SLOTS:
            unit = systemd_unit_name(cfg, slot)
            for cmd in (("disable", "--now", f"{unit}.timer"), ("stop", f"{unit}.service")):
                res = _systemctl(*cmd)
                if res.returncode != 0 and not _is_missing_unit_error(res.stderr):
                    raise RuntimeError(f"systemctl --user {' '.join(cmd)} failed: {res.stderr.strip()}")
            (units_dir / f"{unit}.timer").unlink(missing_ok=True)
            (units_dir / f"{unit}.service").unlink(missing_ok=True)
        reload_res = _systemctl("daemon-reload")
        if reload_res.returncode != 0:
            raise RuntimeError(f"systemctl --user daemon-reload failed: {reload_res.stderr.strip()}")
        return

    target_dir = agents_dir or LAUNCH_AGENTS
    domain = f"gui/{os.getuid()}"
    for slot in SLOTS:
        _launchctl("bootout", f"{domain}/{label(cfg, slot)}")
        (target_dir / f"{label(cfg, slot)}.plist").unlink(missing_ok=True)


def install(paths: Paths, cfg: Config, agents_dir: Path | None = None) -> list[str]:
    if _use_systemd():
        units_dir = agents_dir or SYSTEMD_USER_DIR
        uninstall(cfg, units_dir)
        paths.logs.mkdir(parents=True, exist_ok=True)
        units_dir.mkdir(parents=True, exist_ok=True)
        env_path = os.environ.get("PATH", "/usr/bin:/bin")
        installed: list[str] = []
        for slot in cfg.schedule_times:
            unit = systemd_unit_name(cfg, slot)
            (units_dir / f"{unit}.service").write_text(
                build_systemd_service(paths, cfg, slot, env_path), encoding="utf-8"
            )
            (units_dir / f"{unit}.timer").write_text(build_systemd_timer(cfg, slot), encoding="utf-8")
            installed.append(f"{unit}.timer")
        reload_res = _systemctl("daemon-reload")
        if reload_res.returncode != 0:
            raise RuntimeError(f"systemctl --user daemon-reload failed: {reload_res.stderr.strip()}")
        for timer in installed:
            res = _systemctl("enable", "--now", timer)
            if res.returncode != 0:
                raise RuntimeError(f"systemctl --user enable --now {timer} failed: {res.stderr.strip()}")
        return installed

    target_dir = agents_dir or LAUNCH_AGENTS
    uninstall(cfg, target_dir)
    paths.logs.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    installed = []
    for slot in cfg.schedule_times:
        plist = target_dir / f"{label(cfg, slot)}.plist"
        plist.write_bytes(build_plist(paths, cfg, slot, os.environ.get("PATH", "/usr/bin:/bin")))
        res = _launchctl("bootstrap", domain, str(plist))
        if res.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap {plist.name} failed: {res.stderr.strip()}")
        installed.append(label(cfg, slot))
    return installed


def loaded(cfg: Config) -> list[str]:
    if _use_systemd():
        res = _systemctl("list-timers", "--all", "--no-legend")
        out = res.stdout or ""
        prefix = cfg.label_prefix.replace(" ", "-")
        found: list[str] = []
        for line in out.splitlines():
            for token in line.split():
                if token.startswith(prefix) and token.endswith(".timer"):
                    found.append(token)
                    break
        return sorted(set(found))

    out = _launchctl("list").stdout
    return [line.split()[-1] for line in out.splitlines() if cfg.label_prefix in line]
