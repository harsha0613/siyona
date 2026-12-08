"""[S3-1] WhatsApp voice notes: download, transcribe, then the same path as text."""

from __future__ import annotations

import asyncio
import json

import httpx
import messages
import pytest
import session
import webhook
from dispatcher import CallDispatcher
from fakes import ScriptedModel, call, say
from fastapi.testclient import TestClient
from maps import MockMaps
from telephony import MockTelephony
from vendors.factory import VoiceVendorConfig
from voice_notes import (
    MAX_VOICE_NOTE_BYTES,
    DeepgramTranscriber,
    MockTranscriber,
    TranscriptionError,
    build_transcriber,
    transcribe_voice_note,
)
from webhook import SIGNATURE_HEADER, compute_signature, create_app, parse_messages
from whatsapp import CloudApiClient, Media, MockWhatsApp, WhatsAppConfig, WhatsAppError

SECRET = "dev-secret-not-for-production"
USER = "14155550123"
AUDIO = b"OggS-fake-voice-note"


def _audio_envelope(media_id: str = "media-1", mime: str = "audio/ogg; codecs=opus") -> bytes:
    message = {
        "from": USER,
        "id": "wamid.V",
        "type": "audio",
        "audio": {"id": media_id, "mime_type": mime, "voice": True},
    }
    return json.dumps({"entry": [{"changes": [{"value": {"messages": [message]}}]}]}).encode()


def _post(client: TestClient, body: bytes):
    headers = {
        "Content-Type": "application/json",
        SIGNATURE_HEADER: compute_signature(body, SECRET),
    }
    return client.post("/webhook/whatsapp", content=body, headers=headers)


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHATSAPP_APP_SECRET", SECRET)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    webhook.TASK_STORE.clear()
    session.SESSIONS.clear()
    yield
    webhook.TASK_STORE.clear()
    session.SESSIONS.clear()


def _app(outbox: MockWhatsApp, transcriber: MockTranscriber, assistant=None) -> TestClient:
    return TestClient(
        create_app(
            whatsapp=outbox,
            dialer=CallDispatcher(MockTelephony(), "k"),
            transcriber=transcriber,
            assistant=assistant,
        )
    )


# --- parsing --------------------------------------------------------------------


def test_audio_message_is_parsed_with_its_media_id() -> None:
    [message] = parse_messages(json.loads(_audio_envelope()))
    assert message.error is None
    assert message.audio_id == "media-1"
    assert message.audio_mime == "audio/ogg; codecs=opus"
    assert message.text is None


def test_audio_message_without_media_id_is_an_error() -> None:
    envelope = {
        "entry": [{"changes": [{"value": {"messages": [{"from": USER, "type": "audio"}]}}]}]
    }
    [message] = parse_messages(envelope)
    assert message.error == "audio message has no media id"


# --- end to end through the webhook --------------------------------------------


def test_voice_note_with_a_number_creates_a_task_like_typed_text() -> None:
    outbox = MockWhatsApp(media={"media-1": Media(AUDIO, "audio/ogg")})
    transcriber = MockTranscriber(
        {AUDIO: "Call Bella Vista at +1 415 555 0123 and book a table for four at 7pm"}
    )
    response = _post(_app(outbox, transcriber), _audio_envelope())

    body = response.json()
    assert response.status_code == 200
    assert body["status"] == "accepted"
    assert body["transcribed"] == 1
    [task] = webhook.TASK_STORE.values()
    assert task.instruction.startswith("Call Bella Vista")
    assert task.user_phone == USER
    # The confirmation gate asked for YES, exactly as for a typed message.
    assert any("Reply YES" in text for text in outbox.texts_to(USER))
    assert transcriber.requests == [(AUDIO, "audio/ogg", None)]


def test_voice_note_reply_yes_confirms_a_pending_call() -> None:
    outbox = MockWhatsApp(
        media={"m-task": Media(b"task", "audio/ogg"), "m-yes": Media(b"yes", "audio/ogg")}
    )
    transcriber = MockTranscriber(
        {b"task": "Call the dentist on +1 415 555 0123 to move my appointment", b"yes": "Yes."}
    )
    client = _app(outbox, transcriber)
    _post(client, _audio_envelope("m-task"))
    response = _post(client, _audio_envelope("m-yes"))

    assert response.json()["status"] == "reply_handled"
    assert any(text == messages.CALLING_NOW for text in outbox.texts_to(USER))


def test_voice_note_goes_to_the_assistant_when_it_has_no_number() -> None:
    outbox = MockWhatsApp(media={"media-1": Media(AUDIO, "audio/ogg")})
    transcriber = MockTranscriber({AUDIO: "I live at 950 Main St, Worcester"})
    model = ScriptedModel(
        [
            [call("set_user_location", address="950 Main St, Worcester")],
            say("Saved. What should I find for you?"),
        ]
    )
    from assistant import Assistant

    client = _app(outbox, transcriber, Assistant(model, MockMaps()))
    response = _post(client, _audio_envelope())

    assert response.json()["status"] == "assistant_replied"
    # The model saw the transcript as the user's message.
    assert model.requests[0][-1] == {
        "role": "user",
        "content": "I live at 950 Main St, Worcester",
    }
    assert outbox.texts_to(USER) == ["Saved. What should I find for you?"]
    assert session.session_for(USER).location == "950 Main St, Worcester"


@pytest.mark.parametrize(
    ("media", "transcripts"),
    [
        pytest.param({}, {}, id="download-fails"),
        pytest.param({"media-1": Media(AUDIO, "audio/ogg")}, {}, id="nothing-understood"),
        pytest.param({"media-1": Media(b"", "audio/ogg")}, {}, id="empty-file"),
    ],
)
def test_unreadable_voice_note_asks_to_resend_or_type(media, transcripts) -> None:
    outbox = MockWhatsApp(media=media)
    response = _post(_app(outbox, MockTranscriber(transcripts)), _audio_envelope())

    body = response.json()
    assert body["status"] == "clarification_requested"
    assert body["clarified"] == 1
    assert outbox.texts_to(USER) == [messages.VOICE_NOTE_UNREADABLE]
    assert not webhook.TASK_STORE


# --- transcribe_voice_note --------------------------------------------------------


class _FailingTranscriber:
    async def transcribe(self, audio, mime_type, language=None):
        raise TranscriptionError("boom")


def test_transcription_error_and_oversized_audio_return_none() -> None:
    small = MockWhatsApp(media={"m": Media(AUDIO, "audio/ogg")})
    assert asyncio.run(transcribe_voice_note(small, _FailingTranscriber(), "m")) is None

    huge = MockWhatsApp(media={"m": Media(b"x" * (MAX_VOICE_NOTE_BYTES + 1), "audio/ogg")})
    transcriber = MockTranscriber()
    assert asyncio.run(transcribe_voice_note(huge, transcriber, "m")) is None
    assert transcriber.requests == []  # never sent to the STT


def test_transcript_whitespace_is_collapsed_and_language_passed_through() -> None:
    outbox = MockWhatsApp(media={"m": Media(AUDIO, "audio/ogg")})
    transcriber = MockTranscriber({AUDIO: "  find   a pharmacy \n near me "})
    text = asyncio.run(transcribe_voice_note(outbox, transcriber, "m", "es"))
    assert text == "find a pharmacy near me"
    assert transcriber.requests[0][2] == "es"


# --- vendors (HTTP mocked) ----------------------------------------------------------


def test_deepgram_transcriber_posts_audio_and_parses_transcript() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = {"results": {"channels": [{"alternatives": [{"transcript": "hello there"}]}]}}
        return httpx.Response(200, json=body)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    stt = DeepgramTranscriber("test-deepgram-key", http=http)
    assert asyncio.run(stt.transcribe(AUDIO, "audio/ogg", "hi")) == "hello there"
    assert seen[0].headers["Authorization"] == "Token test-deepgram-key"
    assert seen[0].headers["Content-Type"] == "audio/ogg"
    assert seen[0].url.params["language"] == "hi"
    assert seen[0].content == AUDIO

    # No language: Deepgram detects it.
    asyncio.run(stt.transcribe(AUDIO, "audio/ogg"))
    assert seen[1].url.params["detect_language"] == "true"


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500, text="nope"), httpx.Response(200, json={"results": {}})],
)
def test_deepgram_errors_raise_transcription_error(response) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response))
    with pytest.raises(TranscriptionError):
        asyncio.run(DeepgramTranscriber("k", http=http).transcribe(AUDIO, "audio/ogg"))


def test_cloud_api_downloads_media_in_two_hops_with_the_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "graph.facebook.com":
            return httpx.Response(
                200, json={"url": "https://lookaside.example.net/m1", "mime_type": "audio/ogg"}
            )
        return httpx.Response(200, content=AUDIO, headers={"content-type": "audio/ogg"})

    client = CloudApiClient(
        WhatsAppConfig(access_token="test-token", phone_number_id="1"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    media = asyncio.run(client.download_media("m1"))
    assert media == Media(AUDIO, "audio/ogg")
    assert seen[0].url.path.endswith("/m1")
    assert all(r.headers["Authorization"] == "Bearer test-token" for r in seen)


def test_cloud_api_media_errors_raise() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    client = CloudApiClient(WhatsAppConfig(access_token="t", phone_number_id="1"), http=http)
    with pytest.raises(WhatsAppError):
        asyncio.run(client.download_media("missing"))


def test_build_transcriber_uses_mock_without_a_key() -> None:
    assert isinstance(build_transcriber(VoiceVendorConfig()), MockTranscriber)
    assert isinstance(
        build_transcriber(VoiceVendorConfig(deepgram_api_key="k")), DeepgramTranscriber
    )
