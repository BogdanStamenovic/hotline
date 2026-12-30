"""The Discord bridge's gate and its message splitting.

The gate is the security model. A message that gets past it drives a session with
`bypassPermissions` on a box with `%wheel NOPASSWD: ALL`, so "permitted" means
"root-equivalent". These tests exist because guild membership is *not* sufficient
and it would be very easy to write code where it accidentally is.

py-cord objects are faked rather than constructed: `discord.Message` needs a real
connection state, and none of that is what is under test.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass

import pytest

import hotline.bot as bot_module
from hotline.bot import HotlineBot, chunk
from hotline.config import page_claim

# Deliberately invented snowflakes. The real ids live only in .env -- putting
# them here once meant they were staged for a public push, and the pre-commit
# secret scan is what caught it.
USER = 100000000000000001
GUILD = 200000000000000002
CHANNEL = 300000000000000003


@dataclass
class FakeAuthor:
    id: int
    bot: bool = False


@dataclass
class FakeGuild:
    id: int


@dataclass
class FakeChannel:
    id: int


@dataclass
class FakeDM:
    id: int = 999


@dataclass
class FakeMessage:
    author: FakeAuthor
    channel: object
    guild: FakeGuild | None
    content: str = "hello"


class Gate(HotlineBot):
    """Only the gate, with none of py-cord's constructor."""

    def __init__(self, guild_id: int | None = GUILD, channel_id: int | None = CHANNEL) -> None:
        self.user_id = USER
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.log = lambda _m: None


@pytest.fixture(autouse=True)
def dm_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """`permitted` uses isinstance against discord.DMChannel; point that at the fake."""
    monkeypatch.setattr(bot_module.discord, "DMChannel", FakeDM)


def msg(user: int, channel: int, guild: int | None, bot: bool = False) -> FakeMessage:
    return FakeMessage(
        author=FakeAuthor(id=user, bot=bot),
        channel=FakeChannel(id=channel),
        guild=FakeGuild(id=guild) if guild else None,
    )


def test_bogdan_in_the_right_channel_is_allowed() -> None:
    assert Gate().permitted(msg(USER, CHANNEL, GUILD))


def test_anyone_else_is_refused_even_in_the_right_channel() -> None:
    """The one that matters. Being in the server must not be enough."""
    assert not Gate().permitted(msg(USER + 1, CHANNEL, GUILD))


def test_bots_are_refused() -> None:
    """The pager posts as this same bot; answering itself would loop."""
    assert not Gate().permitted(msg(USER, CHANNEL, GUILD, bot=True))


def test_another_guild_is_refused() -> None:
    assert not Gate().permitted(msg(USER, CHANNEL, GUILD + 1))


def test_another_channel_in_the_right_guild_is_refused() -> None:
    assert not Gate().permitted(msg(USER, CHANNEL + 1, GUILD))


def test_dms_from_bogdan_are_allowed() -> None:
    message = FakeMessage(author=FakeAuthor(id=USER), channel=FakeDM(), guild=None)
    assert Gate().permitted(message)


def test_dms_from_anyone_else_are_refused() -> None:
    message = FakeMessage(author=FakeAuthor(id=USER + 1), channel=FakeDM(), guild=None)
    assert not Gate().permitted(message)


def test_unconfigured_guild_and_channel_do_not_open_the_gate_to_others() -> None:
    """Leaving the ids unset widens which channels work; it must never widen *who*."""
    gate = Gate(guild_id=None, channel_id=None)
    assert gate.permitted(msg(USER, 1, 2))
    assert not gate.permitted(msg(USER + 1, 1, 2))


# ---- the page claim ----------------------------------------------------


def test_no_claim_means_the_bridge_is_listening(fake_claude) -> None:
    assert not HotlineBot.page_outstanding()


def test_an_active_claim_mutes_the_bridge(fake_claude) -> None:
    path = page_claim()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time()))
    assert HotlineBot.page_outstanding()


def test_a_stale_claim_is_ignored(fake_claude) -> None:
    """A pager killed mid-page must not mute the bridge forever."""
    path = page_claim()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time() - bot_module.CLAIM_MAX_AGE - 10))
    assert not HotlineBot.page_outstanding()


def test_a_corrupt_claim_is_ignored(fake_claude) -> None:
    path = page_claim()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not a number")
    assert not HotlineBot.page_outstanding()


# ---- chunking ----------------------------------------------------------


def test_short_answers_are_one_part() -> None:
    assert chunk("hello") == ["hello"]


def test_an_empty_answer_still_says_something() -> None:
    """Discord rejects an empty message, so silence would look like a crash."""
    assert chunk("   ") == ["(no answer)"]


def test_long_answers_split_under_the_limit() -> None:
    """Discord silently rejects an oversized message -- a merely long answer would
    vanish entirely, which is the worst failure for a thing that delivers answers."""
    parts = chunk("word " * 2000)
    assert len(parts) > 1
    assert all(len(part) <= 1900 for part in parts)


def test_splitting_prefers_paragraph_boundaries() -> None:
    text = ("a" * 1000) + "\n\n" + ("b" * 1000)
    parts = chunk(text)
    assert parts[0] == "a" * 1000
    assert parts[1] == "b" * 1000


def test_unbroken_text_is_still_split() -> None:
    parts = chunk("x" * 5000)
    assert all(len(part) <= 1900 for part in parts)
    assert "".join(parts) == "x" * 5000


# ---- which voice channel counts as ours ---------------------------------
#
# One call runs at a time -- one GPU, one Whisper, one Piper, and Bogdan can only
# stand in one room anyway -- so agents get a voice channel each and the hardware
# constraint resolves itself: whichever one he walks into becomes the call.
#
# NOT covered here, and it needs a human: the bot actually joining when he enters
# an agent's channel. That path runs inside py-cord's voice stack and the only
# honest way to exercise it was to have a second bot speak, which meant widening
# HOTLINE_VOICE_ALLOWED_IDS -- and that setting lets another bot talk into a
# root-equivalent shell, so it was removed rather than kept for testing.


@dataclass
class FakeVoiceChannel:
    id: int
    name: str


class VoiceGate(HotlineBot):
    def __init__(self, configured: int | None = 400000000000000004) -> None:
        self.user_id = USER
        self.voice_channel_id = configured
        self.log = lambda _m: None


@pytest.fixture
def voice_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_module.discord, "VoiceChannel", FakeVoiceChannel)


def test_the_configured_channel_is_ours(voice_type: None) -> None:
    gate = VoiceGate()
    assert gate._is_ours(FakeVoiceChannel(400000000000000004, "General")) is True


def test_any_agent_channel_is_ours(voice_type: None) -> None:
    """An agent's own voice channel is created lazily and named by prefix, so the
    bot has to answer in one it was never configured with."""
    gate = VoiceGate()
    assert gate._is_ours(FakeVoiceChannel(999, "agent-builder")) is True


def test_someone_elses_voice_channel_is_not_ours(voice_type: None) -> None:
    gate = VoiceGate()
    assert gate._is_ours(FakeVoiceChannel(999, "Movie Night")) is False


def test_nothing_is_ours_when_it_is_not_a_voice_channel(voice_type: None) -> None:
    gate = VoiceGate()
    assert gate._is_ours(None) is False
    assert gate._is_ours(FakeChannel(400000000000000004)) is False


def test_agent_channels_still_count_with_nothing_configured(voice_type: None) -> None:
    """Voice per agent must not depend on DISCORD_VOICE_CHANNEL_ID being set."""
    gate = VoiceGate(configured=None)
    assert gate._is_ours(FakeVoiceChannel(999, "agent-builder")) is True
    assert gate._is_ours(FakeVoiceChannel(999, "General")) is False


def test_the_owning_agent_is_found_by_its_voice_channel(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Walking into an agent's channel is how you say who you want to talk to."""
    from hotline.agents import Registry

    registry = Registry(path=tmp_path / "agents.json")
    agent = registry.declare("sid-1", "builder", "a job")
    agent.voice_channel_id = 777
    registry.save()
    monkeypatch.setattr("hotline.agents.agents_file", lambda: tmp_path / "agents.json")

    gate = VoiceGate()
    found = gate._agent_for_voice(777)
    assert found is not None and found.name == "builder"
    assert gate._agent_for_voice(778) is None


# ---- an agent's own text channel ----------------------------------------
#
# These channels were created, kept in step with the agent's task and deleted on
# `done` -- and never read. Every message typed into one failed the gate and was
# logged as ignored, so they were write-only and looked complete from the outside
# because the channel appeared. Voice got the binding; text never did.


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """A registry on disk, since permitted() consults it."""
    import hotline.agents as agents_module

    path = tmp_path / "agents.json"
    monkeypatch.setattr(agents_module, "agents_file", lambda: path)
    return agents_module.Registry(path=path)


AGENT_CHANNEL = 500000000000000005


def test_an_agents_own_channel_is_permitted(registry) -> None:
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    assert Gate().permitted(msg(USER, AGENT_CHANNEL, GUILD)) is True


def test_another_channel_is_still_refused_with_a_registry_present(registry) -> None:
    """The security property the old test pinned, kept: widening the gate to agent
    channels must not open it to every channel in the guild."""
    registry.declare("sid-1", "builder", "a job")  # no channel_id
    assert Gate().permitted(msg(USER, 999999999999999999, GUILD)) is False


def test_a_finished_agents_channel_is_refused(registry) -> None:
    """Its channel is deleted on `done`; if the id is reused, it is not ours."""
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.complete("sid-1")
    assert Gate().permitted(msg(USER, AGENT_CHANNEL, GUILD)) is False


def test_anyone_else_in_an_agents_channel_is_still_refused(registry) -> None:
    """The author-id check is the security model and comes first."""
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    assert Gate().permitted(msg(USER + 1, AGENT_CHANNEL, GUILD)) is False


def test_another_guild_is_still_refused_in_an_agent_channel(registry) -> None:
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    assert Gate().permitted(msg(USER, AGENT_CHANNEL, GUILD + 1)) is False


def test_the_owning_agent_is_found_by_its_text_channel(registry) -> None:
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    gate = Gate()
    found = gate._agent_for_text(AGENT_CHANNEL)
    assert found is not None and found.name == "builder"
    assert gate._agent_for_text(AGENT_CHANNEL + 1) is None


def test_text_and_voice_channels_do_not_cross(registry) -> None:
    """They are separate fields; matching the wrong one would route a typed
    message at the voice binding and vice versa."""
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    agent.voice_channel_id = AGENT_CHANNEL + 1
    registry.save()
    gate = Gate()
    assert gate._agent_for_text(AGENT_CHANNEL) is not None
    assert gate._agent_for_text(AGENT_CHANNEL + 1) is None
    assert gate._agent_for_voice(AGENT_CHANNEL + 1) is not None
    assert gate._agent_for_voice(AGENT_CHANNEL) is None


class FakeGateway:
    """A stand-in with py-cord's fatal property: close() is one-way.

    `discord.Client.connect()` is a `while not self.is_closed()` loop, so once
    `close()` latches `_closed` the client's `start()` returns immediately and
    for ever. A supervisor that reuses the instance therefore spins on "exited
    cleanly" and never reaches Discord again -- the 2026-08-25 boot failure.
    """

    def __init__(self, fail_first: int) -> None:
        self.fail_first = fail_first
        self.attempts = 0
        self.closed = False
        self.connected = False

    async def start(self, token: str) -> None:
        self.attempts += 1
        if self.closed:  # the latch: no error, no connection, instant return
            return
        if self.attempts <= self.fail_first:
            raise OSError("Temporary failure in name resolution")
        self.connected = True
        await asyncio.sleep(3600)  # a healthy gateway blocks

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_run_bot_recovers_after_a_boot_time_dns_failure(monkeypatch) -> None:
    """hotlined starts before wlan0 associates; Discord must still come up."""
    monkeypatch.setattr(asyncio, "sleep", _no_wait(asyncio.sleep))
    built: list[FakeGateway] = []

    def rebuild() -> FakeGateway:
        built.append(FakeGateway(fail_first=0))
        return built[-1]

    first = FakeGateway(fail_first=2)  # two DNS failures, as on the real boot
    built.append(first)
    task = asyncio.create_task(
        bot_module.run_bot(first, "token", lambda _m: None, rebuild=rebuild)  # type: ignore[arg-type]
    )
    for _ in range(200):  # let the supervisor churn through its retries
        await asyncio.sleep(0)
        if any(g.connected for g in built):
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert any(g.connected for g in built), "bot never reconnected"
    # The real bug: a closed client was handed back to start().
    assert not any(g.attempts > 1 and g.closed for g in built if g.attempts > 1 and g.closed)


def _no_wait(real):
    async def sleep(delay, *a, **kw):
        return await real(0, *a, **kw)

    return sleep


def test_a_listed_extra_guild_reaches_an_agent_channel(registry, monkeypatch) -> None:
    """Bogdan's room with a guest lives in another guild ("Claude contacts", 12-06)."""
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    monkeypatch.setenv("HOTLINE_EXTRA_GUILD_IDS", str(GUILD + 1))
    assert Gate().permitted(msg(USER, AGENT_CHANNEL, GUILD + 1)) is True
    assert Gate().permitted(msg(USER + 1, AGENT_CHANNEL, GUILD + 1)) is False, "author still gates"
    assert Gate().permitted(msg(USER, CHANNEL, GUILD + 1)) is False, "only agent channels"
    assert Gate().permitted(msg(USER, AGENT_CHANNEL, GUILD + 2)) is False, "only listed guilds"


GUEST = USER + 7


def test_a_listed_guest_reaches_only_that_agent_channel(registry, monkeypatch) -> None:
    """a guest in the shared room (Bogdan's ask, 12-06)."""
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    monkeypatch.setenv("HOTLINE_CHANNEL_GUESTS", f"{AGENT_CHANNEL}:{GUEST}")
    gate = Gate()
    assert gate.is_guest(msg(GUEST, AGENT_CHANNEL, GUILD))
    assert gate.permitted(msg(GUEST, AGENT_CHANNEL, GUILD))
    assert not gate.permitted(msg(GUEST, CHANNEL, GUILD)), "not Bogdan's main channel"
    assert not gate.permitted(msg(GUEST + 1, AGENT_CHANNEL, GUILD)), "only the listed user"
    assert not gate.permitted(msg(GUEST, AGENT_CHANNEL, GUILD + 5)), "not from an unlisted guild"
    assert not gate.is_guest(msg(USER, AGENT_CHANNEL, GUILD)), "Bogdan is never a guest"


def test_a_guest_of_a_finished_agent_is_refused(registry, monkeypatch) -> None:
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.complete("sid-1")
    monkeypatch.setenv("HOTLINE_CHANNEL_GUESTS", f"{AGENT_CHANNEL}:{GUEST}")
    assert not Gate().permitted(msg(GUEST, AGENT_CHANNEL, GUILD))


def test_a_guest_command_reaches_the_agent_as_prose_and_is_labelled(registry, monkeypatch) -> None:
    """`kill x` from a guest must not reach the router; it goes to the agent, marked as not him."""
    agent = registry.declare("sid-1", "builder", "a job")
    agent.channel_id = AGENT_CHANNEL
    registry.save()
    monkeypatch.setenv("HOTLINE_CHANNEL_GUESTS", f"{AGENT_CHANNEL}:{GUEST}")
    sent: list = []

    class Router:
        async def resolve_waking(self, spec):
            return None

        async def deliver(self, spec, text, origin=None):
            sent.append((spec, text, origin))

    class Pool:
        router = Router()

        async def ask(self, *a, **k):
            raise AssertionError("a guest must never reach the router")

    class Reacting(FakeMessage):
        async def add_reaction(self, _e):
            return None

    gate = Gate()
    gate.pool = Pool()
    gate.page_outstanding = lambda: False
    m = Reacting(author=FakeAuthor(id=GUEST), channel=FakeChannel(id=AGENT_CHANNEL),
                 guild=FakeGuild(id=GUILD), content="kill builder")
    m.attachments = []
    m.id = 42
    asyncio.run(gate.on_message(m))
    assert len(sent) == 1
    spec, text, origin = sent[0]
    assert spec == "builder" and text == "kill builder"
    assert origin.author_id == str(GUEST) and "NOT Bogdan" in origin.label
