"""Delivery channels (architecture doc section 8.3).

Secrets and endpoints come only from environment variables. The Telegram channel posts to the
registered chat ids and has no code path that reads inbound messages. A channel reports one of
``accepted``, ``unknown`` (the request may have arrived) or ``failed`` (it certainly did not).
"""

import asyncio
import os
import smtplib
import ssl
from collections.abc import Callable, Sequence
from email.message import EmailMessage
from typing import Literal, Protocol, runtime_checkable

import httpx

Outcome = Literal["accepted", "unknown", "failed"]
TELEGRAM_TOKEN_ENV = "GROWBRIDGE_TELEGRAM_TOKEN"
TELEGRAM_API = "https://api.telegram.org"
SMTP_DEFAULT_PORT = 587
REQUEST_TIMEOUT_SECONDS = 10.0
SMTP_REFUSALS = (
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPAuthenticationError,
    smtplib.SMTPSenderRefused,
    smtplib.SMTPNotSupportedError,
)


class NotifyChannel(Protocol):
    async def send(self, text: str) -> Outcome: ...


@runtime_checkable
class PartialChannel(Protocol):
    """A channel with several recipients that can leave out those who have the message."""

    async def send_missing(self, text: str, reached: set[int]) -> Outcome:
        """Send to every recipient whose place in the channel's list is not in ``reached``, and
        add each one that accepts at once, since the send may be cut off. The outcome covers all
        recipients, so it is never ``failed`` once one has accepted."""
        ...


def _http_outcome(response: httpx.Response) -> Outcome:
    if response.status_code >= 500:
        return "unknown"
    if response.status_code != 200:
        return "failed"
    try:
        return "accepted" if response.json().get("ok") is True else "failed"
    except ValueError:
        return "unknown"


async def _post(client: httpx.AsyncClient, url: str, payload: dict) -> Outcome:
    try:
        return _http_outcome(await client.post(url, json=payload))
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return "failed"  # never connected, so nothing was sent
    except httpx.HTTPError:
        return "unknown"


def _combine(outcomes: Sequence[Outcome]) -> Outcome:
    """``failed`` only when no recipient can have it: a failed message is sent again soonest."""
    if all(o == "accepted" for o in outcomes):
        return "accepted"
    return "failed" if all(o == "failed" for o in outcomes) else "unknown"


class TelegramChannel:
    def __init__(self, chat_ids: Sequence[str], client: httpx.AsyncClient | None = None):
        self.chat_ids = tuple(chat_ids)
        self.client = client

    async def send(self, text: str) -> Outcome:
        return await self.send_missing(text, set())

    async def send_missing(self, text: str, reached: set[int]) -> Outcome:
        token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
        if not token or not self.chat_ids:
            return "unknown" if reached else "failed"
        url = f"{TELEGRAM_API}/bot{token}/sendMessage"
        client = self.client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)
        outcomes: list[Outcome] = ["accepted"] * len(reached)
        try:
            for place, chat_id in enumerate(self.chat_ids):
                if place in reached:
                    continue
                outcome = await _post(client, url, {"chat_id": chat_id, "text": text})
                if outcome == "accepted":
                    reached.add(place)
                outcomes.append(outcome)
        finally:
            if self.client is None:
                await client.aclose()
        return _combine(outcomes)


class _NotConfigured(Exception):
    pass


class _NotSent(Exception):
    """The connection, its greeting or the login failed, before the message was handed over."""


def _smtp_send(message: EmailMessage) -> None:
    host = os.environ.get("GROWBRIDGE_SMTP_HOST")
    if not host:
        raise _NotConfigured("GROWBRIDGE_SMTP_HOST is not set")
    port = int(os.environ.get("GROWBRIDGE_SMTP_PORT", SMTP_DEFAULT_PORT))
    user = os.environ.get("GROWBRIDGE_SMTP_USER")
    password = os.environ.get("GROWBRIDGE_SMTP_PASSWORD", "")
    message["From"] = os.environ.get("GROWBRIDGE_SMTP_FROM", user or "growbridge@localhost")
    sending = False
    try:
        with smtplib.SMTP(host, port, timeout=REQUEST_TIMEOUT_SECONDS) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if user:
                smtp.login(user, password)
            sending = True
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        if sending:
            raise  # the server may have taken the message
        raise _NotSent from error


class EmailChannel:
    def __init__(
        self,
        recipients: Sequence[str],
        sender: Callable[[EmailMessage], None] | None = None,
        subject: str = "GrowBridge notification",
    ):
        self.recipients = tuple(recipients)
        self.sender = sender or _smtp_send
        self.subject = subject

    def _message(self, text: str) -> EmailMessage:
        message = EmailMessage()
        message["To"] = ", ".join(self.recipients)
        message["Subject"] = self.subject
        message.set_content(text)
        return message

    async def send(self, text: str) -> Outcome:
        if not self.recipients:
            return "failed"
        message = self._message(text)
        try:
            await asyncio.to_thread(self.sender, message)
        except (_NotConfigured, _NotSent, *SMTP_REFUSALS):
            return "failed"
        except (OSError, smtplib.SMTPException):
            return "unknown"
        return "accepted"


class HeartbeatChannel:
    """A dead-man's-switch endpoint (for example Healthchecks.io); the URL is read from ``env``."""

    def __init__(self, env: str, client: httpx.AsyncClient | None = None):
        self.env = env
        self.client = client

    async def _get(self, suffix: str) -> bool:
        base = os.environ.get(self.env, "").strip()
        if not base:
            return False
        client = self.client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            return (await client.get(base + suffix)).is_success
        except httpx.HTTPError:
            return False
        finally:
            if self.client is None:
                await client.aclose()

    async def ping(self) -> bool:
        return await self._get("")

    async def fail(self) -> bool:
        return await self._get("/fail")
