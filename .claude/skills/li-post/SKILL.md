---
name: li-post
description: >-
  Write a practitioner-expert LinkedIn post in Polish (primary market) using
  real production decisions from data/proof.json, aligned with global
  copywriting/SKILL.md and gated via bin/li finalize.
---

# li-post

Turns one verified production decision, cost, or lesson into a sharp LinkedIn
post that positions Mateusz Pilecki as an AI systems practitioner worth inviting
to podcasts, webinars, and B2B collaborations.

## Before you write

1. Read `data/voice.md`, `data/topics.md`, `data/proof.json` (only `public: true`
   cards), and the global `copywriting/SKILL.md`.
2. Read `hooks.json` in this folder to choose the strongest concrete opening.
3. **Unattended session rule (critical):** when running inside `linkedin-session`
   without a human, NEVER ask interactive questions ("ask for three past posts",
   "Reply yes to log it"). If there is no verified `public: true` proof card or
   2-source verified topic for today, skip the post and log `Pominięte: brak zweryfikowanych faktów na post`.

## Format (aligned with global `copywriting/SKILL.md`)

- **Opening (first 140 chars):** one concrete, high-signal claim or production
  consequence that survives mobile truncation.
- **Body:** natural 2 to 3 sentence paragraphs (NEVER one-sentence-per-line
  bro-poetry walls). Dissect the decision, what failed or cost money/time, what
  alternative was rejected, and the takeaway.
- **Close:** one specific question only this post could ask (never "Co sądzicie?" or "Agree?").
- **Length:** 900 to 1300 characters working target (hard gate: 200 to 1800 chars).
- **Hashtags:** 0 to 2 real category tags at the very end (never more than 2).
- **Links:** zero URLs in the post body. If a link is needed, put it in a
  separate `first_comment` draft finalized with `bin/li finalize --kind first_comment`.
- **Zero placeholders, zero fabrication:** NEVER write `{{your number}}`,
  `[UZUPEŁNIJ]`, or invented stats. Every number must come from `data/proof.json`
  (`public: true`) or two verified sources listed under `---SOURCES---` in the draft.
- **Zero em-dashes (`—`), en-dashes (`–`), or `" - "` pauses.**

## Finalization (mandatory)

Write the brief to `data/drafts/<YYYY-MM-DD>-post.brief.txt`, let Gemini write the draft
(`linkedin-session` section 0b step 2) into `data/drafts/<YYYY-MM-DD>-post.md` and run:

```bash
bin/li finalize --kind post --draft data/drafts/<YYYY-MM-DD>-post.md
```

Publish ONLY the exact contents of `data/drafts/<YYYY-MM-DD>-post.final.txt` and
log via `bin/li log post --url <url> --text-file <final> [--proof-id <id>]`.
