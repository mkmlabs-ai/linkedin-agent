"""Environment check used by `bin/li doctor` and the setup wizard."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from . import browser, scheduler
from .proof import load_proof_cards
from .settings import ConfigError, Paths, find_cli, load_config
from .targets import load_targets


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


def _version(cmd: str) -> str:
    try:
        out = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else ""


def _is_template(paths: Paths, name: str, template: str) -> bool:
    target, source = paths.data / name, paths.templates / template
    if not target.exists():
        return True
    text = target.read_text(encoding="utf-8").strip()
    return not text or (source.exists() and text == source.read_text(encoding="utf-8").strip())


def run_checks(paths: Paths) -> list[Check]:
    if sys.platform == "darwin":
        platform_check = Check("platform", True, "darwin (launchd)")
    elif sys.platform.startswith("linux"):
        sd_ok, sd_detail = scheduler.systemd_available()
        platform_check = Check(
            "platform",
            sd_ok,
            f"linux ({sd_detail})",
            "Enable systemd user session (loginctl enable-linger $USER) for scheduled timers.",
        )
    else:
        platform_check = Check(
            "platform",
            False,
            sys.platform,
            "Scheduling needs Linux (systemd --user) or macOS (launchd).",
        )

    checks = [
        Check(
            "python",
            sys.version_info >= (3, 9),
            sys.version.split()[0],
            "Install Python 3.9 or newer.",
        ),
        platform_check,
    ]

    try:
        cfg = load_config(paths)
        checks.append(
            Check(
                "config",
                True,
                f"mode={cfg.mode}, language={cfg.language}, bin={cfg.runner.claude_bin}, model={cfg.runner.model}",
            )
        )
    except ConfigError as exc:
        cfg = None
        checks.append(Check("config", False, str(exc), "Run `bin/li init`, then the setup wizard."))

    runner_bin_name = cfg.runner.claude_bin if cfg else "claude"
    runner_bin = find_cli(runner_bin_name)
    runner_detail = (
        f"{runner_bin_name}: {_version(runner_bin) or runner_bin}" if runner_bin else f"{runner_bin_name} not found"
    )
    checks.append(
        Check(
            "runner_cli",
            bool(runner_bin),
            runner_detail,
            f"Install `{runner_bin_name}` and ensure ~/.local/bin is on PATH.",
        )
    )

    if cfg:
        w = cfg.writing
        if w.humanizer_host:
            humanizer_ok = True
            humanizer_detail = f"ssh:{w.humanizer_host} {w.humanizer_bin} --engine {w.engine}"
        else:
            hp = Path(w.humanizer_bin)
            humanizer_ok = hp.exists()
            humanizer_detail = f"{hp} (--engine {w.engine})" if humanizer_ok else f"not found: {hp}"
        checks.append(
            Check(
                "humanizer",
                humanizer_ok,
                humanizer_detail,
                "Install global /usr/local/bin/humanizer or configure writing.humanizer_host.",
            )
        )

        sp = Path(w.strip_bin)
        checks.append(
            Check(
                "strip_watermarks",
                sp.exists(),
                str(sp) if sp.exists() else f"not found: {sp}",
                "Set writing.strip_bin to BRAIN/claude/skills/copywriting/scripts/strip-watermarks.py.",
            )
        )

        cp = Path(w.copywriting_skill)
        checks.append(
            Check(
                "copywriting",
                cp.exists(),
                str(cp) if cp.exists() else f"not found: {cp}",
                "Set writing.copywriting_skill to BRAIN/claude/skills/copywriting/SKILL.md.",
            )
        )

        safe_limits = (
            cfg.limits_per_session["comment"] <= 6
            and cfg.limits_per_day["comment"] <= 12
            and cfg.limits_per_day["like"] <= 30
            and cfg.limits_per_week["comment"] <= 60
        )
        checks.append(
            Check(
                "limits",
                safe_limits,
                (
                    f"comment {cfg.limits_per_session['comment']}/{cfg.limits_per_day['comment']}/"
                    f"{cfg.limits_per_week['comment']}, like {cfg.limits_per_day['like']}/day"
                ),
                "Lower limits in data/config.json to <= 6/session, 12/day, 60/week comments and <= 30 likes/day.",
            )
        )

    default_backend = "ego" if sys.platform == "darwin" else "camoufox"
    backend = cfg.effective_browser_backend(sys.platform) if cfg else default_backend
    if backend == "camoufox":
        camoufox_bin_name = cfg.browser.camoufox_bin if cfg else "camoufox-python"
        camoufox_bin = find_cli(camoufox_bin_name)
        profile_dir = cfg.browser.resolved_profile_dir if cfg else (Path.home() / ".camoufox" / "linkedin")
        profile_ok = profile_dir.exists() and (profile_dir / "cookies.sqlite").exists()
        checks.append(
            Check(
                "camoufox",
                bool(camoufox_bin and profile_ok),
                f"cli: {camoufox_bin or 'not found'}, profile: {profile_dir} ({'seeded' if profile_ok else 'missing'})",
                f"Install `{camoufox_bin_name}` and seed persistent profile at {profile_dir}.",
            )
        )
        proxy_url = cfg.browser.proxy_server if cfg else "socks5://127.0.0.1:1080"
        proxy_ok, proxy_detail = browser.check_proxy_reachable(proxy_url)
        checks.append(
            Check(
                "garaz_socks",
                proxy_ok,
                proxy_detail,
                "Ensure garaz-socks (socks5://127.0.0.1:1080) is active on dedi_mati_ovh.",
            )
        )
    else:
        ego = find_cli("ego-browser")
        app = next(
            (
                p
                for p in (Path("/Applications/ego lite.app"), Path.home() / "Applications" / "ego lite.app")
                if p.exists()
            ),
            None,
        )
        checks.append(
            Check(
                "ego_lite",
                bool(ego and app),
                f"app: {app or 'not found'}, cli: {ego or 'not found'}",
                "Install Ego Lite from https://lite.ego.app/ and finish its onboarding (it adds `ego-browser`).",
            )
        )

    for name, template in (("voice.md", "voice.example.md"), ("topics.md", "topics.example.md")):
        empty = _is_template(paths, name, template)
        checks.append(
            Check(
                name,
                not empty,
                "still the template" if empty else "filled in",
                f"Fill in data/{name} (the setup wizard does it for you).",
            )
        )

    proof_cards, proof_errors = load_proof_cards(paths)
    public_cards = [c for c in proof_cards if c.public]
    checks.append(
        Check(
            "proof.json",
            not proof_errors and len(public_cards) > 0,
            f"errors: {'; '.join(proof_errors)}"
            if proof_errors
            else f"{len(public_cards)} public cards ({len(proof_cards)} total)",
            "Add at least one verified public: true proof card in data/proof.json.",
        )
    )

    targets = load_targets(paths)
    checks.append(
        Check(
            "targets.md",
            len(targets) > 0,
            f"{len(targets)} target profiles" if targets else "no target profiles configured",
            "Fill in Tier A/B/C/D target profiles in data/targets.md.",
        )
    )

    if cfg and (sys.platform == "darwin" or sys.platform.startswith("linux")):
        loaded = scheduler.loaded(cfg)
        checks.append(
            Check(
                "schedule",
                len(loaded) == len(cfg.schedule_times),
                ", ".join(loaded) or "not installed",
                "Run `bin/li schedule on`.",
            )
        )

    checks.append(
        Check(
            "stop_file",
            not paths.stop.exists(),
            "present: sessions are paused" if paths.stop.exists() else "absent",
            "Run `bin/li resume` when you want the agent to work again.",
        )
    )
    return checks


def as_dicts(checks: list[Check]) -> list[dict]:
    return [asdict(c) for c in checks]
