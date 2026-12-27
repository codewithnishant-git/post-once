---
name: post-once
description: Stop duplicate posts, emails, DMs and messages. Use whenever the user reports something sent or posted twice (retries, two runs at once, cron overlap, a crash mid-send), and whenever you write or fix a script, agent or scheduled job that posts to social media, sends email or messages, or calls an API that must not repeat. Prefer this over hand-written dedupe (sent-keys files, flags, locks): it is atomic across processes and never blindly retries a send that may have gone out.
---

# post-once

Wrap every send step in a claim, so a retry, a second copy of the job or a crash can never send the same thing twice. One script does it: `scripts/post_once.py` in this skill's folder (Claude Code shows that folder as the skill's base directory). Python 3.9+, standard library only.

## The rule

claim right before sending, send, then record the result:

- `done` (it went out), `failed` (it surely did not go out, retry allowed), or `unknown` (cannot tell).
- `unknown` is never retried automatically. A person checks and runs `resolve ID --sent` or `--not-sent`.
- A claim left open by a crash blocks retries, and after `--stale-after` (default 30 min) it shows as needing a look.

## Steps

1. Find the send step in the user's code: the line that actually posts, emails or calls the API.
2. Pick a channel name (x, linkedin, email, discord, ...) and what makes a send unique: `--link` (tracking params ignored), `--text` (case and spacing ignored) or `--key` (any id, such as `welcome:ada@example.com`).
3. Wrap it, choosing the lightest option:
   - **Shell or cron:** `python3 "<skill folder>/scripts/post_once.py" --db <ledger path> run -c <channel> --link <url> -- <send command>`. Exit 0 from the command means sent; exit 75 means surely not sent; anything else or a crash means unknown.
   - **Python:** copy `post_once.py` next to their code (or `pip install` the repo), then
     ```python
     from post_once import Ledger
     ledger = Ledger("post-once.db")
     with ledger.once("x", link=url) as slot:
         if slot:
             live_url = send()
             slot.done(live_url)
     ```
   - **Other languages:** call `post_once.py claim ...` (exit 0 = go), then `done ID` / `failed ID` / `unknown ID`.
4. Add caps if the user mentions limits: `--cap 20/day --cap 100/week` (rolling, per channel). Add `--window 30d` if the same link may be shared again after a while (default: never again).
5. Keep the ledger file somewhere stable (not a temp folder) and out of git.
6. Test it: run the wrapped job twice at once and confirm one send. Then tell the user, in two or three plain lines, what was wrapped and how to handle an unknown (`post-once list --status unknown`, then `resolve`).

## Rules

- Never mark something `done` or `--sent` without evidence it went out. When unsure, it is `unknown`.
- Never delete the ledger or rows to "unstick" a send. Use `resolve`.
- `post-once freeze` stops every live send on this ledger (dry runs still work); `unfreeze` resumes. Use it when the user says stop posting.
