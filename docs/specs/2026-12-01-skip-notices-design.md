# Skip notices — design (small change, decided in conversation 2026-12-01)

Why: a comment that mr-agent does not act on (filtered by a rule, skipped or rejected by the user, or an optional
suggestion it will not implement) leaves no trace on GitLab, so the reviewer cannot tell it was seen.

What: with `skip_notices = true` (default false, it posts to GitLab) the agent posts a short reason on the thread:

| Case | Reply | Resolves the thread |
|---|---|---|
| comment dropped by `ignore_authors` / `skip_patterns` (no item exists) | fixed text naming the rule | yes |
| `mr-agent skip ID [--note TEXT]` | your note, or a fixed default | yes |
| `mr-agent reject ID [--note TEXT]` | your note, or a fixed default | yes |
| optional suggestion / unclear comment escalated (waiting for a human) | fixed text | no (still open work) |
| the resolution agent skips a comment itself (added 2026-12-07) | the agent's reason, as an item in the `skip` trust category | yes, on delivery |

How: every case writes a row in a new `notices` table (unique per project, MR, discussion, kind, reference, so it is
queued once). Each scheduler pass, after an MR is processed, `deliver_notices` posts the pending rows of that MR:
not while paused, at most `limits.reply_per_day` replies a day (shared with normal replies), only into threads that
still exist and are still open, never twice (a reply with the same text from the token's user counts as sent), and
the text must pass the same checks as any reply (no @mention, no deadline promise, no secret). A blocked text is
recorded with the reason and notified once; GitLab errors are retried three times.

Non-goals: no model-written text, except the reason of an agent skip, which is a reply-only item under the trust ladder
(approval below level 2; see 2026-12-07-agent-skip-trust-design.md); no replies for internal reasons (stack reset, MR merged, thread gone).
Consequence to know: `skip` now resolves the thread, so a reviewer who disagrees has to reopen it.
