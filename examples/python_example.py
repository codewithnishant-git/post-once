#!/usr/bin/env python3
"""Using post-once as a library inside your own Python sender.

Run from the repo root:  python3 examples/python_example.py
Run it twice: the second run sends nothing.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "skills", "post-once", "scripts"))
from post_once import Ledger, parse_cap  # noqa: E402


def send_email(to: str, subject: str) -> str:
    """Pretend to send. Replace with your real email, API or browser call."""
    print(f"  sending '{subject}' to {to}")
    return f"https://mail.example.com/sent/{abs(hash((to, subject))) % 10000}"


ledger = Ledger("example-ledger.db")
for person in ["ada@example.com", "grace@example.com", "ada@example.com"]:  # Ada twice by mistake
    with ledger.once("email", key=f"welcome:{person}", caps=[parse_cap("100/day")]) as slot:
        if not slot:
            print(f"  skip {person}: {slot.result.detail}")
            continue
        url = send_email(person, "Welcome!")
        slot.done(url)  # forget this line and the send is marked unknown, never retried blindly

print(ledger.summary())
