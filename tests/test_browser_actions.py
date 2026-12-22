"""Reactions, comments and replies against a local copy of LinkedIn's post layout.

The DOM tests need a real Firefox and are skipped without the camoufox package:
``uv run --no-project --with pytest --with camoufox python -m pytest``.
"""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from linkedin_agent import browser, cli
from linkedin_agent.settings import parse_config
from linkedin_agent.state import Store
from linkedin_agent.textgate import sha256_text

BASE = "https://www.linkedin.com/feed/update/urn:li:activity:1/"
TEXT = "Limit na jeden adres niewiele daje.\n\nLiczyłbym próby na konto."

# ``mode`` in the query string picks how the fake LinkedIn misbehaves.
PAGE = """<!doctype html><title>Post | LinkedIn</title><main>
<button id=bar aria-label="Comment" onclick="window.barClicks=(window.barClicks||0)+1">Comment</button>
<div id=react></div><div id=composer></div><div id=list></div></main>
<script>
const mode = new URLSearchParams(location.search).get('mode') || '';
const db = JSON.parse(localStorage.db || '{"liked":false,"own":[],"clicks":0}');
const save = () => { localStorage.db = JSON.stringify(db); };
const mk = (html) => { const d = document.createElement('div'); d.innerHTML = html; return d.firstElementChild; };
function form(prefill, onSend) {
  const f = mk('<form><div role=textbox contenteditable=true style="min-height:20px;white-space:pre-wrap"></div>' +
    '<button type=button class="comments-comment-box__submit-button--cr">Comment</button></form>');
  const ed = f.firstElementChild; ed.textContent = prefill;
  if (mode === 'eats') ed.addEventListener('input', () => { ed.textContent = ed.textContent.slice(0, 5); });
  f.lastElementChild.onclick = () => { db.clicks++; save(); onSend(ed.innerText); };
  return f;
}
function article(id, author, own, text) {
  const a = mk(`<article data-id="urn:li:comment:(activity:1,${id})"><div>${author}</div>` +
    `<div>${own ? '• You' : '• 2nd'}</div><p></p><button aria-label="React Like">Like</button>` +
    `<button aria-label="Reply to ${author}&rsquo;s comment">Reply</button></article>`);
  a.querySelector('p').textContent = text;
  a.querySelectorAll('button')[1].onclick = () => {
    const f = form(mode === 'wrongeditor' ? 'Someone Else ' : author + ' ', t => publish(t, id));
    a.append(f); const ed = f.firstElementChild; if (mode === 'nofocus') return; ed.focus();
    getSelection().selectAllChildren(ed); getSelection().collapseToEnd();
  };
  return a;
}
function publish(text, parent) {
  if (mode.includes('draftonly')) return;
  if (mode === 'vanish') { list.append(article(900, 'Jan Owner', true, text)); return; }
  if (mode === 'cut') text = text.slice(0, 40);
  if (mode === 'elsewhere') parent = 10;
  db.own.push({ id: 900 + db.own.length, text, parent }); save(); location.reload();
}
if (mode === 'old') {
  react.innerHTML = '<button aria-label="Reaction button state: no reaction">Like</button>';
} else if (mode !== 'noreact') {
  react.innerHTML = '<button></button>';
  const b = react.firstElementChild;
  const draw = () => {
    b.ariaLabel = db.liked ? 'Unreact Like' : 'React Like'; b.ariaPressed = db.liked; b.textContent = 'Like';
  };
  b.onclick = () => { db.clicks++; if (mode !== 'nolike') db.liked = !db.liked; save(); draw(); };
  draw();
}
composer.append(form('', t => publish(t, null)));
list.append(article(10, 'Anna Test', false, 'Pierwszy komentarz'), article(11, 'Piotr Test', false, 'Drugi komentarz'));
if (mode.includes('quoted')) list.append(article(12, 'Ewa Test', false, 'Limit na jeden adres niewiele daje. ' +
  'Liczyłbym próby na konto.'));
if (mode === 'nested') list.lastElementChild.prepend(article(13, 'Ola Test', false, 'Odpowiedź'));
for (const c of db.own) {
  const host = c.parent ? document.querySelector(`[data-id$=",${c.parent})"]`) : list;
  host.append(article(c.id, 'Jan Owner', true, c.text));
}
</script>"""


@pytest.fixture(scope="module")
def firefox():
    api = pytest.importorskip("camoufox.sync_api")
    with api.Camoufox(headless=True, os="linux", i_know_what_im_doing=True) as instance:
        yield instance


@pytest.fixture
def linkedin(firefox, monkeypatch):
    """A fresh fake LinkedIn; no request leaves the machine."""
    context = firefox.new_context()
    context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=PAGE))
    page = context.new_page()

    @contextmanager
    def session(cfg):
        yield context, page

    monkeypatch.setattr(browser, "camoufox_session", session)
    monkeypatch.setattr(browser.random, "randint", lambda low, high: 1)
    yield SimpleNamespace(page=page, db=lambda: json.loads(page.evaluate("localStorage.db || '{}'")))
    context.close()


@pytest.fixture
def cfg():
    return parse_config({"mode": "live"})


def test_react_new_layout_is_confirmed_after_reload_and_never_toggled_back(linkedin, cfg):
    assert browser.react_to_post(cfg, BASE, dry=True)["aria"] == "React Like"
    assert linkedin.db().get("clicks", 0) == 0
    clicks = []
    res = browser.react_to_post(cfg, BASE, dry=False, on_submit=clicks.append)
    assert res["confirmed"] and res["after"] == "Unreact Like" and clicks == [BASE]
    with pytest.raises(browser.BrowserError, match="already has"):
        browser.react_to_post(cfg, BASE, dry=False)
    assert linkedin.db()["liked"] is True


def test_react_without_effect_is_uncertain(linkedin, cfg):
    with pytest.raises(browser.UncertainResult):
        browser.react_to_post(cfg, BASE + "?mode=nolike", dry=False)
    assert linkedin.db()["clicks"] == 1


def test_react_falls_back_to_old_label_and_ignores_comment_buttons(linkedin, cfg):
    assert "no reaction" in browser.react_to_post(cfg, BASE + "?mode=old", dry=True)["aria"]
    with pytest.raises(browser.BrowserError, match="not found"):
        browser.react_to_post(cfg, BASE + "?mode=noreact", dry=False)


def test_comment_uses_the_form_button_and_is_confirmed(linkedin, cfg):
    res = browser.comment_on_post(cfg, BASE, TEXT, dry=False)
    assert res["submitted"] and res["comment_id"] == "urn:li:comment:(activity:1,900)"
    assert linkedin.db()["clicks"] == 1
    assert linkedin.page.evaluate("window.barClicks || 0") == 0
    with pytest.raises(browser.BrowserError, match="already published"):
        browser.comment_on_post(cfg, BASE, TEXT, dry=False)
    with pytest.raises(browser.BrowserError, match="already commented"):
        browser.comment_on_post(cfg, BASE, "Inny tekst", dry=False)
    assert linkedin.db()["clicks"] == 1


@pytest.mark.parametrize("mode", ["draftonly", "vanish", "quoted-draftonly", "cut", "elsewhere"])
def test_comment_false_success_is_uncertain(linkedin, cfg, mode):
    """Unsent text in the editor, a comment gone after reload, or a stranger's quote is not a publication."""
    with pytest.raises(browser.UncertainResult):
        browser.comment_on_post(cfg, f"{BASE}?mode={mode}", TEXT, dry=False)


def test_comment_text_mismatch_never_clicks(linkedin, cfg):
    with pytest.raises(browser.BrowserError, match="does not match"):
        browser.comment_on_post(cfg, BASE + "?mode=eats", TEXT, dry=False)
    assert linkedin.db().get("clicks", 0) == 0


def test_dry_comment_and_reply_clear_the_editor_and_never_click(linkedin, cfg):
    url = BASE + "?commentUrn=urn:li:comment:(ugcPost:7,11)"
    for res in (browser.comment_on_post(cfg, BASE, TEXT), browser.reply_to_comment(cfg, url, TEXT)):
        assert res["dry"] and res["submit_button"] and res["editor_cleared"] and not res["submitted"]
    assert linkedin.db().get("clicks", 0) == 0


@pytest.mark.parametrize("mode", ["nested", "nofocus"])
def test_reply_goes_to_the_chosen_comment(linkedin, cfg, mode):
    """Also when a nested reply sits before the comment's own button or the editor gets no focus."""
    res = browser.reply_to_comment(cfg, f"{BASE}?mode={mode}", TEXT, anchor="Drugi komentarz", dry=False)
    assert res["submitted"] and linkedin.db()["own"][0]["parent"] == 11


def test_reply_refuses_ambiguous_target_and_foreign_editor(linkedin, cfg):
    with pytest.raises(browser.BrowserError, match="found 2"):
        browser.reply_to_comment(cfg, BASE, TEXT, anchor="komentarz", dry=False)
    with pytest.raises(browser.BrowserError, match="permalink"):
        browser.reply_to_comment(cfg, BASE, TEXT, dry=False)
    with pytest.raises(browser.BrowserError, match="No reply editor"):
        browser.reply_to_comment(cfg, BASE + "?mode=wrongeditor", TEXT, anchor="Drugi komentarz", dry=False)
    assert linkedin.db().get("clicks", 0) == 0


def test_after_click_keeps_checkpoint_and_turns_other_errors_into_uncertain():
    with pytest.raises(browser.CheckpointDetected), browser._after_click("comment"):
        raise browser.CheckpointDetected("captcha")
    with pytest.raises(browser.UncertainResult, match="timeout"), browser._after_click("comment"):
        raise TimeoutError("timeout")


@pytest.mark.parametrize("action", ["comment", "reply"])
def test_cli_uncertain_result_fails_and_is_never_repeated(paths, write_config, monkeypatch, capsys, action):
    write_config(mode="live")
    draft = paths.data / "x.final.txt"
    draft.write_text(TEXT, encoding="utf-8")
    row = {"status": "ok", "sha256": sha256_text(TEXT), "kind": action, "engine": "opus"}
    paths.textgate.write_text(json.dumps(row) + "\n", encoding="utf-8")
    Store(paths).record_intent(action, BASE)
    calls = []

    def click_without_confirmation(*args, on_submit, **kwargs):
        calls.append(kwargs["dry"])
        on_submit("comment:11" if action == "reply" else BASE)
        raise browser.UncertainResult("not visible")

    monkeypatch.setattr(browser, "camoufox_importable", lambda: True)
    monkeypatch.setattr(browser, "comment_on_post", click_without_confirmation)
    monkeypatch.setattr(browser, "reply_to_comment", click_without_confirmation)
    argv = ["browser", action, "--url", BASE, "--text-file", str(draft)]
    assert cli.main(argv) == 5
    assert "UNCERTAIN" in capsys.readouterr().err
    assert cli.main(argv) == 2
    assert "already clicked" in capsys.readouterr().err
    assert len(calls) == (2 if action == "reply" else 1)
    assert len(paths.submits.read_text().splitlines()) == 1


def test_cli_reply_needs_gate_and_intent(paths, write_config):
    write_config(mode="live")
    draft = paths.data / "x.final.txt"
    draft.write_text(TEXT, encoding="utf-8")
    argv = ["browser", "reply", "--url", BASE, "--text-file", str(draft)]
    assert cli.main(argv) == 2
    row = {"status": "ok", "sha256": sha256_text(TEXT), "kind": "reply", "engine": "opus"}
    paths.textgate.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert cli.main(argv) == 2


def test_stop_set_while_typing_blocks_the_click(paths, write_config, monkeypatch):
    write_config(mode="live")
    Store(paths).record_intent("like", BASE)

    def stop_then_submit(*args, on_submit, **kwargs):
        paths.stop.write_text("stop")
        on_submit(BASE)
        raise AssertionError("clicked despite STOP")

    monkeypatch.setattr(browser, "camoufox_importable", lambda: True)
    monkeypatch.setattr(browser, "react_to_post", stop_then_submit)
    assert cli.main(["browser", "react", "--url", BASE]) == 2
    assert not paths.submits.exists()


def test_text_comparison_keeps_words_and_paragraphs():
    assert browser._lines("a  b\n\n\nc") == browser._lines("a b\nc")
    assert browser._lines("ab\nc") != browser._lines("a b\nc")
    assert browser._lines("a b c") != browser._lines("a b\nc")
