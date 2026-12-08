"""Voice notes: download the audio, transcribe it, and hand the text to the normal path.

A WhatsApp voice note arrives as an ``audio`` message carrying a media id. The
gateway downloads the bytes through the WhatsApp client (``download_media``),
transcribes them with a :class:`SpeechTranscriber`, and from then on treats the
transcript exactly like a typed message: confirmation replies, the rule-based
intake and the assistant all see plain text.

Anything that goes wrong (download error, oversized file, empty or failed
transcription) returns ``None`` and the user is asked to resend or type it.

:class:`DeepgramTranscriber` uses Deepgram's pre-recorded endpoint when
``DEEPGRAM_API_KEY`` is set; otherwise :class:`MockTranscriber` is used, which
knows no audio and so always reports "unreadable" unless a test scripts it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

import httpx
from vendors.factory import VoiceVendorConfig
from whatsapp import MediaDownloader, WhatsAppError

logger = logging.getLogger("siyona.gateway.voice_notes")

# WhatsApp caps audio at 16 MB; anything bigger is refused before transcription.
MAX_VOICE_NOTE_BYTES = 16 * 1024 * 1024
MAX_TRANSCRIPT_CHARS = 2000
DEEPGRAM_LISTEN_URL = "https://api.deepgram.com/v1/listen"


class TranscriptionError(RuntimeError):
    pass


class SpeechTranscriber(Protocol):
    async def transcribe(self, audio: bytes, mime_type: str, language: str | None = None) -> str:
        """Return the transcript ("" if nothing was said). Raise TranscriptionError on failure."""
        ...


class DeepgramTranscriber:
    """Deepgram pre-recorded transcription over HTTP."""

    def __init__(
        self, api_key: str, model: str = "nova-3", http: httpx.AsyncClient | None = None
    ) -> None:
        self._key = api_key
        self._model = model
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))

    async def transcribe(self, audio: bytes, mime_type: str, language: str | None = None) -> str:
        params = {"model": self._model, "smart_format": "true", "punctuate": "true"}
        if language:
            params["language"] = language
        else:
            params["detect_language"] = "true"
        headers = {"Authorization": f"Token {self._key}", "Content-Type": mime_type}
        try:
            response = await self._http.post(
                DEEPGRAM_LISTEN_URL, params=params, content=audio, headers=headers
            )
        except httpx.HTTPError as exc:
            raise TranscriptionError(f"Deepgram request failed: {exc}") from exc
        if response.status_code >= 400:
            raise TranscriptionError(f"Deepgram returned {response.status_code}")
        try:
            channel = response.json()["results"]["channels"][0]
            transcript = channel["alternatives"][0].get("transcript") or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise TranscriptionError("unexpected Deepgram response") from exc
        return str(transcript).strip()


@dataclass
class MockTranscriber:
    """Returns scripted transcripts keyed by the audio bytes. Unknown audio -> ""."""

    transcripts: dict[bytes, str] = field(default_factory=dict)
    # (bytes, mime_type, language) for each request, so tests can assert on them.
    requests: list[tuple[bytes, str, str | None]] = field(default_factory=list)

    async def transcribe(self, audio: bytes, mime_type: str, language: str | None = None) -> str:
        self.requests.append((audio, mime_type, language))
        return self.transcripts.get(audio, "")


def build_transcriber(config: VoiceVendorConfig | None = None) -> SpeechTranscriber:
    config = config or VoiceVendorConfig.from_env()
    if config.deepgram_api_key:
        return DeepgramTranscriber(config.deepgram_api_key, model=config.stt_model)
    logger.info("DEEPGRAM_API_KEY not set; voice notes use MockTranscriber")
    return MockTranscriber()


async def transcribe_voice_note(
    downloader: MediaDownloader,
    transcriber: SpeechTranscriber,
    media_id: str,
    language: str | None = None,
) -> str | None:
    """The voice note's text, or None if it couldn't be downloaded or understood."""
    try:
        media = await downloader.download_media(media_id)
    except WhatsAppError as exc:
        logger.warning("voice note download failed: %s", exc)
        return None
    if not media.content:
        logger.warning("voice note was empty")
        return None
    if len(media.content) > MAX_VOICE_NOTE_BYTES:
        logger.warning("voice note too large (%d bytes)", len(media.content))
        return None
    try:
        text = await transcriber.transcribe(media.content, media.mime_type, language)
    except TranscriptionError as exc:
        logger.warning("voice note transcription failed: %s", exc)
        return None
    text = " ".join(text.split())[:MAX_TRANSCRIPT_CHARS]
    if not text:
        logger.info("voice note transcription was empty")
        return None
    logger.info("voice note transcribed (%d chars)", len(text))
    return text
