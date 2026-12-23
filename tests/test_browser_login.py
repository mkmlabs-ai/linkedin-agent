"""LinkedIn ends a session and signs a remembered profile back in from its login page."""

import pytest

from linkedin_agent import browser, cli
from linkedin_agent.settings import parse_config

FEED = "https://www.linkedin.com/feed/"
LOGIN = "https://www.linkedin.com/login/?session_redirect=https%3A%2F%2Fwww.linkedin.com%2Ffeed%2F"
CHALLENGE = "https://www.linkedin.com/checkpoint/challenge/abc"


class FakePage:
    """Navigation lands on ``first``; after ``after_ms`` LinkedIn itself moves on to ``then``."""

    def __init__(self, first, then=None, after_ms=0):
        self.first, self.then, self.after_ms = first, then, after_ms
        self.url, self.clock, self.gotos = "about:blank", 0, []
        self.login_frames, self.dialog = [], ""

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.url = self.first if len(self.gotos) == 1 else url

    def wait_for_timeout(self, ms):
        self.clock += ms
        if self.then and self.clock >= self.after_ms and self.url == self.first:
            self.url = self.then

    def wait_for_load_state(self, *a, **kw):
        pass

    def title(self):
        return "LinkedIn"

    def evaluate(self, js):
        if "alerts" in js:
            on_login = browser.is_login_page(self.url)
            return {
                "body": "",
                "alerts": "" if on_login else self.dialog,
                "frames": self.login_frames if on_login else [],
            }
        return {"profile_name": "Jan", "profile_url": "/in/jan/", "feed_items": 3, "start_post_visible": True}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The sign-in deadline runs on the fake page's clock."""
    pages = []
    init = FakePage.__init__
    monkeypatch.setattr(FakePage, "__init__", lambda self, *a, **kw: (init(self, *a, **kw), pages.append(self))[0])
    monkeypatch.setattr(browser.time, "monotonic", lambda: pages[-1].clock / 1000)


@pytest.fixture
def check(monkeypatch):
    def run(page):
        class Session:
            def __enter__(self):
                return None, page

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(browser, "camoufox_session", lambda cfg: Session())
        return browser.check_session(parse_config({"mode": "live"}))

    return run


@pytest.mark.parametrize("login", [LOGIN, "https://www.linkedin.com/uas/login?session_redirect=x"])
def test_remembered_profile_is_signed_back_in(check, capsys, login):
    page = FakePage(login, FEED, after_ms=6000)
    assert check(page)["logged_in"] is True
    assert page.gotos == [FEED]
    assert "signed the profile back in" in capsys.readouterr().err


def test_requested_page_is_opened_again_when_sign_in_lands_elsewhere():
    page = FakePage(LOGIN, FEED, after_ms=5000)
    post = "https://www.linkedin.com/feed/update/urn:li:activity:1/"
    browser._goto_with_retry(page, post)
    assert page.gotos == [post, post] and page.url == post


def test_login_page_that_stays_is_a_checkpoint(check):
    page = FakePage(LOGIN)
    with pytest.raises(browser.CheckpointDetected, match="/login"):
        check(page)
    assert page.gotos == [FEED] and page.clock >= browser.AUTO_SIGN_IN_WAIT_MS


def test_challenge_after_login_page_stops_without_another_visit(check):
    page = FakePage(LOGIN, CHALLENGE, after_ms=3000)
    with pytest.raises(browser.CheckpointDetected, match="/checkpoint/"):
        check(page)
    assert page.gotos == [FEED]


def test_challenges_in_the_page_stop_before_another_visit():
    post = "https://www.linkedin.com/feed/update/urn:li:activity:1/"
    captcha = FakePage(LOGIN)
    captcha.login_frames = [{"src": "https://captcha.example/", "width": 300, "height": 300}]
    modal = FakePage(LOGIN, FEED, after_ms=3000)
    modal.dialog = "Verify it's you"
    for page in (captcha, modal):
        with pytest.raises(browser.CheckpointDetected):
            browser._goto_with_retry(page, post)
        assert page.gotos == [post]


@pytest.mark.parametrize(
    ("landed", "same"),
    [
        ("https://www.linkedin.com/search/results/content/?keywords=agenci%20AI&origin=x", True),
        ("https://www.linkedin.com/search/results/content/?keywords=inne", False),
        ("https://www.linkedin.com/search/results/content/", False),
        ("https://www.linkedin.com/feed/?keywords=agenci%20AI", False),
    ],
)
def test_same_destination_compares_the_query(landed, same):
    assert browser._same_destination(landed, "https://linkedin.com/search/results/content?keywords=agenci+AI") is same


@pytest.mark.parametrize(
    "url", [CHALLENGE, "https://www.linkedin.com/authwall?x=1", "https://evil.example/login", FEED]
)
def test_only_the_plain_login_page_is_waited_on(url):
    page = FakePage(url)
    browser._goto_with_retry(page, FEED)
    assert not browser.is_login_page(url) and page.clock == 0


@pytest.mark.parametrize(
    ("url", "body", "owner"),
    [
        (CHALLENGE, "Check your LinkedIn app\nWe sent a notification", True),
        (CHALLENGE, "Prześlij dokument tożsamości", True),
        (CHALLENGE, "Enter the code we sent to your email", False),
        (CHALLENGE, "We can send a code to your phone or to your email", False),
        (CHALLENGE, "", False),
        (LOGIN, "Check your LinkedIn app", False),
        ("https://www.linkedin.com/feed/update/1/?x=/checkpoint/", "government ID", False),
    ],
)
def test_only_id_app_or_phone_checks_need_the_owner(url, body, owner):
    assert browser.needs_the_owner(url, body) is owner


def test_cli_marks_an_owner_only_verification_for_the_runner(paths, monkeypatch):
    def check_session(cfg):
        raise browser.CheckpointDetected("app", owner_only=owner)

    monkeypatch.setattr(browser, "camoufox_importable", lambda: True)
    monkeypatch.setattr(browser, "check_session", check_session)
    for owner in (False, True):
        assert cli.main(["browser", "check-session"]) == 3
        assert paths.owner_verification.exists() is owner
