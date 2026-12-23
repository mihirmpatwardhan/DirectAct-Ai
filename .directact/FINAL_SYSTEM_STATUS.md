# Direct Act — System status (checkpoint 2026-12-07, evening)

Nothing is pushed. `.env` untouched. No real e-mails, bookings or payments were made.

## Done in this milestone
| Area | State | Evidence |
|---|---|---|
| AI voice on the speaker icon (mr-IN / hi-IN / en-IN, code-mixed) | Working, browser-tested | VOICE_IMPLEMENTATION_REPORT.md |
| Spoken Human-in-the-Loop requests + Play voice when autoplay is blocked | Working, browser-tested | same |
| Voice settings stored per user | Working | test_voice.py |
| Task execution: email edit/approve, spoken addresses, booking with one confirmation + total/fees/terms, video ads (skip only when enabled), fewer questions, one autonomous retry | Committed in 028a76b; live booking + spoken-email tasks re-run with the real model today: **2/2 passed** | TASK_INTELLIGENCE_REPORT.md part 2 |
| App UI: thinking indicator, copy reply, Try again on failed replies, Chrome status pill, speaker controls, ember backdrop, animated mark, updated suggestions, no stray greeting after the first message | Done, screenshots checked desktop + 375 px | END_TO_END_TEST_REPORT.md |
| Logo variants (primary, compact, mono ×2, light, dark, animated) | Done | BRAND_IDENTITY.md |

## Open / needs the team
1. **Gemini billing for the AI voice.** Free tier = 10 voice requests per model per day. Decide whether to enable
   billing on the Gemini API project (cost in VOICE_IMPLEMENTATION_REPORT.md). Without it the voice works a few
   times per day, then the browser voice (labelled) or an honest error is used.
2. A human listening check of locally generated voice samples (default voice Erinome).
3. Still not verified on the team's own Chrome profile or on real third-party sites (by design in tests).
4. Earlier open items remain: legal review of Privacy/Terms, public SITE_URL, Gemini key rotation.
5. Uncommitted brand-site photo/order changes (Anand photo, creators order) from another session are still in the
   working tree; they were left untouched.

## Exact next task
Once billing is decided (or the daily quota resets), click a speaker on a Marathi reply in the real app on the
team's PC with speakers on, and confirm by ear; then run `DIRECTACT_LIVE_AI=1 python -m pytest tests/test_voice.py -k live`.
