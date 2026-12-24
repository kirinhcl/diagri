"""One Telegram chat refuses while another accepts: a retry goes only to the chats still missing."""

import asyncio
import json
import logging

import httpx
import pytest

from growbridge.observer import outbox as outbox_module
from growbridge.observer.channels import TelegramChannel
from growbridge.observer.outbox import GIVE_UP_SECONDS, Outbox

BASE = 10.0
CAP = 40.0
GOOD = "111"
BAD = "222"
EVENT = ("e1", "telegram")


class Telegram:
    """The Bot API with two chats: each answers with its entry in ``statuses``, or with 200."""

    def __init__(self):
        self.statuses: dict[str, int] = {}
        self.sent: list[tuple[str, str]] = []
        self.silent: set[str] = set()  # chats whose request is never answered
        self.channel = TelegramChannel(
            [GOOD, BAD], client=httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        )

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.sent.append((body["chat_id"], body["text"]))
        if body["chat_id"] in self.silent:
            await asyncio.Event().wait()
        status = self.statuses.get(body["chat_id"], 200)
        return httpx.Response(status, json={"ok": status == 200})

    def texts(self, chat: str) -> list[str]:
        return [text for to, text in self.sent if to == chat]


@pytest.fixture
def telegram(monkeypatch):
    monkeypatch.setenv("GROWBRIDGE_TELEGRAM_TOKEN", "fake-token-123")
    return Telegram()


@pytest.fixture
def outbox(db, clock):
    return Outbox(db, clock, base_seconds=BASE, cap_seconds=CAP)


async def deliver(outbox, clock, telegram, times=1):
    for _ in range(times):
        await outbox.deliver({"telegram": telegram.channel})
        clock.advance(CAP)


async def test_a_chat_that_accepted_a_message_does_not_get_it_again(outbox, clock, telegram):
    telegram.statuses[BAD] = 403
    outbox.queue_notification(*EVENT, "too hot")

    await deliver(outbox, clock, telegram, times=5)

    assert telegram.texts(GOOD) == ["too hot"]
    assert telegram.texts(BAD) == ["too hot"] * 5
    # never failed: one chat has the message
    assert outbox.results(*EVENT) == ("unknown",) * 5

    telegram.statuses[BAD] = 200
    await deliver(outbox, clock, telegram, times=3)

    assert outbox.status(*EVENT) == "accepted"
    assert telegram.texts(GOOD) == ["too hot"]
    assert telegram.texts(BAD) == ["too hot"] * 6


async def test_a_chat_that_may_have_the_message_is_tried_again(outbox, clock, telegram):
    telegram.statuses[BAD] = 500
    outbox.queue_notification(*EVENT, "too hot")

    await deliver(outbox, clock, telegram, times=3)

    assert telegram.texts(GOOD) == ["too hot"]
    assert telegram.texts(BAD) == ["too hot"] * 3


async def test_nobody_reached_is_still_failed_and_every_chat_is_tried(outbox, clock, telegram):
    telegram.statuses.update({GOOD: 403, BAD: 403})
    outbox.queue_notification(*EVENT, "too hot")

    await deliver(outbox, clock, telegram, times=2)

    assert outbox.results(*EVENT) == ("failed", "failed")
    assert len(telegram.texts(GOOD)) == len(telegram.texts(BAD)) == 2


async def test_the_same_text_of_another_event_reaches_every_chat(outbox, clock, telegram):
    telegram.statuses[BAD] = 403
    outbox.queue_notification(*EVENT, "too hot")
    await deliver(outbox, clock, telegram)

    telegram.statuses[BAD] = 200
    outbox.queue_notification("e2", "telegram", "too hot")
    await deliver(outbox, clock, telegram, times=2)

    assert telegram.texts(GOOD) == ["too hot"] * 2
    assert telegram.texts(BAD) == ["too hot"] * 3  # one of them refused


async def test_a_worse_message_reaches_every_chat(outbox, clock, telegram):
    telegram.statuses[BAD] = 403
    outbox.queue_alert(*EVENT, "warning", "too hot")
    await deliver(outbox, clock, telegram, times=2)

    outbox.queue_alert(*EVENT, "critical", "too hot")
    await deliver(outbox, clock, telegram, times=2)

    assert telegram.texts(GOOD) == ["[warning] too hot", "[critical] too hot"]
    assert telegram.texts(BAD)[2:] == ["[critical] too hot"] * 2


async def test_a_worse_message_queued_during_a_send_reaches_every_chat(outbox, clock, telegram):
    telegram.silent.add(BAD)
    outbox.queue_alert(*EVENT, "warning", "too hot")
    job = asyncio.create_task(outbox.deliver({"telegram": telegram.channel}))
    while not telegram.texts(BAD):
        await asyncio.sleep(0)

    outbox.queue_alert(*EVENT, "critical", "too hot")
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)
    telegram.silent.clear()
    await deliver(outbox, clock, telegram)

    assert telegram.texts(GOOD) == ["[warning] too hot", "[critical] too hot"]
    assert outbox.status(*EVENT) == "accepted"


async def test_a_send_cut_off_by_a_silent_chat_keeps_who_accepted(
    outbox, clock, telegram, monkeypatch
):
    monkeypatch.setattr(outbox_module, "SEND_LIMIT_SECONDS", 0.05)
    telegram.silent.add(BAD)
    outbox.queue_notification(*EVENT, "too hot")

    await deliver(outbox, clock, telegram, times=2)
    monkeypatch.undo()
    monkeypatch.setenv("GROWBRIDGE_TELEGRAM_TOKEN", "fake-token-123")
    telegram.silent.clear()
    await deliver(outbox, clock, telegram)

    assert telegram.texts(GOOD) == ["too hot"]
    assert outbox.results(*EVENT) == ("unknown", "unknown", "accepted")


async def test_a_restart_repeats_the_message_once_per_chat(outbox, db, clock, telegram):
    telegram.statuses[BAD] = 403
    outbox.queue_notification(*EVENT, "too hot")
    await deliver(outbox, clock, telegram, times=2)

    await deliver(Outbox(db, clock, BASE, CAP), clock, telegram, times=3)

    assert telegram.texts(GOOD) == ["too hot"] * 2


async def test_what_is_remembered_goes_with_the_notification(outbox, clock, telegram):
    telegram.statuses[BAD] = 403
    for number in range(50):
        outbox.queue_notification(f"e{number}", "telegram", "too hot")
    await deliver(outbox, clock, telegram)
    assert len(outbox._reached) == 50

    outbox.queue_alert("worse", "telegram", "warning", "too hot")
    await deliver(outbox, clock, telegram)
    assert ("worse", "telegram") in outbox._reached
    outbox.queue_alert("worse", "telegram", "critical", "too hot")
    assert ("worse", "telegram") not in outbox._reached  # replaced

    telegram.statuses[BAD] = 200
    await deliver(outbox, clock, telegram, times=2)
    assert outbox._reached == {}  # accepted

    telegram.statuses[BAD] = 403
    outbox.queue_notification("old", "telegram", "too hot")
    await deliver(outbox, clock, telegram)
    clock.advance(GIVE_UP_SECONDS)
    await deliver(outbox, clock, telegram)
    assert outbox.status("old", "telegram") == "given_up"
    assert outbox._reached == {}


async def test_no_chat_id_or_text_is_logged(outbox, clock, telegram, caplog):
    caplog.set_level(logging.DEBUG, logger="growbridge")
    telegram.statuses[BAD] = 403
    outbox.queue_notification(*EVENT, "too hot")

    await deliver(outbox, clock, telegram, times=3)
    clock.advance(GIVE_UP_SECONDS)
    await deliver(outbox, clock, telegram)

    assert "given up" in caplog.text
    assert not any(secret in caplog.text for secret in (GOOD, BAD, "too hot"))
