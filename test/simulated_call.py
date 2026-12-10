#!/usr/bin/env python3
"""Simulated Twilio call — the $0 end-to-end test.

Pretends to be Twilio Media Streams: opens a WebSocket to the local
server, streams pre-recorded "caller" WAVs as 8 kHz mulaw media events in
real time — one turn after another, like a real conversation — records
everything the bot sends back, and saves it as a WAV you can play.

Usage:
  .venv/bin/python test/simulated_call.py <reply.wav> <caller1.wav> [caller2.wav ...]

Example (María asks for a haircut, then confirms — fixture audio is included):
  .venv/bin/python test/simulated_call.py data/test/bot_reply.wav \
      test/fixtures/caller_es.wav test/fixtures/caller_es_confirm.wav
"""
import asyncio
import base64
import json
import subprocess
import sys
import time
from pathlib import Path

import websockets

WS_URL = "ws://127.0.0.1:8010/media"
STREAM_SID = "SS_simtest"
CHUNK_BYTES = 160        # 20 ms of 8 kHz mulaw
PACE = 0.02              # real-time pacing
TRAILING_SILENCE = 3.0   # seconds of silence after speech (lets VAD close the turn)
IDLE_WINDOW = 25         # bot considered done this long after its last audio
MAX_TURN_WAIT = 150      # hard cap per turn: never hang forever


def to_mulaw_8k(wav_path: Path) -> bytes:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(wav_path), "-ar", "8000", "-ac", "1",
         "-f", "mulaw", "-acodec", "pcm_mulaw", "-"],
        capture_output=True, check=True)
    return out.stdout


async def main() -> None:
    if len(sys.argv) < 3:
        print("usage: simulated_call.py <reply.wav> <caller1.wav> [caller2.wav ...]")
        sys.exit(2)
    reply_wav = Path(sys.argv[1])
    caller_wavs = [Path(a) for a in sys.argv[2:]]
    reply_wav.parent.mkdir(parents=True, exist_ok=True)

    collected = bytearray()   # everything the bot sends back, every turn
    stop_reading = False

    async with websockets.connect(WS_URL, max_size=None) as ws:
        seq = 1
        await ws.send(json.dumps({
            "event": "connected", "protocol": "CallMe", "version": "1.0.0"}))
        await ws.send(json.dumps({
            "event": "start", "sequenceNumber": str(seq),
            "start": {
                "streamSid": STREAM_SID, "callSid": "CA_simtest",
                "tracks": ["inbound"],
                "mediaFormat": {"encoding": "audio/x-mulaw",
                                "sampleRate": 8000, "channels": 1}}}))
        seq += 1

        async def reader() -> None:
            nonlocal stop_reading
            while not stop_reading:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    continue
                evt = json.loads(raw)
                if evt.get("event") == "media":
                    collected.extend(base64.b64decode(evt["media"]["payload"]))
                elif evt.get("event") == "stop":
                    stop_reading = True

        reader_task = asyncio.create_task(reader())

        ts = 0

        async def send_chunk(payload: bytes) -> None:
            nonlocal seq, ts
            await ws.send(json.dumps({
                "event": "media", "sequenceNumber": str(seq),
                "media": {"track": "inbound", "chunk": str(seq),
                          "timestamp": str(ts),
                          "payload": base64.b64encode(payload).decode()},
                "streamSid": STREAM_SID}))
            seq += 1
            ts += 20

        for turn, caller_wav in enumerate(caller_wavs, 1):
            audio = to_mulaw_8k(caller_wav)
            print(f"[call] turn {turn}: streaming caller audio "
                  f"{len(audio) / 8000:.1f}s  ({caller_wav.name})")

            # stream the caller's speech in real time
            for i in range(0, len(audio), CHUNK_BYTES):
                await send_chunk(audio[i:i + CHUNK_BYTES])
                await asyncio.sleep(PACE)

            # trailing silence so the server's VAD hears the caller stop
            silence = b"\xff" * CHUNK_BYTES
            for _ in range(int(TRAILING_SILENCE / PACE)):
                await send_chunk(silence)
                await asyncio.sleep(PACE)

            print("[call] caller finished — listening for the bot's reply ...")
            turn_start = len(collected)
            last_audio = time.monotonic()
            last_len = len(collected)
            started = time.monotonic()
            while not stop_reading:
                await asyncio.sleep(0.2)
                if len(collected) != last_len:      # bot is talking
                    last_len = len(collected)
                    last_audio = time.monotonic()
                if len(collected) > turn_start and \
                        time.monotonic() - last_audio > IDLE_WINDOW:
                    break                            # bot finished this reply
                if time.monotonic() - started > MAX_TURN_WAIT:
                    break                            # hard cap: never hang forever
            got = (len(collected) - turn_start) / 8000
            print(f"[call] turn {turn}: bot replied {got:.1f}s of audio")

        stop_reading = True
        try:
            await asyncio.wait_for(reader_task, timeout=2)
        except asyncio.TimeoutError:
            reader_task.cancel()

    if not collected:
        print("[call] ❌ no audio came back — check the server log")
        sys.exit(1)

    mulaw = bytes(collected)
    proc = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "mulaw", "-ar", "8000", "-ac", "1",
         "-i", "-", "-ar", "16000", str(reply_wav)],
        input=mulaw, capture_output=True)
    if proc.returncode != 0:
        print("[call] ffmpeg decode error:", proc.stderr.decode()[:300])
        sys.exit(1)

    print(f"[call] ✅ call complete: {len(mulaw) / 8000:.1f}s of bot audio -> {reply_wav}")


if __name__ == "__main__":
    asyncio.run(main())
