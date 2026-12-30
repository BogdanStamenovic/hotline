"""hotline-pin: what is ready is computed, nothing is lost, and Discord is only a view."""

from __future__ import annotations

import asyncio
import io
import json
import multiprocessing
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hotline import pinboard
from hotline.agents import Agent, Registry
from hotline.errors import HotlineError
from hotline.pinboard import BLOCKED, MORE, READY, Board, draw, embeds, expand, publish, render


@pytest.fixture(autouse=True)
def mine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOTLINE_PIN_BOARD", "boss")
    monkeypatch.delenv("HOTLINE_STATE", raising=False)

    def offline(name: str) -> Any:
        raise HotlineError("no Discord token here")

    monkeypatch.setattr(pinboard, "_discord", offline)
    monkeypatch.setattr(pinboard.publish, "__defaults__", (offline,))


def pin(*argv: str) -> int:
    try:
        return pinboard.run(["--no-sync", *argv])
    except HotlineError as exc:
        print(exc)
        return 2


def state(ident: str) -> str:
    board = Board("boss").load()
    return board.state(board.tasks[ident])


def chain() -> None:
    pin("add", "login", "Login page")
    pin("add", "mail", "Refund emails", "--after", "login")
    pin("add", "pay", "Card payments", "--after", "mail", "--wait", "bank approval")


# ---- what is ready -----------------------------------------------------------


def test_finishing_a_task_says_what_it_frees(capsys: pytest.CaptureFixture[str]) -> None:
    chain()
    assert (state("login"), state("mail"), state("pay")) == (READY, BLOCKED, BLOCKED)
    capsys.readouterr()
    assert pin("done", "login", "--proof", "live") == 0
    assert "now ready: mail (Refund emails)" in capsys.readouterr().out
    pin("done", "mail", "--proof", "live")
    assert state("pay") == BLOCKED  # the outside thing has not come
    pin("clear", "bank")
    assert state("pay") == READY


def test_reopening_blocks_again(capsys: pytest.CaptureFixture[str]) -> None:
    chain()
    pin("done", "login", "--proof", "live")
    pin("start", "login")
    assert "blocked again: mail" in capsys.readouterr().out
    assert state("mail") == BLOCKED


def test_dropping_frees_what_waited() -> None:
    chain()
    pin("drop", "login")
    assert state("mail") == READY


def test_done_needs_proof() -> None:
    chain()
    assert pin("done", "login") == 2
    assert state("login") == READY


def test_nothing_ready_is_said(capsys: pytest.CaptureFixture[str]) -> None:
    pin("add", "a", "A", "--ask", "pick a price")
    capsys.readouterr()
    pin()
    assert "READY TO START (0): nothing" in capsys.readouterr().out


def test_circles_and_unknown_blockers_are_refused() -> None:
    chain()
    assert pin("edit", "login", "--after", "pay") == 2
    assert pin("edit", "login", "--after", "login") == 2
    assert pin("add", "x", "X", "--after", "nobody") == 2
    assert "x" not in Board("boss").load().tasks
    assert state("login") == READY


def test_a_task_can_be_named_by_its_title() -> None:
    chain()
    assert pin("done", "Login page", "--proof", "live") == 0
    assert state("mail") == READY


def test_ambiguous_clear_changes_nothing() -> None:
    pin("add", "a", "A", "--wait", "bank approval")
    pin("add", "b", "B", "--wait", "bank papers")
    assert pin("clear", "bank") == 2
    assert (state("a"), state("b")) == (BLOCKED, BLOCKED)


def test_started_but_waiting_is_its_own_group(capsys: pytest.CaptureFixture[str]) -> None:
    pin("add", "ship", "Release", "--started")
    pin("add", "text", "New texts", "--after", "ship", "--started")
    capsys.readouterr()
    pin()
    out = capsys.readouterr().out
    assert "STARTED (1)\n  ship" in out and "STARTED, NOW WAITING (1)\n  text" in out
    names = [e["title"] for e in embeds(Board("boss").load())]
    assert names == ["🔨 Started (1)", "⏸️ Started, now waiting (1)"]
    board = Board("boss")
    with board.locked():
        for t in board.tasks.values():
            t["seen"] = time.time() - 30 * 3600
        board.save()
    pin("nag")  # the board itself says when `text` is free, so nobody has to look at it
    out = capsys.readouterr().out
    assert "ship" in out and "text" not in out
    pin("done", "ship", "--proof", "live")
    pin()
    assert "STARTED (1)\n  text" in capsys.readouterr().out


def test_overdue_and_forgotten_tasks_are_nagged(capsys: pytest.CaptureFixture[str]) -> None:
    pin("add", "late", "Late", "--due", "2020-01-01")
    pin("add", "old", "Old", "--started")
    pin("add", "fine", "Fine")
    board = Board("boss")
    with board.locked():
        board.tasks["old"]["seen"] = time.time() - 7 * 3600
        board.save()
    capsys.readouterr()
    assert pin("nag") == 1
    out = capsys.readouterr().out
    assert "late" in out and "old" in out and "fine" not in out
    pin("touch", "old")
    pin("edit", "late", "--due", "-")
    assert pin("nag") == 0


# ---- batch -------------------------------------------------------------------


def test_batch_keeps_good_lines_and_names_bad_ones(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = 'add a "A"\nadd b "B" --after a,nobody\nadd c "C" --after a\nedit c --after nobody --due 2030-01-01\n'
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    assert pin("batch") == 1
    board = Board("boss").load()
    assert set(board.tasks) == {"a", "c"}
    assert "due" not in board.tasks["c"]  # half of a failed line must not stay
    assert "2 of 4 lines not done" in capsys.readouterr().out


# ---- identity, disk, writers -------------------------------------------------


def test_the_board_is_found_through_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOTLINE_PIN_BOARD")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-1")
    assert pin("add", "a", "A") == 2  # not registered: refuse, do not invent a board
    registry = Registry()
    registry.agents["sid-1"] = Agent(session_id="sid-1", name="chief", task="t")
    registry.save()
    assert pin("add", "a", "A") == 0
    assert "a" in Board("chief").load().tasks


def test_a_board_name_cannot_leave_the_directory() -> None:
    assert pin("--board", "../agents", "add", "a", "A") == 2


def test_a_damaged_board_is_never_overwritten() -> None:
    pin("add", "a", "A")
    path = Board("boss").path
    path.write_text("{half")
    assert pin("add", "b", "B") == 2
    assert path.read_text() == "{half"


def _writer(n: int) -> None:
    for i in range(10):
        pinboard.run(["--no-sync", "add", f"w{n}-{i}", f"Task {n} {i}"])
        pinboard.run(["--no-sync", "note", "shared", f"<{n}.{i}>"])


def test_many_writers_lose_nothing() -> None:
    pin("add", "shared", "Shared")
    procs = [multiprocessing.get_context("fork").Process(target=_writer, args=(n,)) for n in range(8)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
        assert p.exitcode == 0
    board = Board("boss").load()
    assert len(board.tasks) == 81
    assert board.tasks["shared"]["info"].count("<") == 80


# ---- Discord -----------------------------------------------------------------


class FakeDiscord:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.gone = False
        self.body: dict[str, Any] = {}

    def __call__(self, path: str, method: str = "GET", body: Any = None) -> dict[str, str]:
        self.calls.append((method, path))
        if method == "PATCH" and self.gone:
            raise HotlineError("discord PATCH failed (404): Unknown Message")
        if body:
            self.body = body
        return {"id": f"m{len(self.calls)}"}

    def connect(self, name: str) -> tuple[Any, int]:
        return self, 7


def test_one_message_is_edited_and_replaced_only_when_gone() -> None:
    chain()
    fake = FakeDiscord()
    publish(Board("boss"), fake.connect)
    publish(Board("boss"), fake.connect)
    assert [m for m, _ in fake.calls] == ["POST", "PUT", "PATCH"]
    fake.gone = True
    publish(Board("boss"), fake.connect)
    assert [m for m, _ in fake.calls[3:]] == ["PATCH", "POST", "PUT"]
    assert set(Board("boss").load().tasks) == {"login", "mail", "pay"}


def test_discord_down_still_saves_and_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    assert pinboard.run(["add", "a", "A"]) == 0
    assert "Discord was NOT updated" in capsys.readouterr().err
    assert "a" in Board("boss").load().tasks
    assert pinboard.run(["sync"]) == 1  # here the drawing is the whole job


def test_he_sees_titles_not_ids() -> None:
    pin("add", "xq-1", "Login page")
    pin("add", "xq-2", "Refund *emails*", "--after", "xq-1")
    pin("add", "xq-3", "Prices", "--ask", "pick a price")
    text = json.dumps(embeds(Board("boss").load()), ensure_ascii=False)
    assert "xq-" not in text
    assert "after Login page" in text and "Needs Bogdan" in text and "pick a price" in text


def test_a_huge_board_fits_one_message() -> None:
    board = Board("boss")
    for i in range(400):
        board.tasks[f"t{i}"] = {"id": f"t{i}", "title": f"Task number {i} " + "x" * 60,
                                "status": "not started", "info": "y" * 300,
                                "changed": 0.0, "seen": 0.0, "added": 0.0}
    out = embeds(board)
    assert sum(len(e["title"]) + len(e["description"]) for e in out) <= 6000
    assert "more" in out[0]["description"]


def buttons(board: Board) -> list[dict[str, Any]]:
    rows = draw(board)[1]
    assert all(len(r["components"]) <= 5 for r in rows)
    return [b for r in rows for b in r["components"]]


def test_a_shortened_section_gets_a_button_that_shows_all_of_it() -> None:
    pin("add", "short", "Short one", "--info", "all visible")
    assert buttons(Board("boss").load()) == []
    for i in range(15):
        pin("add", f"l{i}", f"Idea {i}", "--later")
    pin("edit", "short", "--info", "z" * 300 + " the end")
    found = buttons(Board("boss").load())
    assert [b["label"] for b in found] == ["▶️ Ready to start: details", "📌 Later: 3 more"]
    assert found[1]["custom_id"] == f"{MORE}later:boss"
    assert "the end" in expand(found[0]["custom_id"])[0]["description"]
    later = expand(found[1]["custom_id"])
    assert len(later) == 1 and all(f"Idea {i}*" in later[0]["description"] for i in range(15))
    fake = FakeDiscord()
    publish(Board("boss"), fake.connect)
    assert fake.body["components"][0]["components"] == found


def test_buttons_go_away_and_a_late_click_still_answers() -> None:
    fake = FakeDiscord()
    pin("add", "a", "A", "--info", "y" * 300)
    pin("done", "a", "--proof", "live")
    publish(Board("boss"), fake.connect)
    assert fake.body["components"] == []  # sent empty, so an edit removes old buttons
    assert "Nothing here" in expand(f"{MORE}ready:boss")[0]["description"]
    with pytest.raises(HotlineError):
        expand(f"{MORE}nonsense:boss")


def test_a_huge_section_is_split_and_says_what_it_leaves_out() -> None:
    board = Board("boss")
    with board.locked():
        for i in range(400):
            board.tasks[f"t{i}"] = {"id": f"t{i}", "title": f"Task {i}", "status": "not started",
                                    "info": "y" * 300, "changed": 0.0, "seen": 0.0, "added": 0.0}
        board.save()
    pages = expand(f"{MORE}ready:boss")
    assert len(pages) == 10 and all(len(p["description"]) <= 4096 for p in pages)
    shown = sum(p["description"].count("**Task") for p in pages)
    assert f"and {400 - shown} more" in pages[-1]["description"]


@pytest.mark.parametrize("user", [1, 2])
def test_only_he_can_open_a_section(user: int) -> None:
    pytest.importorskip("discord")
    from hotline.bot import HotlineBot

    pin("add", "a", "Secret title")
    sent: list[dict[str, Any]] = []

    async def send(text: str = "", **kw: Any) -> None:
        sent.append({"text": text, **kw})

    click = SimpleNamespace(
        data={"custom_id": f"{MORE}ready:boss"}, user=SimpleNamespace(id=user),
        response=SimpleNamespace(send_message=send), followup=SimpleNamespace(send=send),
    )
    bot: Any = SimpleNamespace(user_id=1, log=print)
    asyncio.run(HotlineBot._on_board_click(bot, click))  # type: ignore[arg-type]
    assert len(sent) == 1 and sent[0]["ephemeral"]
    assert ("embed" in sent[0] and "Secret title" in sent[0]["embed"].description) == (user == 1)


# ---- taking over a pin.py board ----------------------------------------------


def test_import_keeps_everything(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    at = {"added": "2026-12-01T10:00Z", "changed": "2026-12-02T10:00Z", "seen": "2026-12-03T10:00Z"}
    rows: list[dict[str, Any]] = [
        {"id": "fix", "title": "The fix", "status": "doing", "who": "apps", "note": "PR 7", **at},
        {"id": "ship", "title": "Ship it", "status": "next", "note": "after fix", "due": "2027-01-02", **at},
        {"id": "ask", "title": "Price", "status": "bogdan", "note": "needs a number", **at},
        {"id": "wait", "title": "Papers", "status": "waiting", "who": "legal", "note": "sent", **at},
        {"id": "idea", "title": "Idea", "status": "later", "colour": "red", **at},
        {"id": "old", "title": "Old", "status": "done", "note": "live", **at},
    ]
    source = tmp_path / "pins.json"
    source.write_text(json.dumps({"tasks": rows, "message": "123"}))
    assert pin("import", str(source), "--dry-run") == 0
    assert not Board("boss").load().tasks
    assert pin("import", str(source)) == 0
    out = capsys.readouterr().out
    assert "hotline-pin edit ship --after fix" in out
    assert 'wait: its note is now what it waits on: "sent"' in out
    board = Board("boss").load()
    kept = Board("boss").path.read_text()
    for r in rows:
        for key in ("title", "who", "note", "due", "colour"):
            assert str(r.get(key, "")) in kept
    assert board.meta["message"] == "123"
    assert [board.state(board.tasks[i]) for i in ("fix", "ship", "ask", "wait", "idea", "old")] == [
        "started", "ready", "blocked", "started", "later", "done"]
    assert board.tasks["fix"]["seen"] - board.tasks["fix"]["added"] == 2 * 86400
    assert pin("import", str(source)) == 2  # twice is refused, not doubled
    assert "Ship it" in render(board, everything=True)
