#!/usr/bin/env python3
"""A stand-in for a real "post to X / LinkedIn / email" script.

It "posts" by appending one line to an outbox file, so you can count how many
times a message really went out. Nothing leaves your machine.

  python3 examples/fake_poster.py "Hello world"
  python3 examples/fake_poster.py "Hello" --slow 5       # sends, then hangs 5 s before confirming
  python3 examples/fake_poster.py "Hello" --not-sent     # gives up before sending (exit 75)
"""
import argparse
import os
import sys
import time

p = argparse.ArgumentParser()
p.add_argument("message")
p.add_argument("--outbox", default=os.environ.get("OUTBOX", "outbox.txt"))
p.add_argument("--slow", type=float, default=0.0, help="seconds to hang AFTER sending, before confirming")
p.add_argument("--not-sent", action="store_true", help="fail before sending (exit 75 = safe to retry)")
a = p.parse_args()

if a.not_sent:
    print("network down, nothing sent")
    sys.exit(75)

with open(a.outbox, "a", encoding="utf-8") as f:
    f.write(a.message + "\n")
    f.flush()
    os.fsync(f.fileno())
with open(a.outbox, encoding="utf-8") as f:
    n = sum(1 for _ in f)

time.sleep(a.slow)  # the dangerous gap: sent, but not yet confirmed
print(f"posted: https://example.com/posts/{n}")
