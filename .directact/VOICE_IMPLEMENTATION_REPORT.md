# Direct Act — AI voice implementation report (2026-12-07)

Status: **implemented and browser-tested**. Commits: `9949da8` (voice), plus the follow-up commit with quota handling,
segment fixes and the app UI work. Local only, nothing pushed. `.env` untouched.

## Root cause of the "speaker icon does nothing"
There was no per-message speaker at all. The speaker icon in the workspace header was only a mute toggle for the
browser's built-in `speechSynthesis`, which read Human-in-the-Loop requests; assistant replies had no voice control
and nothing used an AI voice. Nothing to "fix" in a click handler: the whole pipeline was missing.

## Architecture
```
SpeakerButton (React) → lib/speech.js (one player, segments, states)
  → POST /api/v1/voice/speech {source: message|intervention|text, id, segment}   (cookie + CSRF, rate-limited 40/min)
  → owner check (message's session belongs to caller / intervention addressed to caller)
  → speech_text() (no Markdown, code, raw HTML, full URLs, emoji) → language detection → segments()
  → GeminiSpeech (Interactions API, x-goog-api-key on the server) → WAV validation (RIFF, 8–48 kHz, ≥0.2 s)
  → audio/wav, Cache-Control: no-store  → blob: URL → <audio> → revoked after playback
```
- Provider: Gemini API speech generation, `gemini-3.8-flash-tts`, fallback `gemini-3.8-flash-lite-tts`
  (`TTS_MODEL`, `TTS_FALLBACK_MODEL`, `TTS_VOICE`, `TTS_ENABLED` in backend/.env; defaults in config.py).
  Same `GEMINI_API_KEY`; no Google Cloud TTS project or new credential needed.
- Output: WAV, 24 kHz, mono, 16-bit PCM (played natively by every browser; no conversion).
- Long messages: first segment ≤ ~320 chars, then ≤ 900 (large because the free tier allows ~10 requests per model per day; `TTS_SEGMENT_CHARS` / `TTS_FIRST_SEGMENT_CHARS`); a short opening ("नमस्कार!") is never alone;
  over-long sentences are split evenly at commas/spaces; nothing is silently dropped (messages over 12,000 chars end
  with a spoken note that the rest is on screen). The next segment is prefetched while one plays.
- Cache: per user, in memory only, 15 min / 40 MB; identical concurrent requests share one provider call.
  Audio is never written to disk or the database.
- Voice identity: an original "Direct Act" delivery — prebuilt voice + style "clear, calm and warm; measured,
  well-paced delivery like a professional Indian public-address announcement; friendly and confident, never
  dramatic" + per-language pronunciation hint. No real announcer, recording or person is cloned or imitated.
- Language: Marathi / Hindi (both Devanagari, told apart by common words, ळ and ॲ) / Indian English / other.
  The text is never translated for speech; the model reads the language it is given. Code-mixed Marathi–English
  is sent as one text (the model handles the switch; judged natural in the A/B check).

## Default voice selection
Gemini-judged A/B listening comparison (same sentences, both clip orders to cancel position bias) between
Erinome and Sulafat on mr-IN, hi-IN, en-IN and code-mixed text with `gemini-3.8-flash-tts`:
Erinome won Marathi in both orders; Sulafat won code-mixed in both orders; Hindi and English flipped with order (tie).
Default: **Erinome** (Marathi pronunciation was the brief's explicit concern). Samples for a human listen:
Voice samples can be generated locally. **A human listening check is still recommended**; change `TTS_VOICE` or the
per-user Voice setting if the team prefers another voice.

## UI
- Speaker on every assistant reply and on every request card. States: idle, generating (spinner, click cancels),
  playing (live waveform + Pause), paused (Resume), stopped, completed (Replay), error (message + retry by clicking),
  blocked (browser refused autoplay → "Play voice"). Separate Stop button. Status line: "AI voice · Marathi · 1/3".
- One clip at a time app-wide; starting another stops the previous one.
- Settings → Voice: voice output on/off, announce requests, voice, language (auto/mr-IN/hi-IN/en-IN), speed,
  volume, samples in English/मराठी/हिन्दी, browser fallback on/off, privacy note. Stored per user
  (`voice_preferences` table) and cached locally.
- Human-in-the-Loop: when "Announce requests" is on, each new request is spoken with the AI voice (the request's
  `speak_text`, i.e. the same words as the card, condensed). Text always stays on screen.
- Fallback: only when the AI voice fails, only if allowed, labelled "Browser voice (AI voice unavailable)". If the
  browser has no voice for the language (e.g. Marathi on many Windows PCs) an honest error is shown instead of
  mispronounced speech.
- CSP: `media-src 'self' blob:` added (build meta tag and backend SPA header); without it the audio would be blocked.

## Billing / quota (needs the team's decision)
The key is on the Gemini **free tier: 10 TTS requests per day per model** (error text from Google, 2026-12-07).
This is enough to try the feature, not to use it. Once used up, the server recognises the daily limit, stops
calling the provider until it resets (no wasted waits), and the UI shows the reason / uses the labelled browser
voice. Enabling billing on the Gemini API project removes the limit: Gemini 3.8 Flash TTS is $0.50 / 1M input and
$9.00 / 1M audio tokens until 2026-12-31, then $1.00 / $18.00 (25 audio tokens per second → ~US$0.0023 per 10 s
clip now). No billing was enabled.

## Tests actually run
- backend/tests/test_voice.py: 18 passed (speech text, language detection incl. code-mixed, segmentation,
  WAV validation, cache + request sharing + per-user isolation, exact-message selection, other users' messages and
  user messages refused, intervention ownership, honest 503 with Retry-After, preferences per user, rate limit,
  daily-quota recognition) + 4 live (DIRECTACT_LIVE_AI=1: real Marathi, Hindi, English, code-mixed audio: 24 kHz mono,
  >1 s) — passed.
- frontend speech.test.js: 8 passed (markup stripping, language, segment playback + prefetch without duplicates,
  pause/resume/stop, second message stops the first, blocked autoplay → Play voice, labelled browser fallback,
  honest error, unsaved reply read from its text).
- Real Chrome, production build served by the backend (temp DB, port 8011): clicked the speaker on a genuine
  Marathi Gemini reply → `/voice/speech` 200 audio/wav mr-IN → `<audio>` playing (currentTime advancing) →
  Pause holds position → Resume advances → Stop → Replay (served from cache) → all segments ended; status line
  "AI voice · Marathi". A real paused task (no Chrome profile → "Browser access needed") was announced in AI voice
  (`/voice/speech` 200, audio playing). Network failure → honest error. 375 px: no horizontal overflow.
- Not tested: real speakers/human ears (headless), Safari/iOS, a phone. Today's quota ran out during testing.
