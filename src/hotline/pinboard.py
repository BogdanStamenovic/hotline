"""hotline-pin: a manager's task board that works out what is ready.

Each task is not started, started or done. What it waits on is stored as links
to other tasks (`--after`) or as named outside things (`--wait`, `--ask` for
Bogdan), so "ready" and "blocked" are computed on every read and never typed in.
That is the point of the tool: a manager that has just lost its context does not
have to remember that finishing A was what B and C were waiting for.

One board per agent, a JSON file under `~/.local/state/hotline/boards/`, named
by the registry. Every change holds a file lock, so workers can write to their
manager's board with `--board`. The Discord copy is a view: it is drawn after
the change is on disk, and failing to draw it never fails the change.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .config import load_env, state_dir
from .errors import HotlineError

TODO, STARTED, DONE, DROPPED = "not started", "started", "done", "dropped"
READY, BLOCKED, LATER = "ready", "blocked", "later"
Task = dict[str, Any]

# Hours without a look before a task is listed under LOOK AT FIRST.
STALE_HOURS = {STARTED: 6.0, READY: 24.0}
EMBED_TOTAL = 5800  # Discord allows 6000 characters over all embeds of a message
EMBED_FIELD = 4000
EXPAND_PAGES = 10  # messages one click may send
MORE = "pin:more:"  # custom_id prefix of the expand buttons; bot.py answers them

HELP = """\
A task board for an agent that tracks many tasks. Run it bare for "what now".

  hotline-pin                          what to look at, what is ready, started, blocked
  hotline-pin add ID "TITLE" [--after ID,ID] [--wait "outside thing"] [--ask "what Bogdan must do"]
                             [--who W] [--due YYYY-MM-DD] [--info "..."] [--later] [--started]
  hotline-pin start ID [--who W]       also reopens a done task
  hotline-pin stop ID                  back to not started
  hotline-pin done ID --proof "..."    prints what this makes ready
  hotline-pin clear "outside thing"    it happened: removed from every task waiting on it
  hotline-pin edit ID [same options as add] [--title T] [--not-after ID,ID] [--now]
                                       --after/--wait/--ask add to the list; --info replaces;
                                       "-" empties --who, --due or --info
  hotline-pin note ID "..."            append to the info
  hotline-pin drop ID [--why "..."]    not doing it; nothing waits on it any more
  hotline-pin touch ID [ID ...]        looked at it, nothing changed
  hotline-pin show ID [ID ...]         everything about a task
  hotline-pin all                      every task, done and dropped included
  hotline-pin batch                    one command per line on stdin (quoted heredoc)
  hotline-pin nag                      only overdue or forgotten tasks; exit 1 if there are any
  hotline-pin sync                     redraw the Discord message
  hotline-pin import FILE [--dry-run]  take over a pin.py board

The board is yours (from the registry); --board NAME uses another agent's.
"""


def stamp() -> float:
    return round(time.time(), 1)


def today() -> str:
    return time.strftime("%Y-%m-%d")


# ---- the board ---------------------------------------------------------------


class Board:
    def __init__(self, name: str, path: Path | None = None) -> None:
        self.name = name
        self.path = path or state_dir() / "boards" / f"{name}.json"
        self.tasks: dict[str, Task] = {}
        self.meta: dict[str, Any] = {}

    # ---- disk

    def load(self) -> Board:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text())
            except ValueError as exc:
                # Never fall back to an empty board: the next save would erase it.
                raise HotlineError(f"{self.path} is not readable JSON ({exc})") from exc
            self.tasks = {t["id"]: t for t in raw["tasks"]}
            self.meta = raw.get("meta", {})
        else:
            self.tasks, self.meta = {}, {}
        return self

    def save(self) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.stem}.")
        with os.fdopen(fd, "w") as f:
            json.dump(
                {"meta": self.meta, "tasks": list(self.tasks.values())},
                f, ensure_ascii=False, indent=1,
            )
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    @contextlib.contextmanager
    def locked(self, kind: str = "lock") -> Iterator[Board]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(f".{kind}"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self.load()

    # ---- reading

    def find(self, ref: str) -> Task:
        """By id, then by exact title, so a task can be named the way a report names it."""
        if ref in self.tasks:
            return self.tasks[ref]
        low = ref.strip().lower()
        hits = [t for t in self.tasks.values() if low in (t["id"].lower(), t["title"].lower())]
        if len(hits) == 1:
            return hits[0]
        near = [t["id"] for t in self.tasks.values() if low in t["id"] or low in t["title"].lower()]
        hint = f" (close: {', '.join(near[:6])})" if near else ""
        raise HotlineError(f"no task {ref!r}{hint}")

    def open_after(self, t: Task) -> list[str]:
        return [
            i for i in t.get("after", [])
            if i in self.tasks and self.tasks[i]["status"] not in (DONE, DROPPED)
        ]

    def blocked(self, t: Task) -> bool:
        return bool(self.open_after(t) or t.get("waits") or t.get("asks"))

    def state(self, t: Task) -> str:
        if t["status"] != TODO:
            return str(t["status"])
        if t.get("later"):
            return LATER
        return BLOCKED if self.blocked(t) else READY

    def held(self, t: Task) -> bool:
        """Started, but waiting: usually finished and going live with something else."""
        return t["status"] == STARTED and self.blocked(t)

    def group(self, state: str) -> list[Task]:
        found = [t for t in self.tasks.values() if self.state(t) == state]
        if state in (DONE, DROPPED):
            return sorted(found, key=lambda t: t["changed"], reverse=True)
        return sorted(found, key=lambda t: t.get("due") or "9999")

    def waiting_for(self, ident: str) -> list[Task]:
        return [
            t for t in self.tasks.values()
            if ident in t.get("after", []) and t["status"] not in (DONE, DROPPED)
        ]

    def why_look(self, t: Task) -> str:
        """Why this task needs a look now, or '' if it does not."""
        state = self.state(t)
        if state in (DONE, DROPPED):
            return ""
        if t.get("due") and t["due"] <= today():
            return "due today" if t["due"] == today() else f"OVERDUE since {t['due']}"
        hours = (time.time() - t["seen"]) / 3600
        limit = STALE_HOURS.get(state)
        if state == BLOCKED or self.held(t):
            # The board says when a task clears; nothing on it ever clears an outside wait.
            limit = 24.0 if t.get("waits") or t.get("asks") else None
        return f"not looked at for {hours:.0f} h" if limit and hours > limit else ""

    # ---- writing

    def link(self, t: Task, refs: str) -> None:
        for ref in filter(None, (r.strip() for r in refs.split(","))):
            try:
                other = self.find(ref)["id"]
            except HotlineError as exc:
                raise HotlineError(f'{exc}; for something that is not a task use --wait "..."') from exc
            if other == t["id"] or t["id"] in self.upstream(other):
                raise HotlineError(f"{t['id']} cannot wait on {other}: that goes in a circle")
            if other not in t.setdefault("after", []):
                t["after"].append(other)

    def upstream(self, ident: str) -> set[str]:
        seen: set[str] = set()
        todo = [ident]
        while todo:
            for i in self.tasks.get(todo.pop(), {}).get("after", []):
                if i not in seen:
                    seen.add(i)
                    todo.append(i)
        return seen


# ---- text --------------------------------------------------------------------


def waits_text(board: Board, t: Task, titles: bool = False) -> str:
    parts = [board.tasks[i]["title"] if titles else i for i in board.open_after(t)]
    parts += [w if titles else f'"{w}"' for w in t.get("waits", [])]
    parts += [f"Bogdan: {a}" for a in t.get("asks", [])]
    return ", ".join(parts)


def row(board: Board, t: Task, info: bool = True) -> str:
    out = f"  {t['id']}  {t['title']}"
    if t.get("due"):
        out += f" | due {t['due']}"
    if t.get("who"):
        out += f" | {t['who']}"
    waits = waits_text(board, t) if t["status"] not in (DONE, DROPPED) else ""
    if waits:
        out += f" | waits on {waits}"
    if info and t.get("info"):
        out += f" | {t['info']}"
    return out


def render(board: Board, everything: bool = False) -> str:
    if not board.tasks:
        return f'board {board.name} is empty. Add a task: hotline-pin add ID "TITLE"'
    out: list[str] = []
    hot = [(t, why) for t in board.tasks.values() if (why := board.why_look(t))]
    if hot and not everything:
        out.append(f"LOOK AT FIRST ({len(hot)})")
        out += [f"  {t['id']}  {why}" for t, why in hot]
    ready = board.group(READY)
    out.append(f"READY TO START ({len(ready)})" + ("" if ready else ": nothing"))
    out += [row(board, t) for t in ready]
    started = board.group(STARTED)
    for found, head, info in (
        ([t for t in started if not board.held(t)], "STARTED", True),
        ([t for t in started if board.held(t)], "STARTED, NOW WAITING", True),
        (board.group(BLOCKED), "BLOCKED, do not start", everything),
    ):
        if found:
            out.append(f"{head} ({len(found)})")
            out += [row(board, t, info=info) for t in found]
    later, done, dropped = board.group(LATER), board.group(DONE), board.group(DROPPED)
    if everything:
        for found, head in ((later, "LATER"), (done, "DONE"), (dropped, "DROPPED")):
            if found:
                out.append(f"{head} ({len(found)})")
                out += [
                    row(board, t) + (f" | proof: {t['proof']}" if t.get("proof") else "")
                    for t in found
                ]
    else:
        out.append(
            f"(also {len(later)} for later, {len(done)} done, {len(dropped)} dropped: hotline-pin all)"
        )
    return "\n".join(out)


def detail(board: Board, t: Task) -> str:
    out = [f"{t['id']}: {t['title']}", f"  state: {board.state(t)}"]
    waits = waits_text(board, t)
    out += [f"  {k}: {v}" for k, v in (
        ("waits on", waits), ("then", ", ".join(x["id"] for x in board.waiting_for(t["id"]))),
        ("who", t.get("who")), ("due", t.get("due")), ("info", t.get("info")),
        ("proof", t.get("proof")),
        ("changed", time.strftime("%Y-%m-%d %H:%M", time.localtime(t["changed"]))),
    ) if v]
    return "\n".join(out)


# ---- Discord -----------------------------------------------------------------


def _md(text: str) -> str:
    return re.sub(r"([*_~|`>\\])", r"\\\1", " ".join(text.split()))


def sections(board: Board) -> list[tuple[str, str, int, list[Task], int]]:
    """What he sees, in order: key, name, color, tasks, and how many of them at most."""
    asks = [t for t in board.tasks.values() if t.get("asks") and t["status"] not in (DONE, DROPPED)]
    asked = {t["id"] for t in asks}
    started = [t for t in board.group(STARTED) if t["id"] not in asked]
    blocked = [t for t in board.group(BLOCKED) if t["id"] not in asked]
    return [
        ("asks", "🙋 Needs Bogdan", 0xE67E22, asks, 99),
        ("started", "🔨 Started", 0x3498DB, [t for t in started if not board.held(t)], 99),
        ("held", "⏸️ Started, now waiting", 0x9B59B6, [t for t in started if board.held(t)], 99),
        ("ready", "▶️ Ready to start", 0x2ECC71, board.group(READY), 99),
        ("blocked", "⏳ Blocked", 0xF1C40F, blocked, 99),
        ("later", "📌 Later", 0x95A5A6, board.group(LATER), 12),
        ("done", "✅ Done lately", 0x607D8B, board.group(DONE), 6),
    ]


def _line(board: Board, t: Task, key: str, info: int | None) -> str:
    """One task for him; `info` is how much of its info to show, None for all."""
    out = f"**{_md(t['title'])}**"
    if key == "done":
        return out
    if t.get("who"):
        out += f" · {_md(t['who'])}"
    if t.get("due"):
        out += f" · by {t['due'][5:]}"
    if key == "asks":
        out += "\n" + _md("; ".join(t["asks"]))
    elif waits := waits_text(board, t, titles=True):
        out += f"\nafter {_md(waits)}"
    if t.get("info") and info != 0:
        out += "\n" + _md(t["info"][:info])
    return out


def draw(board: Board) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The board for a person on a phone: titles, never ids. Embeds, and the
    buttons that open each section the embeds had to shorten."""
    # Shorter and shorter until it fits: first drop the info, then cap the groups.
    out: list[dict[str, Any]] = []
    buttons: list[dict[str, Any]] = []
    for info, cap in ((200, 99), (0, 99), (0, 20), (0, 10), (0, 5)):
        out, buttons = [], []
        for key, name, color, tasks, most in sections(board):
            if not tasks:
                continue
            shown = tasks[: min(cap, most)]
            left = len(tasks) - len(shown)
            rows = [_line(board, t, key, 0 if key == "later" else info) for t in shown]
            if left and key != "done":
                rows.append(f"… and {left} more")
            out.append({"title": f"{name} ({len(tasks)})", "color": color,
                        "description": "\n".join(rows)})
            if left or rows != [_line(board, t, key, None) for t in shown]:
                buttons.append({"type": 2, "style": 2, "custom_id": f"{MORE}{key}:{board.name}",
                                "label": f"{name}: " + (f"{left} more" if left else "details")})
        size = sum(len(e["title"]) + len(e["description"]) for e in out)
        if size <= EMBED_TOTAL and all(len(e["description"]) <= EMBED_FIELD for e in out):
            return out, _button_rows(buttons)
    for e in out:  # titles of extreme length: cut rather than show nothing
        e["description"] = e["description"][:900]
    return out, _button_rows(buttons)


def _button_rows(buttons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Discord allows five buttons in a row."""
    return [{"type": 1, "components": buttons[i : i + 5]} for i in range(0, len(buttons), 5)]


def embeds(board: Board) -> list[dict[str, Any]]:
    return draw(board)[0]


def expand(custom_id: str) -> list[dict[str, Any]]:
    """The whole section behind a clicked button, as it is now: one embed per message."""
    key, _, name = custom_id.removeprefix(MORE).partition(":")
    board = Board(name).load()
    for found, title, color, tasks, _most in sections(board):
        if found != key:
            continue
        pages: list[str] = []
        for i, t in enumerate(tasks):
            text = _line(board, t, key, None)[: EMBED_FIELD - 100]
            if pages and len(pages[-1]) + len(text) + 1 <= EMBED_FIELD - 100:
                pages[-1] += "\n" + text
            elif len(pages) < EXPAND_PAGES:
                pages.append(text)
            else:
                pages[-1] += f"\n… and {len(tasks) - i} more, too many to show here"
                break
        return [
            {"title": f"{title} ({len(tasks)})" + (f" · {n}/{len(pages)}" if len(pages) > 1 else ""),
             "color": color, "description": page}
            for n, page in enumerate(pages, 1)
        ] or [{"title": title, "color": color, "description": "Nothing here any more."}]
    raise HotlineError(f"no board section {key!r}")


def _discord(name: str) -> tuple[Callable[..., Any], int]:
    from .agents import Registry
    from .channels import from_env

    load_env()
    manager = from_env()
    if manager is None:
        raise HotlineError("no Discord token here")
    manager.timeout = 10.0
    found = [a.channel_id for a in Registry().agents.values() if a.name == name and a.channel_id]
    if not found:
        raise HotlineError(f"{name} has no channel in the registry")
    return manager._call, int(found[-1])


def publish(board: Board, connect: Callable[[str], tuple[Callable[..., Any], int]] = _discord) -> None:
    """Draw the newest state into one pinned message, edited in place.

    Under its own lock, and re-read inside it: whoever draws last draws the
    latest board, and a slow Discord never holds up somebody else's change.
    """
    call, channel = connect(board.name)
    with board.locked("synclock"):
        drawn, buttons = draw(board)
        body = {
            "content": f"📌 **Board** · updated <t:{int(time.time())}:R>",
            "embeds": drawn,
            "components": buttons,
            "allowed_mentions": {"parse": []},
        }
        message = board.meta.get("message")
        if message and board.meta.get("channel") in (None, channel):
            try:
                call(f"/channels/{channel}/messages/{message}", "PATCH", body)
                return
            except HotlineError as exc:
                if "(404)" not in str(exc):
                    raise
        message = str(call(f"/channels/{channel}/messages", "POST", body)["id"])
        with board.locked():
            board.meta.update(message=message, channel=channel)
            board.save()
        try:
            call(f"/channels/{channel}/pins/{message}", "PUT")
        except HotlineError as exc:
            print(f"hotline-pin: the board message is not pinned: {exc}", file=sys.stderr)


# ---- commands ----------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    """Raises instead of exiting, so one bad line does not end a batch."""

    def error(self, message: str) -> Any:
        raise HotlineError(message)


def _parser() -> _Parser:
    top = _Parser(prog="hotline-pin", add_help=False)
    top.add_argument("--board")
    top.add_argument("--no-sync", action="store_true")
    sub = top.add_subparsers(dest="cmd", parser_class=_Parser)

    def cmd(name: str, *names: str) -> _Parser:
        p: _Parser = sub.add_parser(name, add_help=False)
        for n in names:
            p.add_argument(n)
        return p

    for name in ("add", "edit"):
        p = cmd(name, "id")
        if name == "add":
            p.add_argument("title")
            p.add_argument("--started", action="store_true")
        else:
            p.add_argument("--title")
            p.add_argument("--not-after")
            p.add_argument("--now", action="store_true")
        p.add_argument("--after", action="append", default=[])
        p.add_argument("--wait", action="append", default=[])
        p.add_argument("--ask", action="append", default=[])
        for o in ("--who", "--due", "--info"):
            p.add_argument(o)
        p.add_argument("--later", action="store_true")
    cmd("start", "id").add_argument("--who")
    cmd("stop", "id")
    cmd("done", "id").add_argument("--proof")
    cmd("drop", "id").add_argument("--why")
    cmd("note", "id", "text")
    cmd("clear", "text")
    for name in ("touch", "show"):
        cmd(name).add_argument("id", nargs="+")
    for name in ("now", "all", "nag", "sync", "batch", "help"):
        cmd(name)
    cmd("import", "file").add_argument("--dry-run", action="store_true")
    return top


def _date(value: str) -> str:
    if value != "-":
        try:
            time.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            raise HotlineError(f"--due wants YYYY-MM-DD, not {value!r}") from exc
    return "" if value == "-" else value


def _fields(board: Board, t: Task, a: argparse.Namespace) -> None:
    for refs in a.after:
        board.link(t, refs)
    for key, values in (("waits", a.wait), ("asks", a.ask)):
        for v in values:
            if v not in t.setdefault(key, []):
                t[key].append(v)
    if a.due is not None:
        t["due"] = _date(a.due)
    for key in ("who", "info"):
        value = getattr(a, key)
        if value is not None:
            t[key] = "" if value == "-" else value
    if a.later:
        t["later"] = True


def _set(t: Task, status: str) -> None:
    if t["status"] != status:
        t["status"], t["changed"] = status, stamp()


def _freed(board: Board, before: set[str]) -> str:
    """What the change made ready, and what it made blocked again."""
    after = {t["id"] for t in board.group(READY)}
    out = []
    if new := [board.tasks[i] for i in after - before]:
        out.append("now ready: " + ", ".join(f"{t['id']} ({t['title']})" for t in new))
    if gone := [i for i in before - after if board.state(board.tasks[i]) == BLOCKED]:
        out.append("blocked again: " + ", ".join(sorted(gone)))
    return "; ".join(out)


def change(board: Board, a: argparse.Namespace) -> str:
    """Apply one writing command to the loaded board; returns the line to print."""
    before = {t["id"] for t in board.group(READY)}
    said = ""
    if a.cmd == "add":
        if a.id in board.tasks:
            raise HotlineError(f"{a.id} is already on the board ({board.tasks[a.id]['title']})")
        if not re.fullmatch(r"[^\s,]+", a.id):
            raise HotlineError("an id is one word without commas")
        now = stamp()
        t: Task = {"id": a.id, "title": a.title, "status": TODO,
                   "added": now, "changed": now, "seen": now}
        _fields(board, t, a)
        if a.started:
            t["status"] = STARTED
        board.tasks[a.id] = t
        waits = waits_text(board, t)
        return f"added {a.id}: {board.state(t)}" + (f", waits on {waits}" if waits else "")
    if a.cmd == "clear":
        low = a.text.strip().lower()
        texts = {w for t in board.tasks.values() for k in ("waits", "asks") for w in t.get(k, [])}
        hits = {w for w in texts if w.lower() == low} or {w for w in texts if low in w.lower()}
        if len(hits) != 1:
            raise HotlineError(
                f"{'nothing waits on' if not hits else 'more than one match for'} {a.text!r}; "
                f"outside waits: {'; '.join(sorted(hits or texts)) or 'none'}"
            )
        gone = hits.pop()
        for t in board.tasks.values():
            for k in ("waits", "asks"):
                if gone in t.get(k, []):
                    t[k].remove(gone)
                    t["seen"] = stamp()
        said = f"cleared {gone!r}"
    elif a.cmd == "touch":
        for ref in a.id:
            board.find(ref)["seen"] = stamp()
        return "ok"
    else:
        t = board.find(a.id)
        t["seen"] = stamp()
        said = f"{t['id']}: "
        if a.cmd == "start":
            reopened = t["status"] in (DONE, DROPPED)
            _set(t, STARTED)
            t.pop("later", None)
            if reopened:
                t.pop("proof", None)
            if a.who:
                t["who"] = a.who
            said += "reopened, started" if reopened else "started"
            if waits := waits_text(board, t):
                said += f". WARNING: it still waits on {waits}"
        elif a.cmd == "stop":
            _set(t, TODO)
            said += board.state(t)
        elif a.cmd == "done":
            if not a.proof:
                raise HotlineError('done needs --proof "how you know it is finished"')
            waits = waits_text(board, t)
            _set(t, DONE)
            t["proof"] = a.proof
            said += "done" + (f". WARNING: it was still waiting on {waits}" if waits else "")
        elif a.cmd == "drop":
            _set(t, DROPPED)
            if a.why:
                t["proof"] = a.why
            said += "dropped"
        elif a.cmd == "note":
            t["info"] = f"{t['info']}; {a.text}" if t.get("info") else a.text
            said += "noted"
        elif a.cmd == "edit":
            if a.title:
                t["title"] = a.title
            for ref in filter(None, (a.not_after or "").split(",")):
                ident = board.find(ref.strip())["id"]
                if ident not in t.get("after", []):
                    raise HotlineError(f"{t['id']} does not wait on {ident}")
                t["after"].remove(ident)
            _fields(board, t, a)
            if a.now:
                t.pop("later", None)
            waits = waits_text(board, t)
            said += board.state(t) + (f", waits on {waits}" if waits else "")
    freed = _freed(board, before)
    return said + (f". {freed}" if freed else "")


# ---- import ------------------------------------------------------------------

PIN_STATUS = {
    "doing": (STARTED, False), "waiting": (STARTED, False), "next": (TODO, False),
    "bogdan": (TODO, False), "later": (TODO, True), "done": (DONE, False),
}


def import_pins(board: Board, raw: dict[str, Any]) -> list[str]:
    """Take over a kinreply-manager `pin.py` board: every task, field and date.

    Its blockers are prose in the note ("after ai-address"). Those are kept as
    info and offered as commands, not applied: only the manager knows whether
    "with html-mail" means "after".
    """
    def when(text: str) -> float:
        import calendar

        return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%MZ")))

    if clash := [t["id"] for t in raw["tasks"] if t["id"] in board.tasks]:
        raise HotlineError(f"already on the board: {', '.join(clash)}; nothing imported")
    known = {"id", "title", "status", "added", "changed", "seen", "note", "who", "due"}
    for old in raw["tasks"]:
        if old["status"] not in PIN_STATUS:
            raise HotlineError(f"{old['id']}: unknown status {old['status']!r}; nothing imported")
        status, later = PIN_STATUS[old["status"]]
        t: Task = {"id": old["id"], "title": old["title"], "status": status,
                   **{k: when(old.get(k) or old["added"]) for k in ("added", "changed", "seen")}}
        for src, dst in (("note", "info"), ("who", "who"), ("due", "due")):
            if old.get(src):
                t[dst] = old[src]
        if later:
            t["later"] = True
        if old["status"] == "bogdan":
            t["asks"] = [t.pop("info", "") or "his answer"]
        if old["status"] == "waiting":
            t["waits"] = [t.pop("info", "") or f"{old.get('who') or 'somebody else'}"]
        if old["status"] == "done" and t.get("info"):
            t["proof"] = t.pop("info")
        if extra := {k: v for k, v in old.items() if k not in known and v}:
            t["info"] = "; ".join(filter(None, [t.get("info", ""), json.dumps(extra, ensure_ascii=False)]))
        board.tasks[t["id"]] = t
    if raw.get("message") and not board.meta.get("message"):
        board.meta["message"] = str(raw["message"])  # keep editing the message he already has
    hints = [
        f"  {old['id']}: its note is now what it waits on: \"{old['note']}\"  ->  if that is not a"
        f" blocker: hotline-pin clear \"{old['note']}\", then hotline-pin note {old['id']} \"...\""
        for old in raw["tasks"] if old["status"] == "waiting" and old.get("note")
    ]
    for t in board.tasks.values():
        words = t.get("info", "").lower()
        named = [
            o["id"] for o in board.tasks.values()
            if o["id"] != t["id"] and o["status"] != DONE
            and (re.search(rf"(?<![\w-]){re.escape(o['id'].lower())}(?![\w-])", words)
                 or o["title"].lower() in words)
        ]
        if t["status"] == TODO and (named or re.search(r"\b(after|before|when|once|until)\b", words)):
            hints.append(f"  {t['id']}: \"{t['info']}\"" + (
                f"  ->  hotline-pin edit {t['id']} --after {','.join(named)}" if named else ""))
    return hints


# ---- entry -------------------------------------------------------------------


def whose(explicit: str | None) -> str:
    from .agents import Registry

    name = explicit or os.environ.get("HOTLINE_PIN_BOARD")
    if not name:
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        agent = Registry().get(sid) if sid else None
        if agent is None:
            raise HotlineError(
                "no board: this session is not registered. Run `hotline --declare` first, "
                "or name one with --board"
            )
        name = agent.name
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]*", name):
        raise HotlineError(f"not a board name: {name!r}")
    return name


def run(argv: list[str]) -> int:
    parser = _parser()
    a = parser.parse_args(argv)
    if a.cmd == "help":
        print(HELP, end="")
        return 0
    board = Board(whose(a.board))
    if a.cmd in (None, "now", "all"):
        print(render(board.load(), everything=a.cmd == "all"))
        return 0
    if a.cmd == "show":
        board.load()
        print("\n".join(detail(board, board.find(i)) for i in a.id))
        return 0
    if a.cmd == "nag":
        hot = [(t, why) for t in board.load().tasks.values() if (why := board.why_look(t))]
        for t, why in hot:
            print(f"{t['id']} [{board.state(t)}] {why}: {t['title']}")
        return 1 if hot else 0

    failed = 0
    draw = a.cmd != "touch"
    if a.cmd == "import":
        raw = json.loads(Path(a.file).read_text())
        with board.locked():
            hints = import_pins(board, raw)
            if a.dry_run:
                print(render(board, everything=True))
            else:
                board.save()
        print(f"{'would import' if a.dry_run else 'imported'} {len(raw['tasks'])} tasks")
        if hints:
            print("Check these: the import cannot tell which notes are blockers.\n" + "\n".join(hints))
        draw = not a.dry_run
    elif a.cmd == "batch":
        lines = [s for s in sys.stdin.read().splitlines() if s.strip() and not s.strip().startswith("#")]
        with board.locked():
            for text in lines:
                try:
                    words = shlex.split(text)
                    sub = parser.parse_args(words[1:] if words[0] == "hotline-pin" else words)
                    if sub.cmd not in WRITES:
                        raise HotlineError("batch takes only commands that change a task")
                    # A command that fails halfway must leave nothing behind.
                    kept = json.dumps(board.tasks)
                    try:
                        print(change(board, sub))
                    except HotlineError:
                        board.tasks = json.loads(kept)
                        raise
                except (HotlineError, ValueError) as exc:
                    failed += 1
                    print(f"NOT DONE: {text}\n  {exc}")
            board.save()
        if failed:
            print(f"{failed} of {len(lines)} lines not done; the others are saved")
    elif a.cmd != "sync":
        with board.locked():
            said = change(board, a)
            board.save()
        print(said)
    if draw and not a.no_sync:
        try:
            publish(board)
        except HotlineError as exc:
            print(f"hotline-pin: saved, but Discord was NOT updated: {exc}", file=sys.stderr)
            if a.cmd == "sync":
                return 1
    return 1 if failed else 0


WRITES = ("add", "edit", "start", "stop", "done", "drop", "note", "clear", "touch")


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help"):
        argv = ["help"]
    try:
        return run(argv)
    except (HotlineError, OSError, ValueError) as exc:
        print(f"hotline-pin: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
