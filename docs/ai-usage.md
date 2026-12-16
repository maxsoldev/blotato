# Human vs AI work

I used Claude Code heavily, and I want to be clear about it: AI wrote nearly all of the text and code in this repo. What I
brought was the direction, the questions, and the judgment about what mattered and what didn't sit right.

**How I set it up.** Before anything was built, I wrote a framing for how to approach the problem. I asked for every
decision to be grounded in primary sources (Meta's docs, Blotato's own help pages, DDIA, Enterprise Integration Patterns,
Release It!) rather than in the model's memory. I asked to start from the simplest design that works and then strain it,
one stress at a time: load spikes, network and hardware failures, duplicates, scale. And I asked for a critic and mock
interviews to attack it the way a real interviewer would, plus a short "context, decision, why, trade-off" trail for each
decision, so the reasoning is visible and not just the result.

**Where my review changed the design.** The first version came out of a long AI run. When I worked through it, several
things didn't hold up:

- _Do Meta's limits even matter, if the assignment says the platform layer exists?_ That question split "how we call Meta"
  (assumed) from "rules that change the automation" (one private reply per comment, the 24 h window, 750 replies per hour),
  and kept the design focused on the engine.
- _The design ignored a second automation for a user already in a flow._ Blotato runs both. To me that is a lost lead, and
  it started the biggest change in the design.
- _Why can't we tell which reply answers which question?_ Working through it showed that only typed text is ambiguous;
  button taps and swipe-replies can be routed exactly.
- Then I raised the cases that break simple routing: **one message that answers two questions**, and **people who type in
  a flurry** ("hey" … "sure" … "jane@x.com"). I suggested a small LLM to map replies to open questions. That became the
  settle window plus an interpreter with a rules fallback, where our own checks validate every value ([ADR 0024](./decisions/0024-independent-runs-open-questions.md)).
- Before applying it, I asked what else it would break. That surfaced a hidden dependency: matching our own message echoes
  relied on "one run per contact", so it became an explicit rule, one DM in flight per contact.

**Making it real.** I didn't want to defend a design I couldn't run. I asked for a small Python and Postgres mock to test
the tricky cases, insisted we agree its design first and keep it simple, and asked for clean, modular code and strict
linters when the first version got messy. Writing it found four flaws that three review rounds had missed: a settle timer
that could fire too early, a reprompt rule that compared two different clocks, best-effort replies that could stay pending
forever, and a gap in the re-entry claims. I stepped through it in a debugger to make sure I understand every transaction
myself.

**Making it readable.** I pushed back whenever an explanation was too dense to follow: the first summary, a diagram that left
out the run table, the concurrency section. I asked for one coherent document with diagrams that show every step, and then
cut the repo down to what a reviewer actually needs.

**What I would verify next.** A few platform details are still marked unverified and need a Meta sandbox: whether
Instagram sends `reply_to` on swipe-replies, the exact error for a second private reply, and whether a button tap opens the
24 h window ([appendix A8](./design/appendix-a-meta-details.md#a8-sandbox-tests-still-needed)).
