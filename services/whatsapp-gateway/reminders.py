"""Reminders: set, list and cancel them on WhatsApp; a scheduler sends each one once.

Reminders live in the database (the ``reminders`` table in ``services/api/models.py``),
so pending ones survive a restart: the scheduler simply finds them again on its
next pass.

Exactly once: each due reminder is *claimed* with a conditional update
(``pending -> sending``) before it is sent, so two scheduler passes, or two
gateway processes, can never both send it. After a successful send it becomes
``sent``; if the send fails it goes back to ``pending`` and is retried on the
next pass. A process that dies mid-send leaves the row ``sending``; on start-up
:meth:`ReminderStore.recover` puts rows stuck longer than ``STUCK_SENDING_S``
back to ``pending``.

Users set reminders by typing ("remind me in 20 minutes to call mom"), by voice
note, or through the assistant's ``set_reminder`` tool. "my reminders" lists the
pending ones, numbered; "cancel reminder 2" cancels one. The reminder is sent in
the user's chosen language (``language.py``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta  # noqa: F401  (timedelta re-exported)
from typing import Any

from models import Reminder, ReminderStatus, engine_for
from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session as DbSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger("siyona.gateway.reminders")

MAX_REMINDER_CHARS = 300
MAX_REMIND_IN_MINUTES = 60 * 24 * 365
MAX_PENDING_PER_USER = 25
DEFAULT_POLL_S = 30.0
STUCK_SENDING_S = 300


def utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    # SQLite hands back naive datetimes; everything here is UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class ReminderError(ValueError):
    pass


@dataclass(frozen=True)
class ReminderView:
    id: str
    user_phone: str
    message: str
    remind_at: datetime
    language: str
    status: ReminderStatus


def _view(row: Reminder) -> ReminderView:
    return ReminderView(
        row.id, row.user_phone, row.message, _aware(row.remind_at), row.language, row.status
    )


def database_url_from_env() -> str:
    return os.environ.get("DATABASE_URL", "") or "sqlite://"


def make_engine(url: str | None = None) -> Engine:
    url = url or database_url_from_env()
    if url == "sqlite://":
        # One shared in-memory database for every connection in this process.
        from models import Base
        from sqlalchemy import create_engine

        engine = create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        return engine
    return engine_for(url)


class ReminderStore:
    def __init__(self, engine: Engine | None = None) -> None:
        self.engine = engine or make_engine()
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    def _db(self) -> DbSession:
        return self._sessions()

    # --- user commands -----------------------------------------------------------

    def add(
        self,
        user_phone: str,
        message: str,
        remind_at: datetime,
        language: str = "en",
        user_id: str | None = None,
    ) -> ReminderView:
        message = " ".join(message.split())
        if not message:
            raise ReminderError("the reminder needs a message")
        if len(message) > MAX_REMINDER_CHARS:
            raise ReminderError(f"keep the reminder under {MAX_REMINDER_CHARS} characters")
        if _aware(remind_at) <= utcnow():
            raise ReminderError("the reminder time is in the past")
        if len(self.pending_for(user_phone)) >= MAX_PENDING_PER_USER:
            raise ReminderError(f"you already have {MAX_PENDING_PER_USER} pending reminders")
        with self._db() as db, db.begin():
            row = Reminder(
                user_phone=user_phone,
                user_id=user_id,
                message=message,
                remind_at=_aware(remind_at),
                language=language,
            )
            db.add(row)
            db.flush()
            return _view(row)

    def pending_for(self, user_phone: str) -> list[ReminderView]:
        with self._db() as db:
            rows = db.scalars(
                select(Reminder)
                .where(Reminder.user_phone == user_phone)
                .where(Reminder.status == ReminderStatus.PENDING)
                .order_by(Reminder.remind_at)
            ).all()
            return [_view(row) for row in rows]

    def cancel(self, user_phone: str, number: int) -> ReminderView | None:
        """Cancel the user's ``number``-th pending reminder (1-based, soonest first)."""
        pending = self.pending_for(user_phone)
        if not 1 <= number <= len(pending):
            return None
        target = pending[number - 1]
        with self._db() as db, db.begin():
            changed = db.execute(
                update(Reminder)
                .where(Reminder.id == target.id)
                .where(Reminder.user_phone == user_phone)
                .where(Reminder.status == ReminderStatus.PENDING)
                .values(status=ReminderStatus.CANCELLED)
            ).rowcount
        return target if changed == 1 else None

    def delete_for(self, user_phone: str) -> int:
        with self._db() as db, db.begin():
            rows = db.scalars(select(Reminder).where(Reminder.user_phone == user_phone)).all()
            for row in rows:
                db.delete(row)
            return len(rows)

    # --- scheduler -------------------------------------------------------------------

    def due(self, now: datetime | None = None) -> list[ReminderView]:
        now = now or utcnow()
        with self._db() as db:
            rows = db.scalars(
                select(Reminder)
                .where(Reminder.status == ReminderStatus.PENDING)
                .where(Reminder.remind_at <= now)
                .order_by(Reminder.remind_at)
            ).all()
            return [_view(row) for row in rows]

    def claim(self, reminder_id: str) -> bool:
        """``pending -> sending``. True for exactly one caller per reminder."""
        with self._db() as db, db.begin():
            return (
                db.execute(
                    update(Reminder)
                    .where(Reminder.id == reminder_id)
                    .where(Reminder.status == ReminderStatus.PENDING)
                    .values(status=ReminderStatus.SENDING, claimed_at=utcnow())
                ).rowcount
                == 1
            )

    def finish(self, reminder_id: str, sent: bool) -> None:
        values: dict[str, Any] = (
            {"status": ReminderStatus.SENT, "sent_at": utcnow()}
            if sent
            else {"status": ReminderStatus.PENDING, "claimed_at": None}
        )
        with self._db() as db, db.begin():
            db.execute(
                update(Reminder)
                .where(Reminder.id == reminder_id)
                .where(Reminder.status == ReminderStatus.SENDING)
                .values(**values)
            )

    def recover(self, stuck_after_s: float = STUCK_SENDING_S) -> int:
        """On start-up: reminders stuck in ``sending`` (a crash mid-send) go back to pending."""
        cutoff = utcnow() - timedelta(seconds=stuck_after_s)
        with self._db() as db, db.begin():
            return db.execute(
                update(Reminder)
                .where(Reminder.status == ReminderStatus.SENDING)
                .where(Reminder.claimed_at <= cutoff)
                .values(status=ReminderStatus.PENDING, claimed_at=None)
            ).rowcount

    def count_pending(self) -> int:
        with self._db() as db:
            return len(
                db.scalars(
                    select(Reminder.id).where(Reminder.status == ReminderStatus.PENDING)
                ).all()
            )


# --- messages ----------------------------------------------------------------------

_REMINDER_PREFIX = {"en": "⏰ Reminder", "es": "⏰ Recordatorio", "hi": "⏰ रिमाइंडर"}


def reminder_text(view: ReminderView) -> str:
    return f"{_REMINDER_PREFIX.get(view.language, _REMINDER_PREFIX['en'])}: {view.message}"


def describe_delay(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, rest = divmod(minutes, 60)
    if hours < 48:
        text = f"{hours} hour{'s' if hours != 1 else ''}"
        return text + (f" {rest} minute{'s' if rest != 1 else ''}" if rest else "")
    days = round(minutes / 1440)
    return f"{days} days"


def reminder_set_text(message: str, minutes: int) -> str:
    return f"⏰ Done. I'll remind you in {describe_delay(minutes)}: {message}"


def reminders_list_text(pending: list[ReminderView], now: datetime | None = None) -> str:
    if not pending:
        return "You have no pending reminders."
    now = now or utcnow()
    lines = ["Your reminders:"]
    for number, view in enumerate(pending, start=1):
        minutes = max(1, round((view.remind_at - now).total_seconds() / 60))
        lines.append(f"{number}. in {describe_delay(minutes)}: {view.message}")
    lines.append("Reply “cancel reminder <number>” to cancel one.")
    return "\n".join(lines)


# --- typed commands ------------------------------------------------------------------

_UNITS = {"min": 1, "minute": 1, "mins": 1, "minutes": 1, "hour": 60, "hours": 60, "hr": 60,
          "hrs": 60, "day": 1440, "days": 1440}  # fmt: skip
_AMOUNT = r"(?P<n>\d{1,4}|an?|one)\s*(?P<unit>mins?|minutes?|hours?|hrs?|days?)"
_SET_FIRST = re.compile(
    rf"^\s*remind me (in|after) {_AMOUNT} (to|about|that)?\s*(?P<msg>.+?)\s*[.!]?$", re.I
)
_SET_LAST = re.compile(
    rf"^\s*remind me (to|about|that)?\s*(?P<msg>.+?) (in|after) {_AMOUNT}\s*[.!]?$", re.I
)
_LIST = re.compile(r"^\s*((show|list|what are)( me)? )?(my )?(pending )?reminders\s*\??\s*$", re.I)
_CANCEL = re.compile(r"^\s*(cancel|delete|remove) reminder (number |#)?(?P<n>\d{1,3})\s*$", re.I)


@dataclass(frozen=True)
class ReminderCommand:
    kind: str  # "set" | "list" | "cancel"
    message: str = ""
    minutes: int = 0
    number: int = 0


def _minutes(amount: str, unit: str) -> int:
    n = 1 if amount.lower() in ("a", "an", "one") else int(amount)
    return n * _UNITS[unit.lower()]


def parse_command(text: str) -> ReminderCommand | None:
    if _LIST.match(text):
        return ReminderCommand("list")
    if match := _CANCEL.match(text):
        return ReminderCommand("cancel", number=int(match["n"]))
    for pattern in (_SET_FIRST, _SET_LAST):
        if match := pattern.match(text):
            minutes = _minutes(match["n"], match["unit"])
            if 1 <= minutes <= MAX_REMIND_IN_MINUTES:
                return ReminderCommand("set", match["msg"].strip(), minutes)
    return None


# --- scheduler ------------------------------------------------------------------------


class ReminderScheduler:
    def __init__(self, store: ReminderStore, sender: Any, poll_s: float | None = None) -> None:
        self.store = store
        self.sender = sender
        self.poll_s = poll_s if poll_s is not None else poll_s_from_env()

    async def run_once(self, now: datetime | None = None) -> int:
        """Send every due reminder this process manages to claim. Returns how many were sent."""
        sent = 0
        for view in self.store.due(now):
            if not self.store.claim(view.id):
                continue  # another pass or process has it
            try:
                await self.sender.send_text(view.user_phone, reminder_text(view))
            except Exception:
                logger.exception("reminder %s could not be sent; will retry", view.id)
                self.store.finish(view.id, sent=False)
                continue
            self.store.finish(view.id, sent=True)
            sent += 1
        if sent:
            logger.info("sent %d reminder(s)", sent)
        return sent

    async def run_forever(self, stop: asyncio.Event) -> None:
        recovered = self.store.recover()
        logger.info(
            "reminder scheduler started: %d pending, %d recovered",
            self.store.count_pending(),
            recovered,
        )
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("reminder pass failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_s)
            except TimeoutError:
                pass


def poll_s_from_env() -> float:
    return float(os.environ.get("REMINDER_POLL_S", DEFAULT_POLL_S))
