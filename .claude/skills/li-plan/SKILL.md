---
name: li-plan
description: >-
  Build the weekly LinkedIn plan (Polish primary market) centered on real
  production decisions from data/proof.json and target tiers in data/targets.md.
---

# li-plan

Run interactively with the owner once a week to populate `data/plan.md`. Never
block unattended sessions with questions.

## Input

Read `data/voice.md`, `data/topics.md`, `data/proof.json` (`public: true`),
`data/targets.md`, `data/log.jsonl`, and `bin/li metrics --days 14`.

## Weekly post cadence (3 posts/week default: Mon, Wed, Fri)

Quality and practitioner depth beat daily volume. Mix across the week:

| type | cadence | purpose |
| --- | --- | --- |
| **Z wdrożenia (Proof)** | 1 per week | dissect one real production decision from `data/proof.json` with its cost, failure mode, and alternative |
| **Opinia praktyka (Opinion)** | 1 per week | a clear architectural or business stance backed by mechanism, not hype |
| **Lekcja z porażki / Warsztat (Teach)** | 1 per week | what broke in production and the exact safeguard that fixed it |
| **Wystąpienie / Rozmowa (Authority)** | 1 per fortnight (only when a real talk/podcast happened) | key takeaway from a real appearance, naturally signalling openness to podcast/webinar invites |

## Target engagement mix (`data/targets.md`)

- **Tier A (Podcast hosts & producers):** monitor posts <36h, build 3-5 high-value comments over 2-4 weeks before any warm follow-up draft.
- **Tier B (Webinar/conference/community organizers):** watch for topic gaps and speaker calls.
- **Tier C (SaaS/agency founders & B2B partners):** contribute production mechanisms.
- **Tier D (Tech editors & newsletters):** share concise, verified practitioner context.

Write the resulting schedule to `data/plan.md`. Zero em-dashes or en-dashes.
