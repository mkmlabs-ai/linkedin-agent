"""Tests for mandatory textgate, problem alerts, and Stage 2 expert positioning."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from linkedin_agent.cli import main
from linkedin_agent.notify import report_problem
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
    gated_engine,
    strip_sources,
    verify_gated_file,
)

REAL_STRIP = Path("/home/ubuntu/orca/projects/BRAIN/claude/skills/copywriting/scripts/strip-watermarks.py")


ENGINE_LINE = "humanizer: engine=gemini-4-neon-medium\n"


def test_writing_engine_default_and_allowed():
    assert parse_config({}).writing.engine == "gemini"
    assert parse_config({"writing": {"engine": "opus"}}).writing.engine == "opus"
    with pytest.raises(ConfigError, match=r"writing\.engine"):
        parse_config({"writing": {"engine": "gpt"}})


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("humanizer: engine=gemini-4-neon-medium\n", "gemini"),
        ("humanizer: engine=claude-opus-5-6 (fallback, timeout)\n", "opus"),
        ("humanizer: engine=claude-opus-5-6 (fallback, said engine=gemini-x)\n", "opus"),
        ("humanizer: engine=other-model\n", None),
        ("", None),
        (None, None),
    ],
)
def test_answered_engine(stderr, expected):
    from linkedin_agent.textgate import _answered_engine

    assert _answered_engine(stderr) == expected


def test_finalize_stops_when_engine_is_not_confirmed(paths, write_config, tmp_path):
    write_config(writing={"copywriting_skill": str(tmp_path)}, notify={"alert_on_error": False})
    draft = tmp_path / "c.md"
    draft.write_text("Na produkcji warto pilnować klucza idempotencji przy retry CRM.\n", encoding="utf-8")
    run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=kw["input"], stderr="")  # noqa: E731
    res = finalize_draft(paths, load_config(paths), "comment", draft, run=run)
    assert res.rc == EXIT_HUMANIZER_ERROR and "engine not confirmed" in res.message
    assert not draft.with_suffix(".final.txt").exists()


def test_gated_engine_uses_the_entry_of_the_same_kind(paths):
    paths.data.mkdir(parents=True, exist_ok=True)
    pairs = (("comment", "opus"), ("reply", "gemini"))
    rows = [{"status": "ok", "sha256": "x", "kind": k, "engine": e} for k, e in pairs]
    paths.textgate.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert gated_engine(paths, "x", "comment") == "opus"
    assert gated_engine(paths, "x", "reply") == "gemini"


def test_strip_sources_drops_metadata():
    raw = "Konkretna obserwacja z produkcji.\n\n---SOURCES---\nhttps://example.com/a\n"
    assert strip_sources(raw) == "Konkretna obserwacja z produkcji."


def test_finalize_success_with_real_strip_watermarks(paths, write_config, tmp_path):
    if not REAL_STRIP.exists():
        pytest.skip("global strip-watermarks.py not present")
    write_config(
        mode="live",
        writing={"engine": "gemini", "strip_bin": str(REAL_STRIP)},
        notify={"alert_on_error": False},
    )
    cfg = load_config(paths)
    draft = tmp_path / "comment.md"
    draft.write_text(
        "Na produkcji warto pilnować klucza idempotencji przy retry CRM.\n\n---SOURCES---\nhttps://x.test\n"
    )

    fallback = "humanizer: engine=claude-opus-5-6 (fallback, limit)\n"

    def fake_run(cmd, **kw):
        if "--engine" in cmd:
            assert cmd[cmd.index("--engine") + 1] == "gemini"
            assert "--verbose" in cmd
            assert "---SOURCES---" not in kw["input"]
            # Simulate an invisible watermark that real strip-watermarks.py must clean
            return subprocess.CompletedProcess(cmd, 0, stdout=kw["input"] + "\u200b\n", stderr=fallback)
        return subprocess.run(cmd, **kw)

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_OK
    assert res.final_path is not None and res.final_path.exists()
    assert "\u200b" not in res.final_path.read_text(encoding="utf-8")
    ok, digest, reason = verify_gated_file(paths, str(res.final_path))
    assert ok and digest == res.sha256 and reason == "OK"
    assert gated_engine(paths, digest, "comment") == "opus"  # the engine that answered, not the configured one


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
    write_config(notify={"alert_on_error": False})
    cfg = load_config(paths)
    draft = tmp_path / "bad.md"
    draft.write_text(text, encoding="utf-8")
    res = finalize_draft(paths, cfg, kind, draft, run=lambda *a, **kw: pytest.fail("should not call humanizer"))
    assert res.rc == EXIT_LINT
    assert expected_err in res.message


def test_finalize_fact_safety_saves_stderr(paths, write_config, tmp_path):
    write_config(notify={"alert_on_error": False})
    cfg = load_config(paths)
    draft = tmp_path / "fs.md"
    draft.write_text("Mieliśmy 12 awarii w tygodniu przez brak idempotencji.\n")

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="FACT_SAFETY_BLOCKED: lost number 12")

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_FACT_SAFETY
    assert (tmp_path / "fs.factsafety.txt").exists()
    assert not (tmp_path / "fs.final.txt").exists()


def test_finalize_humanizer_exit3_hard_stops_and_alerts(paths, write_config, tmp_path, monkeypatch):
    write_config(notify={"alert_on_error": True})
    cfg = load_config(paths)
    draft = tmp_path / "err.md"
    draft.write_text("Konkretny komentarz ekspercki o kosztach ewaluacji modeli.\n")

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "linkedin_agent.textgate.report_problem",
        lambda c, key, title, details: alerts.append((key, details)) or True,
    )

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 3, stdout="", stderr="claude quota error")

    res = finalize_draft(paths, cfg, "comment", draft, run=fake_run)
    assert res.rc == EXIT_HUMANIZER_ERROR
    assert not (tmp_path / "err.final.txt").exists()
    assert len(alerts) == 1
    assert alerts[0][0] == "humanizer"


@pytest.mark.parametrize(
    ("check_rc", "rc", "keys"), [(1, EXIT_LINT, []), (2, EXIT_HUMANIZER_ERROR, ["strip-watermarks"])]
)
def test_broken_strip_check_is_a_gate_failure_not_lint(paths, write_config, tmp_path, monkeypatch, check_rc, rc, keys):
    strip = tmp_path / "strip.py"
    strip.touch()
    write_config(writing={"engine": "opus", "strip_bin": str(strip), "copywriting_skill": str(strip)})
    draft = tmp_path / "d.md"
    draft.write_text("Konkretny komentarz ekspercki o kosztach ewaluacji modeli.\n")
    seen = []
    monkeypatch.setattr("linkedin_agent.textgate.report_problem", lambda c, key, t, d: seen.append(key) or True)

    def run(cmd, **kw):
        out = "" if str(strip) in cmd else draft.read_text()
        return subprocess.CompletedProcess(cmd, check_rc if "--check" in cmd else 0, stdout=out, stderr=ENGINE_LINE)

    res = finalize_draft(paths, load_config(paths), "comment", draft, run=run)
    assert (res.rc, seen) == (rc, keys)


def test_finalize_rejects_unverified_introduced_numbers_unless_in_proof(paths, write_config, tmp_path):
    if not REAL_STRIP.exists():
        pytest.skip("global strip-watermarks.py not present")
    write_config(writing={"engine": "opus", "strip_bin": str(REAL_STRIP)}, notify={"alert_on_error": False})
    cfg = load_config(paths)
    draft = tmp_path / "num.md"
    draft.write_text("Na produkcji warto mierzyć koszt fallbacku modeli.\n")

    def fake_run(cmd, **kw):
        if "--engine" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Na produkcji koszt fallbacku spada o 47% przy dobrym routingu.\n", stderr=ENGINE_LINE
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


def test_report_problem_goes_to_alert_to_worker(monkeypatch, capsys):
    cfg = parse_config({})
    calls = []
    rc = [0]

    def run(cmd, **kw):
        calls.append((cmd, kw["input"]))
        return subprocess.CompletedProcess(cmd, rc[0], stdout="", stderr="spool full")

    monkeypatch.setattr("linkedin_agent.notify._run", run)
    monkeypatch.setattr("linkedin_agent.notify.find_cli", lambda name: f"/bin/{name}")
    base = ["/bin/alert-to-worker", "report", "--source", "linkedin-agent", "--key", "k", "--project", "LINKEDIN-AGENT"]
    assert report_problem(cfg, "k", "T", "details") is True
    assert calls[-1] == ([*base, "--title", "T"], "details")
    assert report_problem(cfg, "k", "T", "d", needs_owner=True) is True
    assert calls[-1][0][len(base) + 2 : -1] == ["--needs-owner", "access", "--question"]
    rc[0] = 1
    assert report_problem(cfg, "k", "T", "d") is False and "spool full" in capsys.readouterr().err

    monkeypatch.setattr("linkedin_agent.notify._run", lambda *a, **kw: (_ for _ in ()).throw(OSError("gone")))
    assert report_problem(cfg, "k", "T", "d") is False
    monkeypatch.setattr("linkedin_agent.notify.find_cli", lambda name: None)
    assert report_problem(cfg, "k", "T", "d") is False
    assert report_problem(parse_config({"notify": {"alert_on_error": False}}), "k", "T", "d") is False


def test_runner_alerts_on_failure_and_respects_weekend_and_skip(paths, write_config, monkeypatch):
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
        notify_error=lambda c, k, t, d, **kw: alerts.append((t, d)) or True,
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
        notify_error=lambda c, k, t, d, **kw: alerts.append((t, d)) or True,
    )
    assert r_skip("morning", now=False) == 0
    assert calls == []

    # Failed session must trigger an alert
    r_fail = SessionRunner(
        paths,
        cfg,
        run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0),
        run_agent=lambda cmd, **kw: 1,
        sleep=lambda s: None,
        clock=lambda: mon,
        rand=lambda: 0.9,
        notify_error=lambda c, k, t, d, **kw: alerts.append((t, d)) or True,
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


def test_review_regressions_p1_and_p2(paths, write_config, tmp_path):
    """Regression suite for all P1/P2 findings from Codex review and GPT-6.3 Astra."""
    from linkedin_agent import doctor

    # 1. runner.model must be claude-opus-5-6
    with pytest.raises(ConfigError, match=r"runner\.model"):
        parse_config({"runner": {"claude_bin": "claude", "model": "opus"}})

    # 2. proof.json string "false" must NEVER be coerced to public=True
    paths.proof.write_text(
        json.dumps(
            {
                "cards": [
                    {
                        "id": "bad-bool",
                        "role": "architekt",
                        "stage": "production",
                        "claim": "Poufne 99%",
                        "date": "2026-12-01",
                        "source": "wew",
                        "public": "false",
                    }
                ]
            }
        )
    )
    cards, errs = load_proof_cards(paths)
    assert cards == [] and any("boolean" in e for e in errs)
    assert "99%" not in load_proof_numbers(paths)

    # 3. Percent sign preserved: "47" customers must NOT authorize "47%"
    paths.proof.write_text(
        json.dumps(
            {
                "cards": [
                    {
                        "id": "cust-47",
                        "role": "architekt",
                        "stage": "production",
                        "claim": "Obsłużyliśmy 47 klientów",
                        "date": "2026-12-01",
                        "source": "crm",
                        "public": True,
                    }
                ]
            }
        )
    )
    nums = load_proof_numbers(paths)
    assert "47" in nums and "47%" not in nums

    # 4. verify_gated_file rejects wrong kind (followup SHA cannot be logged as post)
    f = tmp_path / "f.final.txt"
    f.write_text("Szkic wiadomości po rozmowie.\n")
    from linkedin_agent.textgate import sha256_text

    paths.textgate.write_text(
        json.dumps(
            {
                "status": "ok",
                "engine": "opus",
                "kind": "followup",
                "sha256": sha256_text("Szkic wiadomości po rozmowie."),
            }
        )
        + "\n"
    )
    ok_post, _, reason_post = verify_gated_file(paths, str(f), expected_kind="post")
    assert not ok_post and "kind=post" in reason_post
    ok_fu, _, _ = verify_gated_file(paths, str(f), expected_kind="followup")
    assert ok_fu

    # 5. Uncommitted post intent reserves daily post slot so crash cannot double-post
    now = datetime(2026, 12, 21, 9, 0)  # Monday (post day)
    write_config(mode="live", post_days=["mon"], limits_per_day={"post": 1}, limits_per_session={"post": 1})
    cfg = load_config(paths)
    store = Store(paths)
    store.record_intent("post", "draft", dry=False, now=now)
    u = usage(cfg, [], {"started": now.isoformat(timespec="seconds")}, now, intents=store.intents())
    assert not u.allows("post")

    # 6. Stale/empty report on rc=0 triggers an alert
    alerts: list[tuple[str, str]] = []
    r = SessionRunner(
        paths,
        cfg,
        run=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0),
        run_agent=lambda cmd, **kw: 0,  # writes no report!
        sleep=lambda s: None,
        clock=lambda: now,
        rand=lambda: 0.9,
        notify_error=lambda c, k, t, d, **kw: alerts.append((t, d)) or True,
    )
    assert r("morning", now=True) == 0
    assert len(alerts) == 1

    # 7. Relationships metrics: dry excluded, duplicates deduped, reply rate <= 1.0
    store.append(
        make_row(
            cfg,
            {"slot": "morning"},
            "comment",
            "https://www.linkedin.com/posts/t1",
            author="Host A",
            text="Komentarz",
            target_tier="A",
            now=now,
        )
    )
    for _ in range(3):
        record_relation(
            paths,
            author="Host A",
            profile_url="https://www.linkedin.com/in/host-a/",
            event="author_replied",
            tier="A",
            thread_url="https://www.linkedin.com/posts/t1",
            comment_id="c1",
            dry=False,
            now=now,
        )
    record_relation(
        paths,
        author="Host B",
        profile_url="https://www.linkedin.com/in/host-b/",
        event="podcast_invite",
        tier="A",
        dry=True,
        now=now,
    )
    m = compute_metrics(paths, days=7, now=now)
    assert m["tier_ab_reply_rate"] == 1.0
    assert m["outcomes"]["author_replied"] == 1
    assert m["outcomes"]["podcast_invite"] == 0

    # 8. Hard anti-ban cap rejects legacy 8/22/55 limits in parse_config
    with pytest.raises(ConfigError, match=r"limits_per_session\.comment"):
        parse_config({"limits_per_session": {"comment": 8}})
    with pytest.raises(ConfigError, match=r"limits_per_day\.comment"):
        parse_config({"limits_per_day": {"comment": 22}})
    with pytest.raises(ConfigError, match=r"limits_per_day\.like"):
        parse_config({"limits_per_day": {"like": 55}})

    # 9. ---SOURCES--- exception applies ONLY to post with >=2 independent HTTPS domains
    if REAL_STRIP.exists():
        write_config(writing={"engine": "opus", "strip_bin": str(REAL_STRIP)}, notify={"alert_on_error": False})
        cfg_gate = load_config(paths)
        same_host_post = tmp_path / "same_host_post.md"
        same_host_post.write_text(
            ("Wdrożenie modeli na produkcji przyniosło 999% wzrostu kosztów przy braku limitów. " * 4)
            + "\n\n---SOURCES---\nhttps://example.com/a#1\nhttps://www.example.com/a#2\n"
        )

        def fake_run_ok(cmd, **kw):
            if "--engine" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=kw["input"] + "\n", stderr=ENGINE_LINE)
            return subprocess.run(cmd, **kw)

        res_same = finalize_draft(paths, cfg_gate, "post", same_host_post, run=fake_run_ok)
        assert res_same.rc == EXIT_LINT and "unverified numbers" in res_same.message

        # Comment with 2 distinct domains still cannot bypass proof.json
        sourced_comment = tmp_path / "sourced_comment.md"
        sourced_comment.write_text(
            "Na produkcji widzieliśmy 999% skok kosztów.\n\n---SOURCES---\nhttps://a.example/1\nhttps://b.example/2\n"
        )
        res_comment = finalize_draft(paths, cfg_gate, "comment", sourced_comment, run=fake_run_ok)
        assert res_comment.rc == EXIT_LINT and "unverified numbers" in res_comment.message

        # Post with 2 independent HTTPS domains passes
        two_domains_post = tmp_path / "two_domains_post.md"
        two_domains_post.write_text(
            ("Nowy raport pokazuje 999% wzrostu użycia agentów w firmach w ostatnim kwartale. " * 4)
            + "\n\n---SOURCES---\nhttps://source-one.example/report\nhttps://source-two.example/analysis\n"
        )
        res_two = finalize_draft(paths, cfg_gate, "post", two_domains_post, run=fake_run_ok)
        assert res_two.rc == EXIT_OK
    checks = {c.name: c for c in doctor.run_checks(paths)}
    assert checks["limits"].ok is True


def test_runner_agent_and_effort_are_pinned():
    for bad in ({"agent": "other"}, {"effort": "high"}):
        with pytest.raises(ConfigError):
            parse_config({"runner": bad})


def test_text_finalized_by_unknown_engine_is_ungated(tmp_path):
    from types import SimpleNamespace

    from linkedin_agent.textgate import sha256_text, verify_gated_file

    f = tmp_path / "t.txt"
    f.write_text("Tekst", encoding="utf-8")
    log = tmp_path / "textgate.jsonl"
    row = {"status": "ok", "sha256": sha256_text("Tekst"), "kind": "post", "engine": "other"}
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert not verify_gated_file(SimpleNamespace(textgate=log), str(f))[0]
    for engine in ("gemini", "opus"):
        log.write_text(json.dumps({**row, "engine": engine}) + "\n", encoding="utf-8")
        assert verify_gated_file(SimpleNamespace(textgate=log), str(f))[0]
