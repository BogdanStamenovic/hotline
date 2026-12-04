"""Idle agents go to sleep, and a message to a sleeping agent wakes it.

Bogdan's rule (10-26): an agent he talks to that is *fully* idle -- nothing
pending, nothing being done, no tool still running -- is shut down to sleep, and
writing in a sleeping agent's channel wakes it again. The operator (whoever
holds sys-admin, today hotline-80) never sleeps.

**Waking is a resume, or a fresh session from a handoff -- whichever is cheaper.**
`claude --resume <id>` in the agent's own working directory brings back the same
session id with its whole context. That is free while the prompt cache is warm
and expensive once it is cold: the whole context is written into cache again.
So before an agent is put to sleep it is asked to write a handoff
(`request_handoff`), and `plan_wake` picks: resume while the cache is warm or
the context is small, otherwise a fresh session seeded from that handoff, the
way the operator has always started (Bogdan, 12-04: "make wake not resume but
read handoff like with hotline"). Every decision is logged with its reason and
the context size (`wake-decisions.jsonl`), so the saving can be measured.

**"Fully idle" is checked, not assumed.** Before this, `pool._close_orphans`
killed any hotline-spawned pane whose transcript had not been written for four
hours. A session waiting on a harness-tracked background task (a
`run_in_background` Bash, a Monitor, a background subagent) writes nothing while
it waits, so that rule killed pm-maker2, pm-sot-live and manager-2 with work
still pending. Each condition below is a separate reason a session is busy, and
`busy_reason` names the one it found, so a session that is kept awake says why.

Only panes hotline spawned (`hl-*`) are put to sleep. A session in a terminal he
opened himself is one he may be sitting at, and nothing here can wake it back
into his terminal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agents import Agent, Registry
from .ccsocks import LiveSession, discover
from .config import sessions_dir
from .errors import HotlineError
from .transcript import transcript_path

log = logging.getLogger(__name__)

# Thirty minutes of full idleness. Short because waking costs seconds and loses
# nothing; not shorter because he often answers a few minutes after a reply, and
# a wake on every message would put a cold start in front of each one.
IDLE_AFTER = 30 * 60.0

# The CLI's Bash and Monitor tools run each command as a direct child shell that
# sources the session's shell snapshot; a background one stays a child until it
# exits. MCP servers are children too, and are not work, so the marker matters.
_TOOL_SHELL_MARK = "/.claude/shell-snapshots/"


def _descriptor(pid: int) -> dict[str, Any]:
    try:
        return json.loads((sessions_dir() / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return {}


def tool_children(pid: int, proc: Path = Path("/proc")) -> list[str]:
    """Command lines of the tool shells still running under session `pid`."""
    found: list[str] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            # Field 4 is the parent pid; the command name (field 2) may contain
            # spaces and parentheses, so split after its closing paren.
            ppid = int(stat[stat.rindex(")") + 2 :].split()[1])
            if ppid != pid:
                continue
            cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except (OSError, ValueError, IndexError):
            continue
        if _TOOL_SHELL_MARK in cmd:
            found.append(cmd.strip())
    return found


def _newest_write(session_id: str) -> float | None:
    """Latest mtime of the transcript or any of its subagents' transcripts."""
    path = transcript_path(session_id)
    if path is None:
        return None
    stamps: list[float] = []
    for candidate in [path, *path.with_suffix("").glob("subagents/*.jsonl")]:
        try:
            stamps.append(candidate.stat().st_mtime)
        except OSError:
            continue
    return max(stamps) if stamps else None


def busy_reason(
    session: LiveSession,
    now: float | None = None,
    idle_after: float = IDLE_AFTER,
    proc: Path = Path("/proc"),
) -> str | None:
    """Why this session must stay awake, or None if it is fully idle.

    The descriptor's `statusUpdatedAt` dates the moment the turn ended, which is
    the right clock: a transcript can sit unwritten through a long tool call.
    The transcript and subagent mtimes are checked as well, because a background
    subagent writes its own file while the parent shows idle.
    """
    moment = time.time() if now is None else now
    desc = _descriptor(session.pid)
    status = desc.get("status", session.status)
    if status != "idle":
        return f"status is {status!r}"
    since = desc.get("statusUpdatedAt")
    if isinstance(since, (int, float)) and moment - since / 1000.0 < idle_after:
        return f"idle only {int(moment - since / 1000.0)}s"
    shells = tool_children(session.pid, proc)
    if shells:
        return f"{len(shells)} tool shell(s) still running: {shells[0][-120:]}"
    newest = _newest_write(session.session_id)
    if newest is not None and moment - newest < idle_after:
        return f"transcript written {int(moment - newest)}s ago"
    # Putting a session down needs evidence it has been idle that long. With no
    # status clock and no transcript there is none, and the cost of guessing
    # wrong (killing live work) is far above the cost of a few idle megabytes.
    if not isinstance(since, (int, float)) and newest is None:
        return "no record of how long it has been idle"
    return None


def _awake_path() -> Path:
    from .config import state_dir

    return state_dir() / "never-sleep.json"


def never_sleep() -> set[str]:
    """Agent names Bogdan wants kept awake (his words for manager-5, 10-30: "make it exempt
    from sleeping"). A name, not a session id, so it survives resume and revive."""
    try:
        data = json.loads(_awake_path().read_text())
    except (OSError, ValueError):
        return set()
    return {str(n) for n in data} if isinstance(data, list) else set()


def set_never_sleep(name: str, on: bool = True) -> set[str]:
    names = never_sleep()
    names.add(name) if on else names.discard(name)
    path = _awake_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(names), indent=1) + "\n")
    return names


def set_mode(agent: Agent, mode: str) -> str:
    """Apply `sleep never` / `sleep` / `sleep now` to the never-sleep list; say what it did.

    Stopping the session for `now` is the caller's job, because the CLI usually
    runs inside the very session it stops and the daemon does not.
    """
    if agent.privileged:
        raise HotlineError(f"{agent.name} is the operator; it never sleeps")
    if mode == "never":
        set_never_sleep(agent.name, True)
        return f"{agent.name}: never sleeps; keepalive revives it if it dies"
    if mode not in ("cycle", "now"):
        raise HotlineError("sleep takes 'never', 'now', or nothing")
    set_never_sleep(agent.name, False)
    if mode == "cycle":
        return f"{agent.name}: back on the normal sleep cycle ({int(IDLE_AFTER // 60)} min idle)"
    return f"{agent.name}: going to sleep now; a message wakes it"


def exempt(agent: Agent | None) -> bool:
    """The operator never sleeps. His words: "just hotline 80"; the role, not the name,
    so a respawned operator that adopts the identity keeps the exemption. Agents he
    names in never-sleep.json are exempt too."""
    if agent is None:
        return False
    return agent.privileged or agent.name in never_sleep()


def candidates(
    sessions: Iterable[LiveSession],
    registry: Registry,
    bound: set[str],
    prefix: str,
) -> list[tuple[LiveSession, Agent | None]]:
    """Sessions this policy may put to sleep: hotline-spawned, unbound, not the operator."""
    by_id = {a.session_id: a for a in registry.agents.values()}
    out = []
    for s in sessions:
        if not (s.tmux_session or "").startswith(prefix) or s.name in bound:
            continue
        agent = by_id.get(s.session_id)
        if exempt(agent):
            continue
        out.append((s, agent))
    return out


# ---- sessions with no registry record --------------------------------------
#
# Not every hl-* pane is a registered agent (meme-trend was not, and it had wake
# tasks addressed to it by name). The registry is what makes a sleeping agent
# findable, so a session put to sleep without a record gets a small one here:
# name -> session id. Without it, "anything put to sleep can be woken" would be
# true only for the agents that happened to declare themselves.


def _slept_path() -> Path:
    from .config import state_dir

    return state_dir() / "slept.json"


def remember(session: LiveSession) -> None:
    """Record an unregistered session as it is put to sleep, so its name still wakes it."""
    path = _slept_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    data[session.name.lower()] = {"session_id": session.session_id, "at": time.time()}
    if session.tmux_session:
        data[session.tmux_session.lower()] = data[session.name.lower()]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def remembered(spec: str) -> Agent | None:
    """A stand-in Agent for an unregistered session we put to sleep, or None."""
    try:
        data = json.loads(_slept_path().read_text())
    except (OSError, ValueError):
        return None
    want = spec.strip().strip("'\"").lower()
    entry = data.get(want) or data.get(want.replace(" ", "-"))
    if not isinstance(entry, dict) or not entry.get("session_id"):
        return None
    return Agent(session_id=entry["session_id"], name=want, task="")


# ---- waking ---------------------------------------------------------------


def sleeping(agent: Agent, live_ids: set[str] | None = None) -> bool:
    """Registered, not finished, and its session is not live.

    Whether it comes back as itself (transcript resume) or as a new session
    seeded from its handoff is `wake`'s problem, not a reason to say no here.
    """
    if agent.done:
        return False
    if live_ids is None:
        live_ids = {s.session_id for s in discover()}
    return agent.session_id not in live_ids


def cwd_of(session_id: str) -> str | None:
    """The directory the session ran in, from its transcript.

    `claude --resume` only finds a session from inside the project it belongs
    to, so this is not optional: resuming from anywhere else starts a stranger.
    """
    path = transcript_path(session_id)
    if path is None:
        return None
    try:
        with path.open() as f:
            for line in f:
                try:
                    cwd = json.loads(line).get("cwd")
                except ValueError:
                    continue
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        return None
    return None


_waking: dict[str, asyncio.Future[LiveSession]] = {}


async def wake(agent: Agent, timeout: float = 120.0) -> LiveSession:
    """Bring a sleeping agent back and return the session to deliver to.

    First choice is its own session (`claude --resume`): same id, whole
    context. When that is impossible -- transcript gone, folder gone, or the CLI
    will not resume it -- a new session is started and seeded from its handoff
    (or what survives of its transcript), the same revive `resume <name>` does.
    Bogdan's words (10-26): after a restart, "a new agent must run and read the
    handoff. It should do that too." Either way a message gets an answer.

    Concurrent wakes of the same agent (two messages a second apart) share one
    wake rather than racing two resumes of one transcript.
    """
    pending = _waking.get(agent.session_id)
    if pending is not None:
        return await asyncio.shield(pending)
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[LiveSession] = loop.create_future()
    _waking[agent.session_id] = fut
    try:
        if agent.privileged:
            # The operator is never resumed by a message. A resume skips its
            # boot routine (adopt, handoff, Discord, device sweep) and carries
            # its context across reboots; on 2026-11-17 a catch-up wake task's
            # `hotline --to hotline-80` beat the watchdog by two minutes and
            # resumed yesterday's session. Start it the way the watchdog does,
            # fresh from its fixed prompt, and deliver once it has adopted.
            operator = await _start_operator(agent, timeout)
            fut.set_result(operator)
            return operator
        plan = plan_wake(agent)
        log_plan(agent, plan)
        session: LiveSession | None = None
        if plan.mode == "fresh":
            try:
                session = await _revive(agent, brief=fresh_brief(agent))
            except HotlineError as exc:
                log.warning("fresh wake of %s failed (%s); resuming it instead", agent.name, exc)
        if session is None:
            try:
                session = await _resume(agent, timeout)
            except HotlineError as exc:
                log.warning("could not resume %s (%s); reviving it from its handoff", agent.name, exc)
                session = await _revive(agent)
        fut.set_result(session)
        return session
    except BaseException as exc:
        fut.set_exception(exc)
        fut.exception()  # retrieved here so a wake nobody else awaited is not "never retrieved"
        raise
    finally:
        _waking.pop(agent.session_id, None)


OPERATOR_START = "/home/bodas/.claude/bin/hotline-run"


async def _start_operator(agent: Agent, timeout: float) -> LiveSession:
    """A fresh operator via hotline-run, which returns once it has adopted the name."""
    done = await asyncio.to_thread(
        subprocess.run, [OPERATOR_START, "start"],
        capture_output=True, text=True, timeout=max(timeout, 120.0),
    )
    fresh = Registry().by_name(agent.name)
    live = {s.session_id: s for s in discover(include_self=True, include_programmatic=True)}
    if fresh is None or fresh.session_id not in live:
        raise HotlineError(
            f"started a fresh {agent.name} but it has not adopted the name: "
            f"{(done.stdout + done.stderr).strip()[-300:] or done.returncode}"
        )
    return live[fresh.session_id]


async def _resume(agent: Agent, timeout: float) -> LiveSession:
    from . import tmuxen

    cwd = cwd_of(agent.session_id)
    if cwd is None:
        raise HotlineError(f"{agent.name} has no transcript to resume from")
    if not os.path.isdir(cwd):
        raise HotlineError(f"{agent.name} ran in {cwd}, which no longer exists")
    session = await tmuxen.spawn(
        agent.name, cwd=cwd, name=agent.name, resume=agent.session_id, timeout=timeout
    )
    if session.session_id != agent.session_id:
        # The CLI started a new session instead of resuming ours (wrong project,
        # or the transcript was unreadable). Delivering into it would hand his
        # message to a stranger, which is the one outcome worse than failing.
        # Its pane is closed so the revive below starts clean instead of being
        # handed this blank session back by name.
        tmuxen.kill(tmuxen.tmux_name(agent.name))
        raise HotlineError(
            f"resuming {agent.name} came back as session {session.session_id[:8]}, "
            f"not {agent.session_id[:8]}"
        )
    return session


async def _revive(agent: Agent, brief: Any = None) -> LiveSession:
    """A new session for the agent, seeded from `brief`, else its handoff or transcript."""
    from .ccsocks import inject
    from .channels import from_env as channels_from_env
    from .revive import resume as revive

    cwd = cwd_of(agent.session_id)
    kwargs: dict[str, Any] = {} if brief is None else {"brief": brief}
    resumed = await revive(
        agent.name,
        Registry(),
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        channels=channels_from_env(),
        **kwargs,
    )
    # The seed goes in first, so the message that caused the wake queues behind
    # it and is read by an agent that already knows who it is.
    await inject(resumed.session, resumed.brief.seed)
    return resumed.session


# ---- a handoff before sleep, and choosing how to wake ---------------------
#
# Numbers behind the constants, measured 2026-12-04:
# * Every cache write in the last 200 transcripts on this box was
#   `ephemeral_1h`: the prompt cache lives an hour from its last use.
# * usage-review, from a week of transcripts: 81 cold resumes, average context
#   ~230k tokens, ~$1.60 API-equivalent each (~$129, 16% of archserver usage).
#   A fresh session seeded from a handoff starts at ~30-50k.

# Under this idle gap a resume reads a warm cache, which is what makes it cheap.
# 55 min rather than 60 leaves room for clock skew and the length of the turn.
WARM_CACHE = 55 * 60.0
# Under this context a cold resume costs about what a fresh session spends
# re-reading its handoff and the files it names, and keeps every detail.
# Measured live 12-04: a fresh session's first turn is ~55k (~29-31k read from
# the prefix cache shared across sessions, ~25-27k written), so a fresh wake
# writes ~30k plus whatever it re-reads; a cold resume writes about context
# minus the shared ~30k. The two cross somewhere around 70-100k.
SMALL_CONTEXT = 100_000
# The pre-sleep handoff turn: one Write and a sentence on a warm cache. Taking
# minutes means it is doing something else, and it is then not put to sleep.
HANDOFF_TIMEOUT = 180.0
# After a handoff turn that timed out, the next sweep sleeps without asking
# again, so a session that cannot write one is not kept awake forever.
HANDOFF_RETRY_AFTER = 6 * 3600.0

HANDOFF_REQUEST = """[hotline] You have been fully idle for {minutes} minutes and are about to be put to sleep.
When a message wakes you, you will most likely come back as a FRESH session that \
starts from the handoff you write now, not from this conversation. So write it for \
a colleague who has none of this context.

Write (overwrite) {path} with: your task and who you report to; the current state \
(what is done and verified, what is in flight, what you are waiting on and from whom); \
next steps; open questions and decisions taken with their reasons; and the exact \
paths, branches, commands, channel names and ids you would need to continue. If you \
already keep a handoff or notes file, point to it rather than copying it all.

Do only this: no other work, no Discord posts, no messages to other agents. \
End your turn as soon as the file is written."""


def handoff_path(name: str) -> Path:
    """Where `name`'s sleep handoff lives. A hotline path, not the agent's cwd:
    several agents share a working directory, and they would overwrite each other."""
    from .config import state_dir

    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return state_dir() / "handoffs" / f"{safe}.md"


def _stamps_path() -> Path:
    from .config import state_dir

    return state_dir() / "sleep-handoffs.json"


# Kept beside the registry rather than as an Agent field on purpose: an older
# hotline skips registry rows with fields it does not know (`Registry.load`), so
# a new field would make an `ownbox rollback` forget every agent that slept.


def _stamps() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_stamps_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_stamp(session_id: str, entry: dict[str, Any] | None) -> None:
    data = _stamps()
    if entry is None:
        data.pop(session_id, None)
    else:
        data[session_id] = entry
    # Sessions die and are forgotten; a week is far past any wake decision.
    cutoff = time.time() - 7 * 86400
    data = {k: v for k, v in data.items() if float(v.get("at", 0)) >= cutoff}
    path = _stamps_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def _mtime(path: Path | None) -> float | None:
    if path is None:
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def handoff_wanted(session_id: str, now: float | None = None) -> bool:
    """False right after a handoff turn that timed out, so the retry sleeps without one."""
    entry = _stamps().get(session_id) or {}
    if not entry.get("failed"):
        return True
    moment = time.time() if now is None else now
    return moment - float(entry.get("at", 0)) > HANDOFF_RETRY_AFTER


def _turn_ended(session: LiveSession, since_stop: int, since: float) -> bool:
    from .stops import stop_stamp

    if stop_stamp(session.session_id) > since_stop:
        return True
    # Without the Stop hook installed the descriptor is the only clock: idle,
    # and updated after the request went in.
    desc = _descriptor(session.pid)
    updated = desc.get("statusUpdatedAt")
    return (
        desc.get("status") == "idle"
        and isinstance(updated, (int, float))
        and updated / 1000.0 > since + 1.0
    )


async def request_handoff(
    session: LiveSession,
    agent: Agent,
    timeout: float = HANDOFF_TIMEOUT,
    poll: float = 1.0,
) -> str:
    """Ask an idle session to write its handoff and wait for the turn to end.

    Returns "written", "no-file" (the turn ended without touching the file),
    "timeout" (still going: the caller must NOT put it to sleep, it may be busy
    with a message that arrived meanwhile) or "inject-failed".
    On "written" the path goes into `agent.handoff` and a freshness stamp is
    kept; `seal` completes the stamp once the session is stopped.
    """
    from .ccsocks import inject
    from .stops import stop_stamp

    path = handoff_path(agent.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    since_stop = stop_stamp(session.session_id)
    since = time.time()
    try:
        await inject(session, HANDOFF_REQUEST.format(minutes=int(IDLE_AFTER // 60), path=path))
    except (HotlineError, OSError) as exc:
        log.warning("could not ask %s for a handoff: %s", agent.name, exc)
        return "inject-failed"
    deadline = time.monotonic() + timeout
    while not _turn_ended(session, since_stop, since):
        if time.monotonic() >= deadline:
            _save_stamp(session.session_id, {"failed": True, "at": time.time()})
            return "timeout"
        await asyncio.sleep(poll)
    written = _mtime(path)
    if written is None or written < since - 1.0:
        _save_stamp(session.session_id, None)
        return "no-file"
    _save_stamp(
        session.session_id,
        {"path": str(path), "written": written, "transcript": None, "at": time.time()},
    )
    registry = Registry()
    record = registry.get(session.session_id)
    if record is not None:
        record.handoff = str(path)
        registry.save()
    return "written"


def seal(session_id: str) -> None:
    """Record the transcript's mtime once the session is stopped.

    Anything written to the transcript after this -- a resume that went on
    working -- means the handoff no longer describes the session, and a later
    wake must not start from it.
    """
    entry = _stamps().get(session_id)
    if entry and entry.get("path"):
        entry["transcript"] = _mtime(transcript_path(session_id))
        _save_stamp(session_id, entry)


def fresh_handoff(agent: Agent) -> Path | None:
    """The sleep handoff, if one exists and still describes the session's last state."""
    entry = _stamps().get(agent.session_id) or {}
    if not entry.get("path") or entry.get("transcript") is None:
        return None
    path = Path(entry["path"])
    written = _mtime(path)
    if written is None or abs(written - float(entry["written"])) > 1.0:
        return None  # rewritten or removed since: not the one this session left
    last = _mtime(transcript_path(agent.session_id))
    if last is not None and last > float(entry["transcript"]) + 1.0:
        return None  # the session did more after writing it
    return path


def context_tokens(session_id: str, tail: int = 512 * 1024) -> int | None:
    """The context the session's last main-thread turn carried, from its usage.

    input + cache_read + cache_creation of the last assistant message: what a
    resume has to put back into cache. Read from the tail because transcripts
    run to tens of megabytes.
    """
    path = transcript_path(session_id)
    if path is None:
        return None
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tail))
            lines = f.read().splitlines()
    except OSError:
        return None
    for raw in reversed(lines):
        if b'"usage"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if entry.get("isSidechain") or entry.get("type") != "assistant":
            continue
        usage = (entry.get("message") or {}).get("usage")
        if isinstance(usage, dict):
            return sum(
                int(usage.get(k) or 0)
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            )
    return None


def decide(idle: float | None, context: int | None, have_handoff: bool) -> tuple[str, str]:
    """(mode, reason): resume or fresh, and why. Unknown sizes and gaps resume."""
    if idle is not None and idle < WARM_CACHE:
        return "resume", "resume-warm"
    if context is not None and context < SMALL_CONTEXT:
        return "resume", "resume-small"
    if context is None:
        return "resume", "resume-unknown-size"
    if have_handoff:
        return "fresh", "fresh-handoff"
    return "resume", "resume-no-handoff"


@dataclass
class WakePlan:
    mode: str
    reason: str
    context: int | None
    idle: float | None
    handoff: Path | None


def plan_wake(agent: Agent, now: float | None = None) -> WakePlan:
    moment = time.time() if now is None else now
    last = _mtime(transcript_path(agent.session_id))
    idle = None if last is None else moment - last
    context = context_tokens(agent.session_id)
    handoff = fresh_handoff(agent)
    mode, reason = decide(idle, context, handoff is not None)
    return WakePlan(mode, reason, context, idle, handoff)


def log_plan(agent: Agent, plan: WakePlan) -> None:
    from .config import state_dir

    idle = "?" if plan.idle is None else f"{plan.idle / 60:.0f}"
    log.info(
        "waking %s: %s (context %s tokens, idle %s min)",
        agent.name, plan.reason, plan.context if plan.context is not None else "?", idle,
    )
    try:
        with (state_dir() / "wake-decisions.jsonl").open("a") as f:
            f.write(json.dumps({
                "at": time.time(), "agent": agent.name, "session": agent.session_id,
                "reason": plan.reason, "context": plan.context,
                "idle_s": None if plan.idle is None else round(plan.idle),
                "handoff": str(plan.handoff) if plan.handoff else None,
            }) + "\n")
    except OSError:
        pass


def fresh_brief(agent: Agent) -> Any:
    """The seed for a fresh wake: who it is, the handoff, and where the old record is."""
    from .revive import Brief

    path = fresh_handoff(agent)
    text = path.read_text() if path is not None else ""
    if not text:
        raise HotlineError(f"{agent.name}'s sleep handoff is gone")
    transcript = transcript_path(agent.session_id)
    return Brief(
        seed=(
            f"You are {agent.name}, woken from sleep as a fresh session. Your previous "
            f"session ({agent.session_id[:8]}) went idle and was put to sleep; before it "
            "stopped it wrote the handoff below, so you can carry on without reloading its "
            "whole context. Same name, same Discord channel, same registry record -- do not "
            f"run `hotline --declare` again.\n\nYour task: {agent.task}\n\n"
            f"The handoff ({path}):\n\n{text}\n\n"
            f"If you need a detail it left out, your previous transcript is at {transcript} "
            "(JSONL, can be tens of MB: search it with grep or python, do not cat it). "
            "Before you sleep again you will be asked to refresh the same handoff file.\n\n"
            "A message woke you and follows this one. Read the handoff, then handle it."
        ),
        from_handoff=True,
    )
