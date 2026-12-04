"""A handoff before sleep, and the choice between resuming and starting fresh on wake."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import make_session

from hotline import sleep as sleep_mod
from hotline.agents import Registry
from hotline.ccsocks import discover
from hotline.errors import InjectFailed
from hotline.stops import record_stop

BIG = 230_000


def _transcript(home: Path, sid: str, cwd: str, context: int | None = BIG, age: float = 0.0) -> Path:
    path = home / "projects" / ("-" + cwd.strip("/").replace("/", "-")) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "cwd": cwd, "sessionId": sid}]
    if context is not None:
        lines.append({
            "type": "assistant",
            "message": {"usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": context - 1010,
                "cache_creation_input_tokens": 1000,
            }},
        })
        # A subagent's turn written after it must not count as the context.
        lines.append({
            "type": "assistant", "isSidechain": True,
            "message": {"usage": {"input_tokens": 5, "cache_read_input_tokens": 7}},
        })
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    if age:
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
    return path


def _age(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


# ---- the decision ---------------------------------------------------------


@pytest.mark.parametrize(
    ("idle", "context", "handoff", "expected"),
    [
        (10 * 60, BIG, True, ("resume", "resume-warm")),
        (3 * 3600, 40_000, True, ("resume", "resume-small")),
        (3 * 3600, BIG, True, ("fresh", "fresh-handoff")),
        (3 * 3600, BIG, False, ("resume", "resume-no-handoff")),
        (3 * 3600, None, True, ("resume", "resume-unknown-size")),
        (None, BIG, True, ("fresh", "fresh-handoff")),
    ],
)
def test_decide(idle, context, handoff, expected) -> None:
    assert sleep_mod.decide(idle, context, handoff) == expected


def test_thresholds_carry_the_measured_numbers() -> None:
    assert sleep_mod.WARM_CACHE < 3600  # inside the 1h cache TTL
    assert sleep_mod.SMALL_CONTEXT == 100_000


def test_context_is_the_last_main_thread_usage(fake_claude: Path, tmp_path: Path) -> None:
    _transcript(fake_claude, "sid-a", str(tmp_path), context=123_456)
    assert sleep_mod.context_tokens("sid-a") == 123_456
    assert sleep_mod.context_tokens("sid-missing") is None


# ---- asking for the handoff -----------------------------------------------


def _live(home: Path, sid: str = "sid-a", pid: int = 4242):
    make_session(home, pid, "worker", "/tmp", session_id=sid, tmux="hl-worker:@0.%0")
    return next(s for s in discover() if s.pid == pid)


async def test_a_written_handoff_is_recorded(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transcript(fake_claude, "sid-a", str(tmp_path))
    agent = Registry().declare("sid-a", "data-a", "the task")
    session = _live(fake_claude)
    asked: list[str] = []

    async def inject(s, text):
        asked.append(text)
        path = sleep_mod.handoff_path("data-a")
        assert str(path) in text
        path.write_text("# handoff\nstate: fine\n")
        record_stop("sid-a")

    monkeypatch.setattr("hotline.ccsocks.inject", inject)
    assert await sleep_mod.request_handoff(session, agent, timeout=5, poll=0.01) == "written"
    assert Registry().by_name("data-a").handoff == str(sleep_mod.handoff_path("data-a"))
    # Not usable until the session is stopped and the stamp sealed.
    assert sleep_mod.fresh_handoff(agent) is None
    sleep_mod.seal("sid-a")
    assert sleep_mod.fresh_handoff(agent) == sleep_mod.handoff_path("data-a")


async def test_a_timed_out_handoff_turn_is_remembered(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transcript(fake_claude, "sid-a", str(tmp_path))
    agent = Registry().declare("sid-a", "data-a", "x")
    session = _live(fake_claude)

    async def inject(s, text):
        pass  # the turn never ends

    monkeypatch.setattr("hotline.ccsocks.inject", inject)
    assert await sleep_mod.request_handoff(session, agent, timeout=0.05, poll=0.01) == "timeout"
    assert Registry().by_name("data-a").handoff is None
    # The next sweep sleeps it without asking again; much later it asks again.
    assert not sleep_mod.handoff_wanted("sid-a")
    assert sleep_mod.handoff_wanted("sid-a", now=time.time() + sleep_mod.HANDOFF_RETRY_AFTER + 1)


async def test_a_turn_without_the_file_is_no_file(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transcript(fake_claude, "sid-a", str(tmp_path))
    agent = Registry().declare("sid-a", "data-a", "x")
    session = _live(fake_claude)

    async def inject(s, text):
        record_stop("sid-a")

    monkeypatch.setattr("hotline.ccsocks.inject", inject)
    assert await sleep_mod.request_handoff(session, agent, timeout=5, poll=0.01) == "no-file"
    assert sleep_mod.handoff_wanted("sid-a")


async def test_an_unreachable_session_is_inject_failed(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = Registry().declare("sid-a", "data-a", "x")
    session = _live(fake_claude)

    async def inject(s, text):
        raise InjectFailed("socket gone")

    monkeypatch.setattr("hotline.ccsocks.inject", inject)
    assert await sleep_mod.request_handoff(session, agent, timeout=5, poll=0.01) == "inject-failed"


def _sealed_handoff(home: Path, tmp_path: Path, sid: str = "sid-a", name: str = "data-a"):
    transcript = _transcript(home, sid, str(tmp_path), age=3 * 3600)
    path = sleep_mod.handoff_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# handoff\nbranch: wake-handoff\n")
    _age(path, 3 * 3600)
    sleep_mod._save_stamp(sid, {
        "path": str(path), "written": path.stat().st_mtime,
        "transcript": transcript.stat().st_mtime, "at": time.time(),
    })
    return transcript, path


def test_a_handoff_is_stale_once_the_session_did_more(fake_claude: Path, tmp_path: Path) -> None:
    transcript, _ = _sealed_handoff(fake_claude, tmp_path)
    agent = Registry().declare("sid-a", "data-a", "x")
    assert sleep_mod.fresh_handoff(agent) is not None
    # Resumed warm, worked, and was stopped without a new handoff.
    _age(transcript, 60)
    assert sleep_mod.fresh_handoff(agent) is None


def test_a_rewritten_handoff_is_not_this_sessions(fake_claude: Path, tmp_path: Path) -> None:
    _, path = _sealed_handoff(fake_claude, tmp_path)
    agent = Registry().declare("sid-a", "data-a", "x")
    path.write_text("someone else's\n")
    assert sleep_mod.fresh_handoff(agent) is None


# ---- waking ---------------------------------------------------------------


async def test_a_cold_big_session_with_a_handoff_wakes_fresh(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hotline.config import state_dir

    transcript, _ = _sealed_handoff(fake_claude, tmp_path)
    agent = Registry().declare("sid-a", "data-a", "the task")
    seeds: list[str] = []
    revived = SimpleNamespace(session_id="sid-new", name="data-a")

    async def spawn(*a, **k):
        raise AssertionError("must not resume a cold 230k context that left a handoff")

    async def revive(name, registry, cwd=None, channels=None, brief=None):
        assert brief is not None and cwd == str(tmp_path)
        return SimpleNamespace(session=revived, brief=brief)

    async def inject(session, text):
        seeds.append(text)

    monkeypatch.setattr("hotline.tmuxen.spawn", spawn)
    monkeypatch.setattr("hotline.revive.resume", revive)
    monkeypatch.setattr("hotline.ccsocks.inject", inject)
    assert await sleep_mod.wake(agent) is revived
    [seed] = seeds
    assert "branch: wake-handoff" in seed
    assert str(transcript) in seed
    assert "KILLED" not in seed.upper().replace("SKILL", "")
    [line] = (state_dir() / "wake-decisions.jsonl").read_text().splitlines()
    logged = json.loads(line)
    assert logged["reason"] == "fresh-handoff" and logged["context"] == BIG


async def test_a_warm_session_resumes_even_with_a_handoff(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hotline.config import state_dir

    transcript, path = _sealed_handoff(fake_claude, tmp_path)
    _age(transcript, 10 * 60)
    _age(path, 10 * 60)
    sleep_mod.seal("sid-a")
    agent = Registry().declare("sid-a", "data-a", "x")

    async def spawn(key, cwd=None, name=None, resume=None, timeout=90.0):
        make_session(fake_claude, 77, key, cwd, session_id=resume, tmux=f"hl-{key}:@0.%0")
        return next(s for s in discover() if s.pid == 77)

    monkeypatch.setattr("hotline.tmuxen.spawn", spawn)
    s = await sleep_mod.wake(agent)
    assert s.session_id == "sid-a"
    assert json.loads((state_dir() / "wake-decisions.jsonl").read_text())["reason"] == "resume-warm"


async def test_no_handoff_resumes_never_the_corpse(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transcript(fake_claude, "sid-a", str(tmp_path), age=3 * 3600)
    agent = Registry().declare("sid-a", "data-a", "x")

    async def spawn(key, cwd=None, name=None, resume=None, timeout=90.0):
        make_session(fake_claude, 77, key, cwd, session_id=resume, tmux=f"hl-{key}:@0.%0")
        return next(s for s in discover() if s.pid == 77)

    async def revive(*a, **k):
        raise AssertionError("a routine wake must not read the corpse")

    monkeypatch.setattr("hotline.tmuxen.spawn", spawn)
    monkeypatch.setattr("hotline.revive.resume", revive)
    assert (await sleep_mod.wake(agent)).session_id == "sid-a"


# ---- the pool's sleep path ------------------------------------------------


def _pool_and_session(fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from hotline.pool import SessionPool

    _transcript(fake_claude, "sid-a", str(tmp_path))
    agent = Registry().declare("sid-a", "data-a", "x")
    session = _live(fake_claude)
    pool = SessionPool()
    killed: list[str] = []

    async def kill_session(spec):
        killed.append(spec)
        return "stopped"

    monkeypatch.setattr(pool.router, "kill_session", kill_session)
    monkeypatch.setattr("hotline.pool.HANDOFF_SETTLE", 0.05)
    return pool, session, agent, killed


async def test_pool_sleeps_after_a_written_handoff_and_seals_it(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, session, agent, killed = _pool_and_session(fake_claude, tmp_path, monkeypatch)
    sealed: list[str] = []

    async def request_handoff(s, a, timeout=0.0):
        return "written"

    monkeypatch.setattr("hotline.sleep.request_handoff", request_handoff)
    monkeypatch.setattr("hotline.sleep.seal", sealed.append)
    await pool._handoff_then_sleep(session, agent)
    assert killed == ["4242"] and sealed == ["sid-a"]
    assert "sid-a" not in pool._putting_down


async def test_pool_does_not_kill_on_a_handoff_timeout(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, session, agent, killed = _pool_and_session(fake_claude, tmp_path, monkeypatch)

    async def request_handoff(s, a, timeout=0.0):
        return "timeout"

    monkeypatch.setattr("hotline.sleep.request_handoff", request_handoff)
    await pool._handoff_then_sleep(session, agent)
    assert killed == []


async def test_pool_sleeps_anyway_when_the_request_cannot_be_delivered(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, session, agent, killed = _pool_and_session(fake_claude, tmp_path, monkeypatch)

    async def request_handoff(s, a, timeout=0.0):
        return "inject-failed"

    monkeypatch.setattr("hotline.sleep.request_handoff", request_handoff)
    await pool._handoff_then_sleep(session, agent)
    assert killed == ["4242"]


async def test_a_message_during_the_handoff_turn_keeps_it_awake(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, session, agent, killed = _pool_and_session(fake_claude, tmp_path, monkeypatch)

    async def request_handoff(s, a, timeout=0.0):
        async def next_turn():
            await asyncio.sleep(0.01)
            record_stop("sid-a")  # a queued message ran a turn right after

        asyncio.get_running_loop().create_task(next_turn())
        return "written"

    monkeypatch.setattr("hotline.sleep.request_handoff", request_handoff)
    await pool._handoff_then_sleep(session, agent)
    assert killed == []
