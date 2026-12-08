"""[S3-2] Language switching between English, Spanish and Hindi, kept per session."""

from __future__ import annotations

import asyncio

import messages
import pytest
import session
import webhook
from assistant import Assistant
from assistant_tools import ToolContext, set_language
from confirmation import Reply, parse_reply
from dispatcher import CallDispatcher
from fakes import ScriptedModel, call, say, whatsapp_envelope
from fastapi.testclient import TestClient
from language import (
    LANGUAGE_SWITCHED,
    LocalizingSender,
    detect_switch,
    language_of,
    localize,
)
from maps import MockMaps
from telephony import MockTelephony
from tools import ToolError
from voice_notes import MockTranscriber
from webhook import SIGNATURE_HEADER, compute_signature, create_app
from whatsapp import Media, MockWhatsApp

SECRET = "dev-secret-not-for-production"
USER = "14155550124"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHATSAPP_APP_SECRET", SECRET)
    webhook.TASK_STORE.clear()
    session.SESSIONS.clear()
    yield
    session.SESSIONS.clear()
    webhook.TASK_STORE.clear()


def _post(client: TestClient, body: bytes):
    headers = {
        "Content-Type": "application/json",
        SIGNATURE_HEADER: compute_signature(body, SECRET),
    }
    return client.post("/webhook/whatsapp", content=body, headers=headers)


def _client(outbox: MockWhatsApp, assistant=None, transcriber=None) -> TestClient:
    return TestClient(
        create_app(
            whatsapp=outbox,
            dialer=CallDispatcher(MockTelephony(), "k"),
            assistant=assistant,
            transcriber=transcriber or MockTranscriber(),
        )
    )


@pytest.mark.parametrize(
    ("text", "language"),
    [
        ("habla español", "es"),
        ("Habla en español por favor", "es"),
        ("Hindi mein baat karo", "hi"),
        ("हिंदी में बात करो", "hi"),
        ("speak English", "en"),
        ("switch to english please", "en"),
        ("Can you speak to me in Spanish?", "es"),
        ("reply in hindi", "hi"),
    ],
)
def test_switch_phrases_are_detected(text: str, language: str) -> None:
    switch = detect_switch(text)
    assert switch is not None and switch.language == language
    assert switch.switch_only


@pytest.mark.parametrize(
    "text",
    ["find a spanish restaurant", "find a clinic where someone speaks hindi", "English muffins"],
)
def test_ordinary_messages_do_not_switch(text: str) -> None:
    assert detect_switch(text) is None


def test_switch_with_a_request_is_not_switch_only() -> None:
    switch = detect_switch("háblame en español y busca una farmacia cerca de mi casa")
    assert switch is not None and switch.language == "es" and not switch.switch_only


def test_switching_is_stored_per_session_and_acknowledged_in_the_new_language() -> None:
    outbox = MockWhatsApp()
    client = _client(outbox)

    response = _post(client, whatsapp_envelope(USER, "habla español"))
    assert response.json()["status"] == "reply_handled"
    assert session.session_for(USER).language == "es"
    assert outbox.texts_to(USER) == [LANGUAGE_SWITCHED["es"]]

    _post(client, whatsapp_envelope(USER, "Hindi mein baat karo"))
    assert language_of(USER) == "hi"
    _post(client, whatsapp_envelope(USER, "speak English"))
    assert language_of(USER) == "en"
    assert outbox.texts_to(USER)[-1] == LANGUAGE_SWITCHED["en"]
    # Other users are unaffected.
    assert language_of("14155550199") == "en"


def test_fixed_messages_go_out_in_the_users_language() -> None:
    outbox = MockWhatsApp()
    client = _client(outbox)
    _post(client, whatsapp_envelope(USER, "habla español"))
    # A non-text message gets the clarification prompt, now in Spanish.
    envelope = (
        b'{"entry":[{"changes":[{"value":{"messages":[{"from":"%s","type":"image"}]}}]}]}'
        % (USER.encode())
    )
    _post(client, envelope)
    assert outbox.texts_to(USER)[-1] == localize(messages.CLARIFY, "es")
    assert outbox.texts_to(USER)[-1] != messages.CLARIFY


def test_spanish_yes_confirms_and_calling_now_is_translated() -> None:
    outbox = MockWhatsApp()
    client = _client(outbox)
    _post(client, whatsapp_envelope(USER, "habla español"))
    _post(client, whatsapp_envelope(USER, "Llama al +1 415 555 0123 para reservar una mesa"))
    response = _post(client, whatsapp_envelope(USER, "Sí"))
    assert response.json()["status"] == "reply_handled"
    assert outbox.texts_to(USER)[-1] == localize(messages.CALLING_NOW, "es")


@pytest.mark.parametrize(
    ("text", "reply"),
    [
        ("sí", Reply.YES),
        ("Haan", Reply.YES),
        ("हाँ", Reply.YES),
        ("nahi", Reply.NO),
        ("नहीं", Reply.NO),
    ],
)
def test_spanish_and_hindi_yes_no(text: str, reply: Reply) -> None:
    assert parse_reply(text) is reply


def test_assistant_replies_in_the_chosen_language() -> None:
    outbox = MockWhatsApp()
    model = ScriptedModel([say("Claro, ¿qué necesitas?")])
    client = _client(outbox, Assistant(model, MockMaps()))
    _post(client, whatsapp_envelope(USER, "habla español"))
    _post(client, whatsapp_envelope(USER, "busca una farmacia"))

    system = model.requests[0][0]["content"]
    assert "Write every reply entirely in Spanish" in system


def test_switch_with_a_request_sets_language_and_still_answers() -> None:
    outbox = MockWhatsApp()
    model = ScriptedModel([say("Claro.")])
    client = _client(outbox, Assistant(model, MockMaps()))
    _post(
        client, whatsapp_envelope(USER, "háblame en español y busca una farmacia cerca de mi casa")
    )
    assert language_of(USER) == "es"
    assert outbox.texts_to(USER) == ["Claro."]
    assert "Spanish" in model.requests[0][0]["content"]


def test_set_language_tool() -> None:
    ctx = ToolContext(session.session_for(USER), MockMaps())
    assert asyncio.run(set_language(ctx, "hi"))["status"] == "saved"
    assert session.session_for(USER).language == "hi"
    with pytest.raises(ToolError):
        asyncio.run(set_language(ctx, "fr"))


def test_assistant_can_switch_with_its_tool() -> None:
    outbox = MockWhatsApp()
    model = ScriptedModel([[call("set_language", language="hi")], say("ठीक है।")])
    client = _client(outbox, Assistant(model, MockMaps()))
    _post(client, whatsapp_envelope(USER, "can we talk in my mother tongue, hindi?"))
    assert language_of(USER) == "hi"


def test_voice_notes_are_transcribed_in_the_chosen_language() -> None:
    outbox = MockWhatsApp(media={"m": Media(b"a", "audio/ogg")})
    transcriber = MockTranscriber({b"a": "hola"})
    client = _client(outbox, transcriber=transcriber)
    _post(client, whatsapp_envelope(USER, "habla español"))
    body = (
        b'{"entry":[{"changes":[{"value":{"messages":[{"from":"%s","type":"audio",'
        b'"audio":{"id":"m","mime_type":"audio/ogg"}}]}}]}]}' % USER.encode()
    )
    _post(client, body)
    assert transcriber.requests[-1][2] == "es"


def test_localizing_sender_passes_unknown_text_and_attributes_through() -> None:
    inner = MockWhatsApp()
    sender = LocalizingSender(inner)
    session.session_for(USER).language = "hi"
    asyncio.run(sender.send_text(USER, "free text"))
    asyncio.run(sender.send_text(USER, messages.DECLINED))
    assert inner.texts_to(USER) == ["free text", localize(messages.DECLINED, "hi")]
    assert sender.outbox is inner.outbox
