#!/usr/bin/env python3
"""(Bench copy of the board kinreply-manager built on 2026-12-28, without its Discord half.)
The manager's pinboard: every task, one status each, mirrored to ONE pinned Discord message.

  pin.py                      show the board
  pin.py next                 what to look at now: overdue, stale, then doing/next
  pin.py add ID STATUS "TITLE" [--who W] [--note N] [--due YYYY-MM-DD]
  pin.py set ID [STATUS] [--title T] [--who W] [--note N] [--due D|-]
  pin.py done ID [--note N]   note = the proof
  pin.py touch ID             looked at it, nothing changed
  pin.py nag                  one line per overdue/stale task, exit 1 if there are any
  pin.py sync                 redraw the Discord message
Statuses: doing, waiting (on --who), bogdan, next, later, done.
Source of truth: plans/pinboard.json. Every change redraws Discord; --no-sync skips that.
"""
from __future__ import annotations
import argparse, fcntl, json, os, sys
from datetime import datetime, timezone
from pathlib import Path

DB = Path.cwd() / "pinboard.json"
GROUPS = [("bogdan", "🙋 Needs Bogdan", 0xE67E22), ("doing", "🔨 Being worked on", 0x3498DB),
          ("waiting", "⏳ Waiting", 0xF1C40F), ("next", "▶️ Next", 0x2ECC71),
          ("later", "📌 Later", 0x95A5A6), ("done", "✅ Done lately", 0x607D8B)]
STATUSES = [g[0] for g in GROUPS]
STALE_H = {"doing": 6, "waiting": 6, "next": 24, "bogdan": 24}

now = lambda: datetime.now(timezone.utc)
stamp = lambda: now().strftime("%Y-%m-%dT%H:%MZ")
age_h = lambda t: (now() - datetime.strptime(t["seen"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)).total_seconds() / 3600
overdue = lambda t: bool(t.get("due")) and t["status"] != "done" and t["due"] <= now().strftime("%Y-%m-%d")
stale = lambda t: age_h(t) > STALE_H.get(t["status"], 1e9)


def line(t, notes=True):
    s = f"**{t['title']}**"
    if t.get("who"): s += f" · {t['who']}"
    if t.get("due") and t["status"] != "done": s += f" · by {t['due'][5:]}"
    if notes and t.get("note"): s += f"\n   {t['note']}"
    return s


def group(db, st):
    ts = [t for t in db["tasks"] if t["status"] == st]
    return sorted(ts, key=lambda t: t["changed"], reverse=True) if st == "done" else ts


def save(db):
    tmp = DB.with_suffix(".tmp"); tmp.write_text(json.dumps(db, ensure_ascii=False, indent=1) + "\n"); os.replace(tmp, DB)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="show", choices=["show", "next", "add", "set", "done", "touch", "nag", "sync"])
    ap.add_argument("id", nargs="?"); ap.add_argument("status", nargs="?"); ap.add_argument("text", nargs="?")
    for o in ("title", "who", "note", "due"): ap.add_argument(f"--{o}")
    ap.add_argument("--no-sync", action="store_true")
    a = ap.parse_args()
    lock = open(DB.with_suffix(".lock"), "w"); fcntl.flock(lock, fcntl.LOCK_EX)
    db = json.loads(DB.read_text()) if DB.exists() else {"tasks": []}
    by = {t["id"]: t for t in db["tasks"]}

    if a.cmd in ("show", "next", "nag"):
        hot = [t for t in db["tasks"] if overdue(t) or stale(t)]
        why = lambda t: "OVERDUE" if overdue(t) else f"not looked at for {age_h(t):.0f} h"
        if a.cmd == "nag":
            for t in hot: print(f"{t['id']} [{t['status']}] {why(t)}: {t['title']}")
            return 1 if hot else 0
        if a.cmd == "next" and hot:
            print("LOOK AT FIRST"); [print(f"  {t['id']}: {why(t)}") for t in hot]
        for st, name, _ in GROUPS:
            if a.cmd == "next" and st in ("later", "done"): continue
            ts = group(db, st)
            if ts: print(f"\n{name} ({len(ts)})")
            for t in ts: print(f"  {t['id']:<16} {t['title']}" + "".join(f" | {k}: {t[k]}" for k in ("who", "due", "note") if t.get(k)))
        return 0
    if a.cmd != "sync":
        if not a.id: ap.error("which task?")
        if a.cmd == "add":
            if a.id in by: ap.error(f"{a.id} exists; use set")
            if not a.text: ap.error("a title is needed")
            t = {"id": a.id, "title": a.text, "status": "", "added": stamp()}; db["tasks"].append(t)
        else:
            t = by.get(a.id) or ap.error(f"no task {a.id}")
        st = "done" if a.cmd == "done" else a.status
        if a.cmd == "add" or st:
            if st not in STATUSES: ap.error(f"status must be one of {', '.join(STATUSES)}")
            if st != t["status"]: t["changed"] = stamp()
            t["status"] = st
        for k in ("title", "who", "note", "due"):
            v = getattr(a, k)
            if v is not None: t[k] = "" if v == "-" else v
        t["seen"] = stamp(); save(db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
