"""[S3-3] Reminders: set, list, cancel; sent exactly once; reloaded after a restart."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
import session
from language import localize  # noqa: F401
from reminders import (
    ReminderScheduler,
    ReminderStore,
    make_engine,
    parse_command,
    utcnow,
)
from whatsapp import MockWhatsApp

USER = "14155550125"


@pytest.fixture(autouse=True)
def _clean():
    session.SESSIONS.clear()
    yield
    session.SESSIONS.clear()


@pytest.mark.parametrize(
    ("text", "kind", "minutes", "message"),
    [
        ("remind me in 20 minutes to call mom", "set", 20, "call mom"),
        ("Remind me to buy milk in 2 hours", "set", 120, "buy milk"),
        ("remind me in a day about rent", "set", 1440, "rent"),
        ("my reminders", "list", 0, ""),
        ("cancel reminder 2", "cancel", 0, ""),
    ],
)
def test_parse_command(text, kind, minutes, message) -> None:
    command = parse_command(text)
    assert command is not None and command.kind == kind
    assert command.minutes == minutes and command.message == message


def test_set_list_cancel() -> None:
    store = ReminderStore()
    store.add(USER, "a", utcnow() + timedelta(minutes=5))
    store.add(USER, "b", utcnow() + timedelta(minutes=10))
    assert [v.message for v in store.pending_for(USER)] == ["a", "b"]
    assert store.cancel(USER, 2).message == "b"
    assert store.cancel("14155550199", 1) is None
    assert [v.message for v in store.pending_for(USER)] == ["a"]


def test_scheduler_sends_each_reminder_exactly_once_in_the_users_language() -> None:
    store = ReminderStore()
    view = store.add(USER, "llamar a mamá", utcnow() + timedelta(minutes=1), "es")
    outbox = MockWhatsApp()
    scheduler = ReminderScheduler(store, outbox, poll_s=0.01)
    later = utcnow() + timedelta(minutes=2)
    assert asyncio.run(scheduler.run_once(later)) == 1
    assert asyncio.run(scheduler.run_once(later)) == 0
    assert outbox.texts_to(USER) == ["⏰ Recordatorio: llamar a mamá"]
    assert store.claim(view.id) is False  # already sent


def test_pending_reminders_survive_a_restart(tmp_path) -> None:
    url = f"sqlite:///{tmp_path / 'r.db'}"
    ReminderStore(make_engine(url)).add(USER, "stretch", utcnow() + timedelta(minutes=1))
    restarted = ReminderStore(make_engine(url))
    outbox = MockWhatsApp()
    sent = asyncio.run(
        ReminderScheduler(restarted, outbox).run_once(utcnow() + timedelta(minutes=2))
    )
    assert sent == 1 and outbox.texts_to(USER) == ["⏰ Reminder: stretch"]
