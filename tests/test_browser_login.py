"""LinkedIn ends a session and signs a remembered profile back in from its login page."""

import pytest

from linkedin_agent import browser
from linkedin_agent.settings import parse_config

FEED = "https://www.linkedin.com/feed/"
LOGIN = "https://www.linkedin.com/login/?session_redirect=https%3A%2F%2Fwww.linkedin.com%2Ffeed%2F"
CHALLENGE = "https://www.linkedin.com/checkpoint/challenge/abc"


class FakePage:
    """Navigation lands on ``first``; after ``after_ms`` LinkedIn itself moves on to ``then``."""

    def __init__(self, first, then=None, after_ms=0):
        self.first, self.then, self.after_ms = first, then, after_ms
        self.url, self.clock, self.gotos = "about:blank", 0, []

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
            return {"body": "", "alerts": "", "frames": []}
        return {"profile_name": "Jan", "profile_url": "/in/jan/", "feed_items": 3, "start_post_visible": True}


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


@pytest.mark.parametrize(
    "url", [CHALLENGE, "https://www.linkedin.com/authwall?x=1", "https://evil.example/login", FEED]
)
def test_only_the_plain_login_page_is_waited_on(url):
    page = FakePage(url)
    browser._goto_with_retry(page, FEED)
    assert not browser.is_login_page(url) and page.clock == 0
