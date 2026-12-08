"""Reply language: English, Spanish or Hindi, chosen per user and kept on the session.

The user switches by saying so ("habla español", "Hindi mein baat karo", "speak
English"). :func:`detect_switch` spots those phrases without a model call, so
switching works with the assistant off. The assistant can also switch with its
``set_language`` tool when the request is phrased some other way.

Once set, the language is used for:

- the assistant's replies (an instruction in its system prompt);
- the gateway's fixed messages, which :class:`LocalizingSender` translates on
  the way out for every recipient whose session has a language;
- reminders (``reminders.py``) and voice-note transcription (Deepgram is told
  the language instead of guessing it).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import messages
from session import SESSIONS

ENGLISH, SPANISH, HINDI = "en", "es", "hi"
LANGUAGE_NAMES = {ENGLISH: "English", SPANISH: "Spanish", HINDI: "Hindi"}
SUPPORTED_LANGUAGES = tuple(LANGUAGE_NAMES)
DEFAULT_LANGUAGE = ENGLISH

# A message this short that matches a switch phrase is only a switch request.
MAX_SWITCH_ONLY_WORDS = 8


def _plain(text: str) -> str:
    """Lower case, accents stripped (español -> espanol), punctuation dropped."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^\w\s]", " ", ascii_ish).split())


_VERB = r"(speak|talk|reply|respond|answer|write|switch|change)"
_TO_ME = r"( to me| with me| back)?( (in|to))?"


def _switch(names: str, native: str) -> re.Pattern[str]:
    """``speak <name>``-style requests, native phrasings, or a message that is only the name."""
    return re.compile(
        rf"\b{_VERB}{_TO_ME} ({names})\b|{native}|^((in|en) )?({names})( please| por favor)?$"
    )


_SWITCH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        SPANISH,
        _switch(
            "spanish|espanol|castellano",
            r"\b(habla(me|r)?|hablemos|responde(me)?|contesta(me)?|escribe(me)?)( en)? "
            r"(espanol|castellano)\b",
        ),
    ),
    (
        HINDI,
        _switch("hindi", r"\bhindi (mein|me|main|mai) (baat|bol|likh|jawab)|हिंदी में|हिन्दी में"),
    ),
    (
        ENGLISH,
        _switch(
            "english|ingles",
            r"\benglish (mein|me|main) (baat|bol|likh|jawab)|\b(habla(me)?|responde(me)?)( en)? "
            r"ingles\b",
        ),
    ),
)


@dataclass(frozen=True)
class LanguageSwitch:
    language: str
    # True when the message asked for nothing but the switch, so it gets a short ack.
    switch_only: bool


def detect_switch(text: str) -> LanguageSwitch | None:
    """The language the user asked to switch to in ``text``, if any."""
    plain = _plain(text)
    raw = text.lower()
    for language, pattern in _SWITCH_PATTERNS:
        if pattern.search(plain) or pattern.search(raw):
            return LanguageSwitch(language, len(plain.split()) <= MAX_SWITCH_ONLY_WORDS)
    return None


def language_of(user_phone: str) -> str:
    """The user's reply language (English until they pick another)."""
    session = SESSIONS.get(user_phone)
    return (session.language if session is not None else None) or DEFAULT_LANGUAGE


def chosen_language(user_phone: str) -> str | None:
    """The language the user explicitly picked, or None (lets the STT detect it)."""
    session = SESSIONS.get(user_phone)
    return session.language if session is not None else None


def reply_instruction(language: str) -> str:
    """The system-prompt line that makes the assistant answer in ``language``."""
    if language == DEFAULT_LANGUAGE:
        return ""
    name = LANGUAGE_NAMES[language]
    script = " in Devanagari script" if language == HINDI else ""
    return (
        f"LANGUAGE\n- The user chose {name}. Write every reply entirely in {name}{script}, "
        "including lists and questions. Keep business names and addresses as Google gives them.\n"
    )


# --- fixed messages ---------------------------------------------------------------

LANGUAGE_SWITCHED = {
    ENGLISH: "👍 Okay, I'll reply in English from now on.",
    SPANISH: "👍 De acuerdo, a partir de ahora te responderé en español.",
    HINDI: "👍 ठीक है, अब से मैं आपको हिंदी में जवाब दूँगी।",
}

TRANSLATIONS: dict[str, dict[str, str]] = {
    messages.CLARIFY: {
        SPANISH: (
            "Lo siento, no pude leer ese mensaje. Puedo trabajar con texto y notas de voz. "
            "Dime a quién llamar, su número y qué necesitas."
        ),
        HINDI: (
            "माफ़ कीजिए, मैं वह संदेश नहीं पढ़ पाई। मैं टेक्स्ट और वॉइस नोट समझ सकती हूँ। "
            "बताइए किसे कॉल करना है, उनका नंबर और आपको क्या चाहिए।"
        ),
    },
    messages.VOICE_NOTE_UNREADABLE: {
        SPANISH: (
            "🎙️ Recibí tu nota de voz pero no logré entenderla. ¿Puedes enviarla de nuevo "
            "o escribir tu mensaje?"
        ),
        HINDI: (
            "🎙️ आपका वॉइस नोट मिला, लेकिन मैं उसे समझ नहीं पाई। क्या आप उसे दोबारा भेज सकते हैं "
            "या अपना संदेश लिख सकते हैं?"
        ),
    },
    messages.CALLING_NOW: {
        SPANISH: "📞 Llamando ahora. Te escribiré cuando termine.",
        HINDI: "📞 अभी कॉल कर रही हूँ। हो जाने पर आपको संदेश भेजूँगी।",
    },
    messages.DECLINED: {
        SPANISH: "De acuerdo, no llamaré. Envíame otra cosa cuando quieras.",
        HINDI: "ठीक है, मैं कॉल नहीं करूँगी। जब चाहें कुछ और भेजिए।",
    },
    messages.CALL_NOT_STARTED: {
        SPANISH: "Lo siento, no pude iniciar esa llamada. No se hizo nada; inténtalo más tarde.",
        HINDI: "माफ़ कीजिए, मैं वह कॉल शुरू नहीं कर पाई। कुछ नहीं हुआ; बाद में फिर कोशिश करें।",
    },
    messages.ASSISTANT_UNAVAILABLE: {
        SPANISH: "Lo siento, no pude resolverlo ahora. Inténtalo de nuevo en un momento.",
        HINDI: "माफ़ कीजिए, अभी मैं यह नहीं कर पाई। कृपया थोड़ी देर में फिर कोशिश करें।",
    },
    messages.CALL_FAILED: {
        SPANISH: (
            "⚠️ Algo falló de mi lado y la llamada no se realizó. No se hizo nada. "
            "Inténtalo más tarde."
        ),
        HINDI: "⚠️ मेरी तरफ़ से कुछ गड़बड़ हुई और कॉल नहीं लगी। कुछ नहीं हुआ। बाद में कोशिश करें।",
    },
}


def localize(text: str, language: str) -> str:
    """``text`` in ``language`` when it is one of the fixed messages; otherwise unchanged."""
    if language == DEFAULT_LANGUAGE:
        return text
    return TRANSLATIONS.get(text, {}).get(language, text)


class LocalizingSender:
    """Wraps a WhatsApp sender and translates fixed messages into each user's language.

    Everything else (download_media, outbox, ...) is passed through to the wrapped sender.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def send_text(self, to: str, body: str) -> None:
        await self.inner.send_text(to, localize(body, language_of(to)))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)
