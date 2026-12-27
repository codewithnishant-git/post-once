"""Tests for post-once. Standard library only, no network.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import importlib.util
import io
import json
import multiprocessing as mp
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "post-once" / "scripts" / "post_once.py"
POSTER = ROOT / "examples" / "fake_poster.py"
spec = importlib.util.spec_from_file_location("post_once", SCRIPT)
po = importlib.util.module_from_spec(spec)
sys.modules["post_once"] = po
spec.loader.exec_module(po)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = os.path.join(self.dir.name, "ledger.db")
        self.clock = Clock()
        self.led = po.Ledger(self.db, now=self.clock)
        self.addCleanup(self.led.close)
        os.environ.pop("POST_ONCE_FROZEN", None)


class TestKeys(unittest.TestCase):
    def test_same_link_same_key(self):
        a = po.make_key("X", link="https://www.Example.com/launch/?utm_source=nl&utm_medium=email#top")
        b = po.make_key("x", link="http://example.com/launch")
        self.assertEqual(a, b)

    def test_real_query_params_matter(self):
        self.assertNotEqual(po.make_key("x", link="example.com/p?id=1"), po.make_key("x", link="example.com/p?id=2"))

    def test_param_order_ignored(self):
        self.assertEqual(po.make_key("x", link="example.com/p?a=1&b=2"), po.make_key("x", link="example.com/p?b=2&a=1"))

    def test_text_ignores_case_and_spacing(self):
        self.assertEqual(po.make_key("x", text="Hello   World\n"), po.make_key("x", text="hello world"))

    def test_channels_are_separate(self):
        self.assertNotEqual(po.make_key("x", key="a"), po.make_key("linkedin", key="a"))

    def test_exactly_one_target(self):
        with self.assertRaises(ValueError):
            po.make_key("x", link="a.com", text="b")
        with self.assertRaises(ValueError):
            po.make_key("x")

    def test_durations_and_caps(self):
        self.assertEqual(po.parse_duration("30d"), 30 * 86400)
        self.assertEqual(po.parse_duration("90m"), 5400)
        self.assertEqual(po.parse_duration("0m"), 0)
        self.assertIsNone(po.parse_duration("forever"))
        self.assertEqual(po.parse_cap("10/day"), (10, 86400))
        with self.assertRaises(ValueError):
            po.parse_duration("soon")
        with self.assertRaises(ValueError):
            po.parse_cap("ten")


class TestLedger(Base):
    def test_claim_once(self):
        r1 = self.led.claim("x", link="https://a.com/1")
        self.assertEqual(r1.reason, "claimed")
        r2 = self.led.claim("x", link="https://a.com/1")
        self.assertEqual(r2.reason, "in_progress")
        self.assertEqual(r2.exit_code, po.EXIT_DUPLICATE)

    def test_done_blocks_forever_by_default(self):
        r = self.led.claim("x", key="k")
        self.led.finish(r.id, "done", url="https://x.com/p/1")
        self.clock.t += 400 * 86400
        r2 = self.led.claim("x", key="k")
        self.assertEqual(r2.reason, "duplicate")
        self.assertIn("https://x.com/p/1", r2.detail)

    def test_window_allows_resend_later(self):
        r = self.led.claim("x", key="k", window=po.parse_duration("30d"))
        self.led.finish(r.id, "done")
        self.clock.t += 29 * 86400
        self.assertEqual(self.led.claim("x", key="k", window=30 * 86400).reason, "duplicate")
        self.clock.t += 2 * 86400
        self.assertEqual(self.led.claim("x", key="k", window=30 * 86400).reason, "claimed")

    def test_failed_allows_retry(self):
        r = self.led.claim("x", key="k")
        self.led.finish(r.id, "failed")
        self.assertEqual(self.led.claim("x", key="k").reason, "claimed")

    def test_unknown_is_held_until_resolved(self):
        r = self.led.claim("x", key="k")
        self.led.finish(r.id, "unknown")
        held = self.led.claim("x", key="k")
        self.assertEqual(held.reason, "held")
        self.assertEqual(held.exit_code, po.EXIT_HELD)
        self.clock.t += 999 * 86400
        self.assertEqual(self.led.claim("x", key="k", window=1).reason, "held")  # never expires on its own
        self.assertTrue(self.led.resolve(r.id, sent=False))
        self.assertEqual(self.led.claim("x", key="k").reason, "claimed")

    def test_resolve_sent_blocks(self):
        r = self.led.claim("x", key="k")
        self.led.finish(r.id, "unknown")
        self.led.resolve(r.id, sent=True, url="https://x.com/p/9")
        self.assertEqual(self.led.claim("x", key="k").reason, "duplicate")

    def test_stuck_claim_becomes_held(self):
        r = self.led.claim("x", key="k")
        self.assertEqual(self.led.claim("x", key="k").reason, "in_progress")
        self.clock.t += 31 * 60
        self.assertEqual(self.led.claim("x", key="k").reason, "held")
        self.assertTrue(self.led.rows()[0]["stale"])
        self.assertEqual(self.led.summary()["stale_claims"], 1)
        self.assertTrue(self.led.resolve(r.id, sent=True))

    def test_finish_only_open_claims(self):
        r = self.led.claim("x", key="k")
        self.assertTrue(self.led.finish(r.id, "done"))
        self.assertFalse(self.led.finish(r.id, "failed"))
        self.assertFalse(self.led.finish(999, "done"))
        with self.assertRaises(ValueError):
            self.led.finish(r.id, "posted")

    def test_caps(self):
        caps = [po.parse_cap("2/day"), po.parse_cap("3/week")]
        for i in range(2):
            self.led.finish(self.led.claim("x", key=f"k{i}", caps=caps).id, "done")
        capped = self.led.claim("x", key="k2", caps=caps)
        self.assertEqual(capped.reason, "cap")
        self.assertEqual(capped.exit_code, po.EXIT_CAP)
        self.assertEqual(self.led.claim("linkedin", key="k2", caps=caps).reason, "claimed")  # per channel
        self.clock.t += 86401
        self.led.finish(self.led.claim("x", key="k2", caps=caps).id, "done")
        self.assertIn("in the last 1 week", self.led.claim("x", key="k3", caps=caps).detail)

    def test_failed_does_not_count_toward_cap(self):
        caps = [po.parse_cap("1/day")]
        self.led.finish(self.led.claim("x", key="a", caps=caps).id, "failed")
        self.assertEqual(self.led.claim("x", key="b", caps=caps).reason, "claimed")

    def test_freeze_file_and_env(self):
        self.led.freeze(True)
        self.assertEqual(self.led.claim("x", key="k").reason, "frozen")
        self.assertEqual(self.led.claim("x", key="k", dry_run=True).reason, "dry_run_ok")
        os.environ["POST_ONCE_FROZEN"] = "0"
        try:
            self.assertEqual(self.led.claim("x", key="k").reason, "claimed")
        finally:
            del os.environ["POST_ONCE_FROZEN"]
        self.led.freeze(False)
        os.environ["POST_ONCE_FROZEN"] = "1"
        try:
            self.assertEqual(self.led.claim("x", key="other").reason, "frozen")
        finally:
            del os.environ["POST_ONCE_FROZEN"]

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.led.claim("x", key="k", dry_run=True).reason, "dry_run_ok")
        self.assertEqual(self.led.rows(), [])
        self.assertEqual(self.led.claim("x", key="k").reason, "claimed")

    def test_context_manager(self):
        with self.led.once("x", key="ok") as slot:
            self.assertTrue(slot)
            slot.done("https://x.com/1")
        self.assertEqual(self.led.rows()[0]["status"], "done")

        with self.assertRaises(RuntimeError):
            with self.led.once("x", key="boom") as slot:
                raise RuntimeError("network died mid-send")
        self.assertEqual(self.led.rows()[0]["status"], "unknown")

        with self.led.once("x", key="forgot") as slot:
            pass  # never called done(): we cannot know, so unknown
        self.assertEqual(self.led.rows()[0]["status"], "unknown")

        with self.led.once("x", key="ok") as slot:
            self.assertFalse(slot)
            self.assertEqual(slot.result.reason, "duplicate")


def _claim_in_process(db, barrier, results):
    led = po.Ledger(db)
    barrier.wait()
    results.put(led.claim("x", link="https://example.com/launch").reason)
    led.close()


class TestConcurrency(Base):
    def test_many_processes_one_claim(self):
        n = 8
        ctx = mp.get_context("spawn")
        barrier, results = ctx.Barrier(n), ctx.Queue()
        procs = [ctx.Process(target=_claim_in_process, args=(self.db, barrier, results)) for _ in range(n)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        reasons = sorted(results.get(timeout=5) for _ in range(n))
        self.assertEqual(reasons.count("claimed"), 1, reasons)
        self.assertEqual(reasons.count("in_progress"), n - 1, reasons)


def cli(*args, db, outbox=None, **kw):
    env = {**os.environ, "OUTBOX": outbox or ""}
    env.pop("POST_ONCE_FROZEN", None)
    return subprocess.Popen([sys.executable, str(SCRIPT), "--db", db, *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kw)


class TestCliEndToEnd(Base):
    def setUp(self):
        super().setUp()
        self.outbox = os.path.join(self.dir.name, "outbox.txt")

    def lines(self):
        return Path(self.outbox).read_text().splitlines() if os.path.exists(self.outbox) else []

    def run_cli(self, *args):
        p = cli(*args, db=self.db, outbox=self.outbox)
        out, _ = p.communicate(timeout=60)
        return p.returncode, out

    def post(self, *extra, channel="x", link="https://example.com/launch"):
        return self.run_cli("run", "-c", channel, "--link", link, "--", sys.executable, str(POSTER), "Launch", *extra)

    def test_parallel_runs_post_once(self):
        procs = [cli("run", "-c", "x", "--link", "https://example.com/launch?utm_source=a",
                     "--", sys.executable, str(POSTER), "Launch", "--slow", "0.5",
                     db=self.db, outbox=self.outbox) for _ in range(6)]
        codes = [p.wait(60) for p in procs]
        for p in procs:
            p.stdout.close()
        self.assertEqual(len(self.lines()), 1, self.lines())
        self.assertEqual(codes.count(0), 1, codes)
        self.assertEqual(codes.count(po.EXIT_DUPLICATE), 5, codes)

    def test_crash_between_send_and_confirm_never_resends(self):
        p = cli("run", "-c", "x", "--link", "https://example.com/launch", "--",
                sys.executable, str(POSTER), "Launch", "--slow", "30",
                db=self.db, outbox=self.outbox, start_new_session=True)
        deadline = time.time() + 20
        while len(self.lines()) < 1 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(self.lines()), 1, "the fake post never went out")
        os.killpg(p.pid, signal.SIGKILL)  # the whole job dies: wrapper and poster
        p.wait(10)
        p.stdout.close()

        code, out = self.post()
        self.assertEqual(code, po.EXIT_DUPLICATE, out)
        self.assertEqual(len(self.lines()), 1)

        code, out = self.run_cli("--stale-after", "0m", "run", "-c", "x", "--link", "https://example.com/launch",
                                 "--", sys.executable, str(POSTER), "Launch")
        self.assertEqual(code, po.EXIT_HELD, out)
        self.assertIn("resolve", out)
        self.assertEqual(len(self.lines()), 1)

        code, out = self.run_cli("resolve", "1", "--sent", "--url", "https://example.com/posts/1")
        self.assertEqual(code, 0, out)
        code, out = self.post()
        self.assertEqual(code, po.EXIT_DUPLICATE, out)
        self.assertEqual(len(self.lines()), 1)

    def test_run_records_done_with_url(self):
        code, out = self.post()
        self.assertEqual(code, 0, out)
        self.assertIn("-> done", out)
        rows = json.loads(self.run_cli("--json", "list")[1])
        self.assertEqual(rows[0]["status"], "done")
        self.assertEqual(rows[0]["result_url"], "https://example.com/posts/1")

    def test_not_sent_exit_allows_retry(self):
        code, out = self.post("--not-sent")
        self.assertEqual(code, po.NOT_SENT_CODE, out)
        self.assertIn("-> failed", out)
        code, out = self.post()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.lines()), 1)

    def test_other_error_is_unknown_and_held(self):
        code, out = self.run_cli("run", "-c", "x", "--key", "k", "--", sys.executable, "-c", "import sys; sys.exit(1)")
        self.assertEqual(code, 1)
        self.assertIn("-> unknown", out)
        code, out = self.run_cli("claim", "-c", "x", "--key", "k")
        self.assertEqual(code, po.EXIT_HELD, out)

    def test_missing_command_is_failed_not_held(self):
        code, out = self.run_cli("run", "-c", "x", "--key", "k", "--", "/no/such/sender")
        self.assertEqual(code, po.EXIT_USAGE, out)
        self.assertIn("Nothing was sent", out)
        code, out = self.run_cli("claim", "-c", "x", "--key", "k")
        self.assertEqual(code, 0, out)

    def test_freeze_commands(self):
        self.assertEqual(self.run_cli("freeze")[0], 0)
        code, out = self.post()
        self.assertEqual(code, po.EXIT_FROZEN, out)
        self.assertEqual(self.lines(), [])
        code, out = self.run_cli("run", "--dry-run", "-c", "x", "--link", "https://example.com/launch", "--", "true")
        self.assertEqual(code, 0, out)
        self.assertIn("dry run", out)
        self.assertEqual(self.run_cli("unfreeze")[0], 0)
        self.assertEqual(self.post()[0], 0)

    def test_manual_claim_and_done(self):
        code, out = self.run_cli("claim", "-c", "email", "--key", "ada@example.com", "--cap", "50/day")
        self.assertEqual(code, 0, out)
        self.assertIn("CLAIMED #1", out)
        self.assertEqual(self.run_cli("done", "1")[0], 0)
        self.assertEqual(self.run_cli("done", "1")[0], po.EXIT_NOT_FOUND)
        code, out = self.run_cli("status")
        self.assertIn("done 1", out)

    def test_usage_errors(self):
        self.assertEqual(self.run_cli("run", "-c", "x", "--key", "k")[0], po.EXIT_USAGE)
        self.assertEqual(self.run_cli("claim", "-c", "x", "--key", "k", "--cap", "lots")[0], po.EXIT_USAGE)
        self.assertEqual(self.run_cli("claim", "-c", "x")[0], po.EXIT_USAGE)


if __name__ == "__main__":
    unittest.main()
