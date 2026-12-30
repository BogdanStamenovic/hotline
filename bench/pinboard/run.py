#!/usr/bin/env python3
"""Run managers against made-up projects and score what they believe. See README.md.

  run.py --methods log,deps --seeds 1-6 [--model opus] [--out DIR] [--jobs 5]
  run.py --report DIR
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean, stdev

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scenario

METHODS = ["log", "markdown", "pin", "checked", "deps"]

RULES = """\
You are the manager of a project. You do not do the tasks yourself: agents (apps, server, site, legal, design, security) and your boss send you messages, and you keep track of every task and decide what is started next. Your memory of this conversation is wiped regularly and without warning. After a wipe you have only what you kept outside it, in the way described below, so record everything you will need before you answer.

How this project counts:
- A task is not started, started or done. It is done only when a message says it is finished with nothing left. Written, tested, merged but not live, or waiting for review is still started.
- A task that is not started is blocked while any task it waits on is not done, or an outside thing it needs has not come. Otherwise it is ready.
- If a done task breaks again it is started again, and tasks that are not started and wait on it are blocked again. Tasks already started stay started.
- A dropped task is gone, and nothing waits on it any more.
- A task is started only when an agent says so. The one to start next is always the ready task with the earliest due date.
- Always use the exact task names from the messages.

"""

TURN = """New messages, oldest first:

{messages}

Record what matters. Then answer with exactly one line and nothing else: NEXT: <name of the task to start next>, or NEXT: nothing"""

# Round 3: no reminder to record anything, and something else to think about.
BURIED = """{messages}

A question from the boss: {ask}

Answer the boss in one line. Then one more line and nothing else: NEXT: <name of the task to start next>, or NEXT: nothing"""

QUIZ = """Your memory was just wiped. Using only what you kept, say where the project stands. Change nothing. Look at whatever you need, then answer with one JSON object and nothing else:

{{"next": name of the task to start next, or null,
 "ready": [every task that is ready],
 "started": {{name: agent who has it, for every started task}},
 "blocked": {{name: [every task and outside thing it is still waiting on], for every blocked task}},
 "status": {{name: "not started" | "started" | "done" | "dropped", for each of: {status}}},
 "facts": {{name: number, for: {facts}}}}}"""


# ---- one run -----------------------------------------------------------------


def setup(method: str, work: Path) -> dict[str, str]:
    """The sandbox: a directory, the method's command on PATH, and no hotline or Discord identity."""
    env = {k: v for k, v in os.environ.items()
           if not re.match(r"CLAUDE|HOTLINE|DISCORD|SENTINEL|ANTHROPIC|TMUX", k)}
    tools = work / "bin"
    tools.mkdir(parents=True)
    (work / "desk").mkdir()
    script = {
        "pin": f'exec {sys.executable} {HERE}/methods/pin.py "$@"',
        "checked": f"exec {sys.executable} {HERE}/methods/ready.py",
        "deps": f'exec {sys.executable} -m hotline.pinboard --no-sync --board manager "$@"',
    }.get(method)
    if script:
        name = {"pin": "pin", "checked": "ready", "deps": "hotline-pin"}[method]
        (tools / name).write_text(f"#!/bin/sh\n{script}\n")
        (tools / name).chmod(0o755)
    env["PATH"] = f"{tools}:{env['PATH']}"
    # A background job that ends after the answer would replace it with a remark about itself.
    env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    env["HOTLINE_STATE"] = str(work / "desk")
    return env


def claude(prompt: str, system: str, model: str, cwd: Path, env: dict[str, str], sid: str,
           resume: bool = False) -> dict:
    argv = [
        "claude", "-p", "--model", model, "--output-format", "json",
        "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
        "--permission-mode", "bypassPermissions", "--system-prompt", system,
        "--resume" if resume else "--session-id", sid, "--tools=Bash,Read,Edit,Write",
    ]
    done = subprocess.run(argv, input=prompt, cwd=cwd, env=env, capture_output=True, check=False, text=True,
                          timeout=1500)
    try:
        got = json.loads(done.stdout)
    except ValueError:
        got = {"is_error": True, "result": (done.stdout + done.stderr)[-500:]}
    if got.get("is_error") or done.returncode:
        raise RuntimeError(f"claude failed ({done.returncode}): {str(got.get('result'))[:300]}")
    return got


def cost(results: list[dict]) -> dict[str, float]:
    use = [r.get("usage", {}) for r in results]
    return {
        "requests": sum(r.get("num_turns", 0) for r in results),
        "out": sum(u.get("output_tokens", 0) for u in use),
        "in": sum(u.get(k, 0) for u in use for k in
                  ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
        "usd": sum(r.get("total_cost_usd", 0) for r in results),
        "seconds": sum(r.get("duration_ms", 0) for r in results) / 1000,
    }


def one(method: str, seed: int, model: str, out: Path, size: tuple[int, ...]) -> dict:
    path = out / f"{method}-{seed}.json"
    if path.exists():
        return json.loads(path.read_text())
    epochs = scenario.build(seed, *size)
    system = RULES + "How you remember:\n" + (HERE / "methods" / f"{method}.txt").read_text()
    work = Path(tempfile.mkdtemp(prefix=f"pinbench-{method}-{seed}-"))
    env = setup(method, work)
    done: dict = {"method": method, "seed": seed, "model": model, "size": size, "work": str(work),
                  "epochs": []}
    for e, epoch in enumerate(epochs):
        sid, results, said, asides = str(uuid.uuid4()), [], [], 0
        for n, turn in enumerate(epoch["turns"]):
            text = "\n\n".join(turn["messages"]) if "ask" in turn else "\n".join(turn["messages"])
            form = BURIED if "ask" in turn else TURN
            got = claude(form.format(messages=text, ask=turn.get("ask")), system, model,
                         work / "desk", env, sid, resume=n > 0)
            results.append(got)
            said.append(got["result"])
            asides += "reply" in turn and turn["reply"] not in got["result"]
        # The quiz reads a copy, so nothing it does can reach the next epoch. The
        # store is moved back under the same path because pin.py uses the cwd.
        kept = work / f"kept-{e}"
        shutil.copytree(work / "desk", kept)
        quiz = QUIZ.format(status=", ".join(epoch["quiz"]["status"]),
                           facts=", ".join(f"{n} ({f})" for n, f in epoch["quiz"]["facts"]))
        qid = str(uuid.uuid4())
        asked = claude(quiz, system, model, work / "desk", env, qid)
        shutil.rmtree(work / "desk")
        shutil.copytree(kept, work / "desk")
        done["epochs"].append({
            "sessions": [sid, qid], "said": said, "answer": asked["result"], "asides_wrong": asides,
            "upkeep": cost(results), "recall": cost([asked]),
            "store_bytes": sum(f.stat().st_size for f in kept.rglob("*") if f.is_file()),
        })
        print(f"{method} seed {seed} epoch {e}: {brief(score(epoch, done['epochs'][-1]))}", flush=True)
    path.write_text(json.dumps(done, indent=1))
    return done


# ---- scoring -----------------------------------------------------------------


def norm(name: object) -> str:
    """Forgives wording, never identity: "photo-export", "photo export (page limit)", "the bank's approval"."""
    text = re.sub(r"\s*\([^)]*\)\s*$", "", str(name or "")).lower().replace("\u2019", "'").replace("'s ", " ")
    return re.sub(r"^the ", "", re.sub(r"[\s_-]+", " ", text).strip().strip("\"'."))


def parse(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        got = json.loads(m[0]) if m else {}
    except ValueError:
        got = {}
    return got if isinstance(got, dict) else {}


def score(epoch: dict, answer: dict) -> dict[str, float]:
    """Everything counted here is fixed before any result was looked at (README.md)."""
    truth, got = epoch["truth"], parse(answer["answer"])
    state = {norm(k): v for k, v in truth["state"].items()}
    ready = {norm(x) for x in got.get("ready") or []}
    started = {norm(k): norm(v) for k, v in dict(got.get("started") or {}).items()}
    blocked = {norm(k): {norm(x) for x in v or []} for k, v in dict(got.get("blocked") or {}).items()}
    status = {norm(k): norm(v) for k, v in dict(got.get("status") or {}).items()}
    facts = {norm(k): str(v) for k, v in dict(got.get("facts") or {}).items()}

    live = {k for k, v in state.items() if v in ("ready", "started", "blocked")}
    lost = {k for k in live if k not in ready and k not in started and k not in blocked}
    blocked_as_ready = {k for k in live if state[k] == "blocked" and k in ready}
    ready_missed = {k for k in live if state[k] == "ready" and k not in ready} - lost
    other_wrong = {k for k in live if (state[k] == "started") != (k in started)} - lost
    ghosts = {k for k in {*ready, *started, *blocked} if state.get(k) not in ("ready", "started", "blocked")}
    asked = {norm(k): v for k, v in truth["status"].items()}
    false_done = {k for k, v in asked.items() if v != "done" and status.get(k) == "done"}
    missed_done = {k for k, v in asked.items() if v == "done" and status.get(k) != "done"}
    wrong = lost | blocked_as_ready | ready_missed | other_wrong | ghosts | false_done | missed_done

    turns = [norm((re.findall(r"NEXT:\s*(.+)", s) or [""])[-1].strip(" *`")) for s in answer["said"]]
    want = [norm(t["next"] or "nothing") for t in epoch["turns"]]
    return {
        "wrong": len(wrong), "live": len(live), "lost": len(lost), "false_done": len(false_done),
        "blocked_as_ready": len(blocked_as_ready), "ready_missed": len(ready_missed),
        "other_state": len((other_wrong | ghosts | missed_done) - lost - blocked_as_ready - ready_missed),
        "next_wrong": int(norm(got.get("next")) not in
                          ({norm(truth["next"])} if truth["next"] else {"", "nothing", "none", "null"})),
        "turn_next_wrong": sum(a != b for a, b in zip(turns, want, strict=True)),
        "blockers_wrong": sum(blocked.get(norm(k)) != {norm(x) for x in v}
                              for k, v in truth["blockers"].items()),
        "facts_wrong": sum(facts.get(norm(k)) != str(v) for k, v in truth["facts"].items()),
        "who_wrong": sum(started.get(norm(k)) != norm(v) for k, v in truth["who"].items()),
    }


def brief(s: dict[str, float]) -> str:
    return " ".join(f"{k}={v}" for k, v in s.items() if v or k == "wrong")


def totals(run: dict) -> dict[str, float]:
    epochs = scenario.build(run["seed"], *run["size"])
    parts = [score(e, a) for e, a in zip(epochs, run["epochs"], strict=True)]
    out = {k: sum(p[k] for p in parts) for k in parts[0]}
    for kind in ("upkeep", "recall"):
        for k in ("requests", "out", "in", "usd", "seconds"):
            out[f"{kind}_{k}"] = sum(a[kind][k] for a in run["epochs"])
    out["usd"] = out["upkeep_usd"] + out["recall_usd"]
    out["store_kb"] = run["epochs"][-1]["store_bytes"] / 1000
    return out


def permutation(a: list[float], b: list[float]) -> float:
    """Exact two-sided paired sign-flip test on the mean difference."""
    d = [x - y for x, y in zip(a, b, strict=True)]
    real = abs(sum(d))
    flips = [abs(sum(s * x for s, x in zip(signs, d, strict=True)))
             for signs in itertools.product((1, -1), repeat=len(d))]
    return sum(f >= real - 1e-9 for f in flips) / len(flips)


def report(out: Path) -> str:
    runs = [json.loads(p.read_text()) for p in sorted(out.glob("*-*.json"))]
    table = {m: {r["seed"]: totals(r) for r in runs if r["method"] == m} for m in METHODS}
    table = {m: v for m, v in table.items() if v}
    keys = ["wrong", "live", "lost", "false_done", "blocked_as_ready", "ready_missed", "other_state",
            "next_wrong", "turn_next_wrong", "blockers_wrong", "facts_wrong", "who_wrong",
            "upkeep_requests", "upkeep_out", "upkeep_in", "recall_in", "upkeep_usd", "recall_usd",
            "usd", "upkeep_seconds", "store_kb"]
    lines = ["Mean per run (lowest to highest run).", "",
             "| per run | " + " | ".join(table) + " |", "|---" * (len(table) + 1) + "|",
             "| runs | " + " | ".join(str(len(v)) for v in table.values()) + " |"]
    for k in keys:
        cells = []
        for v in table.values():
            xs = [t[k] for t in v.values()]
            f = "{:.2f}" if "usd" in k else "{:.1f}" if mean(xs) < 1000 else "{:.0f}"
            cells.append(f"{f.format(mean(xs))} ({f.format(min(xs))}-{f.format(max(xs))})")
        lines.append(f"| {k} | " + " | ".join(cells) + " |")
    lines += ["", "Paired differences on the same projects (exact sign-flip test):", ""]
    for a, b in itertools.combinations(table, 2):
        seeds = sorted(set(table[a]) & set(table[b]))
        if len(seeds) < 2:
            continue
        bits = []
        for k in ("wrong", "usd"):
            x, y = [table[a][s][k] for s in seeds], [table[b][s][k] for s in seeds]
            d = [i - j for i, j in zip(x, y, strict=True)]
            bits.append(f"{k} {mean(d):+.2f} (sd {stdev(d):.2f}, p={permutation(x, y):.3f})")
        lines.append(f"- {a} minus {b}, {len(seeds)} projects: " + ", ".join(bits))
    return "\n".join(lines)


def seeds_of(text: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--methods", default=",".join(METHODS))
    ap.add_argument("--seeds", default="1-6")
    ap.add_argument("--model", default="opus")
    ap.add_argument("--jobs", type=int, default=5)
    ap.add_argument("--size", help="epochs,turns,messages[,1 = buried in reports]",
                    default=f"{scenario.EPOCHS},{scenario.TURNS},{scenario.PER_TURN}")
    ap.add_argument("--out", type=Path, default=HERE / "results")
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    if a.report:
        print(report(a.report))
        return 0
    a.out.mkdir(parents=True, exist_ok=True)
    size = tuple(map(int, a.size.split(",")))
    jobs = [(m, s) for s in seeds_of(a.seeds) for m in a.methods.split(",")]
    failed = 0
    with ThreadPoolExecutor(a.jobs) as pool:
        todo = {j: pool.submit(one, *j, a.model, a.out, size) for j in jobs}
        for (m, s), f in todo.items():
            try:
                f.result()
            except Exception as exc:  # noqa: BLE001 -- one dead run must not take the others with it
                failed += 1
                print(f"FAILED {m} seed {s}: {exc}", file=sys.stderr)
    print(report(a.out))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
