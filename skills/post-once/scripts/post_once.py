#!/usr/bin/env python3
"""post-once: make sure your automation posts each thing exactly once.

Every send goes through three steps:

  claim   right before the send. Fails if the same thing was already sent,
          is being sent right now, or might have been sent (unknown).
  send    your code posts, emails or messages.
  finish  done (sent, with its URL), failed (surely not sent, may retry)
          or unknown (we cannot tell). Unknown is never retried on its own:
          a person checks and resolves it.

A crash between claim and finish leaves the claim in place, so a rerun can
never send twice. Claims are atomic across processes (SQLite, BEGIN
IMMEDIATE), so two copies of a job started at once still send one post.

Standard library only. Use it as a CLI (`post-once ...`) or a library
(`from post_once import Ledger`).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Iterator, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

VERSION = "0.1.0"

# Exit codes for the CLI. 0 means "go ahead and send".
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FROZEN = 3
EXIT_DUPLICATE = 4   # already sent, or a send is in progress
EXIT_HELD = 5        # a previous attempt ended unknown: a person must resolve it
EXIT_CAP = 6         # daily/weekly cap reached
EXIT_NOT_FOUND = 7

NOT_SENT_CODE = 75   # a wrapped command exits with this to say "surely not sent, safe to retry"

BLOCKING = ("claimed", "done", "unknown")
STATES = ("claimed", "done", "failed", "unknown", "skipped")

TRACKING_PARAMS = re.compile(r"^(utm_.*|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|igshid|si|ref|ref_src|s)$", re.I)
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")

UNITS = {"m": 60, "min": 60, "h": 3600, "hour": 3600, "d": 86400, "day": 86400, "w": 604800, "week": 604800}


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------

def normalize_url(url: str) -> str:
    """Same link, same key: drop scheme, www, tracking params, fragment and trailing slash."""
    raw = url.strip().rstrip(".,;:!?")
    if "://" not in raw:
        raw = "https://" + raw
    u = urlsplit(raw)
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if u.port and u.port not in (80, 443):
        host = f"{host}:{u.port}"
    path = re.sub(r"/{2,}", "/", u.path or "").rstrip("/")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
                             if not TRACKING_PARAMS.match(k)))
    return urlunsplit(("", host, path, query, "")).lstrip("/")


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def make_key(channel: str, link: Optional[str] = None, text: Optional[str] = None,
             key: Optional[str] = None) -> str:
    """One stable key per (channel, thing). Exactly one of link, text or key."""
    given = [x for x in (link, text, key) if x is not None]
    if len(given) != 1:
        raise ValueError("give exactly one of link, text or key")
    channel = channel.strip().lower()
    if not channel:
        raise ValueError("channel is empty")
    if link is not None:
        thing = "link:" + normalize_url(link)
    elif text is not None:
        thing = "text:" + hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()[:24]
    else:
        thing = "key:" + key.strip()
    return f"{channel}|{thing}"


def parse_duration(spec: str) -> Optional[float]:
    """'30d', '12h', '90m', '2w' -> seconds. 'forever' or '' -> None."""
    s = (spec or "").strip().lower()
    if s in ("", "forever", "never", "none"):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-z]+)", s)
    if not m or m.group(2) not in UNITS:
        raise ValueError(f"bad duration {spec!r}: use forms like 90m, 12h, 30d, 2w or forever")
    return float(m.group(1)) * UNITS[m.group(2)]


def parse_cap(spec: str):
    """'10/day' -> (10, 86400). Rolling windows."""
    m = re.fullmatch(r"\s*(\d+)\s*/\s*([a-z]+)\s*", spec.lower())
    if not m or m.group(2) not in UNITS:
        raise ValueError(f"bad cap {spec!r}: use forms like 10/day, 3/hour, 50/week")
    return int(m.group(1)), UNITS[m.group(2)]


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------

@dataclass
class Result:
    ok: bool
    reason: str               # claimed | dry_run_ok | duplicate | in_progress | held | cap | frozen
    id: Optional[int] = None
    key: str = ""
    detail: str = ""

    @property
    def exit_code(self) -> int:
        return {
            "claimed": EXIT_OK, "dry_run_ok": EXIT_OK, "frozen": EXIT_FROZEN,
            "duplicate": EXIT_DUPLICATE, "in_progress": EXIT_DUPLICATE,
            "held": EXIT_HELD, "cap": EXIT_CAP,
        }[self.reason]

    def as_dict(self):
        return {"ok": self.ok, "reason": self.reason, "id": self.id, "key": self.key, "detail": self.detail}


SCHEMA = """
create table if not exists actions (
    id integer primary key autoincrement,
    key text not null,
    channel text not null,
    target text,
    status text not null,
    claimed_at real not null,
    finished_at real,
    result_url text,
    note text
);
create index if not exists actions_key on actions(key, status);
create index if not exists actions_channel on actions(channel, claimed_at);
"""


class Ledger:
    """A post-once ledger stored in one SQLite file."""

    def __init__(self, path: str = "post-once.db", stale_after: float = 1800.0, now=time.time):
        self.path = path
        self.stale_after = stale_after
        self._now = now
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        with contextlib.suppress(sqlite3.OperationalError):
            self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma busy_timeout=30000")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # -- freeze ------------------------------------------------------------
    @property
    def freeze_file(self) -> str:
        return os.path.abspath(self.path) + ".frozen"

    def is_frozen(self) -> bool:
        env = os.environ.get("POST_ONCE_FROZEN")
        if env == "1":
            return True
        if env == "0":
            return False
        return os.path.exists(self.freeze_file)

    def freeze(self, on: bool = True):
        if on:
            with open(self.freeze_file, "w") as f:
                f.write(f"frozen at {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        elif os.path.exists(self.freeze_file):
            os.remove(self.freeze_file)

    # -- core --------------------------------------------------------------
    def _blocker(self, key: str, window: Optional[float], now: float):
        """Return (reason, row) for the newest row that blocks a new claim, or (None, None)."""
        rows = self.db.execute(
            "select * from actions where key=? and status in ('claimed','done','unknown') order by id desc",
            (key,)).fetchall()
        for r in rows:
            if r["status"] == "unknown":
                return "held", r
            if r["status"] == "claimed":
                # A claim that never finished: still sending, or the sender crashed.
                return ("held" if now - r["claimed_at"] > self.stale_after else "in_progress"), r
            if r["status"] == "done":
                if window is None or now - (r["finished_at"] or r["claimed_at"]) < window:
                    return "duplicate", r
        return None, None

    def _cap_hit(self, channel: str, caps, now: float):
        for limit, seconds in caps or []:
            used = self.db.execute(
                "select count(*) from actions where channel=? and status in ('claimed','done','unknown') "
                "and claimed_at>=?", (channel, now - seconds)).fetchone()[0]
            if used >= limit:
                return f"{used}/{limit} in the last {_human(seconds)}"
        return None

    def claim(self, channel: str, *, link: Optional[str] = None, text: Optional[str] = None,
              key: Optional[str] = None, window: Optional[float] = None, caps=None,
              dry_run: bool = False, note: Optional[str] = None) -> Result:
        """Claim the right to send once. Atomic across processes."""
        k = make_key(channel, link=link, text=text, key=key)
        ch = channel.strip().lower()
        if not dry_run and self.is_frozen():
            return Result(False, "frozen", key=k, detail="sending is frozen (post-once freeze, or POST_ONCE_FROZEN=1)")
        now = self._now()
        self.db.execute("begin immediate")  # one writer at a time: check and insert cannot interleave
        try:
            reason, row = self._blocker(k, window, now)
            if reason:
                self.db.execute("rollback")
                detail = {
                    "duplicate": f"already sent (#{row['id']}){' ' + row['result_url'] if row['result_url'] else ''}",
                    "in_progress": f"another run claimed it {_human(now - row['claimed_at'])} ago (#{row['id']})",
                    "held": f"#{row['id']} may or may not have been sent; check, then run: post-once resolve {row['id']} --sent or --not-sent",
                }[reason]
                return Result(False, reason, id=row["id"], key=k, detail=detail)
            capped = self._cap_hit(ch, caps, now)
            if capped:
                self.db.execute("rollback")
                return Result(False, "cap", key=k, detail=f"cap reached for {ch}: {capped}")
            if dry_run:
                self.db.execute("rollback")
                return Result(True, "dry_run_ok", key=k, detail="would claim (dry run, nothing written)")
            cur = self.db.execute(
                "insert into actions(key, channel, target, status, claimed_at, note) values (?,?,?,?,?,?)",
                (k, ch, link or key or (text[:200] if text else None), "claimed", now, note))
            self.db.execute("commit")
            return Result(True, "claimed", id=cur.lastrowid, key=k, detail="go ahead and send")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                self.db.execute("rollback")
            raise

    def finish(self, action_id: int, status: str, url: Optional[str] = None, note: Optional[str] = None) -> bool:
        """Record how a claimed send ended: done, failed, unknown or skipped."""
        if status not in ("done", "failed", "unknown", "skipped"):
            raise ValueError("status must be done, failed, unknown or skipped")
        cur = self.db.execute(
            "update actions set status=?, finished_at=?, result_url=coalesce(?, result_url), "
            "note=coalesce(?, note) where id=? and status='claimed'",
            (status, self._now(), url, note, action_id))
        return cur.rowcount == 1

    def resolve(self, action_id: int, sent: bool, url: Optional[str] = None, note: Optional[str] = None) -> bool:
        """A person checked an unknown (or stuck) send: it was sent, or it was not."""
        cur = self.db.execute(
            "update actions set status=?, finished_at=?, result_url=coalesce(?, result_url), "
            "note=coalesce(?, note) where id=? and status in ('unknown','claimed')",
            ("done" if sent else "failed", self._now(), url, note, action_id))
        return cur.rowcount == 1

    def get(self, action_id: int):
        r = self.db.execute("select * from actions where id=?", (action_id,)).fetchone()
        return dict(r) if r else None

    def rows(self, status: Optional[str] = None, channel: Optional[str] = None, limit: int = 50):
        q, args = "select * from actions where 1=1", []
        if status:
            q += " and status=?"
            args.append(status)
        if channel:
            q += " and channel=?"
            args.append(channel.lower())
        q += " order by id desc limit ?"
        args.append(limit)
        now = self._now()
        out = []
        for r in self.db.execute(q, args):
            d = dict(r)
            if d["status"] == "claimed" and now - d["claimed_at"] > self.stale_after:
                d["stale"] = True
            out.append(d)
        return out

    def summary(self):
        counts = {s: 0 for s in STATES}
        for r in self.db.execute("select status, count(*) n from actions group by status"):
            counts[r["status"]] = r["n"]
        stale = self.db.execute("select count(*) from actions where status='claimed' and claimed_at<?",
                                (self._now() - self.stale_after,)).fetchone()[0]
        return {"counts": counts, "stale_claims": stale, "frozen": self.is_frozen()}

    @contextlib.contextmanager
    def once(self, channel: str, **kw) -> Iterator["Slot"]:
        """with ledger.once("x", link=url) as slot:
               if slot: post(); slot.done(url)

        Leaving the block without done()/failed()/skipped() marks it unknown,
        and so does an exception: a half-finished send is never retried blindly.
        """
        res = self.claim(channel, **kw)
        slot = Slot(self, res)
        try:
            yield slot
        except BaseException:
            if res.reason == "claimed" and not slot.finished:
                self.finish(res.id, "unknown", note="exception during send")
            raise
        else:
            if res.reason == "claimed" and not slot.finished:
                self.finish(res.id, "unknown", note="block ended without done() or failed()")


class Slot:
    def __init__(self, ledger: Ledger, result: Result):
        self.ledger, self.result, self.finished = ledger, result, False

    def __bool__(self):
        return self.result.reason == "claimed"

    def _end(self, status, url=None, note=None):
        if self.result.reason == "claimed" and not self.finished:
            self.ledger.finish(self.result.id, status, url=url, note=note)
            self.finished = True

    def done(self, url=None, note=None):
        self._end("done", url, note)

    def failed(self, note=None):
        self._end("failed", note=note)

    def skipped(self, note=None):
        self._end("skipped", note=note)


def _human(seconds: float) -> str:
    seconds = max(0, int(seconds))
    for name, size in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {name}{'s' if n != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _add_target(p):
    p.add_argument("--channel", "-c", required=True, help="where it goes: x, linkedin, email, discord, ...")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--link", help="the link being shared (tracking params are ignored)")
    g.add_argument("--text", help="the message text (case and spacing are ignored)")
    g.add_argument("--key", help="any id you choose, for example post-42 or ada@example.com")
    p.add_argument("--window", default="forever", help="how long a sent item blocks a resend: forever (default), 30d, 12h ...")
    p.add_argument("--cap", action="append", default=[], help="limit per channel, rolling: 10/day, 3/hour, 50/week (repeatable)")
    p.add_argument("--note", help="free text stored with the claim")


def _say(args, res: Result):
    if args.json:
        print(json.dumps(res.as_dict()))
    else:
        label = {"claimed": "CLAIMED", "dry_run_ok": "OK (dry run)"}.get(res.reason, "BLOCKED")
        extra = f" #{res.id}" if res.id and res.reason == "claimed" else ""
        print(f"{label}{extra}: {res.detail}" + ("" if res.ok else f" [{res.reason}]"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="post-once", description="Make sure each post, email or message goes out exactly once.")
    p.add_argument("--db", default=os.environ.get("POST_ONCE_DB", "post-once.db"),
                   help="ledger file (default: post-once.db, or $POST_ONCE_DB)")
    p.add_argument("--stale-after", default="30m", help="a claim older than this with no result counts as unknown (default 30m)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--version", action="version", version=f"post-once {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("claim", help="claim before sending; exit 0 means send now")
    _add_target(c)
    c.add_argument("--dry-run", action="store_true", help="only check, write nothing (works while frozen)")

    r = sub.add_parser("run", help="claim, run your send command, record the result")
    _add_target(r)
    r.add_argument("--dry-run", action="store_true", help="only check, do not run the command")
    r.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command that sends")

    for name, helptext in (("done", "mark a claim as sent"), ("failed", "mark a claim as surely not sent (may retry)"),
                           ("unknown", "mark a claim as maybe sent (blocks retries)"), ("skipped", "mark a claim as not needed")):
        f = sub.add_parser(name, help=helptext)
        f.add_argument("id", type=int)
        if name == "done":
            f.add_argument("--url", help="where it went live")
        f.add_argument("--note")

    rs = sub.add_parser("resolve", help="after checking by hand, settle an unknown or stuck claim")
    rs.add_argument("id", type=int)
    grp = rs.add_mutually_exclusive_group(required=True)
    grp.add_argument("--sent", action="store_true", help="it did go out")
    grp.add_argument("--not-sent", action="store_true", help="it did not go out (a retry is allowed)")
    rs.add_argument("--url")
    rs.add_argument("--note")

    ls = sub.add_parser("list", help="show recent claims")
    ls.add_argument("--status", choices=STATES)
    ls.add_argument("--channel")
    ls.add_argument("--limit", type=int, default=20)

    sub.add_parser("status", help="counts, stuck claims and freeze state")
    sub.add_parser("freeze", help="stop all live sends (dry runs still work)")
    sub.add_parser("unfreeze", help="allow live sends again")

    a = p.parse_args(argv)
    try:
        stale = parse_duration(a.stale_after)
        stale = float("inf") if stale is None else stale
    except ValueError as exc:
        p.error(str(exc))
    led = Ledger(a.db, stale_after=stale)
    try:
        return _dispatch(p, a, led)
    finally:
        led.close()


def _dispatch(p, a, led: Ledger) -> int:
    if a.cmd in ("claim", "run"):
        try:
            window = parse_duration(a.window)
            caps = [parse_cap(x) for x in a.cap]
        except ValueError as exc:
            p.error(str(exc))
        if a.cmd == "run":
            cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
            if not cmd:
                p.error("run needs a command after --, for example: post-once run -c x --link URL -- python3 post.py")
        res = led.claim(a.channel, link=a.link, text=a.text, key=a.key, window=window, caps=caps,
                        dry_run=a.dry_run, note=a.note)
        if a.cmd == "claim" or not res.ok or res.reason == "dry_run_ok":
            _say(a, res)
            return res.exit_code
        return _run(a, led, res, cmd)

    if a.cmd in ("done", "failed", "unknown", "skipped"):
        ok = led.finish(a.id, a.cmd, url=getattr(a, "url", None), note=a.note)
        print(f"#{a.id} -> {a.cmd}" if ok else f"#{a.id} is not an open claim (already finished, or no such id)")
        return EXIT_OK if ok else EXIT_NOT_FOUND

    if a.cmd == "resolve":
        ok = led.resolve(a.id, sent=a.sent, url=a.url, note=a.note)
        state = "done (counts as sent)" if a.sent else "failed (a retry is allowed)"
        print(f"#{a.id} -> {state}" if ok else f"#{a.id} is not unknown or claimed")
        return EXIT_OK if ok else EXIT_NOT_FOUND

    if a.cmd == "list":
        rows = led.rows(status=a.status, channel=a.channel, limit=a.limit)
        if a.json:
            print(json.dumps(rows))
        elif not rows:
            print("nothing yet")
        else:
            for r in rows:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["claimed_at"]))
                st = r["status"] + (" (stale)" if r.get("stale") else "")
                print(f"#{r['id']:<4} {when}  {st:<16} {r['channel']:<10} {r['target'] or ''}"
                      + (f"  -> {r['result_url']}" if r["result_url"] else ""))
        return EXIT_OK

    if a.cmd == "status":
        s = led.summary()
        if a.json:
            print(json.dumps(s))
        else:
            c = s["counts"]
            print(f"done {c['done']}, failed {c['failed']}, unknown {c['unknown']}, claimed {c['claimed']} "
                  f"({s['stale_claims']} stuck), skipped {c['skipped']}")
            if c["unknown"] or s["stale_claims"]:
                print("Needs a look: post-once list --status unknown, then post-once resolve ID --sent or --not-sent")
            print("FROZEN: live sends are stopped" if s["frozen"] else "live sends allowed")
        return EXIT_OK

    if a.cmd in ("freeze", "unfreeze"):
        led.freeze(a.cmd == "freeze")
        if a.cmd == "unfreeze" and os.environ.get("POST_ONCE_FROZEN") == "1":
            print("Removed the freeze file, but POST_ONCE_FROZEN=1 is still set in your environment.")
        print("FROZEN: live sends are stopped" if led.is_frozen() else "live sends allowed")
        return EXIT_OK
    return EXIT_USAGE


def _run(a, led: Ledger, res: Result, cmd) -> int:
    """Run the send command for a claim we hold, then record what happened."""
    if not a.json:
        print(f"CLAIMED #{res.id}: running {' '.join(cmd)}", flush=True)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env={**os.environ, "POST_ONCE_ID": str(res.id)})
    except OSError as exc:
        led.finish(res.id, "failed", note=f"could not start command: {exc}")
        print(f"#{res.id} -> failed: could not start the command ({exc.strerror}). Nothing was sent.", file=sys.stderr)
        return EXIT_USAGE

    def forward(signum, _frame):
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(signum)

    old = {s: signal.signal(s, forward) for s in (signal.SIGINT, signal.SIGTERM)}
    out_lines = []
    try:
        for line in proc.stdout:
            sys.stdout.write(line)
            out_lines.append(line)
        code = proc.wait()
    finally:
        for s, h in old.items():
            signal.signal(s, h)

    urls = URL_RE.findall("".join(out_lines[-50:]))
    url = urls[-1] if urls else None
    if code == 0:
        status, msg = "done", "sent"
    elif code == NOT_SENT_CODE:
        status, msg = "failed", f"command said not sent (exit {NOT_SENT_CODE}); a retry is allowed"
    else:
        status, msg = "unknown", (f"command exited {code}; it may or may not have sent. "
                                  f"Check, then: post-once resolve {res.id} --sent or --not-sent")
    led.finish(res.id, status, url=url if status == "done" else None, note=f"exit {code}")
    print(f"#{res.id} -> {status}: {msg}" + (f" ({url})" if status == "done" and url else ""), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
