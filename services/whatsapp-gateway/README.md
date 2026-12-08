# whatsapp-gateway

Inbound WhatsApp handling and per-user session state.

- `webhook.py` — `POST /webhook/whatsapp` verifies the `X-Hub-Signature-256`
  HMAC over the raw body, parses the Cloud API envelope, and creates a Task
  stub with the raw text and sender. Bad or missing signature → `403`, nothing
  written. A message we can't act on → error logged and a clarification prompt
  sent to the sender. Status callbacks → `200 ignored`.
- `voice_notes.py` — WhatsApp voice notes: the audio is downloaded
  (`download_media`), transcribed by a `SpeechTranscriber` (`DeepgramTranscriber`
  with `DEEPGRAM_API_KEY`, otherwise `MockTranscriber`), and the transcript takes
  the same path as typed text. Unreadable audio → "please resend or type it".
- `language.py` — reply language (English / Spanish / Hindi) per session.
  "habla español", "Hindi mein baat karo", "speak English" switch it; the
  assistant's `set_language` tool covers other phrasings. `LocalizingSender`
  translates the fixed messages; the assistant is told to reply in the language.
- `whatsapp.py` — outbound sender. `CloudApiClient` when
  `WHATSAPP_ACCESS_TOKEN` is set, otherwise `MockWhatsApp` (records, never sends).
- `confirmation.py` — the confirmation gate. Every new task gets a who / what /
  when summary; YES → `in_progress` and the call is dialled, NO or timeout →
  `cancelled` with no call.
- `intake.py` / `phone.py` — rule-based parsing of the instruction; numbers come
  only from the user's text (libphonenumber).
- `tasks.py` — the in-memory task store.
- `assistant.py` — the WhatsApp assistant: a tool-calling model loop for
  messages without a phone number. On when `OPENAI_API_KEY` is set.
- `assistant_tools.py` — the assistant's tools (`set_user_location`,
  `google_places`, `place_details`, `create_call_request`, `get_directions`),
  same schema contract as `voice-agent/tools.py`.
- `POST /calls/report` (in `webhook.py`) — the voice agent's signed
  end-of-call report; the user gets the summary and the transcript.
- `maps.py` — Google Maps boundary: `GoogleMaps` with `GOOGLE_MAPS_API_KEY`,
  otherwise `MockMaps`.
- `session.py` — per-user saved address, last Places results, the place being
  discussed, and history.
- `messages.py` — every user-facing message text in one place.

```bash
uvicorn webhook:app --app-dir services/whatsapp-gateway --reload
```

The task store is an in-process dict for now; R2 replaces it with Redis for
session state plus a write-through to the API service.
