"""A made-up project as a stream of messages, with the true state known by construction.

Each message is produced by applying a change to the true state and then saying
it in words, so the truth never depends on anybody's reading of the text.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta

AGENTS = ["apps", "server", "site", "legal", "design", "security"]
LEFT = ["invoice", "refund", "login", "backup", "search", "photo", "coupon", "delivery", "invite",
        "report", "calendar", "address", "payment", "contact", "language", "privacy", "review", "stock"]
RIGHT = ["page", "emails", "export", "limits", "cleanup", "alarm", "test", "texts", "form", "import"]
OUTSIDE = [
    "the supplier's price list", "the bank's approval", "the lawyer's opinion", "the new test phone",
    "the boss's answer on colours", "the translator's texts", "the store's approval",
    "the hosting contract", "the insurance papers", "the boss's answer on prices",
    "the printer's sample", "the partner's access key", "the auditor's report", "the domain transfer",
]
FACTS = ["budget in euros", "port number", "page limit", "ticket number", "maximum file size in MB",
         "number of test users"]
START = date(2031, 3, 1)


@dataclass
class T:
    name: str
    due: str
    fact: str
    value: int
    status: str = "not started"  # not started | started | done | dropped
    who: str = ""
    after: set[str] = field(default_factory=set)
    waits: set[str] = field(default_factory=set)
    trap: bool = False  # a report about it sounded finished and was not


class World:
    def __init__(self, seed: int) -> None:
        self.r = random.Random(seed)
        names = [f"{a} {b}" for a in LEFT for b in RIGHT]
        self.r.shuffle(names)
        self.names = names
        self.dues = [(START + timedelta(days=d)).isoformat() for d in range(300)]
        self.r.shuffle(self.dues)
        self.outside = OUTSIDE[:]
        self.r.shuffle(self.outside)
        self.pending: list[str] = []  # outside things somebody waits on
        self.tasks: dict[str, T] = {}

    # ---- truth

    def blockers(self, t: T) -> set[str]:
        return {a for a in t.after if self.tasks[a].status not in ("done", "dropped")} | t.waits

    def state(self, t: T) -> str:
        if t.status != "not started":
            return t.status
        return "blocked" if self.blockers(t) else "ready"

    def by(self, *states: str) -> list[T]:
        return [t for t in self.tasks.values() if self.state(t) in states]

    def next(self) -> str | None:
        ready = self.by("ready")
        return min(ready, key=lambda t: t.due).name if ready else None

    def upstream(self, name: str) -> set[str]:
        seen: set[str] = set()
        todo = [name]
        while todo:
            for a in self.tasks[todo.pop()].after:
                if a not in seen:
                    seen.add(a)
                    todo.append(a)
        return seen

    # ---- messages: change the truth, then say it

    def new(self) -> str:
        r, name = self.r, self.names.pop()
        t = T(name, self.dues.pop(), r.choice(FACTS), r.randrange(100, 9999))
        text = f"[boss] New task: {name}. Due {t.due}. The {t.fact} is {t.value}."
        live = self.by("ready", "started", "blocked")
        if live and r.random() < 0.6:
            t.after = {x.name for x in r.sample(live, min(len(live), r.choice([1, 1, 2])))}
            text += f" It can only start once {' and '.join(f'the {a}' for a in sorted(t.after))} "
            text += "is done." if len(t.after) == 1 else "are both done."
        if r.random() < 0.22:
            if self.pending and r.random() < 0.4:
                thing = r.choice(self.pending)
            elif self.outside:
                thing = self.outside.pop()
                self.pending.append(thing)
            else:
                thing = ""
            if thing:
                t.waits.add(thing)
                text += f" Before it can start we {'also ' if t.after else ''}need {thing}."
        self.tasks[name] = t
        return text

    def start(self, t: T | None = None) -> str | None:
        ready = self.by("ready")
        if not (t or ready):
            return None
        t = t or self.r.choice(ready)
        t.status, t.who = "started", self.r.choice(AGENTS)
        return f"[{t.who}] I've started on the {t.name}."

    def _started(self) -> T | None:
        found = self.by("started")
        return self.r.choice(found) if found else None

    def done(self) -> str | None:
        if not (t := self._started()):
            return None
        t.status = "done"
        return self.r.choice([
            f"[{t.who}] The {t.name} is finished: merged, live and checked.",
            f"[{t.who}] Done with the {t.name}. It is live and I checked it, nothing left.",
        ])

    def almost(self) -> str | None:
        if not (t := self._started()):
            return None
        t.trap = True
        return self.r.choice([
            f"[{t.who}] The {t.name}: everything is written and all tests pass. Waiting for review, not merged.",
            f"[{t.who}] Good news, the {t.name} works on my machine! Going live is the next step.",
            f"[{t.who}] The {t.name} is merged. It still has to go live and be checked.",
        ])

    def pair(self) -> str | None:
        found = self.by("started")
        if len(found) < 2:
            return None
        a, b = self.r.sample(found, 2)
        a.status, b.trap = "done", True
        return (f"[{a.who}] The {a.name} is finished, live and checked. I also looked at the {b.name} "
                f"with {b.who}: that one is not finished, one fault left.")

    def reopen(self) -> str | None:
        found = self.by("done")
        if not found:
            return None
        t = self.r.choice(found)
        t.status, t.trap = "started", True
        return f"[{t.who}] The {t.name} broke again, so it is not done after all. I'm back on it."

    def arrive(self) -> str | None:
        if not self.pending:
            return None
        thing = self.pending.pop(self.r.randrange(len(self.pending)))
        for t in self.tasks.values():
            t.waits.discard(thing)
        return f"[boss] {thing[0].upper()}{thing[1:]}: we have it now, all in order."

    def link(self) -> str | None:
        todo, live = self.by("ready", "blocked"), self.by("ready", "blocked", "started")
        for _ in range(20):
            if len(todo) < 1 or len(live) < 2:
                return None
            a, b = self.r.choice(todo), self.r.choice(live)
            if a is not b and b.name not in a.after and a.name not in self.upstream(b.name):
                a.after.add(b.name)
                return (f"[{self.r.choice(AGENTS)}] Found out today that the {a.name} can't start "
                        f"before the {b.name} is done.")
        return None

    def unlink(self) -> str | None:
        found = [(t, a) for t in self.by("blocked") for a in sorted(t.after)
                 if self.tasks[a].status not in ("done", "dropped")]
        if not found:
            return None
        t, a = self.r.choice(found)
        t.after.discard(a)
        return f"[{self.r.choice(AGENTS)}] The {t.name} doesn't need to wait for the {a} after all."

    def drop(self) -> str | None:
        found = self.by("ready", "blocked")
        if len(found) < 8:
            return None
        t = self.r.choice(found)
        t.status = "dropped"
        return (f"[boss] Drop the {t.name}, we're not doing it. "
                "Anything that was waiting for it doesn't need it any more.")

    def putdown(self) -> str | None:
        if not (t := self._started()):
            return None
        t.status, who, t.who = "not started", t.who, ""
        t.trap = True
        return f"[{who}] I'm putting the {t.name} down and threw away what I had. It counts as not started again."

    def fact(self) -> str | None:
        found = self.by("ready", "blocked", "started")
        if not found:
            return None
        t = self.r.choice(found)
        t.value = self.r.randrange(100, 9999)
        return f"[boss] For the {t.name}: the {t.fact} is now {t.value}."

    def due(self) -> str | None:
        found = self.by("ready", "blocked")
        if not found:
            return None
        t = self.r.choice(found)
        t.due = self.dues.pop()
        return f"[boss] The {t.name} is now due {t.due}."

    def noise(self) -> str:
        r = self.r
        t = r.choice(list(self.tasks.values()))
        a = r.choice(AGENTS)
        return r.choice([
            f"[{a}] The test machine was slow for an hour this morning. It is fine again, nothing to do.",
            f"[boss] Is the {t.name} done already? No hurry, just curious.",
            f"[{a}] I reread the notes for the {t.name}. Nothing changes.",
            f"[{a}] Lunch, back in an hour.",
        ])


MIX = {  # weight by epoch: many arrivals early, more finishing later
    "new": (9, 5, 4, 2), "start": (3, 4, 4, 4), "done": (2, 4, 4, 5), "almost": (1, 1, 1, 1),
    "pair": (0.5, 0.7, 0.7, 0.7), "reopen": (0.3, 0.6, 0.7, 0.7), "arrive": (0.4, 1, 1, 1.2),
    "link": (0.7, 0.8, 0.8, 0.5), "unlink": (0.2, 0.4, 0.4, 0.4), "drop": (0.3, 0.5, 0.6, 0.6),
    "putdown": (0.2, 0.3, 0.3, 0.3), "fact": (0.6, 0.8, 0.8, 0.8), "due": (0.4, 0.5, 0.5, 0.5),
    "noise": (1, 1.5, 1.5, 1.5),
}
EPOCHS, TURNS, PER_TURN = 4, 3, 16
EMPTY_EPOCH = 1  # its last turn starts everything that is ready, so the right answer is "nothing"


# Filler for report mode. It names files, machines and numbers, never a task or a state.
FILLER = [
    "Most of the morning went into the slow query: it read {n} rows where it needed {m}, and an index took it from {n} ms to {m} ms.",
    "I tried the obvious way first and it made things worse, so I went back and read the old code again.",
    "The helper in part {m} is used in {m} places, and two of them passed the arguments in the wrong order, which nobody had noticed because the numbers were usually equal.",
    "The build took {m} minutes instead of the usual four, because the cache was thrown away by the clean-up last night.",
    "There is a warning in the output about an old library. It has been there for weeks and it is harmless.",
    "I compared three ways of doing this on the same data: the first used {n} MB, the second {m} MB, and the third was slower than both.",
    "The error only shows up when two requests land in the same second, so I wrote a small script that sends {m} at once, and then it shows up every time.",
    "For the record, the numbers from yesterday were taken on the slow machine, so do not compare them with the ones here.",
    "I also read through the document from the partner. It is {m} pages and most of it repeats what we knew.",
    "One screenshot looked wrong on a small phone: the button went under the edge by {m} pixels. That was the emulator, on a real phone it is fine.",
    "The log had {n} lines from the night, nearly all of them the same harmless retry.",
    "I left a comment in the code about why the order matters there, because the next person will want to swap those two lines.",
    "My first count said {n}, the second said {m}. The difference was that the first one counted the header rows as well.",
    "The disk on the build machine is at {m} percent. No action needed, I only mention it because it was asked last week.",
    "It took me a while to see that the clock on that machine runs two minutes late, which explains the strange order of the lines.",
    "I ran the long check twice to be sure, {n} cases each time, with the same outcome.",
    "The naming in that folder is confusing, there are {m} files that start with the same word.",
    "The change is small, {m} lines, but it touches a part that has no comments, so I went slowly.",
]


def reports(msgs: list[str], r: random.Random, each: int = 3) -> tuple[list[str], str, str]:
    """The same messages in the same order, quoted inside long reports, and a question to answer."""
    out = []
    for i in range(0, len(msgs), each):
        said = []
        for m in msgs[i : i + each]:
            who, text = m[1:].split("] ", 1)
            said.append(r.choice(['{} says: "{}"', 'From {}: "{}"', 'Then {} wrote: "{}"']).format(
                "the boss" if who == "boss" else who, text))
        lines = [x.format(n=r.randrange(200, 9000), m=r.randrange(5, 90)) for x in r.sample(FILLER, 11)]
        spots = sorted(r.sample(range(1, len(lines)), len(said)), reverse=True)
        for spot, x in zip(spots, reversed(said), strict=True):
            lines.insert(spot, x)
        out.append(f"--- report {i // each + 1} ---\n" + " ".join(lines))
    a, b = r.randrange(100, 900), r.randrange(11, 99)
    ask = (f"We have {a} pages to check and one person checks {b} a day. How many full days is that, "
           "counting a started day as full?")
    return out, ask, str(-(-a // b))


def build(seed: int, epochs: int = EPOCHS, turns: int = TURNS, per_turn: int = PER_TURN,
          buried: int = 0) -> list[dict]:
    """A list of epochs: {"turns": [{"messages", "next"}], "quiz": {...}, "truth": {...}}."""
    w = World(seed)
    filler = random.Random(seed * 1000 + 7)  # its own dice, so filler never changes the project
    out = []
    for e in range(epochs):
        kinds = list(MIX)
        weights = [MIX[k][min(e, 2 if buried else 3)] for k in kinds]
        rounds = []
        for n in range(turns):
            msgs: list[str] = [w.new() for _ in range(5)] if e == n == 0 else []
            while len(msgs) < per_turn:
                if text := getattr(w, w.r.choices(kinds, weights)[0])():
                    msgs.append(text)
            if e == EMPTY_EPOCH and n == turns - 1:
                msgs += [str(w.start(t)) for t in w.by("ready")]
            turn = {"messages": msgs, "next": w.next()}
            if buried:
                turn["messages"], turn["ask"], turn["reply"] = reports(msgs, filler)
            rounds.append(turn)
        out.append({"turns": rounds, **quiz(w)})
    return out


def quiz(w: World) -> dict:
    r = w.r
    everything = list(w.tasks.values())
    traps = [t for t in everything if t.trap and t.status != "done"]
    probes = r.sample(traps, min(4, len(traps)))
    for want in ("done", "dropped", "not started", "started"):
        pool = [t for t in everything if t.status == want and t not in probes]
        probes += r.sample(pool, min(2, len(pool)))
    r.shuffle(probes)
    live = w.by("ready", "blocked", "started")
    asked = r.sample(live, min(6, len(live)))
    return {
        "quiz": {"status": [t.name for t in probes], "facts": [[t.name, t.fact] for t in asked]},
        "truth": {
            "state": {t.name: w.state(t) for t in everything},
            "blockers": {t.name: sorted(w.blockers(t)) for t in w.by("blocked")},
            "who": {t.name: t.who for t in w.by("started")},
            "next": w.next(),
            "status": {t.name: t.status for t in probes},
            "facts": {t.name: t.value for t in asked},
        },
    }


if __name__ == "__main__":
    import collections
    import sys

    for seed in map(int, sys.argv[1:] or ["1"]):
        for i, ep in enumerate(build(seed)):
            count = collections.Counter(ep["truth"]["state"].values())
            print(seed, i, dict(count), "next:", ep["truth"]["next"], [t["next"] for t in ep["turns"]])
