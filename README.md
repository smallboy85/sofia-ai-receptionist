# 📞 Sofía — the AI receptionist that answers every call

*by RM Que*

**Sofía** answers your business phone in seconds — in Spanish, English, or
Portuguese — books appointments, takes messages, and alerts you instantly.
Built for small businesses that lose money to missed calls.

Powered by your own AI brain ([freellmapi](https://github.com/) / Pipecat /
Twilio). Runs on a single Mac. **$0/month in AI costs.**

---

## What it does

| Caller says | Sofía does |
|---|---|
| *"¿Tienen turno mañana a las 3?"* | Checks the calendar, books it, confirms out loud |
| *"How much is a haircut?"* | Answers from `business.json` — prices, hours, address |
| *"Can the owner call me back?"* | Saves the message + pings you instantly |

Every booking fires a **macOS notification** on your machine (and an optional
webhook — Telegram, Slack, anything that accepts a JSON POST).

## Quick start (this Mac)

```bash
cd ~/sofia
.venv/bin/python -m sofia.server          # Sofía goes on duty (port 8010)
```

In a second terminal, simulate a phone call (no Twilio needed):

```bash
.venv/bin/python test/simulated_call.py data/test/bot_reply.wav \
    data/test/caller_es.wav data/test/caller_es_confirm.wav
open data/test/bot_reply.wav            # hear the whole conversation
open http://127.0.0.1:8010/dashboard    # live bookings & messages board
cat data/appointments.json              # see the booking Sofía made
```

## Customizing the business

Edit **`business.json`** — name, address, hours, services, prices, and the
language Sofía greets in. No code, just edit and restart the server.

## Going live with a real phone number (free Twilio trial)

1. Create a free account at [twilio.com](https://www.twilio.com/try-twilio).
2. Claim your trial number (Console → Phone Numbers).
3. Put your **Account SID** and **Auth Token** in `.env`
   (copy `.env.example` → `.env` first).
4. Expose this Mac to the internet — easiest free way is ngrok:
   ```bash
   ngrok http 8010        # gives you something like https://abc123.ngrok.app
   ```
5. In the Twilio Console, set the number's **"A call comes in"** webhook to:
   ```
   https://abc123.ngrok.app/twiml
   ```
6. Call your trial number. Sofía picks up. 🎉

> Trial accounts can only call numbers you verify in Twilio first — that's a
> Twilio rule, not ours. The trial is free; calls to your own cell are included.

## Project layout

```
business.json      ← the business profile (edit this!)
sofia/
  config.py        ← .env loading + brain connection settings
  prompts.py       ← Sofía's system prompt, built from business.json
  tools.py         ← booking / availability / messages + owner alerts
  server.py        ← the phone server (Twilio websockets + pipecat pipeline)
test/
  simulated_call.py← fake-Twilio: tests the whole call flow for free
data/              ← appointments.json, messages.json (created at runtime)
```

## Requirements

- macOS (uses `osascript` for owner notifications)
- Python 3.13 (`.venv` already set up)
- The freellmapi brain running on `127.0.0.1:31415`
- `ffmpeg` on PATH (test script uses it)
- Intel-Mac note: `onnxruntime` is pinned to 1.23.2 (last x86_64 build);
  `requirements.txt` reflects exactly what works here.

## Cost model

| | This Mac | In production |
|---|---|---|
| AI (STT + LLM + TTS) | $0 (your brain) | $0–25/mo API |
| Twilio number | free trial | ~$1.15/mo + ~$0.014/min |
| **What you charge** | — | **$100–150/mo per business** |

---

MIT license. Built with 🧡 as part of the RM Que Bot suite.
