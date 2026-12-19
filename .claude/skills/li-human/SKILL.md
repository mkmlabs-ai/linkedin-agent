---
name: li-human
description: >-
  DEPRECATED as a publish gate (replaced by global copywriting skill +
  bin/li finalize using /usr/local/bin/humanizer --engine gemini and
  strip-watermarks.py --check). Keep detect.py only as an optional local
  diagnostic metric.
---

# li-human (optional diagnostic only)

**Do NOT use `li-human` to prepare or approve outbound LinkedIn text.**

Every outbound post, comment, reply, first comment, and follow-up draft MUST go
through:
1. Global `copywriting` skill (`/home/ubuntu/orca/projects/BRAIN/claude/skills/copywriting/SKILL.md`)
2. `bin/li finalize --kind <kind> --draft <file>` (which runs `/usr/local/bin/humanizer --engine gemini` and `strip-watermarks.py --in-place` + `--check`).

`detect.py` in this folder may be run purely as a read-only local diagnostic
metric; `humanize.py` is no longer part of the publishing chain.
