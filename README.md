# 📞 Sofía — the AI receptionist that answers every call

*by RM Que*

**Sofía** answers your business phone in seconds — in Filipino/Tagalog,
Cebuano/Visayan, English, Spanish, or Portuguese — books appointments, takes
messages, and alerts you instantly. Built for small businesses that lose
money to missed calls.

Powered by your own AI brain ([freellmapi](https://github.com/) / Pipecat /
Twilio). Runs on a single Mac. **$0/month in AI costs.**

---

## What it does

| Caller says | Sofía does |
|---|---|
| *"¿Tienen turno mañana a las 3?"* | Checks the calendar, books it, confirms out loud |
| *"How much is a haircut?"* | Answers from `business.json` — prices, hours, address |
| *"Can the owner call me back?"* | Saves the message + pings you instantly |

Every booking fires a **desktop notification** on the machine running her
(macOS out of the box; optional
webhook — Telegram, Slack, anything that accepts a JSON POST).

## Quick start (this Mac)

```bash
cd ~/sofia
.venv/bin/python -m sofia.server          # Sofía goes on duty (port 8010)
```

In a second terminal, simulate a phone call (no Twilio needed):

```bash
.venv/bin/python test/simulated_call.py data/test/bot_reply.wav \
    test/fixtures/caller_es.wav test/fixtures/caller_es_confirm.wav
open data/test/bot_reply.wav            # hear the whole conversation
open http://127.0.0.1:8010/dashboard    # live bookings & messages board
cat data/appointments.json              # see the booking Sofía made
```

## See & hear her

🎧 [Hear Sofía book a real appointment](docs/demo-call.mp3) — the live
simulated-call recording from the regression test: a Spanish caller asks for
a haircut, she checks the calendar, books it, and confirms.

![Sofía's live dashboard](docs/dashboard.png)

*Her dashboard: upcoming bookings, overflow voicemails, lane status, and the
phone wiring at a glance.*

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

## Hybrid resilience — she never loses a call ☁️

**1 · Overflow lane (busy brain → cloud brain).** Sofía serves
`SOFIA_MAX_LOCAL_CALLS` (default 2) live calls on your Mac's own brain — $0.
Call #3+ spills to a cloud brain: put any OpenAI-compatible endpoint in
`FREELLMAPI_CLOUD_BASE_URL` / `_API_KEY` / `_MODEL` (see `.env.example`).
No cloud lane configured? The caller is never dropped — see #2.

**2 · Capacity gate → voicemail.** When every local lane is busy and no
cloud lane is armed, Twilio asks `/twiml` and Sofía politely answers in the
business's language: *"We're helping other callers right now… leave your
name, number and a short message."* The voicemail lands in the dashboard
messages feed and fires the owner notification — the call becomes a
message, never a drop.

**3 · Cloud backup body (Mac asleep? Sofía isn't).** The same repo runs on
a ~$5/mo VPS via the included Docker files:

```bash
# on the VPS
git clone https://github.com/smallboy85/sofia-ai-receptionist && cd sofia-ai-receptionist
cp .env.cloud.example .env    # point it at a cloud brain, add Twilio creds
docker compose up -d --build
```

Then in the Twilio Console set **"Primary handler fails"** to
`http://YOUR-VPS:8010/twiml`. Normal days: Twilio → your Mac ($0). Mac
asleep, ngrok down, or the server crashed: Twilio automatically falls back
to the VPS body — the caller never knows. Bookings made on the VPS land in
its own volume and ping you the same way.

**4 · Telegram body (chat + voice notes).** Create a bot with
[@BotFather](https://t.me/BotFather), paste the token into
`TELEGRAM_BOT_TOKEN`, restart. Sofía long-polls Telegram — no webhooks, no
public port, $0. Customers can text her or send voice notes; she replies
with text *and* a voice note, and can book appointments right in the chat
using the same tools as the phone line.

## Project layout

```
business.json      ← the business profile (edit this!)
sofia/
  config.py        ← .env loading + brain connection + overflow-lane knobs
  prompts.py       ← Sofía's system prompt, built from business.json
  tools.py         ← booking / availability / messages + owner alerts
  server.py        ← the phone server (Twilio websockets + pipecat pipeline)
  telegram.py      ← the Telegram body (chat + voice notes, optional)
test/
  simulated_call.py← fake-Twilio: tests the whole call flow for free
  fixtures/        ← demo caller audio (María's haircut, in Spanish)
docs/
  dashboard.png    ← what her live dashboard looks like
  demo-call.mp3    ← a real recorded conversation (listen!)
Dockerfile         ← cloud backup body image (Flavor 1)
docker-compose.yml ← one-command VPS deploy
.env.cloud.example ← preset for the cloud body
data/              ← appointments.json, messages.json (created at runtime)
```

## Requirements

- **Windows or macOS** — the pipeline is platform-agnostic. Desktop owner
  notifications fire on macOS (`osascript`); on Windows they're skipped
  silently (bookings still log, and `OWNER_WEBHOOK_URL` pings on both).
  Or any Docker host for the cloud backup body.
- Python 3.13 (`.venv` already set up)
- **Your own AI brain**: any OpenAI-compatible endpoint with STT, chat and
  TTS (`FREELLMAPI_BASE_URL` + `FREELLMAPI_API_KEY` in `.env` — e.g. a local
  server, OpenAI, Groq, or any cloud provider). No brain ships with this repo.
- `ffmpeg` on PATH (test script + Telegram voice notes use it)
- Intel-Mac note: `onnxruntime` is pinned to 1.23.2 (last x86_64 build);
  `requirements.txt` reflects exactly what works here.

## Cost model

| | This Mac | In production |
|---|---|---|
| AI (STT + LLM + TTS) | $0 (your brain) | $0–25/mo API |
| Twilio number | free trial | ~$1.15/mo + ~$0.014/min |
| Cloud backup body (optional) | — | ~$5/mo VPS, idle until needed |
| **What you charge** | — | **$100–150/mo per business** |

---

MIT licensed — free to use, run, and build businesses on. If Sofía earns her
keep for you, [RM Que](https://github.com/smallboy85) would love to hear about it. 🧡
