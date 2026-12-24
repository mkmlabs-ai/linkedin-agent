"""Command line entry point: ``bin/li <command>``.

init                              copy templates/ into data/ (never overwrites)
status                            mode, today's counters, remaining limits
can ACTION                        exit 0 if ACTION is within limits
target URL [--author NAME] [--action comment|reply|like]
                                  exit 0 if URL is new (comment: and author not in cooldown)
intent ACTION --url U [--author A]
                                  record pre-publish intent (prevents duplicate on crash)
finalize --kind K --draft FILE    run mandatory writing gate (copywriting + humanizer + strip)
log ACTION --url U [--author A] [--text-file F] [--dry] [--archetype X] [--tier T] [--proof-id P]
relation --author A --profile-url U --event E [...]
                                  record relationship / outcome event
metrics [--days 7]                weekly expert positioning & outcome metrics
pause                             sleep a random human-like pause
typing-delay                      print a random per-key delay in ms
session-start SLOT / session-end  mark the session window
run SLOT [--now]                  one scheduled session (used by launchd)
doctor [--json]                   check Python, claude, humanizer, strip-watermarks, config, proof, targets
stop [REASON] / resume            pause or resume all sessions
schedule on|off|status            install or remove the launchd jobs
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from . import browser, doctor, scheduler
from .relationships import RELATION_EVENTS, compute_metrics, record_relation
from .runner import SessionRunner
from .settings import ACTIONS, OUTBOUND_TEXT_ACTIONS, SLOTS, ConfigError, Paths, load_config, project_root
from .state import Store, check_target, make_row, now_iso, read_text, usage
from .targets import TIERS, target_tier_for_author
from .textgate import OUTBOUND_KINDS, finalize_draft, gated_engine, verify_gated_file

TEMPLATES = {
    "config.example.json": "config.json",
    "voice.example.md": "voice.md",
    "topics.example.md": "topics.md",
    "plan.example.md": "plan.md",
    "proof.example.json": "proof.json",
    "targets.example.md": "targets.md",
}


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1))


def cmd_init(paths: Paths, _: argparse.Namespace) -> int:
    for sub in (paths.data, paths.drafts, paths.reports, paths.logs):
        sub.mkdir(parents=True, exist_ok=True)
    for src, dst in TEMPLATES.items():
        source = paths.templates / src
        if not source.exists():
            continue
        target = paths.data / dst
        if target.exists():
            print(f"keep    {target.relative_to(paths.root)}")
        else:
            shutil.copyfile(source, target)
            print(f"created {target.relative_to(paths.root)}")
    return 0


def cmd_status(paths: Paths, _: argparse.Namespace) -> int:
    cfg, store = load_config(paths), Store(paths)
    session = store.session()
    u = usage(cfg, store.entries(), session, intents=store.intents())
    _print_json(
        {
            "mode": cfg.mode,
            "language": cfg.language,
            "stop_file": paths.stop.exists(),
            "session": session,
            "today": u.today,
            "week": u.week,
            "this_session": u.session,
            "remaining_session": u.remaining,
            "post_day": u.post_day,
        }
    )
    return 0


def cmd_can(paths: Paths, a: argparse.Namespace) -> int:
    cfg, store = load_config(paths), Store(paths)
    u = usage(cfg, store.entries(), store.session(), intents=store.intents())
    if u.allows(a.action):
        print("OK")
        return 0
    if a.action == "post" and not u.post_day:
        print("LIMIT post: today is not a posting day (config post_days)")
    else:
        week_count = (u.week or {}).get(a.action, 0)
        print(f"LIMIT {a.action}: session {u.session[a.action]}, day {u.today[a.action]}, week {week_count}")
    return 1


def cmd_target(paths: Paths, a: argparse.Namespace) -> int:
    cfg, store = load_config(paths), Store(paths)
    tier = target_tier_for_author(paths, a.author)
    ok, reason = check_target(
        cfg,
        store.entries(),
        a.url,
        a.author,
        action=a.action,
        intents=store.intents(),
        target_tier=tier,
    )
    print("OK" if ok else f"SKIP {reason}")
    return 0 if ok else 1


def cmd_intent(paths: Paths, a: argparse.Namespace) -> int:
    cfg, store = load_config(paths), Store(paths)
    store.record_intent(a.action, a.url, a.author, dry=a.dry or not cfg.live)
    print("INTENT", a.action)
    return 0


def cmd_finalize(paths: Paths, a: argparse.Namespace) -> int:
    cfg = load_config(paths)
    res = finalize_draft(paths, cfg, a.kind, Path(a.draft))
    if res.rc == 0 and res.final_path:
        print(res.final_path)
        print(res.message)
    else:
        print(res.message, file=sys.stderr)
    return res.rc


def cmd_log(paths: Paths, a: argparse.Namespace) -> int:
    cfg, store = load_config(paths), Store(paths)
    sha = None
    if a.action in OUTBOUND_TEXT_ACTIONS:
        ok, sha, reason = verify_gated_file(paths, a.text_file, expected_kind=a.action)
        if not ok:
            print(f"error: {reason}", file=sys.stderr)
            return 2

    tier = a.tier or target_tier_for_author(paths, a.author)
    row = make_row(
        cfg,
        store.session(),
        a.action,
        a.url,
        a.author,
        read_text(a.text_file),
        a.dry,
        archetype=a.archetype,
        target_tier=tier,
        proof_id=a.proof_id,
        textgate_sha256=sha,
        engine=gated_engine(paths, sha, a.action) if sha else None,
    )
    store.append(row)
    print("LOGGED", row["action"], "dry" if row["dry"] else "live")
    return 0


def cmd_relation(paths: Paths, a: argparse.Namespace) -> int:
    cfg = load_config(paths)
    row = record_relation(
        paths,
        author=a.author,
        profile_url=a.profile_url,
        event=a.event,
        tier=a.tier or target_tier_for_author(paths, a.author),
        thread_url=a.thread_url,
        comment_id=a.comment_id,
        archetype=a.archetype,
        proof_id=a.proof_id,
        note=a.note or "",
        dry=a.dry or not cfg.live,
    )
    print("RELATION", row["event"], row["author"])
    return 0


def cmd_metrics(paths: Paths, a: argparse.Namespace) -> int:
    _print_json(compute_metrics(paths, days=a.days))
    return 0


def cmd_pause(paths: Paths, _: argparse.Namespace) -> int:
    p = load_config(paths).pause_seconds
    seconds = random.uniform(p.min, p.max)
    time.sleep(seconds)
    print(f"paused {seconds:.0f}s")
    return 0


def cmd_typing(paths: Paths, _: argparse.Namespace) -> int:
    t = load_config(paths).typing_delay_ms
    print(random.randint(int(t.min), int(t.max)))
    return 0


def cmd_session_start(paths: Paths, a: argparse.Namespace) -> int:
    Store(paths).start_session(a.slot)
    return cmd_status(paths, a)


def cmd_session_end(paths: Paths, _: argparse.Namespace) -> int:
    cfg, store = load_config(paths), Store(paths)
    session, rows = store.session(), store.entries()
    started = session.get("started")
    drafts = sum(1 for r in rows if r.get("dry") and started and str(r["ts"]) >= started)
    done = usage(cfg, rows, session, intents=store.intents()).session
    _print_json({"session": session, "done": done, "dry_run_drafts": drafts})
    return 0


def cmd_doctor(paths: Paths, a: argparse.Namespace) -> int:
    checks = doctor.run_checks(paths)
    if a.json:
        _print_json(doctor.as_dicts(checks))
    else:
        for c in checks:
            print(f"{'OK ' if c.ok else 'FIX'}  {c.name:<16} {c.detail}")
            if not c.ok and c.fix:
                print(f"     {'':<16} -> {c.fix}")
    return 0 if all(c.ok for c in checks) else 1


def cmd_stop(paths: Paths, a: argparse.Namespace) -> int:
    paths.data.mkdir(parents=True, exist_ok=True)
    paths.stop.write_text(f"{now_iso()} {a.reason}\n", encoding="utf-8")
    print("STOPPED: no session will run until `bin/li resume`")
    return 0


def cmd_resume(paths: Paths, _: argparse.Namespace) -> int:
    if paths.stop.exists():
        print("STOP reason was:", paths.stop.read_text(encoding="utf-8").strip())
        paths.stop.unlink()
    print("RESUMED")
    return 0


def cmd_run(paths: Paths, a: argparse.Namespace) -> int:
    return SessionRunner(paths, load_config(paths))(a.slot, now=a.now)


def cmd_schedule(paths: Paths, a: argparse.Namespace) -> int:
    cfg = load_config(paths)
    if a.state == "on":
        for name in scheduler.install(paths, cfg):
            print("loaded", name)
    elif a.state == "off":
        scheduler.uninstall(cfg)
        print("removed")
    else:
        print("\n".join(scheduler.loaded(cfg)) or "no jobs loaded")
    return 0


def _enforce_live_browser_guards(paths: Paths, cfg, action: str, url: str, sha: str = "", *, target: str = "") -> None:
    """Enforce STOP file, limits, and pre-publish intent before any live browser submission."""
    if paths.stop.exists():
        raise RuntimeError("STOP file is present; refusing live browser action")
    store = Store(paths)
    intents = store.intents()
    has_intent = any(
        not row.get("dry") and row.get("action") == action and (action == "post" or row.get("url") == url)
        for row in intents
    )
    if not has_intent:
        raise RuntimeError(
            f"Missing pre-publish intent for live {action} (run `bin/li intent {action} --url ...` first)"
        )
    u = usage(cfg, store.entries(), store.session())
    if not u.allows(action):
        raise RuntimeError(f"Action limit reached for live {action}; refusing to publish")
    if store.was_submitted(action, target or url, sha):
        raise RuntimeError(f"Live {action} was already clicked once for this target; refusing to repeat it")


def cmd_browser(paths: Paths, a: argparse.Namespace) -> int:
    cfg = load_config(paths)
    action = a.browser_cmd
    # Enforce safety gates BEFORE re-execing Camoufox so violations fail fast.
    verified_text: str | None = None
    sha = ""
    if action in ("react", "comment", "reply", "post"):
        dry = a.dry or not cfg.live
        state_action = "like" if action == "react" else action
        if action in ("comment", "reply", "post"):
            ok, sha, reason = verify_gated_file(paths, a.text_file, expected_kind=action)
            if not ok:
                print(f"error: {reason}", file=sys.stderr)
                return 2
            verified_text = Path(a.text_file).read_text(encoding="utf-8").strip()
        if not dry:
            target_url = getattr(a, "url", "draft")
            _enforce_live_browser_guards(paths, cfg, state_action, target_url, sha)

    def on_submit(target: str) -> None:
        # Runs under the browser profile lock right before the public click: STOP, limits and
        # earlier clicks are checked again, and even a crash cannot lead to a second click.
        kind = "like" if action == "react" else action
        _enforce_live_browser_guards(paths, cfg, kind, getattr(a, "url", "draft"), sha, target=target)
        Store(paths).record_submit(kind, target, sha)

    if not browser.camoufox_importable():
        return browser.reexec_under_camoufox(cfg, paths, a.browser_argv)

    if action == "check-ip":
        _print_json(browser.check_ip(cfg))
    elif action == "check-session":
        _print_json(browser.check_session(cfg))
    elif action == "feed":
        _print_json(browser.extract_feed(cfg, limit=a.limit))
    elif action == "notifications":
        _print_json(browser.extract_notifications(cfg, limit=a.limit))
    elif action == "activity":
        _print_json(browser.extract_activity(cfg, a.profile_url, limit=a.limit))
    elif action == "search":
        _print_json(browser.search_posts(cfg, a.query, limit=a.limit))
    elif action == "probe-composer":
        _print_json(browser.probe_composer(cfg, post_url=a.post_url))
    elif action == "react":
        dry = a.dry or not cfg.live
        _print_json(browser.react_to_post(cfg, a.url, dry=dry, on_submit=on_submit))
    elif action == "comment":
        dry = a.dry or not cfg.live
        assert verified_text is not None
        _print_json(browser.comment_on_post(cfg, a.url, verified_text, dry=dry, on_submit=on_submit))
    elif action == "reply":
        dry = a.dry or not cfg.live
        assert verified_text is not None
        _print_json(
            browser.reply_to_comment(cfg, a.url, verified_text, anchor=a.anchor, dry=dry, on_submit=on_submit)
        )
    elif action == "post":
        dry = a.dry or not cfg.live
        assert verified_text is not None
        _print_json(browser.publish_post(cfg, verified_text, dry=dry, on_submit=on_submit))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="li", description="LinkedIn agent state and runner.")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("init", help="create data/ from templates").set_defaults(f=cmd_init)
    sp.add_parser("status").set_defaults(f=cmd_status)
    p = sp.add_parser("can")
    p.add_argument("action", choices=ACTIONS)
    p.set_defaults(f=cmd_can)
    p = sp.add_parser("target")
    p.add_argument("url")
    p.add_argument("--author")
    p.add_argument("--action", choices=("comment", "reply", "like"), default="comment")
    p.set_defaults(f=cmd_target)
    p = sp.add_parser("intent", help="record pre-publish intent to prevent duplicates on crash")
    p.add_argument("action", choices=ACTIONS)
    p.add_argument("--url", required=True)
    p.add_argument("--author")
    p.add_argument("--dry", action="store_true")
    p.set_defaults(f=cmd_intent)
    p = sp.add_parser("finalize", help="run mandatory writing gate (copywriting + humanizer + strip-watermarks)")
    p.add_argument("--kind", choices=OUTBOUND_KINDS, required=True)
    p.add_argument("--draft", required=True)
    p.set_defaults(f=cmd_finalize)
    p = sp.add_parser("log")
    p.add_argument("action", choices=ACTIONS)
    p.add_argument("--url", required=True)
    p.add_argument("--author")
    p.add_argument("--text-file")
    p.add_argument("--dry", action="store_true")
    p.add_argument("--archetype")
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--proof-id")
    p.set_defaults(f=cmd_log)
    p = sp.add_parser("relation", help="record relationship or outcome event")
    p.add_argument("--author", required=True)
    p.add_argument("--profile-url", required=True)
    p.add_argument("--event", choices=RELATION_EVENTS, required=True)
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--thread-url")
    p.add_argument("--comment-id")
    p.add_argument("--archetype")
    p.add_argument("--proof-id")
    p.add_argument("--note")
    p.add_argument("--dry", action="store_true")
    p.set_defaults(f=cmd_relation)
    p = sp.add_parser("metrics", help="print weekly expert positioning metrics")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(f=cmd_metrics)
    sp.add_parser("pause").set_defaults(f=cmd_pause)
    sp.add_parser("typing-delay").set_defaults(f=cmd_typing)
    p = sp.add_parser("session-start")
    p.add_argument("slot", choices=SLOTS)
    p.set_defaults(f=cmd_session_start)
    sp.add_parser("session-end").set_defaults(f=cmd_session_end)
    p = sp.add_parser("run", help="run one scheduled session")
    p.add_argument("slot", choices=SLOTS)
    p.add_argument("--now", action="store_true", help="skip the random start delay and weekend/skip gates")
    p.set_defaults(f=cmd_run)
    p = sp.add_parser("doctor", help="check that everything needed is installed")
    p.add_argument("--json", action="store_true")
    p.set_defaults(f=cmd_doctor)
    p = sp.add_parser("stop", help="pause the agent (creates data/STOP)")
    p.add_argument("reason", nargs="?", default="stopped by the owner")
    p.set_defaults(f=cmd_stop)
    sp.add_parser("resume", help="remove data/STOP").set_defaults(f=cmd_resume)
    p = sp.add_parser("schedule", help="manage scheduled jobs (systemd --user on Linux, launchd on macOS)")
    p.add_argument("state", choices=("on", "off", "status"))
    p.set_defaults(f=cmd_schedule)

    bp = sp.add_parser("browser", help="operate LinkedIn via Camoufox on Linux (garaz-socks + flock)")
    bsp = bp.add_subparsers(dest="browser_cmd", required=True)
    bsp.add_parser("check-ip", help="verify Camoufox exit IP via garaz-socks").set_defaults(f=cmd_browser)
    bsp.add_parser("check-session", help="verify authenticated LinkedIn session").set_defaults(f=cmd_browser)
    bf = bsp.add_parser("feed", help="read recent posts from home feed")
    bf.add_argument("--limit", type=int, default=10)
    bf.set_defaults(f=cmd_browser)
    bn = bsp.add_parser("notifications", help="read recent notifications")
    bn.add_argument("--limit", type=int, default=15)
    bn.set_defaults(f=cmd_browser)
    ba = bsp.add_parser("activity", help="read recent posts from a profile")
    ba.add_argument("profile_url")
    ba.add_argument("--limit", type=int, default=10)
    ba.set_defaults(f=cmd_browser)
    bs = bsp.add_parser("search", help="search recent LinkedIn posts")
    bs.add_argument("query")
    bs.add_argument("--limit", type=int, default=10)
    bs.set_defaults(f=cmd_browser)
    bpr = bsp.add_parser("probe-composer", help="safe dry-run test of comment composer (never submits)")
    bpr.add_argument("--post-url")
    bpr.set_defaults(f=cmd_browser)
    br = bsp.add_parser("react", help="react (Like) to a post")
    br.add_argument("--url", required=True)
    br.add_argument("--dry", action="store_true")
    br.set_defaults(f=cmd_browser)
    bc = bsp.add_parser("comment", help="comment on a post using a finalized text file")
    bc.add_argument("--url", required=True)
    bc.add_argument("--text-file", required=True)
    bc.add_argument("--dry", action="store_true")
    bc.set_defaults(f=cmd_browser)
    brp = bsp.add_parser("reply", help="answer one comment using a finalized text file")
    brp.add_argument("--url", required=True, help="comment permalink (commentUrn), or the post URL with --anchor")
    brp.add_argument("--anchor", help="fragment of the comment to answer; must match exactly one comment")
    brp.add_argument("--text-file", required=True)
    brp.add_argument("--dry", action="store_true")
    brp.set_defaults(f=cmd_browser)
    bpo = bsp.add_parser("post", help="publish a post using a finalized text file")
    bpo.add_argument("--text-file", required=True)
    bpo.add_argument("--dry", action="store_true")
    bpo.set_defaults(f=cmd_browser)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw_argv)
    if args.cmd == "browser":
        args.browser_argv = raw_argv[1:]
    try:
        return args.f(Paths(project_root()), args)
    except browser.CheckpointDetected as exc:
        print(f"CHECKPOINT: {exc}", file=sys.stderr)
        if exc.owner_only:
            Paths(project_root()).owner_verification.write_text(f"{now_iso()} {exc}\n", encoding="utf-8")
        return 3
    except browser.UncertainResult as exc:
        print(f"UNCERTAIN (do not retry, do not log as published): {exc}", file=sys.stderr)
        return 5
    except (ConfigError, FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
