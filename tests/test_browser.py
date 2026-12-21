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


def test_detect_checkpoint_ignores_passive_hidden_iframes_on_normal_post_page():
    post_url = "https://www.linkedin.com/feed/update/urn:li:share:7540701049448292352/"
    passive_frames = [
        # Real passive hidden telemetry iframe observed on logged-in LinkedIn post pages
        {
            "src": "https://li.protechts.net/index.html?app_id=PXdOjV695v&uc=scraping",
            "id": "humanThirdPartyIframe",
            "hidden": False,
            "aria_hidden": True,
            "display": "none",
            "visibility": "hidden",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 0,
            "height": 0,
            "right": 0,
            "bottom": 0,
        },
        # Real passive invisible reCAPTCHA Enterprise anchor observed on logged-in LinkedIn post pages
        {
            "src": "https://www.google.com/recaptcha/enterprise/anchor?ar=1&size=invisible&hl=pl",
            "hidden": False,
            "aria_hidden": False,
            "display": "inline",
            "visibility": "hidden",
            "opacity": 1.0,
            "hidden_ancestor": True,
            "in_dialog": False,
            "width": 0,
            "height": 0,
            "right": 0,
            "bottom": 0,
        },
        # Floating passive reCAPTCHA invisible badge (256x60, outside dialog)
        {
            "src": "https://www.google.com/recaptcha/enterprise/anchor?ar=1&size=invisible&hl=pl",
            "hidden": False,
            "aria_hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 256,
            "height": 60,
            "right": 1440,
            "bottom": 900,
        },
        # Offscreen negative-coordinate arkose/captcha preload iframe
        {
            "src": "https://client-api.arkoselabs.com/fc/gc/",
            "hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 300,
            "height": 250,
            "left": -9999,
            "top": -9999,
            "right": -9699,
            "bottom": -9749,
            "viewport_width": 1440,
            "viewport_height": 900,
        },
        # Offscreen positive-coordinate preload iframe (below/right of viewport)
        {
            "src": "https://client-api.arkoselabs.com/fc/gc/",
            "hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 300,
            "height": 250,
            "left": 2000,
            "top": 1200,
            "right": 2300,
            "bottom": 1450,
            "viewport_width": 1440,
            "viewport_height": 900,
        },
        # Zero-opacity / 1x1 tracking iframe
        {
            "src": "https://www.linkedin.com/checkpoint/challenge/pixel",
            "hidden": False,
            "aria_hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 0.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 1,
            "height": 1,
            "right": 1,
            "bottom": 1,
        },
    ]
    assert (
        browser.detect_checkpoint(
            post_url,
            "(25) Post | Feed | LinkedIn",
            "Mateusz Pilecki\nFeed detail update\nBartosz Ferenc",
            iframes=passive_frames,
        )
        is None
    )


def test_detect_checkpoint_catches_visible_blocking_challenge_iframes():
    post_url = "https://www.linkedin.com/feed/update/urn:li:share:7540701049448292352/"
    visible_cases = [
        # Interactive reCAPTCHA Enterprise challenge popup (bframe)
        {
            "src": "https://www.google.com/recaptcha/enterprise/bframe?hl=pl&v=abc",
            "hidden": False,
            "aria_hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 400,
            "height": 580,
            "right": 920,
            "bottom": 740,
        },
        # Interactive reCAPTCHA v2 checkbox (non-invisible anchor)
        {
            "src": "https://www.google.com/recaptcha/api2/anchor?ar=1&size=normal&hl=pl",
            "hidden": False,
            "aria_hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 304,
            "height": 78,
            "right": 600,
            "bottom": 400,
        },
        # Visible Arkose / FunCaptcha challenge
        {
            "src": "https://client-api.arkoselabs.com/fc/gc/",
            "hidden": False,
            "aria_hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": True,
            "width": 350,
            "height": 300,
            "right": 900,
            "bottom": 600,
        },
        # Visible Protechts security verification modal
        {
            "src": "https://li.protechts.net/index.html?app_id=PXdOjV695v",
            "hidden": False,
            "aria_hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": True,
            "width": 420,
            "height": 480,
            "right": 930,
            "bottom": 700,
        },
        # Invisible reCAPTCHA anchor forced inside an active modal dialog
        {
            "src": "https://www.google.com/recaptcha/enterprise/anchor?ar=1&size=invisible",
            "hidden": False,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": True,
            "width": 256,
            "height": 60,
            "left": 544,
            "top": 440,
            "right": 800,
            "bottom": 500,
            "viewport_width": 1440,
            "viewport_height": 900,
        },
        # Visible bframe even if marked aria-hidden="true" (ARIA does not hide visually)
        {
            "src": "https://www.google.com/recaptcha/enterprise/bframe?hl=pl&v=aria",
            "hidden": False,
            "aria_hidden": True,
            "display": "block",
            "visibility": "visible",
            "opacity": 1.0,
            "hidden_ancestor": False,
            "in_dialog": False,
            "width": 400,
            "height": 580,
            "left": 520,
            "top": 160,
            "right": 920,
            "bottom": 740,
            "viewport_width": 1440,
            "viewport_height": 900,
        },
    ]
    for frame in visible_cases:
        reason = browser.detect_checkpoint(
            post_url,
            "Post | LinkedIn",
            "Mateusz Pilecki",
            iframes=[frame],
        )
        assert reason is not None, f"Expected checkpoint for visible frame: {frame['src']}"
        assert "Visible challenge/CAPTCHA iframe detected" in reason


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
