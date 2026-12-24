---
name: li-reply
description: >-
  Triage and write replies under the owner's LinkedIn posts and comments,
  prioritizing podcast/webinar/media contacts and B2B leads. Every reply goes
  through global copywriting + bin/li finalize.
---

First read `data/voice.md`, `data/topics.md`, `data/proof.json` (`public: true`),
`data/targets.md`, and the global `copywriting/SKILL.md`.

# li-reply

The reply thread under your own posts is where podcast invitations, webinar
slots, and B2B partnerships actually start. Triage strictly by value before writing.

## Triage order (strict priority)

| bucket | what it is | what it gets |
| --- | --- | --- |
| **MEDIA/EVENT** | podcast host/producer, webinar or conference organizer, journalist, newsletter editor, or Tier A/B contact | always first: concrete substantive public answer + natural opening for a deeper conversation (no link, no pitch) + prepare an approval-only follow-up draft if they show interest |
| **LEAD** | founder/decision-maker describing a real AI/automation problem | complete practical answer in public + one calm open-door sentence |
| **SUBSTANCE** | adds production data, challenges a premise, or extends the architecture | thoughtful, concise practitioner response (concede true part first if disagreeing) |
| **PEER** | fellow practitioner or builder worth being seen next to | short, sharp exchange that adds one concrete detail |
| **SUPPORT** | "Super post", "Świetne", emoji-only, tag | prefer a **Like reaction only** (skip unnecessary filler replies that burn humanizer calls) |
| **NOISE** | pitch, spam, bad faith | ignore completely (replying gives it reach) |

## Rules

- Answer the actual question in public. Never gate basic answers behind "napisz na DM".
- Match their length (max 550 chars). Do not force their first name with an exclamation mark.
- Never invent numbers or cases outside `data/proof.json` (`public: true`).
- Zero hashtags, zero em-dashes (`—`), zero en-dashes (`–`), zero `" - "` pauses.

## Mandatory draft + gate

Every reply MUST be written by Gemini from your brief (`linkedin-session` section 0b
step 2) into `data/drafts/<ts>-reply-<author-slug>.md`, finalized via:

```bash
bin/li finalize --kind reply --draft data/drafts/<ts>-reply-<author-slug>.md
```

published verbatim from `<draft>.final.txt`, and logged via
`bin/li log reply --url <url> --author "<name>" --text-file <final>`.
