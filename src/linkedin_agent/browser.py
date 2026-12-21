"""Native Linux Camoufox browser backend for LinkedIn on dedi_mati_ovh.

Guarantees:
- Persistent profile at ``~/.camoufox/linkedin`` (configurable in ``browser.profile_dir``)
  guarded by a non-blocking ``fcntl.flock`` lock so concurrent runs never corrupt the profile.
- Explicit SOCKS5 egress via ``garaz-socks`` (``socks5://127.0.0.1:1080``) so the OVH IP
  never touches LinkedIn.
- IPv4-only DNS preference (``network.dns.disableIPv6: True``, ``network.proxy.socks_remote_dns: False``,
  ``network.http.http3.enabled: False``) so Firefox resolves IPv4 A records before sending them through
  the IPv4-only garage SSH SOCKS5 tunnel, preventing 45s IPv6 connection timeouts.
- Linux keyboard shortcuts (``Control+a`` instead of macOS ``Meta+a``).
- Stable Linux Firefox fingerprint persisted at ``<profile_dir>/.camoufox-fingerprint.json``
  (``os="linux"``, ``window=(1440, 900)``, ``canvas_noise=False``) so LinkedIn never sees
  random OS/GPU fingerprint rotation across sessions (which triggers session revocation).
- Checkpoint / CAPTCHA / soft-warning detection: NEVER bypasses security gates.
- Clean context teardown so zero orphan Firefox processes remain.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import random
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .settings import Config, Paths, find_cli

CAMOUFOX_FIREFOX_PREFS: dict[str, Any] = {
    "network.dns.disableIPv6": True,
    "network.proxy.socks_remote_dns": False,
    "network.http.http3.enabled": False,
}

CHECKPOINT_URL_MARKERS = (
    "/checkpoint/",
    "/authwall",
    "/login",
    "/uas/login",
    "/challenge/",
)

CHECKPOINT_TEXT_MARKERS = (
    "verify it's you",
    "security verification",
    "let's do a quick security check",
    "zweryfikuj swoją tożsamość",
    "potwierdź, że to ty",
    "you're commenting too fast",
    "this action is restricted",
    "unusual activity",
    "sign in to linkedin",
    "zaloguj się na linkedin",
)

ALLOWED_PROXY_SCHEMES = ("socks5", "socks5h", "http", "https")


class BrowserError(RuntimeError):
    """Raised when Camoufox or proxy preconditions fail."""


class CheckpointDetected(BrowserError):
    """Raised when LinkedIn shows a login wall, CAPTCHA, checkpoint, or soft warning."""


def select_all_shortcut(platform: str | None = None) -> str:
    """Return the OS-appropriate select-all key chord (Control+a on Linux, Meta+a on macOS)."""
    plat = platform or sys.platform
    return "Meta+a" if plat == "darwin" else "Control+a"


def validate_proxy_server(proxy_server: str) -> tuple[str, int]:
    """Validate proxy URL and return ``(host, port)``. Rejects empty or non-proxy URLs."""
    raw = (proxy_server or "").strip()
    if not raw:
        raise BrowserError("browser.proxy_server is empty; refusing to launch Camoufox without garaz-socks proxy")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ALLOWED_PROXY_SCHEMES:
        raise BrowserError(f"Unsupported proxy scheme in {raw!r}; expected one of {ALLOWED_PROXY_SCHEMES}")
    if not parts.hostname or parts.port is None:
        raise BrowserError(f"Proxy URL must include host and port, got {raw!r}")
    return parts.hostname, parts.port


def check_proxy_reachable(proxy_server: str, timeout: float = 2.0) -> tuple[bool, str]:
    """Verify the configured proxy (default garaz-socks 127.0.0.1:1080) accepts TCP connections."""
    try:
        host, port = validate_proxy_server(proxy_server)
    except BrowserError as exc:
        return False, str(exc)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"{proxy_server} reachable"
    except OSError as exc:
        return False, f"{proxy_server} unreachable: {exc}"


def lock_path_for(profile_dir: Path) -> Path:
    """Return the sibling flock file for ``profile_dir`` (e.g. ``~/.camoufox/.linkedin.lock``)."""
    resolved = profile_dir.expanduser()
    return resolved.parent / f".{resolved.name}.lock"


@contextmanager
def profile_lock(profile_dir: Path) -> Iterator[Path]:
    """Acquire an exclusive non-blocking flock for the Camoufox persistent profile."""
    lpath = lock_path_for(profile_dir)
    lpath.parent.mkdir(parents=True, exist_ok=True)
    with lpath.open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BrowserError(f"Camoufox profile is already locked by another process ({lpath})") from exc
        try:
            yield lpath
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def detect_checkpoint(url: str, title: str, body_text: str) -> str | None:
    """Return a human-readable checkpoint/soft-warning reason if detected, else None."""
    low_url = (url or "").lower()
    for marker in CHECKPOINT_URL_MARKERS:
        if marker in low_url:
            return f"URL matched security/login gate ({marker}): {url}"
    combined = f"{title or ''}\n{(body_text or '')[:1500]}".lower()
    for marker in CHECKPOINT_TEXT_MARKERS:
        if marker in combined:
            return f"Page text matched checkpoint/soft-warning ({marker})"
    return None


def fingerprint_path_for(profile_dir: Path) -> Path:
    """Return the persisted Camoufox fingerprint path inside ``profile_dir``."""
    return profile_dir.expanduser() / ".camoufox-fingerprint.json"


def load_or_create_fingerprint(profile_dir: Path) -> dict[str, Any] | None:
    """Load a persisted Linux Firefox fingerprint or generate and save one once.

    Pinning the fingerprint prevents Camoufox from rotating OS/GPU/UA across launches,
    which otherwise causes LinkedIn to invalidate the session cookie.
    """
    fp_path = fingerprint_path_for(profile_dir)
    if fp_path.exists():
        try:
            data = json.loads(fp_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return data
        except (OSError, json.JSONDecodeError):
            pass
    try:
        from camoufox.fingerprints import generate_fingerprint
    except ImportError:
        return None
    fp = generate_fingerprint(os="linux", window=(1440, 900))
    fp_path.parent.mkdir(parents=True, exist_ok=True)
    fp_path.write_text(json.dumps(fp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return fp


def build_camoufox_kwargs(cfg: Config) -> dict[str, Any]:
    """Build validated keyword arguments for ``camoufox.sync_api.Camoufox``."""
    validate_proxy_server(cfg.browser.proxy_server)
    profile_dir = cfg.browser.resolved_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    # Playwright expects socks5:// (not socks5h://); IPv4-only DNS avoids dead IPv6 channels.
    proxy_url = cfg.browser.proxy_server.replace("socks5h://", "socks5://", 1)
    kwargs: dict[str, Any] = {
        "persistent_context": True,
        "user_data_dir": str(profile_dir),
        "headless": cfg.browser.headless,
        "os": "linux",
        "window": (1440, 900),
        "canvas_noise": False,
        "humanize": True,
        "geoip": True,
        "locale": cfg.browser.locale,
        "proxy": {"server": proxy_url},
        "firefox_user_prefs": dict(CAMOUFOX_FIREFOX_PREFS),
        "i_know_what_im_doing": True,
    }
    fp = load_or_create_fingerprint(profile_dir)
    if fp is not None:
        kwargs["fingerprint"] = fp
    return kwargs


def camoufox_importable() -> bool:
    try:
        import camoufox.sync_api  # noqa: F401
    except ImportError:
        return False
    return True


def reexec_under_camoufox(cfg: Config, paths: Paths, argv: list[str]) -> int:
    """Run ``bin/li browser ...`` under ``camoufox-python`` when called from system Python."""
    camoufox_bin = find_cli(cfg.browser.camoufox_bin)
    if not camoufox_bin:
        raise BrowserError(
            f"{cfg.browser.camoufox_bin!r} not found on PATH; install Camoufox venv or set browser.camoufox_bin"
        )
    # Invoke the current code checkout's bin/li (even when LINKEDIN_AGENT_HOME points elsewhere for data/).
    cli_path = Path(__file__).resolve().parents[2] / "bin" / "li"
    if not cli_path.exists():
        cli_path = paths.root / "bin" / "li"
    cmd = [camoufox_bin, str(cli_path), "browser", *argv]
    res = subprocess.run(cmd, check=False)
    return res.returncode


@contextmanager
def camoufox_session(cfg: Config) -> Iterator[tuple[Any, Any]]:
    """Open a locked, proxy-enforced Camoufox persistent context and close it cleanly on exit."""
    ok, detail = check_proxy_reachable(cfg.browser.proxy_server)
    if not ok:
        raise BrowserError(f"Proxy preflight failed: {detail}")
    try:
        from camoufox.sync_api import Camoufox
    except ImportError as exc:
        raise BrowserError(
            "camoufox Python package is not installed in this interpreter; run via camoufox-python"
        ) from exc

    kwargs = build_camoufox_kwargs(cfg)
    with profile_lock(cfg.browser.resolved_profile_dir), Camoufox(**kwargs) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        yield ctx, page


def _ensure_no_checkpoint(page: Any) -> None:
    body_text = ""
    with contextlib.suppress(Exception):
        body_text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 1500)")
    reason = detect_checkpoint(page.url, page.title(), body_text)
    if reason:
        raise CheckpointDetected(reason)


def _typing_delay(cfg: Config) -> int:
    return random.randint(int(cfg.typing_delay_ms.min), int(cfg.typing_delay_ms.max))


def _clear_active_editor(page: Any) -> None:
    page.keyboard.press(select_all_shortcut())
    page.keyboard.press("Backspace")


def _goto_with_retry(page: Any, url: str, *, timeout: int = 45000, attempts: int = 2) -> None:
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except Exception as exc:
            last_exc = exc
            if attempt + 1 >= attempts:
                raise
            page.wait_for_timeout(1500)
    if last_exc:
        raise last_exc


def check_ip(cfg: Config) -> dict[str, Any]:
    """Verify exit IP through Camoufox + garaz-socks."""
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, "https://api.ipify.org?format=json", timeout=25000)
        raw = page.locator("body").inner_text().strip()
        try:
            ip = json.loads(raw).get("ip", raw)
        except json.JSONDecodeError:
            ip = raw
        return {
            "ip": ip,
            "proxy": cfg.browser.proxy_server,
            "profile_dir": str(cfg.browser.resolved_profile_dir),
        }


def check_session(cfg: Config) -> dict[str, Any]:
    """Verify authenticated LinkedIn session in ~/.camoufox/linkedin."""
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, "https://www.linkedin.com/feed/", timeout=45000)
        page.wait_for_timeout(4000)
        _ensure_no_checkpoint(page)
        info = page.evaluate(
            """() => {
            const meImg = document.querySelector('img.global-nav__me-photo, img[alt*="Mateusz"]');
            const profileLink = document.querySelector('a[href*="/in/"]');
            const posts = document.querySelectorAll(
                'div[role="listitem"][componentkey*="update-card"], [data-urn*="urn:li:activity"]'
            );
            const startPost = document.querySelector(
                'button.share-box-feed-entry__trigger, button, [role="button"]'
            );
            const hasStartPost = Array.from(document.querySelectorAll('button, [role="button"]')).some(el => {
                const t = (el.innerText || '').trim();
                return t === 'Start a post' || t === 'Zacznij publikację';
            });
            return {
                profile_name: meImg ? meImg.getAttribute('alt') : null,
                profile_url: profileLink ? profileLink.getAttribute('href') : null,
                feed_items: posts.length,
                start_post_visible: hasStartPost || !!startPost,
            };
        }"""
        )
        return {
            "logged_in": True,
            "url": page.url,
            "title": page.title(),
            **info,
        }


_EXTRACT_POSTS_JS = """(limit) => {
    const raw = Array.from(document.querySelectorAll(
        'div[role="listitem"][componentkey*="update-card"], [data-urn*="urn:li:activity"], div[role="listitem"]'
    ));
    const seen = new Set();
    const out = [];
    for (const el of raw) {
        if (seen.has(el)) continue;
        seen.add(el);
        const text = (el.innerText || '').trim();
        if (text.length < 40) continue;
        const commentBtn = el.querySelector('button[aria-label*="Comment"], button[aria-label*="Skomentuj"]');
        const reactBtn = el.querySelector(
            'button[aria-label*="Reaction"], button[aria-label*="Reaguj"], ' +
            'button[aria-label*="Poleć"], button[aria-label*="Like"]'
        );
        if (!commentBtn && !reactBtn) continue;
        const links = Array.from(el.querySelectorAll('a[href]')).map(a => a.getAttribute('href') || '');
        const actLink = links.find(
            h => h.includes('/feed/update/') || h.includes('/posts/') || h.includes('urn:li:activity')
        );
        const profileLink = links.find(h => h.includes('/in/') || h.includes('/company/'));
        const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
        const author = lines.find(l => l !== 'Feed post' && !l.endsWith('likes this') && !l.endsWith('lubi to')) || '';
        out.push({
            author: author.slice(0, 100),
            profile_url: profileLink || null,
            post_url: actLink || null,
            urn: el.getAttribute('data-urn') || el.getAttribute('componentkey') || null,
            has_comment_btn: !!commentBtn,
            has_react_btn: !!reactBtn,
            react_aria: reactBtn ? reactBtn.getAttribute('aria-label') : null,
            text: text.slice(0, 1200),
        });
        if (out.length >= limit) break;
    }
    return out;
}"""


def extract_feed(cfg: Config, limit: int = 10) -> list[dict[str, Any]]:
    """Read recent posts from the home feed."""
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, "https://www.linkedin.com/feed/", timeout=45000)
        page.wait_for_timeout(4000)
        _ensure_no_checkpoint(page)
        page.mouse.wheel(0, 1200)
        page.wait_for_timeout(1500)
        return page.evaluate(_EXTRACT_POSTS_JS, limit)


def extract_notifications(cfg: Config, limit: int = 15) -> list[dict[str, Any]]:
    """Read recent notifications from https://www.linkedin.com/notifications/."""
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, "https://www.linkedin.com/notifications/", timeout=45000)
        page.wait_for_timeout(4500)
        _ensure_no_checkpoint(page)
        return page.evaluate(
            """(limit) => {
            const main = document.querySelector('main') || document.body;
            const candidates = Array.from(main.querySelectorAll('article, section, div[role="listitem"], div'));
            const out = [];
            const seenText = new Set();
            for (const el of candidates) {
                const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                if (txt.length < 25 || txt.length > 450) continue;
                if (el.querySelectorAll('div').length > 14) continue;
                if (seenText.has(txt)) continue;
                const re = new RegExp(
                    '(commented|replied|reacted|mentioned|skomentował|odpowiedział|' +
                    'zareagował|wspomniał|likes|lubi|posted|opublikował)',
                    'i'
                );
                if (!re.test(txt)) {
                    continue;
                }
                seenText.add(txt);
                const link = el.querySelector('a[href*="/feed/update/"], a[href*="/posts/"], a[href*="/in/"]');
                out.push({
                    text: txt,
                    url: link ? link.getAttribute('href') : null,
                });
                if (out.length >= limit) break;
            }
            return out;
        }""",
            limit,
        )


def extract_activity(cfg: Config, profile_url: str, limit: int = 10) -> list[dict[str, Any]]:
    """Read recent posts from a LinkedIn profile's activity page."""
    base = profile_url.rstrip("/")
    target = base if "/recent-activity" in base else f"{base}/recent-activity/all/"
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, target, timeout=45000)
        page.wait_for_timeout(4000)
        _ensure_no_checkpoint(page)
        return page.evaluate(_EXTRACT_POSTS_JS, limit)


def search_posts(cfg: Config, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search recent LinkedIn posts for ``query`` sorted by date_posted."""
    url = f"https://www.linkedin.com/search/results/content/?keywords={quote(query)}&sortBy=%22date_posted%22"
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, url, timeout=45000)
        page.wait_for_timeout(4500)
        _ensure_no_checkpoint(page)
        return page.evaluate(_EXTRACT_POSTS_JS, limit)


def probe_composer(cfg: Config, post_url: str | None = None) -> dict[str, Any]:
    """Safe live dry-run: open comment composer, type char-by-char, clear with Control+a, never submit."""
    target = post_url or "https://www.linkedin.com/feed/"
    sample = "Test kompozytora Camoufox"
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, target, timeout=45000)
        page.wait_for_timeout(4000)
        _ensure_no_checkpoint(page)

        start_btn = page.locator(
            "button:has-text('Start a post'), button:has-text('Zacznij publikację'), "
            "[role='button']:has-text('Start a post'), [role='button']:has-text('Zacznij publikację')"
        ).first
        start_visible = False
        with contextlib.suppress(Exception):
            start_visible = start_btn.is_visible()

        comment_btn = page.locator('button[aria-label="Comment"], button[aria-label="Skomentuj"]').first
        comment_btn.scroll_into_view_if_needed()
        comment_btn.click()
        page.wait_for_timeout(1500)

        editor = page.locator(
            "div[role='textbox'][contenteditable='true'], div.ql-editor[contenteditable='true']"
        ).first
        editor.wait_for(state="visible", timeout=10000)
        editor.click()
        page.keyboard.type(sample, delay=_typing_delay(cfg))
        typed = editor.inner_text().strip()
        _clear_active_editor(page)
        after_clear = editor.inner_text().strip()

        return {
            "url": page.url,
            "start_post_visible": start_visible,
            "comment_editor_visible": True,
            "typed_matches": typed == sample,
            "cleared_with_shortcut": select_all_shortcut(),
            "after_clear_empty": after_clear == "",
            "submitted": False,
        }


def react_to_post(cfg: Config, url: str, *, dry: bool = True) -> dict[str, Any]:
    """React (Like) to a LinkedIn post if not already reacted."""
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, url, timeout=45000)
        page.wait_for_timeout(3500)
        _ensure_no_checkpoint(page)
        btn = page.locator(
            'button[aria-label*="Reaction button state: no reaction"], '
            'button[aria-label*="Poleć"], button[aria-label="Like"]'
        ).first
        btn.wait_for(state="visible", timeout=10000)
        aria = btn.get_attribute("aria-label") or ""
        if not dry:
            btn.scroll_into_view_if_needed()
            btn.click()
            page.wait_for_timeout(1200)
            _ensure_no_checkpoint(page)
        return {"url": page.url, "aria": aria, "dry": dry, "clicked": not dry}


def comment_on_post(cfg: Config, url: str, text_file: Path, *, dry: bool = True) -> dict[str, Any]:
    """Type a finalized comment on ``url`` character-by-character; submit only when ``dry=False``."""
    text = text_file.read_text(encoding="utf-8").strip()
    if not text:
        raise BrowserError(f"Comment text file is empty: {text_file}")
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, url, timeout=45000)
        page.wait_for_timeout(3500)
        _ensure_no_checkpoint(page)
        btn = page.locator('button[aria-label="Comment"], button[aria-label="Skomentuj"]').first
        btn.scroll_into_view_if_needed()
        btn.click()
        page.wait_for_timeout(1500)
        editor = page.locator(
            "div[role='textbox'][contenteditable='true'], div.ql-editor[contenteditable='true']"
        ).first
        editor.wait_for(state="visible", timeout=10000)
        editor.click()
        page.keyboard.type(text, delay=_typing_delay(cfg))
        if dry:
            _clear_active_editor(page)
            return {"url": page.url, "dry": True, "submitted": False, "chars": len(text)}
        submit = page.locator(
            "button.comments-comment-box__submit-button, "
            "button:has-text('Comment'):not([aria-label='Comment']), "
            "button:has-text('Skomentuj'):not([aria-label='Skomentuj'])"
        ).first
        submit.wait_for(state="visible", timeout=10000)
        submit.click()
        page.wait_for_timeout(2500)
        _ensure_no_checkpoint(page)
        return {"url": page.url, "dry": False, "submitted": True, "chars": len(text)}


def publish_post(cfg: Config, text_file: Path, *, dry: bool = True) -> dict[str, Any]:
    """Open 'Start a post', type finalized text char-by-char; submit only when ``dry=False``."""
    text = text_file.read_text(encoding="utf-8").strip()
    if not text:
        raise BrowserError(f"Post text file is empty: {text_file}")
    with camoufox_session(cfg) as (_, page):
        _goto_with_retry(page, "https://www.linkedin.com/feed/", timeout=45000)
        page.wait_for_timeout(4000)
        _ensure_no_checkpoint(page)
        start_btn = page.locator(
            "button:has-text('Start a post'), button:has-text('Zacznij publikację'), "
            "[role='button']:has-text('Start a post'), [role='button']:has-text('Zacznij publikację')"
        ).first
        start_btn.click()
        page.wait_for_timeout(2000)
        editor = page.locator(
            "div[role='textbox'][contenteditable='true'], div.ql-editor[contenteditable='true']"
        ).first
        editor.wait_for(state="visible", timeout=10000)
        editor.click()
        page.keyboard.type(text, delay=_typing_delay(cfg))
        if dry:
            _clear_active_editor(page)
            page.keyboard.press("Escape")
            return {"url": page.url, "dry": True, "submitted": False, "chars": len(text)}
        submit = page.locator("button:has-text('Post'), button:has-text('Opublikuj')").first
        submit.wait_for(state="visible", timeout=10000)
        submit.click()
        page.wait_for_timeout(3500)
        _ensure_no_checkpoint(page)
        return {"url": page.url, "dry": False, "submitted": True, "chars": len(text)}
