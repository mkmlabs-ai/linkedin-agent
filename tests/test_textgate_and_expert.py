"""Tests for mandatory textgate, Telegram error alerts, and Stage 2 expert positioning."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from linkedin_agent.cli import main
from linkedin_agent.notify import send_telegram_error
from linkedin_agent.proof import load_proof_cards, load_proof_numbers
from linkedin_agent.relationships import compute_metrics, record_relation
from linkedin_agent.runner import SessionRunner
from linkedin_agent.settings import ConfigError, load_config, parse_config
from linkedin_agent.state import Store, check_target, make_row, usage
from linkedin_agent.targets import load_targets, target_tier_for_author
from linkedin_agent.textgate import (
    EXIT_FACT_SAFETY,
    EXIT_HUMANIZER_ERROR,
    EXIT_LINT,
    EXIT_OK,
    finalize_draft,
    strip_sources,
    verify_gated_file,
)

REAL_STRIP = Path("/home/ubuntu/orca/projects/BRAIN/claude/skills/copywriting/scripts/strip-watermarks.py")


def test_writing_engine_rejects_non_gemini():
    with pytest.raises(ConfigError, match=r"writing\.engine"):
        parse_config({"writing": {"engine": "opus"}})


def test_strip_sources_drops_metadata():
    raw = "Konkretna obserwacja z produkcji.\n\n---SOURCES---\nhttps://example.com/a\n"
    assert strip_sources(raw) == "Konkretna obserwacja z produkcji."


def test_finalize_success_with_real_strip_watermarks(paths, write_config, tmp_path):
    if not REAL_STRIP.exists():
        pytest.skip("global strip-watermarks.py not present")
    write_config(
        mode="live",
        writing={"engine": "gemini", "strip_bin": str(REAL_STRIP)},
        notify={"telegram_on_error": False},
    )
    cfg = load_config(paths)
    draft = tmp_path / "comment.md"
    draft.write_text("Na produkcji warto pilnować klucza idempotencji przy retry CRM.\n\n---SOURCES---\nhttps://x.test\n")

    def fake_run(cmd, **kw):
        if "--engine" in cmd:
            assert cmd[cmd.index("--engine") + 1] == "gemini"
            assert "---SOURCES---" not in kw["input"]
            # Simulate an invisible watermark that real strip-watermarks.py must clean
            return subprocess.CompletedProcess(cmd, 0, stdout=kw["input"] + "\u200b\n", stderr="")
        return subprocess.run(cmd, **kw)

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_OK
    assert res.final_path is not None and res.final_path.exists()
    assert "\u200b" not in res.final_path.read_text(encoding="utf-8")
    ok, digest, reason = verify_gated_file(paths, str(res.final_path))
    assert ok and digest == res.sha256 and reason == "OK"


@pytest.mark.parametrize(
    "kind, text, expected_err",
    [
        ("post", "Tekst z {{your number}} i jeszcze sporo słów " * 10, "placeholder"),
        ("post", "Tekst z [UZUPEŁNIJ: kwota] i jeszcze sporo słów " * 10, "placeholder"),
        ("post", "Sprawdź https://example.com i jeszcze sporo słów " * 10, "raw URL"),
        ("post", "Konkretny wpis praktyka " * 15 + " #ai #biznes #extra", "too many hashtags"),
        ("comment", "Komentarz z #hashtag", "too many hashtags"),
        ("connection_note", "a" * 305, "too long"),
    ],
)
def test_finalize_pre_lint_rejects_bad_drafts(paths, write_config, tmp_path, kind, text, expected_err):
    write_config(notify={"telegram_on_error": False})
    cfg = load_config(paths)
    draft = tmp_path / "bad.md"
    draft.write_text(text, encoding="utf-8")
    res = finalize_draft(paths, cfg, kind, draft, run=lambda *a, **kw: pytest.fail("should not call humanizer"))
    assert res.rc == EXIT_LINT
    assert expected_err in res.message


def test_finalize_fact_safety_saves_stderr(paths, write_config, tmp_path):
    write_config(notify={"telegram_on_error": False})
    cfg = load_config(paths)
    draft = tmp_path / "fs.md"
    draft.write_text("Mieliśmy 12 awarii w tygodniu przez brak idempotencji.\n")

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="FACT_SAFETY_BLOCKED: lost number 12")

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_FACT_SAFETY
    assert (tmp_path / "fs.factsafety.txt").exists()
    assert not (tmp_path / "fs.final.txt").exists()


def test_finalize_humanizer_exit3_hard_stops_and_alerts_telegram(paths, write_config, tmp_path, monkeypatch):
    write_config(notify={"telegram_on_error": True})
    cfg = load_config(paths)
    draft = tmp_path / "err.md"
    draft.write_text("Konkretny komentarz ekspercki o kosztach ewaluacji modeli.\n")

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "linkedin_agent.textgate.send_telegram_error",
        lambda c, title, details: alerts.append((title, details)) or True,
    )

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 3, stdout="", stderr="agy quota error")

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_HUMANIZER_ERROR
    assert not (tmp_path / "err.final.txt").exists()
    assert len(alerts) == 1
    assert "Humanizer" in alerts[0][0]


def test_finalize_rejects_unverified_introduced_numbers_unless_in_proof(paths, write_config, tmp_path):
    if not REAL_STRIP.exists():
        pytest.skip("global strip-watermarks.py not present")
    write_config(writing={"engine": "gemini", "strip_bin": str(REAL_STRIP)}, notify={"telegram_on_error": False})
    cfg = load_config(paths)
    draft = tmp_path / "num.md"
    draft.write_text("Na produkcji warto mierzyć koszt fallbacku modeli.\n")

    def fake_run(cmd, **kw):
        if "--engine" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Na produkcji koszt fallbacku spada o 47% przy dobrym routingu.\n", stderr=""
            )
        return subprocess.run(cmd, **kw)

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_LINT
    assert "unverified numbers" in res.message

    # Now add a verified public: true proof card containing 47%
    paths.proof.write_text(
        json.dumps(
            {
                "cards": [
                    {
                        "id": "p1",
                        "role": "architekt",
                        "stage": "production",
                        "claim": "Routing obniżył koszt o 47%",
                        "number": "47%",
                        "date": "2026-12-01",
                        "source": "billing",
                        "public": True,
                    }
                ]
            }
        )
    )
    res2 = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res2.rc == EXIT_OK


def test_telegram_notifier_reads_env_file_and_strips_dashes(tmp_path):
    env_file = tmp_path / "secrets.env"
    env_file.write_text("TELEGRAM_NOTIFY_BOT_TOKEN='tok123'\nTELEGRAM_NOTIFY_CHAT_ID='999'\n")
    cfg = parse_config({"notify": {"telegram_on_error": True, "telegram_env_file": str(env_file)}})
    captured: list[tuple[str, dict]] = []

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=10.0):
        captured.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return FakeResp()

    ok = send_telegram_error(cfg, "Błąd \u2014 sesji", "Szczegóły \u2013 test", urlopen=fake_urlopen)
    assert ok is True
    assert captured[0][0] == "https://api.telegram.org/bottok123/sendMessage"
    assert captured[0][1]["chat_id"] == "999"
    assert "\u2014" not in captured[0][1]["text"]
    assert "\u2013" not in captured[0][1]["text"]


def test_runner_alerts_telegram_on_failure_and_respects_weekend_and_skip(paths, write_config, monkeypatch):
    monkeypatch.setattr("linkedin_agent.runner.find_cli", lambda name: None)
    write_config(weekend_slots=["morning"], session_skip_probability=0.5)
    cfg = load_config(paths)

    # Saturday midday should be skipped (not in weekend_slots)
    sat = datetime(2026, 12, 19, 12, 35)
    calls = []
    alerts = []
    r = SessionRunner(
        paths,
        cfg,
        run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0),
        run_agent=lambda cmd, **kw: calls.append(cmd) or 0,
        sleep=lambda s: None,
        clock=lambda: sat,
        rand=lambda: 0.9,
        notify_error=lambda c, t, d: alerts.append((t, d)) or True,
    )
    assert r("midday", now=False) == 0
    assert calls == [] and alerts == []

    # Weekday with rand < skip_probability should skip
    mon = datetime(2026, 12, 21, 8, 5)
    r_skip = SessionRunner(
        paths,
        cfg,
        run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0),
        run_agent=lambda cmd, **kw: calls.append(cmd) or 0,
        sleep=lambda s: None,
        clock=lambda: mon,
        rand=lambda: 0.1,
        notify_error=lambda c, t, d: alerts.append((t, d)) or True,
    )
    assert r_skip("morning", now=False) == 0
    assert calls == []

    # Failed session must trigger Telegram alert
    r_fail = SessionRunner(
        paths,
        cfg,
        run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0),
        run_agent=lambda cmd, **kw: 1,
        sleep=lambda s: None,
        clock=lambda: mon,
        rand=lambda: 0.9,
        notify_error=lambda c, t, d: alerts.append((t, d)) or True,
    )
    assert r_fail("morning", now=True) == 1
    assert len(alerts) == 1


def test_weekly_limit_intent_dedup_and_target_tier_cooldown(paths):
    now = datetime(2026, 12, 19, 12, 0)
    cfg = parse_config(
        {
            "mode": "live",
            "limits_per_session": {"comment": 6},
            "limits_per_day": {"comment": 12},
            "limits_per_week": {"comment": 2},
            "author_cooldown_days": 5,
            "target_author_cooldown_days": 3,
        }
    )
    rows = [
        {"ts": (now - timedelta(days=2)).isoformat(timespec="seconds"), "action": "comment", "url": "https://li/1"},
        {"ts": (now - timedelta(days=1)).isoformat(timespec="seconds"), "action": "comment", "url": "https://li/2"},
    ]
    u = usage(cfg, rows, {"started": now.isoformat(timespec="seconds")}, now)
    assert u.remaining["comment"] == 0 and not u.allows("comment")

    # Pre-publish intent blocks duplicate target even before log row exists
    store = Store(paths)
    store.record_intent("comment", "https://www.linkedin.com/posts/xyz", "Jan", dry=False, now=now)
    ok, reason = check_target(
        cfg, [], "https://www.linkedin.com/posts/xyz?utm_source=x", "Jan", now, intents=store.intents()
    )
    assert (ok, reason) == (False, "already engaged")

    # Tier A target author has 3-day cooldown instead of 5-day
    recent_4d = [
        {
            "ts": (now - timedelta(days=4)).isoformat(timespec="seconds"),
            "action": "comment",
            "url": "https://li/old",
            "author": "Host Podcastu",
        }
    ]
    assert check_target(cfg, recent_4d, "https://li/new", "Host Podcastu", now, target_tier=None) == (
        False,
        "author cooldown",
    )
    assert check_target(cfg, recent_4d, "https://li/new", "Host Podcastu", now, target_tier="A") == (True, "OK")


def test_proof_targets_relationships_and_metrics(paths, write_config, capsys):
    write_config(mode="live")
    paths.proof.write_text(
        json.dumps(
            {
                "cards": [
                    {
                        "id": "prod-1",
                        "role": "architekt",
                        "stage": "production",
                        "claim": "Skróciliśmy czas z 45 min do 3 min",
                        "number": "3 min",
                        "denominator": "na 100 zgłoszeń",
                        "failure_or_cost": "koszt walidacji",
                        "alternative": "ręczna obróbka",
                        "date": "2026-12-10",
                        "source": "logi",
                        "public": True,
                        "topics": ["agenci AI"],
                    },
                    {
                        "id": "priv-1",
                        "role": "architekt",
                        "stage": "test",
                        "claim": "Prywatny test 999%",
                        "date": "2026-12-10",
                        "source": "wewnętrzny",
                        "public": False,
                    },
                ]
            }
        )
    )
    cards, errs = load_proof_cards(paths)
    assert not errs and len(cards) == 2
    nums = load_proof_numbers(paths)
    assert "45" in nums and "999%" not in nums

    paths.targets.write_text(
        "## Tier A - Podcasty\n- Jan Podcast | https://www.linkedin.com/in/jan-podcast/ | AI podcast\n"
    )
    targets = load_targets(paths)
    assert len(targets) == 1 and targets[0].tier == "A"
    assert target_tier_for_author(paths, "jan podcast") == "A"

    # Reject placeholder non-https profile URL
    with pytest.raises(ValueError, match="https://"):
        record_relation(paths, author="Jan Podcast", profile_url="jan-podcast", event="commented")

    store, cfg = Store(paths), load_config(paths)
    store.append(
        make_row(
            cfg,
            {"slot": "morning"},
            "comment",
            "https://www.linkedin.com/posts/p1",
            author="Jan Podcast",
            text="Komentarz",
            archetype="brakujacy_warunek",
            target_tier="A",
            proof_id="prod-1",
        )
    )
    record_relation(
        paths,
        author="Jan Podcast",
        profile_url="https://www.linkedin.com/in/jan-podcast/",
        event="author_replied",
        tier="A",
        thread_url="https://www.linkedin.com/posts/p1",
        comment_id="c123",
    )
    record_relation(
        paths,
        author="Jan Podcast",
        profile_url="https://www.linkedin.com/in/jan-podcast/",
        event="podcast_invite",
        tier="A",
    )
    m = compute_metrics(paths, days=7)
    assert m["tier_ab_reply_rate"] == 1.0
    assert m["outcomes"]["podcast_invite"] == 1
    assert m["top_archetypes"][0][0] == "brakujacy_warunek"

    # CLI metrics works cleanly
    capsys.readouterr()
    assert main(["metrics", "--days", "7"]) == 0
    cli_m = json.loads(capsys.readouterr().out)
    assert cli_m["outcomes"]["podcast_invite"] == 1
