# Chat options guide

What every part of the Chat page does, what limits apply and where it lives in the code (`chat-api/main.py`,
`chat-api/briefs.py`, `chat-api/static/chat.js`). Numbers are from the code on 2026-12-16.

## The one-line answer

Chat is a small public chat that answers questions about the six naveenlabs projects (Trust, Radar, Blueprints, TradFi,
Web3, Chat) and anything else. It runs **gemma3:4b** on the shared server's CPU through Ollama, with no paid model.
**Code decides first** (limits, keyword screens, which project the question is about) and **code checks last** (a safety
model and a number check); the model writes the reply in between.

## What you see and what each control does

| Control | What it does | Model used? |
|---|---|---|
| Message box (up to 1,000 characters) | Sends your question | Yes, unless a gate stops it |
| Project chips (for example "How is Trust built?") | Asks a ready-made question about that project; the project is sent with it | Yes |
| **More on the architecture / strengths / intelligence** (appear under a project answer) | Asks for a deeper answer on one section of that project's brief | Yes |
| **Show the checked brief** (under a project answer) | Prints the project's whole checked brief as written | **No model** |
| Notice text at the bottom | Says it is an experimental small model, can be wrong, nothing you type is stored | n/a |

## What happens to a question, in order

1. **Rate limit:** 10 questions a minute per visitor (429 "Too many requests, slow down").
2. **Daily cap:** 50 a day per visitor and 1,000 a day for the whole site (429 "Daily limit reached, come back tomorrow").
3. **Keyword screens:** self-harm wording gets a support-line message; blocked topics get a refusal. Instant, no model.
4. **Which project is it about?** `route()` picks the project the question names, otherwise the page's current project when
   the question looks like a follow-up. Also decides if it is a project question at all.
5. **Show the checked brief:** if that button was pressed, the brief is returned now and no model runs.
6. **Free slot?** Only 2 answers are generated at a time; otherwise 503 "Busy, try again in a few seconds" with a 5 second retry.
7. **Guard on the question:** Llama Guard 3 (1B) judges it; unsafe gets a refusal, or the support line for self-harm,
   and the slot is freed. If the guard cannot answer, the message passes on the keyword screens alone and a warning is logged.
8. **The model answers:** gemma3:4b streams the reply, at most 600 tokens. A project answer gets the whole project brief in
   the prompt, at temperature 0. A general question gets the base prompt.
9. **Checks on the way out:** the streamed text is screened for blocked content; the guard judges the whole exchange and
   an unsafe one replaces the answer; for a project answer **code checks every number against the brief**, and a number
   the brief does not hold replaces the answer with the checked section.
10. **If the model is unreachable:** 503 "Model unavailable, try again shortly".

## The checked briefs

One Markdown brief per project in `chat-api/briefs/`: an intro, then architecture, strengths and intelligence sections.
They exist because a small model invents facts about projects it has never seen; the answer is written from the brief,
and numbers are checked against it by code. A banned-word check keeps brand names out of the briefs.

## Limits and caveats

- Small model: it can be wrong, especially on general questions (no brief to check against).
- Nothing you type is stored by the app.
- Guard and keyword screens are not perfect: the keyword screens miss paraphrases, which is what the guard is for; if the
  guard is down the screens still run.
- Limits live in memory and reset when the container restarts.

## Answers I can give safely

- "Why gemma3:4b?" It was chosen over a faster 1.5B model that got test answers wrong; the price is seconds per reply on a CPU.
- "How do you stop it making things up about the projects?" Answers are written from a checked brief at temperature 0, and
  code checks every number against it.
- "Why a guard model and keyword screens?" Keywords are instant and free but miss paraphrases; the trained guard catches more.
- "Is anything stored?" No, and the limits are counted in memory.

## Do not claim

- That general answers are reliable.
- That the guard is fail-closed: it fails open to the keyword screens.
- That limits survive a restart.

## Try it

Example questions to try, with what to expect, are in `test-data/README.md` next to this file.
