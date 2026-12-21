import socket
from pathlib import Path

import pytest

from linkedin_agent import browser, doctor
from linkedin_agent.settings import ConfigError, load_config, parse_config


def test_select_all_shortcut_is_os_aware():
    assert browser.select_all_shortcut("linux") == "Control+a"
    assert browser.select_all_shortcut("darwin") == "Meta+a"


def test_validate_proxy_server_enforces_garaz_socks_only():
    assert browser.validate_proxy_server("socks5://127.0.0.1:1080") == ("127.0.0.1", 1080)
    assert browser.validate_proxy_server("socks5h://127.0.0.1:1080") == ("127.0.0.1", 1080)
    assert browser.validate_proxy_server("socks5://localhost:1080") == ("localhost", 1080)
    with pytest.raises(browser.BrowserError, match="empty"):
        browser.validate_proxy_server("")
    with pytest.raises(browser.BrowserError, match="Unsupported proxy scheme"):
        browser.validate_proxy_server("http://127.0.0.1:1080")
    with pytest.raises(browser.BrowserError, match="host and port"):
        browser.validate_proxy_server("socks5://127.0.0.1")
    with pytest.raises(browser.BrowserError, match="Unapproved proxy endpoint"):
        browser.validate_proxy_server("socks5://127.0.0.1:9050")
    with pytest.raises(browser.BrowserError, match="Unapproved proxy endpoint"):
        browser.validate_proxy_server("socks5://10.0.0.5:1080")


def test_build_camoufox_kwargs_enforces_proxy_and_ipv4_prefs(tmp_path):
    profile = tmp_path / "linkedin"
    cfg = parse_config(
        {
            "browser": {
                "backend": "camoufox",
                "profile_dir": str(profile),
                "proxy_server": "socks5h://127.0.0.1:1080",
                "locale": "pl-PL",
                "headless": True,
            }
        }
    )
    kw = browser.build_camoufox_kwargs(cfg)
    assert kw["persistent_context"] is True
    assert kw["user_data_dir"] == str(profile)
    assert kw["proxy"] == {"server": "socks5://127.0.0.1:1080"}
    assert kw["firefox_user_prefs"]["network.dns.disableIPv6"] is True
    assert kw["firefox_user_prefs"]["network.proxy.socks_remote_dns"] is False
    assert kw["firefox_user_prefs"]["network.http.http3.enabled"] is False
    assert kw["os"] == "linux"
    assert kw["window"] == (1440, 900)
    assert kw["canvas_noise"] is False
    assert kw["humanize"] is True
    assert kw["geoip"] is True
    assert profile.exists()


def test_load_or_create_fingerprint_reuses_persisted_file(tmp_path):
    profile = tmp_path / "linkedin"
    profile.mkdir()
    fp_file = browser.fingerprint_path_for(profile)
    fp_file.write_text('{"navigator": {"userAgent": "Mozilla/5.0 Linux"}}\n', encoding="utf-8")
    loaded = browser.load_or_create_fingerprint(profile)
    assert loaded == {"navigator": {"userAgent": "Mozilla/5.0 Linux"}}


def test_profile_lock_prevents_concurrent_access_and_releases(tmp_path):
    profile = tmp_path / "linkedin"
    with browser.profile_lock(profile) as lpath:
        assert lpath == tmp_path / ".linkedin.lock"
        with pytest.raises(browser.BrowserError, match="already locked"), browser.profile_lock(profile):
            pass
    # Re-acquiring after clean exit must succeed.
    with browser.profile_lock(profile):
        pass


def test_detect_checkpoint_catches_security_gates_and_ignores_normal_feed():
    assert browser.detect_checkpoint("https://www.linkedin.com/checkpoint/challenge/123", "LinkedIn", "") is not None
    assert browser.detect_checkpoint("https://www.linkedin.com/login", "Sign In", "") is not None
    assert (
        browser.detect_checkpoint("https://www.linkedin.com/feed/", "Feed", "Please verify it's you to continue")
        is not None
    )
    assert browser.detect_checkpoint("https://www.linkedin.com/feed/", "Feed", "You're commenting too fast") is not None
    assert (
        browser.detect_checkpoint(
            "https://www.linkedin.com/feed/", "Feed", "normal feed", alert_text="This action is restricted"
        )
        is not None
    )
    assert (
        browser.detect_checkpoint("https://www.linkedin.com/feed/", "Feed", "normal", has_challenge_frame=True)
        is not None
    )
    assert (
        browser.detect_checkpoint(
            "https://www.linkedin.com/feed/",
            "(5) Feed | LinkedIn",
            "Mateusz Pilecki\nCEO MKM Labs\nStart a post",
        )
        is None
    )


def test_check_proxy_reachable_rejects_unapproved_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        ok, detail = browser.check_proxy_reachable(f"socks5://127.0.0.1:{port}", timeout=1.0)
        assert ok is False
        assert "Unapproved proxy endpoint" in detail


def test_reexec_under_camoufox_prevents_infinite_recursion(paths, monkeypatch):
    cfg = load_config(paths)
    monkeypatch.setenv(browser.REEXEC_ENV_VAR, "1")
    with pytest.raises(browser.BrowserError, match="could not be imported"):
        browser.reexec_under_camoufox(cfg, paths, ["check-ip"])


def test_cli_browser_enforces_textgate_stop_and_intent(paths, tmp_path, write_config, monkeypatch):
    from linkedin_agent.cli import main

    write_config(mode="live")
    monkeypatch.setenv("LINKEDIN_AGENT_HOME", str(paths.root))
    draft = tmp_path / "ungated.txt"
    draft.write_text("Raw unhumanized comment text", encoding="utf-8")

    # 1. Ungated text file must fail with exit 2 before launching Camoufox.
    rc = main(["browser", "comment", "--url", "https://www.linkedin.com/feed/update/1", "--text-file", str(draft)])
    assert rc == 2

    # 2. Live react without pre-publish intent must fail with exit 2.
    assert main(["browser", "react", "--url", "https://www.linkedin.com/feed/update/1"]) == 2

    # 3. Live react when STOP file exists must fail with exit 2.
    paths.stop.write_text("stopped\n", encoding="utf-8")
    assert main(["browser", "react", "--url", "https://www.linkedin.com/feed/update/1"]) == 2


def test_browser_config_validation():
    cfg = parse_config({})
    assert cfg.effective_browser_backend("linux") == "camoufox"
    assert cfg.effective_browser_backend("darwin") == "ego"
    assert cfg.browser.profile_dir == "~/.camoufox/linkedin"
    assert cfg.browser.proxy_server == "socks5://127.0.0.1:1080"

    with pytest.raises(ConfigError, match=r"browser\.backend"):
        parse_config({"browser": {"backend": "chrome"}})
    with pytest.raises(ConfigError, match=r"browser\.proxy_server"):
        parse_config({"browser": {"backend": "camoufox", "proxy_server": ""}})


def test_doctor_uses_camoufox_and_systemd_on_linux(paths, tmp_path, write_config, monkeypatch):
    profile = tmp_path / "linkedin"
    profile.mkdir()
    (profile / "cookies.sqlite").write_bytes(b"sqlite")
    write_config(browser={"backend": "auto", "profile_dir": str(profile), "proxy_server": "socks5://127.0.0.1:1080"})

    monkeypatch.setattr(doctor.sys, "platform", "linux")
    monkeypatch.setattr(doctor.scheduler, "systemd_available", lambda: (True, "systemd --user (running)"))
    monkeypatch.setattr(
        doctor.scheduler,
        "loaded",
        lambda cfg: [f"{cfg.label_prefix}-{s}.timer" for s in cfg.schedule_times],
    )
    monkeypatch.setattr(doctor, "find_cli", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(doctor.browser, "check_proxy_reachable", lambda url: (True, f"{url} reachable"))

    checks = {c.name: c for c in doctor.run_checks(paths)}
    assert "macos" not in checks
    assert "ego_lite" not in checks
    assert checks["platform"].ok is True
    assert checks["camoufox"].ok is True
    assert checks["garaz_socks"].ok is True
    assert checks["schedule"].ok is True
    assert load_config(paths).browser.resolved_profile_dir == Path(profile)
