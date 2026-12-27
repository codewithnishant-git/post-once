#!/usr/bin/env bash
# Shows the three things post-once is for. Uses a fake poster that writes to
# outbox.txt, so nothing leaves your machine. Run from the repo root:
#   bash examples/demo.sh
set -u
cd "$(mktemp -d)" || exit 1
PO="python3 $OLDPWD/skills/post-once/scripts/post_once.py"
POSTER="python3 $OLDPWD/examples/fake_poster.py"
LINK="https://example.com/launch?utm_source=newsletter"

echo "== 1. Five copies of the same job start at once =="
for i in 1 2 3 4 5; do
  $PO run -c x --link "$LINK" -- $POSTER "Launch post" > "run$i.log" 2>&1 &
done
wait
grep -h -E "^#|BLOCKED" run*.log
echo "Lines in outbox: $(wc -l < outbox.txt | tr -d ' ')  (should be 1)"

echo
echo "== 2. The job crashes after sending, before confirming =="
$PO run -c linkedin --link "$LINK" -- $POSTER "Launch post" --slow 30 &
PID=$!
sleep 1
{ kill -9 "$PID"; wait "$PID"; } 2>/dev/null   # simulate a crash or a closed laptop
pkill -f "fake_poster.py Launch post --slow" 2>/dev/null
sleep 0.5
echo "Rerun after the crash:"
$PO run -c linkedin --link "$LINK" -- $POSTER "Launch post"
echo "Lines in outbox: $(wc -l < outbox.txt | tr -d ' ')  (should be 2: one for x, one for linkedin)"

echo
echo "== 3. A person checks, then settles it =="
$PO --stale-after 0m list
ID=$($PO --json list --channel linkedin | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
$PO resolve "$ID" --sent --url https://example.com/posts/2
$PO status
