"""Native Linux Camoufox browser backend for LinkedIn on dedi_mati_ovh.

Guarantees:
- Persistent profile at ``~/.camoufox/linkedin`` (configurable in ``browser.profile_dir``)
  guarded by a non-blocking ``fcntl.flock`` lock so concurrent runs never corrupt the profile.
- Strict SOCKS5 egress via ``garaz-socks`` (``socks5://127.0.0.1:1080``) so the OVH IP
  never touches LinkedIn and arbitrary proxies are rejected.
- IPv4-only DNS preference (``network.dns.disableIPv6: True``, ``network.proxy.socks_remote_dns: False``,
  ``network.http.http3.enabled: False``) so Firefox resolves IPv4 A records before sending them through
  the IPv4-only garage SSH SOCKS5 tunnel, preventing 45s IPv6 connection timeouts.
- Stable Linux Firefox fingerprint atomically persisted under lock at
  ``<profile_dir>/.camoufox-fingerprint.json`` (``os="linux"``, ``window=(1440, 900)``,
  ``canvas_noise=False``) so LinkedIn never sees random OS/GPU fingerprint rotation across sessions.
- Linux keyboard shortcuts (``Control+a`` instead of macOS ``Meta+a``).
- Checkpoint / CAPTCHA / soft-warning detection across URL, title, body, alerts, dialogs,
  and challenge iframes: NEVER bypasses security gates.
- Clean context teardown so zero orphan Firefox processes remain.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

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

# LinkedIn ends a session now and then. With its own "remember me" cookie (li_rm) the login page
# then signs the profile back in by itself after about 4-6 s, without any input (11 of 11 times on 2026-12-19).
LOGIN_PAGE_PATHS = ("/login", "/uas/login")
AUTO_SIGN_IN_WAIT_MS = 25000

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

# On a checkpoint page only: verifications that need the owner's ID document, LinkedIn app or phone.
# An e-mailed code, CAPTCHA or plain login is not one of them, a repair worker looks at those first.
OWNER_ONLY_TEXT_MARKERS = (
    "government-issued id",
    "government id",
    "dokument tożsamości",
    "dokumentu tożsamości",
    "check your linkedin app",
    "open your linkedin app",
    "sprawdź aplikację linkedin",
    "otwórz aplikację linkedin",
    "code to your phone",
    "sent to your phone",
    "wiadomość sms",
)
# The page also offers a way that does not need the owner.
OTHER_WAY_TEXT_MARKERS = ("email", "e-mail", "captcha", "puzzle", "nie jesteś robotem", "not a robot")

CHALLENGE_IFRAME_SRC_MARKERS = (
    "captcha",
    "challenge",
    "arkose",
    "funcaptcha",
    "protechts",
    "checkpoint",
)

MIN_VISIBLE_CHALLENGE_DIM_PX = 30

APPROVED_PROXY_SCHEMES = ("socks5", "socks5h")
APPROVED_PROXY_HOSTS = ("127.0.0.1", "localhost")
APPROVED_PROXY_PORT = 1080
REEXEC_ENV_VAR = "LINKEDIN_AGENT_CAMOUFOX_REEXEC"


class BrowserError(RuntimeError):
    """Raised when Camoufox or proxy preconditions fail."""


class CheckpointDetected(BrowserError):
    """Raised when LinkedIn shows a login wall, CAPTCHA, checkpoint, or soft warning.

    ``owner_only``: the page asks for something only the account owner has (ID, app, phone).
    """

    def __init__(self, reason: str, *, owner_only: bool = False) -> None:
        super().__init__(reason)
        self.owner_only = owner_only


class UncertainResult(BrowserError):
    """Raised after a public click whose effect was not confirmed. Never retry it automatically."""


def select_all_shortcut(platform: str | None = None) -> str:
    """Return the OS-appropriate select-all key chord (Control+a on Linux, Meta+a on macOS)."""
    plat = platform or sys.platform
    return "Meta+a" if plat == "darwin" else "Control+a"


def validate_proxy_server(proxy_server: str) -> tuple[str, int]:
    """Validate proxy URL against the approved garaz-socks endpoint (socks5[h]://127.0.0.1:1080)."""
    raw = (proxy_server or "").strip()
    if not raw:
        raise BrowserError("browser.proxy_server is empty; refusing to launch Camoufox without garaz-socks proxy")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in APPROVED_PROXY_SCHEMES:
        raise BrowserError(
            f"Unsupported proxy scheme in {raw!r}; only {APPROVED_PROXY_SCHEMES} via garaz-socks is allowed"
        )
    if not parts.hostname or parts.port is None:
        raise BrowserError(f"Proxy URL must include host and port, got {raw!r}")
    if parts.hostname.lower() not in APPROVED_PROXY_HOSTS or parts.port != APPROVED_PROXY_PORT:
        raise BrowserError(
            f"Unapproved proxy endpoint {raw!r}; LinkedIn on Linux must exit via garaz-socks (127.0.0.1:1080)"
        )
    return parts.hostname, parts.port


def check_proxy_reachable(proxy_server: str, timeout: float = 2.0) -> tuple[bool, str]:
    """Verify the approved garaz-socks proxy accepts TCP connections."""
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


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def find_blocking_challenge_frame(frames: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the first visible, on-screen challenge/CAPTCHA iframe, ignoring passive hidden embeds.

    LinkedIn embeds hidden 0x0 telemetry/anti-scraping iframes (such as ``li.protechts.net``
    with ``display:none``/``aria-hidden="true"`` and invisible reCAPTCHA Enterprise anchors with
    ``size=invisible``/``visibility:hidden``) on normal logged-in post pages. Those must NOT be
    treated as blocking checkpoints, whereas any visible challenge iframe (reCAPTCHA ``bframe``
    or interactive checkbox, Arkose/FunCaptcha, visible Protechts/checkpoint modal) MUST stop
    the session immediately.
    """
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        low_src = str(frame.get("src") or "").lower()
        if not any(marker in low_src for marker in CHALLENGE_IFRAME_SRC_MARKERS):
            continue
        if frame.get("hidden") or frame.get("hidden_ancestor"):
            continue
        if str(frame.get("display") or "").lower() == "none":
            continue
        if str(frame.get("visibility") or "").lower() in ("hidden", "collapse"):
            continue
        if _as_float(frame.get("opacity"), 1.0) <= 0.0:
            continue
        width = _as_float(frame.get("width"), 0.0)
        height = _as_float(frame.get("height"), 0.0)
        if width < MIN_VISIBLE_CHALLENGE_DIM_PX or height < MIN_VISIBLE_CHALLENGE_DIM_PX:
            continue
        left = frame.get("left")
        top = frame.get("top")
        right = frame.get("right")
        bottom = frame.get("bottom")
        vw = frame.get("viewport_width")
        vh = frame.get("viewport_height")
        if (
            (right is not None and _as_float(right, 1.0) <= 0.0)
            or (bottom is not None and _as_float(bottom, 1.0) <= 0.0)
            or (left is not None and vw is not None and _as_float(left, 0.0) >= _as_float(vw, float("inf")))
            or (top is not None and vh is not None and _as_float(top, 0.0) >= _as_float(vh, float("inf")))
        ):
            continue
        # Passive invisible reCAPTCHA Enterprise/v2 anchor badge outside a dialog is not an
        # interactive challenge; actual interactive popups render in /bframe or non-invisible anchor.
        if (
            "recaptcha" in low_src
            and "/anchor" in low_src
            and "size=invisible" in low_src
            and not frame.get("in_dialog")
        ):
            continue
        return frame
    return None


def detect_checkpoint(
    url: str,
    title: str,
    body_text: str,
    *,
    alert_text: str = "",
    has_challenge_frame: bool = False,
    iframes: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return a human-readable checkpoint/soft-warning reason if detected, else None."""
    low_url = (url or "").lower()
    for marker in CHECKPOINT_URL_MARKERS:
        if marker in low_url:
            return f"URL matched security/login gate ({marker}): {url}"
    blocking_frame = find_blocking_challenge_frame(iframes or [])
    if blocking_frame is not None:
        src = str(blocking_frame.get("src") or "")[:120]
        return f"Visible challenge/CAPTCHA iframe detected on {url} (src={src})"
    if has_challenge_frame:
        return f"Challenge/CAPTCHA iframe detected on {url}"
    body = body_text or ""
    # Inspect head, tail, and any visible alert/dialog text so toasts below long feeds are caught.
    sampled = f"{title or ''}\n{body[:2000]}\n{body[-1500:] if len(body) > 2000 else ''}\n{alert_text or ''}".lower()
    for marker in CHECKPOINT_TEXT_MARKERS:
        if marker in sampled:
            return f"Page text matched checkpoint/soft-warning ({marker})"
    return None


def needs_the_owner(url: str, body_text: str) -> bool:
    """True when a LinkedIn checkpoint page asks for the owner's ID document, app or phone."""
    path = urlsplit(url or "").path.lower()
    text = " ".join((body_text or "").lower().split())
    return (
        ("/checkpoint/" in path or "/challenge/" in path)
        and any(m in text for m in OWNER_ONLY_TEXT_MARKERS)
        and not any(m in text for m in OTHER_WAY_TEXT_MARKERS)
    )


def fingerprint_path_for(profile_dir: Path) -> Path:
    """Return the persisted Camoufox fingerprint path inside ``profile_dir``."""
    return profile_dir.expanduser() / ".camoufox-fingerprint.json"


def load_or_create_fingerprint(profile_dir: Path) -> dict[str, Any] | None:
    """Load a persisted Linux Firefox fingerprint or atomically generate and save one once.

    Must be called while holding ``profile_lock(profile_dir)``.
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
    fd, tmp_name = tempfile.mkstemp(prefix=".camoufox-fp-", suffix=".tmp", dir=str(fp_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(fp, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, fp_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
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
    """Run ``bin/li browser ...`` once under ``camoufox-python`` when called from system Python."""
    if os.environ.get(REEXEC_ENV_VAR) == "1":
        raise BrowserError(
            f"camoufox could not be imported even after re-execing under {cfg.browser.camoufox_bin!r}; "
            "check the Camoufox Python virtualenv"
        )
    camoufox_bin = find_cli(cfg.browser.camoufox_bin)
    if not camoufox_bin:
        raise BrowserError(
            f"{cfg.browser.camoufox_bin!r} not found on PATH; install Camoufox venv or set browser.camoufox_bin"
        )
    # Invoke the current code checkout's bin/li (even when LINKEDIN_AGENT_HOME points elsewhere for data/).
    cli_path = Path(__file__).resolve().parents[2] / "bin" / "li"
    if not cli_path.exists():
        cli_path = paths.root / "bin" / "li"
    env = {**os.environ, REEXEC_ENV_VAR: "1"}
    cmd = [camoufox_bin, str(cli_path), "browser", *argv]
    res = subprocess.run(cmd, env=env, check=False)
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

    # Acquire profile_lock BEFORE building kwargs (which reads/writes .camoufox-fingerprint.json).
    with profile_lock(cfg.browser.resolved_profile_dir):
        kwargs = build_camoufox_kwargs(cfg)
        with Camoufox(**kwargs) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            yield ctx, page


def _inspect_page(page: Any) -> dict[str, Any]:
    """Body text, alert/dialog text and iframes of the current page."""
    try:
        return page.evaluate(
            """() => {
            const body = document.body ? (document.body.innerText || '') : '';
            const alerts = Array.from(
                document.querySelectorAll('[role="alert"], [role="dialog"], .artdeco-toast-item')
            ).map(el => (el.innerText || '').trim()).filter(Boolean).join('\\n');
            const frames = Array.from(document.querySelectorAll('iframe')).map(f => {
                const cs = window.getComputedStyle(f);
                const rect = f.getBoundingClientRect();
                let hiddenAncestor = false;
                let p = f.parentElement;
                while (p) {
                    const pcs = window.getComputedStyle(p);
                    if (
                        p.hidden ||
                        pcs.display === 'none' ||
                        pcs.visibility === 'hidden' ||
                        pcs.visibility === 'collapse' ||
                        parseFloat(pcs.opacity) === 0
                    ) {
                        hiddenAncestor = true;
                        break;
                    }
                    p = p.parentElement;
                }
                return {
                    src: f.getAttribute('src') || '',
                    title: f.getAttribute('title') || '',
                    id: f.id || '',
                    hidden: Boolean(f.hidden),
                    display: cs.display,
                    visibility: cs.visibility,
                    opacity: parseFloat(cs.opacity),
                    hidden_ancestor: hiddenAncestor,
                    in_dialog: Boolean(f.closest('[role="dialog"], [role="alertdialog"], .artdeco-modal')),
                    width: rect.width,
                    height: rect.height,
                    left: rect.left,
                    top: rect.top,
                    right: rect.right,
                    bottom: rect.bottom,
                    viewport_width: window.innerWidth,
                    viewport_height: window.innerHeight,
                };
            });
            return { body, alerts, frames };
        }"""
        )
    except Exception as exc:
        raise BrowserError(f"Failed to inspect page for checkpoint/alerts: {exc}") from exc


def _ensure_no_checkpoint(page: Any) -> None:
    snap = _inspect_page(page)
    reason = detect_checkpoint(
        page.url,
        page.title(),
        snap.get("body", ""),
        alert_text=snap.get("alerts", ""),
        iframes=snap.get("frames") or [],
    )
    if reason:
        raise CheckpointDetected(reason, owner_only=needs_the_owner(page.url, snap.get("body", "")))


def _typing_delay(cfg: Config) -> int:
    return random.randint(int(cfg.typing_delay_ms.min), int(cfg.typing_delay_ms.max))


def _clear_active_editor(page: Any) -> None:
    page.keyboard.press(select_all_shortcut())
    page.keyboard.press("Backspace")


def is_login_page(url: str) -> bool:
    """True for LinkedIn's plain login page, never for a checkpoint, challenge or authwall."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    return (host == "linkedin.com" or host.endswith(".linkedin.com")) and parts.path.rstrip("/") in LOGIN_PAGE_PATHS


def _wait_for_auto_sign_in(page: Any) -> None:
    """On the login page, only wait for LinkedIn's own "remember me" sign-in; never type or click.

    Closing the browser earlier interrupts that sign-in and leaves the profile logged out.
    Raises CheckpointDetected on any challenge and when the login page stays.
    """
    deadline = time.monotonic() + AUTO_SIGN_IN_WAIT_MS / 1000
    while is_login_page(page.url):
        if time.monotonic() >= deadline:
            raise CheckpointDetected(f"LinkedIn login page stayed, the profile is logged out: {page.url}")
        try:
            frames = _inspect_page(page)["frames"]
        except BrowserError:  # the page is just navigating away
            frames = []
        frame = find_blocking_challenge_frame(frames)
        if frame is not None:
            raise CheckpointDetected(f"Visible challenge/CAPTCHA iframe on the login page (src={frame['src'][:120]})")
        page.wait_for_timeout(500)
    reason = detect_checkpoint(page.url, "", "")
    if reason:
        # Read the page too: it tells whether only the owner can pass this verification.
        with contextlib.suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        body = ""
        with contextlib.suppress(BrowserError):
            body = _inspect_page(page)["body"]
        raise CheckpointDetected(reason, owner_only=needs_the_owner(page.url, body))
    with contextlib.suppress(Exception):
        page.wait_for_load_state("domcontentloaded", timeout=max(1000, (deadline - time.monotonic()) * 1000))
    page.wait_for_timeout(2500)
    _ensure_no_checkpoint(page)


def _same_destination(landed: str, requested: str) -> bool:
    a, b = urlsplit(landed), urlsplit(requested)
    query = parse_qs(a.query)
    return (
        (a.hostname or "").removeprefix("www.") == (b.hostname or "").removeprefix("www.")
        and unquote(a.path).rstrip("/") == unquote(b.path).rstrip("/")
        and all(query.get(key) == value for key, value in parse_qs(b.query).items())
    )


def _goto_with_retry(page: Any, url: str, *, timeout: int = 45000, attempts: int = 2) -> None:
    _goto(page, url, timeout=timeout, attempts=attempts)
    if not is_login_page(page.url):
        return
    _wait_for_auto_sign_in(page)
    print("NOTE: LinkedIn ended the session and signed the profile back in by itself", file=sys.stderr)
    if not _same_destination(page.url, url):
        _goto(page, url, timeout=timeout, attempts=attempts)


def _goto(page: Any, url: str, *, timeout: int, attempts: int) -> None:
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
    """Verify authenticated LinkedIn session in ~/.camoufox/linkedin using positive evidence."""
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
            const hasStartPost = Array.from(document.querySelectorAll('button, [role="button"]')).some(el => {
                const t = (el.innerText || '').trim();
                return t === 'Start a post' || t === 'Zacznij publikację';
            });
            return {
                profile_name: meImg ? meImg.getAttribute('alt') : null,
                profile_url: profileLink ? profileLink.getAttribute('href') : null,
                feed_items: posts.length,
                start_post_visible: hasStartPost,
            };
        }"""
        )
        has_identity = bool(info.get("profile_name") or (info.get("profile_url") and "/in/" in info["profile_url"]))
        has_feed_surface = bool(info.get("feed_items", 0) > 0 or info.get("start_post_visible"))
        logged_in = ("/feed" in page.url) and has_identity and has_feed_surface
        return {
            "logged_in": logged_in,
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


# Current layout first ("React Like" / "Unreact Like" toggle), older labels as fallback.
# Reaction buttons of individual comments sit inside comment articles and never count.
_REACT_SELECTORS = (
    'main button[aria-label="React Like"], main button[aria-label^="Unreact "]',
    'main button[aria-label*="Reaction button state:"], main button[aria-label="Like"], '
    'main button[aria-label="Poleć"]',
)
_NOT_IN_COMMENT = "xpath=self::*[not(ancestor::article[contains(@data-id, 'urn:li:comment')])]"
_EDITOR = "div[role='textbox'][contenteditable='true']"
_SUBMIT_CLASS = 'button[class*="comments-comment-box__submit"]'
_SUBMIT_TEXT = (
    "button:text-is('Comment'), button:text-is('Skomentuj'), button:text-is('Reply'), button:text-is('Odpowiedz')"
)
_REPLY_BUTTON = 'button[aria-label^="Reply to"], button[aria-label^="Odpowiedz"]'
_EXPAND_COMMENTS = (
    "See previous replies",
    "Load more comments",
    "Zobacz poprzednie odpowiedzi",
    "Załaduj więcej komentarzy",
)

# Every article with its own text only: nested reply articles and open editors are cut out,
# so a thread never "contains" a reply and a typed but unsent text never counts as published.
_ARTICLES_JS = """() => Array.from(document.querySelectorAll('article')).map((el, index) => {
    let text = el.innerText || '';
    for (const inner of el.querySelectorAll('article, [contenteditable="true"]')) {
        const t = inner.innerText || '';
        if (t.trim()) text = text.replace(t, () => ' ');
    }
    const lines = text.split('\\n').map(l => l.replace(/\\s+/g, ' ').trim()).filter(Boolean);
    const outer = el.parentElement ? el.parentElement.closest('article') : null;
    let depth = 1;
    for (let p = outer; p; p = p.parentElement ? p.parentElement.closest('article') : null) depth++;
    return {
        index,
        depth,
        parent: outer ? outer.getAttribute('data-id') || outer.getAttribute('data-urn') : null,
        id: el.getAttribute('data-id') || el.getAttribute('data-urn') || null,
        text: lines.join(' '),
        // LinkedIn's own marker is the line right under the author's name.
        own: /^(Premium )?• ?(You|Ty|Ja)$/.test(lines[1] || ''),
    };
})"""


def _lines(text: str) -> list[str]:
    """Non-empty lines with single spaces: the editor only renders blank lines differently."""
    clean = text.replace("\ufeff", "").replace("\u200b", "")
    return [" ".join(line.split()) for line in clean.splitlines() if line.strip()]


def _flat(text: str) -> str:
    return " ".join(_lines(text))


def _comment_number(urn: str | None) -> str:
    """``urn:li:comment:(activity:1,22)`` -> ``22``; the post part may be activity, share or ugcPost."""
    return (urn or "").rstrip(")").rpartition(",")[2] if "," in (urn or "") else ""


def _open_post(page: Any, url: str) -> None:
    _goto_with_retry(page, url, timeout=45000)
    page.wait_for_timeout(random.randint(4500, 6500))
    _ensure_no_checkpoint(page)


def _expand_comments(page: Any) -> None:
    """Open collapsed replies and further comments (best effort, read only)."""
    for label in _EXPAND_COMMENTS:
        for _ in range(3):
            btn = page.get_by_text(label).first
            try:
                if not btn.count():
                    break
                btn.click(timeout=5000)
            except Exception:
                break
            page.wait_for_timeout(1800)
    _ensure_no_checkpoint(page)


def _own_comments(page: Any, text: str | None = None) -> list[dict[str, Any]]:
    """Return the owner's published comments, optionally only those with the full ``text``."""
    wanted = _flat(text or "")
    return [
        a for a in page.evaluate(_ARTICLES_JS) if a["own"] and _comment_number(a["id"]) and wanted in _flat(a["text"])
    ]


@contextmanager
def _after_click(what: str) -> Iterator[None]:
    """After a public click every failure except a checkpoint means: outcome unknown."""
    try:
        yield
    except (CheckpointDetected, UncertainResult):
        raise
    except Exception as exc:
        raise UncertainResult(f"{what}: clicked, but the result could not be checked ({exc})") from exc


def _find_react_button(page: Any) -> tuple[Any, str, bool]:
    """Return the post's reaction button, its label and whether the owner already reacted."""
    for selector in _REACT_SELECTORS:
        btn = page.locator(selector).locator(_NOT_IN_COMMENT).first
        with contextlib.suppress(Exception):
            btn.wait_for(state="visible", timeout=8000)
            aria = btn.get_attribute("aria-label") or ""
            reacted = (
                btn.get_attribute("aria-pressed") == "true"
                or aria.startswith("Unreact ")
                or ("Reaction button state:" in aria and "no reaction" not in aria)
            )
            return btn, aria, reacted
    raise BrowserError("Reaction button of the post not found; nothing was clicked")


def react_to_post(
    cfg: Config, url: str, *, dry: bool = True, on_submit: Callable[[str], None] | None = None
) -> dict[str, Any]:
    """Like a post once and confirm the reaction after a reload."""
    with camoufox_session(cfg) as (_, page):
        _open_post(page, url)
        btn, aria, reacted = _find_react_button(page)
        if dry:
            return {"url": page.url, "aria": aria, "already_reacted": reacted, "dry": True, "clicked": False}
        if reacted:
            raise BrowserError(f"Post already has the owner's reaction ({aria}); nothing was clicked")
        btn.scroll_into_view_if_needed()
        page.wait_for_timeout(random.randint(2500, 6000))
        _ensure_no_checkpoint(page)
        if on_submit:
            on_submit(url)
        with _after_click("reaction"):
            btn.click()
            page.wait_for_timeout(2500)
            _ensure_no_checkpoint(page)
            _open_post(page, url)
            _, after, confirmed = _find_react_button(page)
            if not confirmed:
                raise UncertainResult(f"reaction: not visible after reload (button: {after!r})")
        return {"url": page.url, "aria": aria, "after": after, "dry": False, "clicked": True, "confirmed": True}


def _post_editor(page: Any) -> Any:
    """Return the post's own comment editor (never a reply editor inside a thread)."""
    editor = page.locator(f"main form {_EDITOR}").locator(_NOT_IN_COMMENT).first
    with contextlib.suppress(Exception):
        editor.wait_for(state="visible", timeout=6000)
        return editor
    # Older layout: the editor appears only after the action-bar button is clicked.
    page.locator('main button[aria-label="Comment"], main button[aria-label="Skomentuj"]').first.click(timeout=9000)
    editor.wait_for(state="visible", timeout=10000)
    return editor


def _find_thread_article(page: Any, url: str, anchor: str | None) -> dict[str, Any]:
    """Return the single comment to answer, by ``commentUrn``/``replyUrn`` in the URL or by its text."""
    query = parse_qs(urlsplit(url).query)
    urn = (query.get("replyUrn") or query.get("commentUrn") or [""])[0]
    number = _comment_number(urn)
    articles = page.evaluate(_ARTICLES_JS)
    by_urn = [a for a in articles if number and _comment_number(a["id"]) == number]
    if anchor:
        found = [a for a in articles if _flat(anchor) in _flat(a["text"])]
        if number:
            found = [a for a in found if a in by_urn]
    elif number:
        found = by_urn
    else:
        raise BrowserError("Reply needs a comment permalink (commentUrn) or --anchor with the comment text")
    found = [a for a in found if _comment_number(a["id"])]
    if len(found) != 1:
        raise BrowserError(f"Expected exactly one comment to answer, found {len(found)}; nothing was typed")
    return found[0]


def _reply_editor(page: Any, target: dict[str, Any]) -> tuple[Any, str]:
    """Open the reply editor of ``target``; return it with its prefilled mention."""
    # Same article depth = the comment's own button, not one of a reply nested in it.
    own_level = f"xpath=self::*[count(ancestor::article)={target['depth']}]"
    btn = page.locator("article").nth(target["index"]).locator(_REPLY_BUTTON).locator(own_level).first
    label = btn.get_attribute("aria-label", timeout=9000) or ""
    # The editor opens in the chosen comment or its thread; LinkedIn does not always focus it.
    # Its prefilled mention, equal to the name on the clicked button, proves whom it answers.
    editors = page.locator(f"article form {_EDITOR}")
    for _ in range(2):
        btn.click(timeout=9000)
        for _ in range(12):
            page.wait_for_timeout(500)
            matching = []
            for i in range(editors.count()):
                editor = editors.nth(i)
                host = editor.evaluate("e => e.closest('article').getAttribute('data-id')")
                prefill = editor.inner_text()
                if host in (target["id"], target["parent"]) and _flat(prefill) and _flat(prefill) in _flat(label):
                    matching.append((editor, prefill))
            if len(matching) > 1:
                raise BrowserError("More than one open reply editor fits the chosen comment; nothing was typed")
            if matching:
                editor, prefill = matching[0]
                if not editor.evaluate("e => e.contains(document.activeElement)"):
                    editor.click()
                    page.keyboard.press("Control+End")
                return editor, prefill
    raise BrowserError(f"No reply editor mentioning the comment's author opened ({label!r}); nothing was typed")


def _write_and_submit(
    cfg: Config,
    url: str,
    text: str,
    *,
    kind: str,
    dry: bool,
    anchor: str | None,
    on_submit: Callable[[str], None] | None,
) -> dict[str, Any]:
    cleaned = text.strip()
    if not cleaned:
        raise BrowserError(f"{kind.capitalize()} text is empty")
    with camoufox_session(cfg) as (_, page):
        _open_post(page, url)
        _expand_comments(page)
        before = _own_comments(page)
        target, submit_key = None, url
        if _own_comments(page, cleaned):
            raise BrowserError("This text is already published under the post; nothing was typed")
        if kind == "comment" and before and not dry:
            raise BrowserError("The owner already commented under this post; nothing was typed")
        if kind == "reply":
            target = _find_thread_article(page, url, anchor)
            submit_key = f"comment:{_comment_number(target['id'])}"
            editor, prefill = _reply_editor(page, target)
        else:
            editor, prefill = _post_editor(page), ""
            editor.scroll_into_view_if_needed()
            editor.click()
            if _flat(editor.inner_text()):
                raise BrowserError("The comment editor already holds a draft; nothing was typed")
        try:
            for char in cleaned:
                page.keyboard.type(char)
                page.wait_for_timeout(_typing_delay(cfg))
            page.wait_for_timeout(1500)
            typed = editor.inner_text()
            if _lines(typed) != _lines(f"{prefill.rstrip()} {cleaned}"):
                raise BrowserError(f"Typed text does not match the approved text: {typed!r}")
            form = editor.locator("xpath=ancestor::form[1]")
            submit = form.locator(_SUBMIT_CLASS)
            if not submit.count():
                submit = form.locator(_SUBMIT_TEXT)
            if submit.count() != 1 or not submit.is_enabled():
                raise BrowserError(f"Expected one active submit button in the editor's form, found {submit.count()}")
            _ensure_no_checkpoint(page)
            if on_submit and not dry:
                on_submit(submit_key)
        except BaseException:
            with contextlib.suppress(Exception):
                editor.focus()
                _clear_active_editor(page)
            raise
        result = {"url": page.url, "kind": kind, "chars": len(cleaned)}
        if dry:
            editor.focus()
            _clear_active_editor(page)
            page.wait_for_timeout(500)
            return {
                **result,
                "dry": True,
                "submitted": False,
                "submit_button": True,
                "own_comments": len(before),
                "editor_cleared": not _flat(editor.inner_text()),
            }
        with _after_click(kind):
            submit.click(timeout=9000)
            page.wait_for_timeout(5000)
            _ensure_no_checkpoint(page)
            _open_post(page, url)
            _expand_comments(page)
            known = {a["id"] for a in before}
            threads = (target["id"], target["parent"]) if target else (None,)
            new = [a for a in _own_comments(page, cleaned) if a["id"] not in known and a["parent"] in threads]
            if not new:
                raise UncertainResult(f"{kind}: not visible under the post after reload")
        return {**result, "dry": False, "submitted": True, "comment_id": new[0]["id"]}


def comment_on_post(
    cfg: Config, url: str, text: str, *, dry: bool = True, on_submit: Callable[[str], None] | None = None
) -> dict[str, Any]:
    """Type verified ``text`` in the post's comment form; submit once and confirm after a reload."""
    return _write_and_submit(cfg, url, text, kind="comment", dry=dry, anchor=None, on_submit=on_submit)


def reply_to_comment(
    cfg: Config,
    url: str,
    text: str,
    *,
    anchor: str | None = None,
    dry: bool = True,
    on_submit: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Answer one comment (permalink or ``anchor`` text); submit once and confirm after a reload."""
    return _write_and_submit(cfg, url, text, kind="reply", dry=dry, anchor=anchor, on_submit=on_submit)


def publish_post(
    cfg: Config, text: str, *, dry: bool = True, on_submit: Callable[[str], None] | None = None
) -> dict[str, Any]:
    """Open 'Start a post', type verified ``text`` char-by-char; submit inside dialog and verify."""
    cleaned = text.strip()
    if not cleaned:
        raise BrowserError("Post text is empty")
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
        dialog = page.locator("div[role='dialog']").first
        dialog.wait_for(state="visible", timeout=10000)
        editor = dialog.locator(
            "div[role='textbox'][contenteditable='true'], div.ql-editor[contenteditable='true']"
        ).first
        editor.wait_for(state="visible", timeout=10000)
        editor.click()
        page.keyboard.type(cleaned, delay=_typing_delay(cfg))
        if dry:
            _clear_active_editor(page)
            page.keyboard.press("Escape")
            return {"url": page.url, "dry": True, "submitted": False, "chars": len(cleaned)}
        _ensure_no_checkpoint(page)
        submit = dialog.locator(
            "button.share-actions__primary-action, button:text-is('Post'), button:text-is('Opublikuj')"
        ).first
        submit.wait_for(state="visible", timeout=10000)
        if on_submit:
            on_submit("draft")
        with _after_click("post"):
            submit.click()
            dialog_closed = False
            with contextlib.suppress(Exception):
                dialog.wait_for(state="hidden", timeout=15000)
                dialog_closed = True
            page.wait_for_timeout(2000)
            _ensure_no_checkpoint(page)
            post_url = page.evaluate(
                """() => {
                const link = document.querySelector(
                    '.artdeco-toast-item a[href*="/feed/update/"], .artdeco-toast-item a[href*="/posts/"], ' +
                    '[role="alert"] a[href*="/feed/update/"], [role="alert"] a[href*="/posts/"]'
                );
                return link ? link.getAttribute('href') : null;
            }"""
            )
            if not (dialog_closed and post_url):
                raise UncertainResult("post: no link to the published post appeared")
        return {"url": post_url, "post_url": post_url, "dry": False, "submitted": True, "chars": len(cleaned)}
