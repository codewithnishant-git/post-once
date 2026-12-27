# post-once

**Make your automation post each thing exactly once.**

Any script or AI agent that posts, emails or sends DMs will one day send the same thing twice. A retry fires after a timeout that actually worked. Two copies of a cron job start together. The laptop sleeps between "sent" and "saved". post-once closes all three holes with one small ledger file.

```
claim  ->  send  ->  done | failed | unknown
```

- **Claim right before you send.** The claim fails if that post already went out, is going out right now, or might have gone out.
- **Atomic.** Claims go through SQLite with a write lock, so eight copies of a job started at once still send one post.
- **Unknown is never retried on its own.** If a send crashed halfway, post-once blocks it until a person checks and says "sent" or "not sent". A duplicate is worse than a delay.
- **Same link, same post.** `https://www.site.com/launch/?utm_source=x` and `site.com/launch` count as one.
- **Caps and a kill switch.** `--cap 20/day --cap 100/week` per channel. `post-once freeze` stops every live send at once; dry runs keep working.
- **Nothing to install.** One Python file, standard library only. Works from the shell, from Python, or as a Claude Code skill.

## Try it in 1 minute

You need Python 3.9 or newer (`python3 --version`) and git.

```bash
git clone https://github.com/codewithnishant-git/post-once.git
cd post-once
bash examples/demo.sh
```

The demo uses a fake poster that writes to a local `outbox.txt`, so nothing leaves your machine. Real output (paths shortened):

```
== 1. Five copies of the same job start at once ==
BLOCKED: another run claimed it 0 seconds ago (#1) [in_progress]
BLOCKED: another run claimed it 0 seconds ago (#1) [in_progress]
BLOCKED: another run claimed it 0 seconds ago (#1) [in_progress]
#1 -> done: sent (https://example.com/posts/1)
BLOCKED: another run claimed it 0 seconds ago (#1) [in_progress]
Lines in outbox: 1  (should be 1)

== 2. The job crashes after sending, before confirming ==
CLAIMED #2: running python3 .../fake_poster.py Launch post --slow 30
Rerun after the crash:
BLOCKED: another run claimed it 1 second ago (#2) [in_progress]
Lines in outbox: 2  (should be 2: one for x, one for linkedin)

== 3. A person checks, then settles it ==
#2    2026-12-17 23:55  claimed (stale)  linkedin   https://example.com/launch?utm_source=newsletter
#1    2026-12-17 23:55  done             x          https://example.com/launch?utm_source=newsletter  -> https://example.com/posts/1
#2 -> done (counts as sent)
done 2, failed 0, unknown 0, claimed 0 (0 stuck), skipped 0
live sends allowed
```

## Use it with your own sender

### From the shell (cron, launchd, any language)

Put `post-once run` in front of the command that sends:

```bash
python3 skills/post-once/scripts/post_once.py --db ~/post-once.db \
  run --channel x --link "https://example.com/launch" --cap 10/day \
  -- python3 my_post_script.py "Launch day"
```

What your command's exit code means:

| Your command exits | post-once records | Can it run again? |
|---|---|---|
| `0` | **done** (and saves the last URL it printed) | No, it went out |
| `75` | **failed**: you are sure nothing went out | Yes |
| anything else, or it crashes | **unknown** | No, until a person runs `resolve` |

Prefer a short command? Install it once and use `post-once` everywhere:

```bash
pip install .          # from the cloned folder
post-once --help
```

### From Python

```python
from post_once import Ledger, parse_cap

ledger = Ledger("post-once.db")
with ledger.once("email", key="welcome:ada@example.com", caps=[parse_cap("100/day")]) as slot:
    if slot:                      # False if already sent, in progress, held or capped
        url = send_welcome_email("ada@example.com")
        slot.done(url)            # leave this out (or raise) and it is marked unknown
```

`examples/python_example.py` runs this for real. Run it twice: the second run sends nothing.

### Without wrapping (two calls)

```bash
post-once claim -c discord --text "Weekly update is live"   # exit 0 = go, prints the claim id
# ... send it your own way ...
post-once done 7 --url https://discord.com/channels/...      # or: failed 7, unknown 7
```

### Inside Claude Code

```
/plugin marketplace add codewithnishant-git/post-once
/plugin install post-once@post-once
```

Or copy the skill folder: `mkdir -p ~/.claude/skills && cp -r skills/post-once ~/.claude/skills/`

Then ask in your own words, for example: "my cron job posted the same tweet twice, fix it". Claude finds the send step, wraps it with post-once and tests it with two runs at once.

## Commands

| Command | What it does |
|---|---|
| `claim -c CH (--link URL \| --text T \| --key K)` | Claim before sending. Exit 0 means send now. |
| `run ... -- COMMAND` | Claim, run your send command, record the result from its exit code. |
| `done ID [--url U]`, `failed ID`, `unknown ID`, `skipped ID` | Record how a claimed send ended. |
| `resolve ID --sent [--url U]` or `--not-sent` | After checking by hand, settle an unknown or stuck send. |
| `list [--status unknown] [--channel CH]` | Recent claims. Stuck ones show as `(stale)`. |
| `status` | Counts, stuck claims, freeze state. |
| `freeze` / `unfreeze` | Stop or allow all live sends on this ledger. `POST_ONCE_FROZEN=1` does the same. |

Options for `claim` and `run`: `--window 30d` lets the same item go out again after 30 days (default: never), `--cap 10/day` (repeatable, rolling, per channel), `--dry-run` checks without writing, `--note` stores text. Global options: `--db FILE` (or `POST_ONCE_DB`), `--stale-after 30m`, `--json`.

Exit codes: `0` go or ok, `2` usage error, `3` frozen, `4` already sent or in progress, `5` held (an unknown needs a person), `6` cap reached, `7` no such open claim. When `run` actually starts your command, it returns your command's own exit code instead, so check the printed `#ID -> done / failed / unknown` line (or `post-once list`) rather than the number alone.

## Good to know

- Keep the ledger file somewhere stable (not `/tmp`) and out of git. One ledger can serve many jobs on the same machine.
- A claim that never finished (the process was killed) blocks retries. After `--stale-after` (default 30 minutes) it is shown as stale so you know to check it.
- `failed` means you are sure it did not go out. When in doubt, use `unknown`: it costs you a manual check, never a duplicate.
- post-once guards one machine (or one shared disk). For many servers, put the same idea on a shared database.
- Runs on macOS and Linux. The crash test in the suite uses POSIX signals.

## Run the tests

```bash
python3 -m unittest discover -s tests -v
```

30 tests, no network, no extra packages. They include 8 processes claiming at the same moment, 6 real parallel runs of a fake poster, and a job killed with `SIGKILL` right after it sent.

Want this set up for your business? [codewithnishant.dev](https://codewithnishant.dev)

## License

MIT. See [LICENSE](LICENSE).
