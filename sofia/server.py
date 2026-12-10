"""Sofía — the phone server (by RM Que).

One FastAPI app with two doors:

  /twiml  — the webhook Twilio asks for instructions when a call arrives.
            It answers with a <Connect><Stream> pointing at /media.
  /media  — the live audio WebSocket. Every connected call runs its own
            pipecat pipeline: caller audio → VAD → freellmapi STT →
            freellmapi LLM (with booking tools) → freellmapi TTS → back
            to the caller as 8 kHz mulaw.

Everything talks to the brain at FREELLMAPI_BASE_URL (default
http://127.0.0.1:31415/v1) — the same brain RM Que Bot already uses. $0/mo.

Run:  .venv/bin/python -m sofia.server
"""
import html
import io
import json
import os
import wave
from urllib.parse import unquote_plus
from contextlib import asynccontextmanager
from datetime import date

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from loguru import logger
from openai import AsyncOpenAI

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    ErrorFrame,
    LLMRunFrame,
    TTSAudioRawFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregator,
    LLMUserAggregator,
    LLMUserAggregatorParams,
)
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.services.tts_service import TTSService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.utils.time import time_now_iso8601
from pipecat.workers.runner import WorkerRunner

from sofia import tools
from sofia.config import (
    audio_model_name,
    cloud_lane_api_key,
    cloud_lane_base_url,
    cloud_lane_enabled,
    cloud_lane_model,
    freellm_api_key,
    freellm_base_url,
    local_capacity,
    model_name,
)
from sofia.prompts import system_prompt
from sofia.telegram import bot_token, start_telegram_body, voice_replies_enabled

PHONE_RATE = 8000      # Twilio's rate, end to end
STT_RATE = 16000       # what we hand the transcription API
TTS_RATE = 24000       # what freellmapi's speech endpoint returns
VAD_STOP_SECS = 0.5    # silence before we decide the caller finished

# ---------------------------------------------------------------------------
# overflow-lane bookkeeping (flavor 2). Single process, single event loop,
# so plain counters are safe: a call is counted on its lane from stream
# start until the pipeline finishes.
# ---------------------------------------------------------------------------
_active_local = 0      # live calls on the local Mac brain
_active_cloud = 0      # live calls spilled to the cloud brain


# ---------------------------------------------------------------------------
# freellmapi services (the brain) as pipecat processors
# ---------------------------------------------------------------------------

class FreellmSTTService(SegmentedSTTService):
    """Speech-to-text via freellmapi /v1/audio/transcriptions.

    SegmentedSTTService buffers caller audio between VAD start/stop and hands
    the finished utterance to run_stt(), so the API sees one complete phrase.
    """

    def __init__(self, *, api_key: str, base_url: str, model: str | None = None, **kwargs):
        self._model = model or audio_model_name()
        super().__init__(
            sample_rate=STT_RATE,
            settings=STTSettings(model=self._model, language=None),
            **kwargs,
        )
        self._client = AsyncOpenAI(api_key=api_key or "missing-key", base_url=base_url)

    async def run_stt(self, audio: bytes):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:  # freellmapi accepts any WAV; wrap raw PCM
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(STT_RATE)
            w.writeframes(audio)
        try:
            resp = await self._client.audio.transcriptions.create(
                model=self._model,
                file=("audio.wav", buf.getvalue(), "audio/wav"),
            )
            text = (getattr(resp, "text", "") or "").strip()
            if text:
                logger.info(f"Caller said: {text}")
                yield TranscriptionFrame(text, "", time_now_iso8601())
            else:
                logger.debug("STT returned empty text")
        except Exception as e:
            logger.error(f"STT failed: {e}")
            yield ErrorFrame(error=f"STT failed: {e}")


class FreellmTTSService(TTSService):
    """Text-to-speech via freellmapi /v1/audio/speech (always returns WAV)."""

    def __init__(self, *, api_key: str, base_url: str, voice: str = "nova", model: str | None = None, **kwargs):
        self._model = model or audio_model_name()
        self._voice = voice
        super().__init__(
            sample_rate=TTS_RATE,
            settings=TTSSettings(model=self._model, voice=voice, language=None),
            **kwargs,
        )
        self._client = AsyncOpenAI(api_key=api_key or "missing-key", base_url=base_url)

    async def run_tts(self, text: str, context_id: str):
        text = text.strip()
        if not text:
            return
        try:
            resp = await self._client.audio.speech.create(
                model=self._model, voice=self._voice, input=text,
                response_format="wav",
            )
            data = resp.content
            with wave.open(io.BytesIO(data), "rb") as w:
                pcm = w.readframes(w.getnframes())
            if pcm:
                # Tagged with the true rate; pipecat resamples to the phone rate.
                yield TTSAudioRawFrame(pcm, TTS_RATE, 1, context_id=context_id)
        except Exception as e:
            logger.error(f"TTS failed: {e}")
            yield ErrorFrame(error=f"TTS failed: {e}")


# ---------------------------------------------------------------------------
# booking tools, wired as pipecat function schemas
# ---------------------------------------------------------------------------

def _arguments(params) -> dict:
    a = params.arguments
    return json.loads(a) if isinstance(a, str) else (a or {})


async def _check_availability_handler(params) -> None:
    a = _arguments(params)
    result = await tools.check_availability(date=a.get("date", ""))
    await params.result_callback(result)


async def _book_appointment_handler(params) -> None:
    a = _arguments(params)
    result = await tools.book_appointment(
        customer_name=a.get("customer_name", ""),
        service=a.get("service", ""),
        date=a.get("date", ""),
        time=a.get("time", ""),
    )
    await params.result_callback(result)


async def _leave_message_handler(params) -> None:
    a = _arguments(params)
    result = await tools.leave_message_for_owner(
        caller_name=a.get("caller_name", ""),
        message=a.get("message", ""),
    )
    await params.result_callback(result)


def tool_schemas() -> list:
    return [
        FunctionSchema(
            name="check_availability",
            description="Look up which times are already booked on a date, before offering a slot.",
            properties={
                "date": {"type": "string",
                         "description": "The date to check, formatted YYYY-MM-DD."},
            },
            required=["date"],
            handler=_check_availability_handler,
        ),
        FunctionSchema(
            name="book_appointment",
            description="Book an appointment after the caller confirms day and time.",
            properties={
                "customer_name": {"type": "string", "description": "The caller's name."},
                "service": {"type": "string",
                            "description": "Service name exactly as listed in the knowledge section."},
                "date": {"type": "string", "description": "Date, formatted YYYY-MM-DD."},
                "time": {"type": "string",
                         "description": "Start time in 24-hour format, e.g. 15:00."},
            },
            required=["customer_name", "service", "date", "time"],
            handler=_book_appointment_handler,
        ),
        FunctionSchema(
            name="leave_message_for_owner",
            description="Take a message for the owner (questions you cannot answer, callbacks).",
            properties={
                "caller_name": {"type": "string", "description": "Who is leaving the message."},
                "message": {"type": "string", "description": "What they want the owner to know."},
            },
            required=["caller_name", "message"],
            handler=_leave_message_handler,
        ),
    ]


# ---------------------------------------------------------------------------
# one pipeline per phone call
# ---------------------------------------------------------------------------

async def run_call(websocket: WebSocket, stream_sid: str, call_sid: str) -> None:
    global _active_local, _active_cloud

    # Overflow lane: when the local brain is at capacity, spill this call to
    # the cloud brain instead of dropping it. No cloud lane configured?
    # Stay on the local lane (the /twiml gate already decided that).
    use_cloud = cloud_lane_enabled() and _active_local >= local_capacity()
    if use_cloud:
        key, base, lane_model = cloud_lane_api_key(), cloud_lane_base_url(), cloud_lane_model()
        lane = "cloud"
    else:
        key, base, lane_model = freellm_api_key(), freellm_base_url(), model_name()
        lane = "local"
    if not key:
        logger.error(f"No brain key for the {lane} lane — cannot run the call.")
        return

    if lane == "cloud":
        _active_cloud += 1
    else:
        _active_local += 1
    logger.info(
        f"Call on the {lane} lane ({_active_local} local / {_active_cloud} cloud active) — "
        f"Sofía greets the caller")
    try:
        serializer = TwilioFrameSerializer(
            stream_sid=stream_sid,
            call_sid=call_sid or "unknown-call",
            account_sid=os.environ.get("TWILIO_ACCOUNT_SID") or None,
            auth_token=os.environ.get("TWILIO_AUTH_TOKEN") or None,
            params=TwilioFrameSerializer.InputParams(
                audio_in_sample_rate=PHONE_RATE,
                audio_out_sample_rate=PHONE_RATE,
                auto_hang_up=False,  # hang-up handled when the socket closes (v1)
            ),
        )
        transport = FastAPIWebsocketTransport(
            websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                serializer=serializer,
            ),
        )

        llm = OpenAILLMService(
            api_key=key,
            base_url=base,
            settings=OpenAILLMService.Settings(model=lane_model),
        )
        # Audio endpoints only take bare model ids — the local lane strips the
        # chat-routing suffix (audio_model_name()); the cloud lane's model is
        # already a bare audio id chosen by the operator.
        audio_model = lane_model if lane == "cloud" else None
        stt = FreellmSTTService(api_key=key, base_url=base, model=audio_model)
        tts = FreellmTTSService(api_key=key, base_url=base, model=audio_model)

        context = LLMContext(
            messages=[{"role": "system", "content": system_prompt()}],
            tools=tool_schemas(),
        )

        pipeline = Pipeline(
            [
                transport.input(),  # Twilio mulaw → 8 kHz PCM
                stt,                # utterances → text (audio passes through)
                LLMUserAggregator(
                    context,
                    params=LLMUserAggregatorParams(
                        vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=VAD_STOP_SECS)),
                    ),
                ),
                llm,                # brain — streams words + calls tools
                tts,                # words → 24 kHz WAV PCM
                transport.output(), # resample to 8 kHz → mulaw → Twilio
                LLMAssistantAggregator(context),
            ]
        )

        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(
                audio_in_sample_rate=PHONE_RATE,
                audio_out_sample_rate=PHONE_RATE,
            ),
            idle_timeout_secs=300,
        )

        @transport.event_handler("on_client_connected")
        async def _on_connected(transport, client):
            logger.info(f"Call connected (stream {stream_sid}) — Sofía greets the caller")
            await worker.queue_frames([LLMRunFrame()])  # bot speaks first

        @transport.event_handler("on_client_disconnected")
        async def _on_disconnected(transport, client):
            logger.info("Call ended")
            try:
                await runner.cancel("caller hung up")
            except Exception as e:
                logger.debug(f"Runner already finished: {e}")

        # A WorkerRunner attaches the worker — tool handlers need its runner
        # reference — and runs the pipeline until the call ends.
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await runner.add_workers(worker)
        await runner.run()
    finally:
        if lane == "cloud":
            _active_cloud -= 1
        else:
            _active_local -= 1
        logger.info(f"Call released ({_active_local} local / {_active_cloud} cloud active)")


# ---------------------------------------------------------------------------
# the HTTP app
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start/stop the optional Telegram body alongside the phone line."""
    app.state.telegram_task = start_telegram_body()
    yield
    task = app.state.telegram_task
    if task:
        task.cancel()


app = FastAPI(title="Sofía — AI receptionist (by RM Que)",
              docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/")
async def health():
    return JSONResponse({"status": "ok", "service": "sofia"})


_DASHBOARD_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #061712; color: #edf8ef;
       font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif; }
main { max-width: 860px; margin: 0 auto; padding: 40px 22px 60px; }
h1 { font-size: 1.5rem; margin: 0; }
.sub { color: #a9c4b0; margin: 6px 0 0; font-size: .95rem; }
.status { display: flex; flex-wrap: wrap; gap: 10px 22px; margin: 22px 0;
          padding: 14px 16px; border: 1px solid rgba(114, 217, 138, .25);
          border-radius: 12px; background: rgba(4, 20, 19, .6);
          font-size: .85rem; color: #c3d7c8; }
.dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; }
.dot.ok { background: #a3edb1; box-shadow: 0 0 10px rgba(163, 237, 177, .8); }
h2 { font-size: 1rem; color: #f0fff3; margin: 28px 0 10px; }
table { width: 100%; border-collapse: collapse; font-size: .88rem; }
th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid rgba(114, 217, 138, .16); }
th { color: #789584; font-size: .72rem; text-transform: uppercase; letter-spacing: .1em; }
.empty { color: #6f8a79; font-style: italic; }
ul { list-style: none; padding: 0; margin: 0; font-size: .9rem; }
li { padding: 9px 0; border-bottom: 1px solid rgba(114, 217, 138, .16); }
.when { display: block; color: #6f8a79; font-size: .74rem; margin-top: 3px; }
code { color: #a3edb1; background: rgba(163, 237, 177, .08); padding: 1px 6px; border-radius: 6px; }
footer { margin-top: 34px; color: #6f8a79; font-size: .78rem; }
"""


def _load_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


@app.get("/dashboard")
async def dashboard():
    """Mini status page — bookings, messages, and phone wiring at a glance."""
    b = tools.load_business()
    appointments = _load_json(tools.APPOINTMENTS_FILE, [])
    messages = _load_json(tools.DATA_DIR / "messages.json", [])
    today = date.today().isoformat()
    upcoming = sorted(
        (a for a in appointments if a.get("date", "") >= today),
        key=lambda a: (a.get("date", ""), a.get("time", "")),
    )
    appt_rows = "\n".join(
        f"<tr><td>{html.escape(a.get('date', '?'))} {html.escape(a.get('time', '?'))}</td>"
        f"<td>{html.escape(a.get('customer_name', '?'))}</td>"
        f"<td>{html.escape(a.get('service', '?'))}</td></tr>"
        for a in upcoming[:30]
    ) or '<tr><td colspan="3" class="empty">No upcoming appointments yet</td></tr>'
    msg_items = "\n".join(
        f"<li><strong>{html.escape(str(m.get('caller', '?')))}</strong> — "
        f"{html.escape(str(m.get('message', '')))}"
        f"<span class='when'>{html.escape(str(m.get('at', m.get('created_at', ''))).replace('T', ' ')[:16])}</span></li>"
        for m in reversed(messages[-15:])
    ) or '<li class="empty">No messages yet</li>'
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RM Que Voice — {html.escape(str(b.get('name', '')))}</title>
<style>{_DASHBOARD_CSS}</style>
</head>
<body>
  <main>
    <header>
      <h1>📞 Sofía</h1>
      <p class="sub">by RM Que · {html.escape(str(b.get('name', '')))} · Sofía is on duty</p>
    </header>
    <section class="status">
      <div><span class="dot ok"></span> Server running on port 8010</div>
      <div>Brain: <code>{html.escape(freellm_base_url())}</code></div>
      <div>Call lanes: {_active_local}/{local_capacity()} local · {'cloud lane armed' if cloud_lane_enabled() else 'overflow → voicemail'}</div>
      <div>Telegram body: {'on duty · voice replies ' + ('on' if voice_replies_enabled() else 'off') if bot_token() else 'off (no token)'}</div>
      <div>Twilio webhook: <code>/twiml</code> · Live audio: <code>/media</code></div>
    </section>
    <section>
      <h2>Upcoming appointments ({len(upcoming)})</h2>
      <table>
        <thead><tr><th>When</th><th>Customer</th><th>Service</th></tr></thead>
        <tbody>{appt_rows}</tbody>
      </table>
    </section>
    <section>
      <h2>Messages for the owner ({len(messages)})</h2>
      <ul>{msg_items}</ul>
    </section>
    <footer>Business profile lives in <code>business.json</code> — edit it and restart the
    server to teach Sofía something new.</footer>
  </main>
</body>
</html>"""
    return HTMLResponse(page)


_SAY_VOICES = {  # business language -> Twilio <Say> voice + locale
    "spanish": ("Polly.Lupe", "es-US"),
    "portuguese": ("Polly.Vitoria", "pt-BR"),
    "english": ("Polly.Joanna", "en-US"),
    # Filipino/Tagalog/Cebuano/Visayan — Google voices (Polly has no Filipino).
    "filipino": ("Google.fil-PH-Wavenet-A", "fil-PH"),
    "tagalog": ("Google.fil-PH-Wavenet-A", "fil-PH"),
    "cebuano": ("Google.fil-PH-Wavenet-A", "fil-PH"),
    "visayan": ("Google.fil-PH-Wavenet-A", "fil-PH"),
}

# Overflow-to-voicemail wording per language family (English is the default).
_SAY_OVERFLOW = {
    "fil": (
        "Hi! Ito po ang {business}. Kausap po muna namin ang ibang tumatawag, "
        "pero ayaw po naming makaligtaan kayo. Pakiwan po ang inyong pangalan, "
        "numero, at maikling mensahe pagkatapos ng tunog.",
        "Maraming salamat po! Tatawagan po namin kayo sa lalong madaling "
        "panahon. Paalam po.",
    ),
    "ceb": (
        "Maayong adlaw! Kini ang {business}. Busy pa kami sa ubang tawag "
        "karong panahona, apan dili kami gusto makalimot kanimo. Palihug "
        "iwan ang imong ngalan, numero, ug mubo nga mensahe human sa beep.",
        "Daghang salamat! Balikan ka namo sa labing madali. Babay!",
    ),
}


def _say_voice() -> tuple[str, str]:
    lang = str(tools.load_business().get("greeting_language", "English")).strip().lower()
    return _SAY_VOICES.get(lang, _SAY_VOICES["english"])


def _say_overflow_texts(business_name: str) -> tuple[str, str]:
    lang = str(tools.load_business().get("greeting_language", "English")).strip().lower()
    if lang in ("filipino", "tagalog"):
        family = "fil"
    elif lang in ("cebuano", "visayan"):
        family = "ceb"
    else:
        family = "en"
    greeting, farewell = _SAY_OVERFLOW.get(
        family,
        (
            "Hi, you have reached {business}. We are helping other callers "
            "right now, but we do not want to miss you. Please leave your "
            "name, number, and a short message after the tone.",
            "Thank you. We will call you right back. Goodbye.",
        ),
    )
    return greeting.format(business=business_name), farewell


@app.api_route("/twiml", methods=["GET", "POST"])
async def twiml(request: Request):
    """Tell Twilio what to do with a call.

    Two doors: at capacity with a cloud lane configured, the call still
    streams to /media (run_call picks the cloud brain). At capacity with
    no cloud lane, the caller gets a polite overflow greeting and can
    leave a voicemail — the call becomes a message, never a drop.
    """
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("host", request.url.netloc)
    ws_scheme = "wss" if proto == "https" else "ws"
    media_url = f"{ws_scheme}://{host}/media"

    if _active_local >= local_capacity() and not cloud_lane_enabled():
        business_name = tools.load_business().get("name", "our office")
        voice, locale = _say_voice()
        greeting_text, farewell_text = _say_overflow_texts(business_name)
        logger.info(
            f"At capacity ({_active_local}/{local_capacity()}), no cloud lane — "
            f"overflowing call to voicemail")
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            f'<Say voice="{voice}" language="{locale}">{greeting_text}</Say>'
            '<Record timeout="10" maxLength="120" action="/recording-done" method="POST"/>'
            f'<Say voice="{voice}" language="{locale}">{farewell_text}</Say>'
            "</Response>"
        )
        return PlainTextResponse(xml, media_type="text/xml")

    logger.info(f"TwiML requested — streaming to {media_url}")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Response><Connect><Stream url="%s"/></Connect></Response>' % media_url
    )
    return PlainTextResponse(xml, media_type="text/xml")


@app.post("/recording-done")
async def recording_done(request: Request):
    """Twilio posts here after an overflow voicemail is recorded.

    Twilio sends application/x-www-form-urlencoded — parsed with the stdlib
    so no extra dependency is needed.
    """
    body = (await request.body()).decode("utf-8", errors="replace")
    fields = {}
    for pair in body.split("&"):
        key, _, value = pair.partition("=")
        fields[unquote_plus(key)] = unquote_plus(value)
    recording_url = fields.get("RecordingUrl", "").strip()
    from_number = fields.get("From", "").strip()
    try:
        duration = int(float(fields.get("RecordingDuration", 0) or 0))
    except (TypeError, ValueError):
        duration = 0
    if not recording_url:
        return PlainTextResponse("<Response/>", media_type="text/xml")
    await tools.save_voicemail(from_number, recording_url, duration)
    return PlainTextResponse("<Response/>", media_type="text/xml")


@app.websocket("/media")
async def media_endpoint(websocket: WebSocket):
    await websocket.accept()

    # Twilio says "connected" then "start" before any audio — read those first
    # so the serializer knows which call it is talking about.
    stream_sid, call_sid = "", ""
    try:
        while not stream_sid:
            raw = await websocket.receive_text()
            evt = json.loads(raw)
            if evt.get("event") == "start":
                start = evt.get("start", {})
                stream_sid = start.get("streamSid", "")
                call_sid = start.get("callSid", "")
    except WebSocketDisconnect:
        return

    try:
        await run_call(websocket, stream_sid, call_sid)
    except Exception as e:
        logger.exception(f"Call crashed: {e}")


def main() -> None:
    port = int(os.environ.get("SOFIA_PORT", "8010"))
    host = os.environ.get("SOFIA_HOST", "127.0.0.1").strip() or "127.0.0.1"
    print()
    print("  Sofía — by RM Que · going on duty 📞")
    print(f"  listening on    : http://{host}:{port}")
    print(f"  phone websocket : ws://127.0.0.1:{port}/media")
    print(f"  twiml webhook   : http://127.0.0.1:{port}/twiml")
    print(f"  brain           : {freellm_base_url()}")
    if os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        print("  telegram body   : on duty (long-poll)")
    else:
        print("  telegram body   : off (no TELEGRAM_BOT_TOKEN)")
    print("  (keep this window open — Ctrl+C ends the shift)")
    print()
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
