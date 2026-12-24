---
name: li-comment
description: >-
  Write practitioner-expert LinkedIn comments (1-2 tight sentences: mechanism
  and consequence) that earn replies from podcast hosts, webinar organizers,
  and B2B founders. Every comment goes through global copywriting + bin/li finalize.
---

First read `data/voice.md`, `data/topics.md`, `data/proof.json` (only `public: true`
cards), and the global `copywriting/SKILL.md`. Match the language of the target
post (primary market: Polish).

# li-comment

Commenting is the main lever for earning podcast, webinar, and B2B collaboration
invitations. A comment that exposes a real production mechanism or hidden cost
makes hosts and founders click the profile. A generic compliment is invisible.

## Input

The full post text, author name, role, and profile URL read from the feed or
`data/targets.md`. If the full post cannot be read, skip it.

## Practitioner archetypes (pick by substance, never rotate mechanically)

| archetype | when to use | shape |
| --- | --- | --- |
| **brakujacy_warunek** | post is right in theory but breaks in production | name the exact failure mode or operational cost (e.g. duplicate CRM writes on lost response needing an idempotency key, eval cost, model fallback) and its consequence |
| **z_wdrozenia** | you have a matching `public: true` card in `data/proof.json` | share one concrete production decision, its cost/denominator, and why it applies to the author's point |
| **rama_decyzyjna** | post debates X vs Y without a clear rule | give a 2-sentence decision boundary showing when X wins and when Y wins |
| **pytanie_hosta** | post opens a strong topic with an unasked operational angle | ask one sharp question a podcast host would want to ask on air (never "curious to hear") |
| **korekta_mitu** | post states a factual or architectural misconception | concede the valid premise first, then state the precise mechanism briefly and calmly |

## Strict rules

- **1 to 2 tight sentences** (at most 3 if a production mechanism truly needs it; max 650 chars).
- **Mechanism + consequence tied directly to the author's thesis.** Do not restate the post.
- **No forced author first name** and no praise openers ("Świetny post", "Super wpis", "Great post", "Zgadzam się w 100%").
- **No emoji openers, no hashtags, no links.**
- **Zero pitch, zero CTA, zero mention of MKM Labs** in comments under other people's posts (the company works through the profile, never through comment spam).
- **Zero invented numbers or stories.** Only cite figures, dates, or case studies that exist verbatim in a `public: true` card in `data/proof.json`. Without a matching card, write strictly conditional mechanism/effect analysis.
- **Zero em-dashes (`—`), en-dashes (`–`), or `" - "` pauses.**

## Finalization (mandatory)

Never use local `li-human` as the publish gate. Write a brief per comment and let
Gemini write the draft (`linkedin-session` section 0b step 2) into
`data/drafts/<ts>-comment-<author-slug>.md`, then run:

```bash
bin/li finalize --kind comment --draft data/drafts/<ts>-comment-<author-slug>.md
```

Publish ONLY the exact contents of `<draft>.final.txt` and log with
`--archetype <archetype>` (and `--proof-id <id>` if a proof card was used).
