#!/usr/bin/env python3
"""Reads TASKS.md and says what is ready. The file is edited by hand; this only computes.

One task per line:
- [ ] name | after: other name, other name | wait: outside thing | due: 2031-01-31 | who: x | info
[ ] not started, [~] started, [x] done, [-] dropped. Every field after the name is optional.
"""
import re
import sys

tasks, bad = {}, []
for n, line in enumerate(open("TASKS.md"), 1):
    if not line.strip().startswith("- ["):
        continue
    m = re.match(r"\s*- \[([ ~x-])\] ([^|]+)(.*)", line)
    if not m:
        bad.append(f"line {n} is not readable: {line.strip()}")
        continue
    t = {"mark": m[1], "after": [], "wait": [], "due": "9999"}
    for part in m[3].split("|"):
        key, _, value = part.strip().partition(":")
        if key in ("after", "wait"):
            t[key] = [v.strip() for v in value.split(",") if v.strip()]
        elif key == "due":
            t["due"] = value.strip()
    name = m[2].strip()
    if name in tasks:
        bad.append(f"line {n}: {name} is there twice")
    tasks[name] = t
ready, started, blocked = [], [], []
for name, t in tasks.items():
    for a in t["after"]:
        if a not in tasks:
            bad.append(f"{name}: waits on {a!r}, which is not a task (outside things go in wait:)")
    left = [a for a in t["after"] if tasks.get(a, {"mark": " "})["mark"] not in "x-"] + t["wait"]
    if t["mark"] == "~":
        started.append(name)
    elif t["mark"] == " ":
        (blocked if left else ready).append((t["due"], name, left))
for b in bad:
    print("FIX:", b)
print(f"READY ({len(ready)})")
for due, name, _ in sorted(ready):
    print(f"  {name} | due {due}")
print(f"STARTED ({len(started)}):", ", ".join(started))
print(f"BLOCKED ({len(blocked)})")
for _, name, left in sorted(blocked):
    print(f"  {name} | waits on {', '.join(left)}")
sys.exit(1 if bad else 0)
