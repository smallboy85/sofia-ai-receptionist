"""Sofía's Telegram body — the same receptionist in a chat window.

Long-polls the Bot API (no webhooks, no public port needed) and handles:

  text messages  -> freellmapi brain (same booking tools as the phone line)
  voice notes    -> ffmpeg to WAV -> STT -> brain -> text + voice-note reply

Config-gated: without TELEGRAM_BOT_TOKEN in .env this module never starts
and the server behaves exactly like before ($0, phone only).

Run: it starts with the server  (.venv/bin/python -m sofia.server)
"""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import aiohttp
from loguru import logger

from sofia.config import (
    audio_model_name,
    freellm_api_key,
    freellm_base_url,
    model_name,
)
from sofia.prompts import system_prompt
from sofia.tools import TOOL_HANDLERS, TOOL_SPECS

TELEGRAM_API = "https://api.telegram.org"
HISTORY_TURNS = 12        # per-chat turns kept in memory
MAX_TOOL_ROUNDS = 4
TTS_VOICE = "nova"


def bot_token() -> str:
    """Never printed or logged."""
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def voice_replies_enabled() -> bool:
    return os.environ.get("TELEGRAM_VOICE_REPLIES", "1").strip() not in ("0", "false", "no")


def start_telegram_body():
    """Start the poller as a task (call inside a running event loop).

    Returns the asyncio Task, or None when no token is configured.
    """
    token = bot_token()
    if not token:
        logger.info("No TELEGRAM_BOT_TOKEN — Telegram body stays off (phone only).")
        return None
    body = TelegramBody(token)
    return asyncio.get_running_loop().create_task(body.run())


class TelegramBody:
    """One long-poll worker serving every chat Sofía has on Telegram."""

    def __init__(self, token: str):
        self._token = token
        self._offset = 0
        self._history: dict[int, list] = {}
        self._session: aiohttp.ClientSession | None = None

    # ---------------- telegram plumbing ----------------

    async def run(self) -> None:
        self._session = aiohttp.ClientSession()
        try:
            me = await self._api("getMe")
            logger.info(f"Telegram body on duty: @{me['result'].get('username', '?')}")
            while True:
                try:
                    data = await self._api("getUpdates", timeout=30, offset=self._offset)
                    for update in data.get("result", []):
                        self._offset = max(self._offset, update["update_id"] + 1)
                        await self._handle_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"Telegram poll hiccup: {e} — retrying in 10s")
                    await asyncio.sleep(10)
        except asyncio.CancelledError:
            logger.info("Telegram body going off duty")
        finally:
            if self._session:
                await self._session.close()

    async def _api(self, method: str, **params) -> dict:
        url = f"{TELEGRAM_API}/bot{self._token}/{method}"
        timeout = aiohttp.ClientTimeout(total=45)
        async with self._session.post(url, json=params, timeout=timeout) as resp:
            data = await resp.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"{method} failed: {data.get('description', '?')}")
        return data

    async def _handle_update(self, update: dict) -> None:
        msg = update.get("message") or update.get("edited_message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if chat_id is None:
            return
        try:
            if msg.get("voice") or msg.get("audio"):
                await self._handle_voice(chat_id, msg)
            elif msg.get("text"):
                await self._handle_text(chat_id, msg["text"])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Telegram message failed: {e}")
            await self._send_text(chat_id, "Sorry, something glitched — try again in a moment.")

    async def _send_text(self, chat_id: int, text: str) -> None:
        if not text:
            return
        await self._api("sendMessage", chat_id=chat_id, text=text)

    # ---------------- voice notes ----------------

    async def _download(self, file_id: str) -> bytes:
        info = await self._api("getFile", file_id=file_id)
        path = info["result"]["file_path"]
        url = f"{TELEGRAM_API}/file/bot{self._token}/{path}"
        async with self._session.get(url) as resp:
            resp.raise_for_status()
            return await resp.read()

    async def _handle_voice(self, chat_id: int, msg: dict) -> None:
        clip = msg.get("voice") or msg.get("audio")
        ogg = await self._download(clip["file_id"])
        text = await self._stt(ogg)
        if not text:
            await self._send_text(chat_id, "I could not hear that clearly — could you type it?")
            return
        logger.info(f"Telegram voice note heard: {text}")
        reply = await self._brain(chat_id, text)
        await self._send_text(chat_id, reply)
        if voice_replies_enabled():
            await self._send_voice_note(chat_id, reply)

    async def _handle_text(self, chat_id: int, text: str) -> None:
        reply = await self._brain(chat_id, text)
        await self._send_text(chat_id, reply)

    async def _stt(self, ogg: bytes) -> str:
        """ogg/opus -> 16 kHz mono WAV -> freellmapi transcriptions."""
        tmp = Path(tempfile.mkdtemp(prefix="sofia_tg_"))
        try:
            src, wav = tmp / "in.ogg", tmp / "out.wav"
            src.write_bytes(ogg)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src), "-ac", "1", "-ar", "16000", str(wav),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0:
                logger.error(f"ffmpeg STT convert failed: {err.decode(errors='replace')[:200]}")
                return ""
            form = aiohttp.FormData()
            form.add_field("model", audio_model_name())
            form.add_field("file", wav.read_bytes(),
                           filename="audio.wav", content_type="audio/wav")
            url = f"{freellm_base_url()}/audio/transcriptions"
            headers = {"Authorization": f"Bearer {freellm_api_key()}"}
            timeout = aiohttp.ClientTimeout(total=120)
            async with self._session.post(url, data=form, headers=headers, timeout=timeout) as resp:
                data = await resp.json(content_type=None)
            return (data.get("text") or "").strip()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def _send_voice_note(self, chat_id: int, text: str) -> None:
        """TTS to WAV, convert to ogg/opus, send as a voice note. Text already sent."""
        try:
            wav = await self._tts(text)
            if not wav:
                return
            tmp = Path(tempfile.mkdtemp(prefix="sofia_tg_"))
            try:
                src, ogg = tmp / "out.wav", tmp / "voice.ogg"
                src.write_bytes(wav)
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(src), "-c:a", "libopus", "-b:a", "48k",
                    "-ar", "48000", "-ac", "1", str(ogg),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                _, err = await proc.communicate()
                if proc.returncode != 0:
                    logger.error(f"ffmpeg voice-note convert failed: {err.decode(errors='replace')[:200]}")
                    return
                form = aiohttp.FormData()
                form.add_field("chat_id", str(chat_id))
                form.add_field("voice", ogg.read_bytes(),
                               filename="sofia.ogg", content_type="audio/ogg")
                timeout = aiohttp.ClientTimeout(total=60)
                async with self._session.post(
                        f"{TELEGRAM_API}/bot{self._token}/sendVoice",
                        data=form, timeout=timeout) as resp:
                    data = await resp.json(content_type=None)
                if not data.get("ok"):
                    logger.warning(f"sendVoice failed: {data.get('description', '?')}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        except Exception as e:
            logger.warning(f"Voice note skipped: {e}")

    async def _tts(self, text: str) -> bytes:
        url = f"{freellm_base_url()}/audio/speech"
        payload = {
            "model": audio_model_name(),
            "voice": TTS_VOICE,
            "input": text,
            "response_format": "wav",
        }
        headers = {"Authorization": f"Bearer {freellm_api_key()}"}
        timeout = aiohttp.ClientTimeout(total=120)
        async with self._session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
            resp.raise_for_status()
            return await resp.read()

    # ---------------- the brain (shared tools, per-chat memory) ----------------

    async def _brain(self, chat_id: int, user_text: str) -> str:
        history = self._history.setdefault(chat_id, [])
        history.append({"role": "user", "content": user_text})
        messages = [{"role": "system", "content": system_prompt("telegram")}]
        messages += history[-HISTORY_TURNS:]

        payload_tools = [{"type": "function", "function": spec} for spec in TOOL_SPECS]
        headers = {"Authorization": f"Bearer {freellm_api_key()}"}
        timeout = aiohttp.ClientTimeout(total=120)
        url = f"{freellm_base_url()}/chat/completions"

        try:
            for _ in range(MAX_TOOL_ROUNDS):
                payload = {"model": model_name(), "messages": messages}
                if payload_tools:
                    payload["tools"] = payload_tools
                async with self._session.post(url, json=payload, headers=headers,
                                              timeout=timeout) as resp:
                    data = await resp.json(content_type=None)
                if "error" in data:
                    logger.error(f"Brain error: {data['error']}")
                    return "My brain is taking a breather — one moment, try again."
                choice = (data.get("choices") or [{}])[0].get("message") or {}
                tool_calls = choice.get("tool_calls") or []
                if not tool_calls:
                    reply = (choice.get("content") or "").strip()
                    if not reply:
                        return "Could you say that once more?"
                    history.append({"role": "assistant", "content": reply})
                    return reply
                messages.append(choice)
                for call in tool_calls:
                    fn = (call.get("function") or {}).get("name", "")
                    raw_args = (call.get("function") or {}).get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        args = {}
                    handler = TOOL_HANDLERS.get(fn)
                    try:
                        result = await handler(**args) if handler else {"ok": False, "error": "unknown tool"}
                    except Exception as e:
                        result = {"ok": False, "error": str(e)}
                    logger.info(f"Telegram tool call {fn}({args}) -> {json.dumps(result)[:120]}")
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": json.dumps(result, ensure_ascii=False),
                    })
            return "Give me one more moment to sort that out — could you re-send it?"
        finally:
            # keep memory bounded even when replies fail mid-loop
            del history[:-HISTORY_TURNS * 2]
