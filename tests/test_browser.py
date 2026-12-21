import socket
from pathlib import Path

import pytest

from linkedin_agent import browser, doctor
from linkedin_agent.settings import ConfigError, load_config, parse_config


def test_select_all_shortcut_is_os_aware():
    assert browser.select_all_shortcut("linux") == "Control+a"
    assert browser.select_all_shortcut("darwin") == "Meta+a"


def test_validate_proxy_server_accepts_socks5_and_rejects_empty():
    assert browser.validate_proxy_server("socks5://127.0.0.1:1080") == ("127.0.0.1", 1080)
    assert browser.validate_proxy_server("socks5h://127.0.0.1:1080") == ("127.0.0.1", 1080)
    with pytest.raises(browser.BrowserError, match="empty"):
        browser.validate_proxy_server("")
    with pytest.raises(browser.BrowserError, match="Unsupported proxy scheme"):
        browser.validate_proxy_server("ftp://127.0.0.1:1080")
    with pytest.raises(browser.BrowserError, match="host and port"):
        browser.validate_proxy_server("socks5://127.0.0.1")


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
            "https://www.linkedin.com/feed/",
            "(5) Feed | LinkedIn",
            "Mateusz Pilecki\nCEO MKM Labs\nStart a post",
        )
        is None
    )


def test_check_proxy_reachable_live_socket():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        ok, detail = browser.check_proxy_reachable(f"socks5://127.0.0.1:{port}", timeout=1.0)
        assert ok is True
        assert str(port) in detail
    ok_closed, _ = browser.check_proxy_reachable(f"socks5://127.0.0.1:{port}", timeout=0.5)
    assert ok_closed is False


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
