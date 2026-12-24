# linkedin-agent

Agent that runs the owner's LinkedIn account in Ego Lite via Claude Code (`claude --model claude-opus-5-6`). Primary market: Polish (`language: "pl"`). See README.md.

## Scheduled session rules (`linkedin-operator`)

When invoked with `Run the linkedin-session skill for slot=<slot>...`:
- You run exactly one session of the `linkedin-session` skill for the slot given in the prompt. Load that skill first (`.agents/skills/linkedin-session/SKILL.md`) and follow it step by step.
- Fail fast at session start if `data/voice.md` or `data/topics.md` are still unfilled templates.
- Every outbound text (post, comment, reply, first comment, or approval-only follow-up draft) MUST follow the global `copywriting` skill (`/home/ubuntu/orca/projects/BRAIN/claude/skills/copywriting/SKILL.md` or `writing.copywriting_skill` in config) be drafted by `/usr/local/bin/humanizer --draft` from your brief (you choose the target, facts and angle, you do not write the text yourself), and pass through `bin/li finalize --kind <kind> --draft <file>` (which runs `/usr/local/bin/humanizer` and `strip-watermarks.py --check`).
- Hard stop on any humanizer error (`exit 3`): NEVER publish raw unhumanized text, never switch the engine yourself (Gemini 4 Neon Medium writes and humanizes, the humanizer falls back to Claude Opus 5.6 on its own), and let the runner/gate report it to a repair worker (`alert-to-worker`, source `linkedin-agent`). Never message the owner yourself.
- Before submitting any live action, record pre-publish intent (`bin/li intent`), publish the exact contents of `*.final.txt`, and log with `bin/li log ... --text-file <final>`. `bin/li log` rejects any ungated outbound text (`UNGATED`, exit 2).
- Use the host-appropriate browser: `ego-browser` (Ego Lite) on macOS, or Camoufox (`~/.camoufox/linkedin` via `bin/li browser ...` and `garaz-socks` `socks5://127.0.0.1:1080`) on Linux (`dedi_mati_ovh`).
- Work only inside the project root (the current directory). Do not edit files outside `data/`.
- Do not change `data/config.json`. Finish with the report from section 7 written to the path given in the prompt.

## Interactive usage

- If `data/config.json` does not exist or `bin/li doctor` reports `voice.md`/`topics.md`/`proof.json` as missing or template, offer to run the `setup` skill and run it on "yes".
- "zatrzymaj agenta" / "stop the agent" = `bin/li stop`; "wznów" / "resume" = `bin/li resume`.
- "przełącz na live" / "go live" = set `"mode": "live"` in `data/config.json` after one confirmation; "tryb próbny" / "dry run" = `"mode": "dry_run"`.
- "co dziś zrobił agent?" / "what did the agent do?" = `bin/li status`, `bin/li metrics`, plus the latest file in `data/reports/`, summarised in plain Polish.

## Project rules

- Skills live in `.claude/skills/` (symlinked at `.agents/skills/`): `linkedin-session` (operator playbook), `setup` (first-run wizard), `li-post`, `li-comment`, `li-reply`, `li-plan`, `li-human` (optional diagnostic metric only, never replaces `bin/li finalize`).
- CLI: `bin/li` (state, limits, intent, finalize, log, relation, metrics, runner, schedule, doctor). Code in `src/linkedin_agent/`, tests in `tests/`.
- Private state is `data/` (git-ignored): config, voice, topics, proof, targets, plan, log, intents, textgate, relationships, drafts, reports. Never commit anything from `data/` and never copy personal facts into tracked files.
- Mode: `data/config.json` `mode` = `dry_run` or `live`. Emergency stop: `touch data/STOP`.
- No external posting APIs. Browser = Ego Lite on macOS, Camoufox (`~/.camoufox/linkedin` via `bin/li browser ...` + `garaz-socks`) on Linux.
- Before committing: `uv run --no-project --with pytest python -m pytest` and `uvx ruff check .`.
