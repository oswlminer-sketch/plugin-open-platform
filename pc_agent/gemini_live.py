"""Gemini Live API (`BidiGenerateContent`) WebSocket Client for Real-Time Glasses Subtitles.

Supports Google's two lowest-latency streaming audio architectures (Dec 2026):
  1. `gemini-4-live-translate` (strategy='translate'):
     Single persistent WebSocket that ingests 100 ms 16 kHz 16-bit PCM chunks and streams back
     BOTH `inputTranscription` (French transcript) and `outputTranscription` (English translation)
     with built-in wearable/speaker echo handling.
  2. `gemini-transcribe-live-1` + `gemini-3.5-flash-lite` (strategy='transcribe'):
     Sub-420 ms text-only streaming STT (`responseModalities: ["TEXT"]`, zero audio output tokens)
     paired with instant `gemini-3.5-flash-lite` translation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import urllib.parse
from collections.abc import Awaitable, Callable

import websockets

from providers import (
    GEMINI_LIVE_TRANSCRIBE_MODEL,
    GEMINI_LIVE_TRANSLATE_MODEL,
    Track1Result,
    get_gemini_api_key,
    is_silence_hallucination,
    lang_to_bcp47,
    lang_to_short_code,
    run_track1_from_text,
)

BIDI_WS_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)


def _tail_window(text: str, max_chars: int = 145) -> str:
    """Keep a readable smart-glasses HUD window during continuous non-stop video narration."""
    clean = " ".join(text.split())
    if len(clean) <= max_chars:
        return clean
    # Prefer breaking at the most recent sentence boundary if within the last 170 chars
    tail = clean[-max_chars:]
    space_idx = tail.find(" ")
    if 0 < space_idx < 24:
        tail = tail[space_idx + 1 :]
    return "…" + tail


class GeminiLiveAudioSession:
    """Persistent BidiGenerateContent WebSocket session streaming 16 kHz PCM -> HUD callbacks."""

    def __init__(
        self,
        *,
        strategy: str = "translate",  # 'translate' (gemini-4-live-translate) or 'transcribe' (gemini-transcribe-live-1)
        speaker_lang: str = "French",
        your_lang: str = "English",
        on_subtitle: Callable[[Track1Result, bool, float], Awaitable[None]],
        state: dict,
    ) -> None:
        self.strategy = strategy
        self.speaker_lang = speaker_lang
        self.your_lang = your_lang
        self.on_subtitle = on_subtitle
        self.state = state

        self._pcm_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=45)
        self._closed = False
        self._in_buf = ""
        self._out_buf = ""
        self._last_hud_emit = 0.0
        self._turn_t0 = 0.0

    def feed_pcm16_16khz(self, pcm_chunk: bytes) -> None:
        """Enqueue a 100 ms 16 kHz 16-bit mono PCM chunk without blocking the audio poll loop."""
        if self._closed:
            return
        if self._pcm_queue.full():
            try:
                self._pcm_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._pcm_queue.put_nowait(pcm_chunk)
        except asyncio.QueueFull:
            pass

    def close(self) -> None:
        self._closed = True
        try:
            self._pcm_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    def _build_setup_message(self) -> dict:
        if self.strategy == "translate":
            target_short = lang_to_short_code(self.your_lang, default="en")
            return {
                "setup": {
                    "model": f"models/{GEMINI_LIVE_TRANSLATE_MODEL}",
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "translationConfig": {
                            "targetLanguageCode": target_short,
                            "echoTargetLanguage": False,
                        },
                    },
                }
            }

        src_bcp47 = lang_to_bcp47(self.speaker_lang)
        in_cfg = {"languageCodes": [src_bcp47]} if src_bcp47 else {}
        return {
            "setup": {
                "model": f"models/{GEMINI_LIVE_TRANSCRIBE_MODEL}",
                "inputAudioTranscription": in_cfg,
                "generationConfig": {
                    "responseModalities": ["TEXT"],
                },
            }
        }

    async def run(self) -> bool:
        """Connect, await setupComplete, and pump bidirectional audio/transcripts.

        Returns True if the session ran normally (or was cancelled cleanly),
        or False if setup failed immediately so the caller can fall back to another strategy.
        """
        api_key = get_gemini_api_key()
        if not api_key:
            return False

        ws_url = f"{BIDI_WS_ENDPOINT}?key={urllib.parse.quote(api_key)}"
        model_label = (
            GEMINI_LIVE_TRANSLATE_MODEL
            if self.strategy == "translate"
            else f"{GEMINI_LIVE_TRANSCRIBE_MODEL} + gemini-3.5-flash-lite"
        )

        established_once = False
        while not self._closed:
            try:
                async with websockets.connect(
                    ws_url,
                    max_size=4 * 1024 * 1024,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=8.0,
                ) as ws:
                    await ws.send(json.dumps(self._build_setup_message()))

                    # Must wait for setupComplete before streaming audio (Gemini Live API contract)
                    raw_first = await asyncio.wait_for(ws.recv(), timeout=8.0)
                    first_msg = json.loads(
                        raw_first.decode("utf-8")
                        if isinstance(raw_first, (bytes, bytearray))
                        else raw_first
                    )
                    if "setupComplete" not in first_msg:
                        err_detail = first_msg.get("error") or first_msg
                        print(f"\n  [Gemini Live] {model_label} setup rejected: {err_detail}")
                        return established_once

                    established_once = True
                    print(f"\n  [Gemini Live] Connected WebSocket -> {model_label} (streaming 16kHz PCM)")

                    should_reconnect = await self._pump_session(ws)
                    if not should_reconnect or self._closed:
                        return True
                    print("\n  [Gemini Live] Rotating session before 60m GoAway limit...")
            except asyncio.CancelledError:
                self._closed = True
                return True
            except Exception as exc:
                if not established_once:
                    print(f"\n  [Gemini Live] WebSocket {model_label} unavailable ({exc}); falling back...")
                    return False
                if self._closed:
                    return True
                print(f"\n  [Gemini Live] Reconnecting after transient drop ({exc})...")
                await asyncio.sleep(1.0)
        return established_once

    async def _pump_session(self, ws) -> bool:
        reconnect_flag = False

        async def _sender() -> None:
            while not self._closed:
                chunk = await self._pcm_queue.get()
                if chunk is None:
                    break
                if not self._turn_t0:
                    self._turn_t0 = time.perf_counter()
                msg = {
                    "realtimeInput": {
                        "audio": {
                            "mimeType": "audio/pcm;rate=16000",
                            "data": base64.b64encode(chunk).decode("ascii"),
                        }
                    }
                }
                await ws.send(json.dumps(msg))

        async def _receiver() -> None:
            nonlocal reconnect_flag
            async for raw in ws:
                text_json = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
                payload = json.loads(text_json)
                if "goAway" in payload:
                    reconnect_flag = True
                    break
                sc = payload.get("serverContent")
                if not sc:
                    continue
                await self._handle_server_content(sc)

        send_task = asyncio.create_task(_sender())
        recv_task = asyncio.create_task(_receiver())
        try:
            done, pending = await asyncio.wait(
                {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for p in pending:
                p.cancel()
            for d in done:
                exc = d.exception()
                if exc and not isinstance(exc, asyncio.CancelledError):
                    raise exc
        finally:
            send_task.cancel()
            recv_task.cancel()
        return reconnect_flag

    async def _handle_server_content(self, sc: dict) -> None:
        src_code = lang_to_short_code(self.speaker_lang, default="fr").upper()
        now = time.perf_counter()
        t0 = self._turn_t0 or now

        if self.strategy == "translate":
            in_tr = sc.get("inputTranscription") or {}
            out_tr = sc.get("outputTranscription") or {}
            if in_tr.get("text"):
                self._in_buf += str(in_tr["text"])
            if out_tr.get("text"):
                self._out_buf += str(out_tr["text"])

            turn_done = bool(sc.get("turnComplete"))
            out_clean = self._out_buf.strip()
            in_clean = self._in_buf.strip()

            # Flush early on clean sentence boundary if continuous narration exceeds 95 chars
            sentence_ready = (
                len(out_clean) >= 95 and out_clean[-1:] in (".", "?", "!")
            )

            if (turn_done or sentence_ready) and out_clean:
                self._in_buf = ""
                self._out_buf = ""
                self._turn_t0 = 0.0
                self._last_hud_emit = now
                if not is_silence_hallucination(out_clean):
                    res = Track1Result(
                        source_text=_tail_window(in_clean, 140) if in_clean else f"[{src_code} live]",
                        source_lang=str(in_tr.get("languageCode") or src_code).split("-")[0].upper(),
                        translated_text=_tail_window(out_clean, 155),
                        needs_research=not bool(self.state.get("translate_only", True)),
                        search_query=out_clean[-120:],
                    )
                    await self.on_subtitle(res, True, t0)
            elif out_clean and (now - self._last_hud_emit >= 0.42):
                # Stream smooth live partial English captions while the speaker is mid-sentence
                self._last_hud_emit = now
                res = Track1Result(
                    source_text=_tail_window(in_clean, 120),
                    source_lang=src_code,
                    translated_text=_tail_window(out_clean, 145),
                    needs_research=False,
                    search_query="",
                )
                await self.on_subtitle(res, False, t0)
            elif turn_done:
                self._in_buf = ""
                self._out_buf = ""
                self._turn_t0 = 0.0
            return

        # Strategy 2: gemini-transcribe-live-1 (<420ms text-only STT) -> gemini-3.5-flash-lite
        final_in = sc.get("inputTranscription") or {}
        if final_in.get("text"):
            committed_src = str(final_in["text"]).strip()
            detected_lang = str(final_in.get("languageCode") or src_code).split("-")[0].upper()
            self._turn_t0 = 0.0
            if committed_src and not is_silence_hallucination(committed_src):
                translate_only = bool(self.state.get("translate_only", True))
                prev_ctx = str(self.state.get("prev_context", ""))
                t1 = await asyncio.to_thread(
                    run_track1_from_text,
                    committed_src,
                    your_lang=self.your_lang,
                    speaker_lang=self.speaker_lang,
                    translate_only=translate_only,
                    prev_context=prev_ctx,
                )
                t1_fixed = Track1Result(
                    source_text=committed_src,
                    source_lang=detected_lang or t1.source_lang,
                    translated_text=t1.translated_text,
                    needs_research=t1.needs_research,
                    search_query=t1.search_query,
                )
                await self.on_subtitle(t1_fixed, True, t0)
