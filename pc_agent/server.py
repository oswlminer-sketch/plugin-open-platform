#!/usr/bin/env python3
"""MemoMind PC Parallel Conversation Agent Server (Track 1 Fast Translation + Track 2 Async Research).

Usage on Windows (inside D:\\Code\\Memo):
    pip install websockets
    py pc_agent\\server.py

Optional cloud keys (auto-detected if set; otherwise runs in zero-key Demo Mode):
    $env:GEMINI_API_KEY="your-key"
    # or $env:OPENAI_API_KEY="your-key"
    # or $env:DEEPGRAM_API_KEY="your-key"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import time
from pathlib import Path

import websockets

from knowledge import LocalKnowledgeBase, live_web_search
from ogg_opus import unpack_ws_opus_frame, wrap_opus_frames_to_ogg
from providers import (
    Track1Result,
    detect_available_providers,
    run_track1_from_ogg,
    run_track1_from_text,
    synthesize_track2_answer,
)

HERE = Path(__file__).resolve().parent
KB_DIR = HERE / "knowledge_base"


def get_lan_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


class SessionState:
    def __init__(self, mode: str, kb: LocalKnowledgeBase) -> None:
        self.mode = mode
        self.kb = kb
        self.your_lang = "English"
        self.speaker_lang = "Auto-Detect"
        self.active_opus_frames: list[bytes] = []
        self.silence_frames = 0
        self.total_chunks = 0
        self.demo_mic_cooldown_until = 0.0
        self.bg_tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)


async def send_json(ws, payload: dict) -> None:
    try:
        await ws.send(json.dumps(payload, ensure_ascii=False))
    except websockets.ConnectionClosed:
        pass


async def stream_track1_and_launch_track2(
    ws,
    session: SessionState,
    track1: Track1Result,
    t0: float,
    *,
    simulate_streaming_tokens: bool = False,
) -> None:
    # 1. Speculatively launch Track 2 Research IMMEDIATELY in parallel before even finishing partial UI streaming!
    research_task: asyncio.Task | None = None
    if track1.needs_research and track1.search_query:
        research_task = asyncio.create_task(
            run_track2_pipeline(ws, session, track1, t0)
        )

    # 2. Emit Track 1 Live Translation (partial -> final)
    words = track1.translated_text.split()
    if simulate_streaming_tokens and len(words) > 4:
        mid = max(2, len(words) // 2)
        await send_json(
            ws,
            {
                "type": "translation",
                "sourceLang": track1.source_lang,
                "text": " ".join(words[:mid]),
                "isFinal": False,
            },
        )
        await asyncio.sleep(0.09)

    t1_ms = int((time.perf_counter() - t0) * 1000)
    await send_json(
        ws,
        {
            "type": "translation",
            "sourceLang": track1.source_lang,
            "text": track1.translated_text,
            "isFinal": True,
            "latencyMs": t1_ms,
        },
    )
    print(f"  [Track 1 · {t1_ms}ms] ({track1.source_lang}->{session.your_lang}) {track1.translated_text}")

    if research_task is not None:
        await research_task


async def run_track2_pipeline(
    ws,
    session: SessionState,
    track1: Track1Result,
    t0: float,
) -> None:
    query = track1.search_query
    await send_json(
        ws,
        {
            "type": "research_status",
            "text": f"Researching: {query[:48]}…",
        },
    )

    # Search local Markdown/text knowledge base (<2 ms) + parallel live web search if local score is low
    local_hits = session.kb.search(f"{query} {track1.source_text}", top_k=3)
    web_hits = []
    if len(local_hits) < 2 or local_hits[0].score < 3.0:
        web_hits = await asyncio.to_thread(live_web_search, query, 2, 1.5)

    combined = (local_hits + web_hits)[:4]
    answer = await asyncio.to_thread(
        synthesize_track2_answer,
        track1,
        combined,
        your_lang=session.your_lang,
        mode=session.mode,
    )
    t2_ms = int((time.perf_counter() - t0) * 1000)
    await send_json(
        ws,
        {
            "type": "answer_card",
            "answer": answer.answer_in_source_lang,
            "gloss": answer.meaning_gloss,
            "sourceLang": answer.source_lang,
            "sources": answer.sources_used,
            "latencyMs": t2_ms,
        },
    )
    print(
        f"  [Track 2 · {t2_ms}ms] ({answer.source_lang} via {answer.sources_used}) "
        f"{answer.answer_in_source_lang} | [{answer.meaning_gloss}]"
    )


async def process_opus_utterance(
    ws,
    session: SessionState,
    opus_frames: list[bytes],
) -> None:
    t0 = time.perf_counter()
    ogg_bytes = wrap_opus_frames_to_ogg(opus_frames)
    try:
        track1 = await asyncio.to_thread(
            run_track1_from_ogg,
            ogg_bytes,
            your_lang=session.your_lang,
            speaker_lang=session.speaker_lang,
            mode=session.mode,
        )
    except Exception as exc:
        print(f"  [Track 1 Error] {exc}")
        return
    if track1 is None or not track1.translated_text:
        return
    await stream_track1_and_launch_track2(ws, session, track1, t0)


async def handle_binary_opus(ws, session: SessionState, raw: bytes) -> None:
    chunk = unpack_ws_opus_frame(raw)
    if chunk is None:
        return
    session.total_chunks += 1

    # Opus VBR packet-size speech activity heuristic:
    # DTX/silence frames at 16 kHz mono 20 ms are tiny (<= 12 bytes); active speech is typically 28-80+ bytes.
    avg_bytes = sum(len(f) for f in chunk.frames) / len(chunk.frames)
    is_speech = avg_bytes >= 22.0

    if session.total_chunks % 20 == 1:
        await send_json(
            ws,
            {
                "type": "audio_ack",
                "seq": chunk.sequence,
                "rmsDb": f"{int(avg_bytes)}B/20ms {'SPEECH' if is_speech else 'idle'}",
            },
        )

    if is_speech:
        session.active_opus_frames.extend(chunk.frames)
        session.silence_frames = 0
    elif session.active_opus_frames:
        session.silence_frames += len(chunk.frames)
        session.active_opus_frames.extend(chunk.frames)

    # Flush utterance on ~360 ms pause after >= 600 ms of speech, or cap at 3.2 s (160 x 20 ms frames)
    n_frames = len(session.active_opus_frames)
    should_flush = (n_frames >= 30 and session.silence_frames >= 18) or (n_frames >= 160)
    if should_flush:
        utterance_frames = session.active_opus_frames[:]
        session.active_opus_frames.clear()
        session.silence_frames = 0

        providers = detect_available_providers()
        is_demo_only = session.mode == "demo" or providers == ["demo"]
        now = time.monotonic()
        if is_demo_only:
            if now < session.demo_mic_cooldown_until:
                return
            session.demo_mic_cooldown_until = now + 5.0
        session.spawn(process_opus_utterance(ws, session, utterance_frames))


async def handle_text_message(ws, session: SessionState, raw_text: str) -> None:
    try:
        msg = json.loads(raw_text)
    except json.JSONDecodeError:
        return

    mtype = msg.get("type")
    if mtype == "config":
        session.your_lang = str(msg.get("yourLang") or session.your_lang)
        session.speaker_lang = str(msg.get("speakerLang") or session.speaker_lang)
        print(f"  [Config] Top HUD={session.your_lang} | Speaker={session.speaker_lang}")

    elif mtype == "stream_start":
        session.active_opus_frames.clear()
        session.silence_frames = 0
        print(f"  [Mic Stream Started] {msg.get('resolved')}")

    elif mtype == "stream_stop":
        if len(session.active_opus_frames) >= 20:
            rem = session.active_opus_frames[:]
            session.active_opus_frames.clear()
            session.spawn(process_opus_utterance(ws, session, rem))
        else:
            session.active_opus_frames.clear()
        print("  [Mic Stream Stopped]")

    elif mtype == "simulate_utterance":
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        session.your_lang = str(msg.get("yourLang") or session.your_lang)
        session.speaker_lang = str(msg.get("speakerLang") or session.speaker_lang)
        t0 = time.perf_counter()
        print(f"\n[Simulated Utterance] {text}")
        try:
            track1 = await asyncio.to_thread(
                run_track1_from_text,
                text,
                your_lang=session.your_lang,
                speaker_lang=session.speaker_lang,
                mode=session.mode,
            )
            session.spawn(
                stream_track1_and_launch_track2(
                    ws, session, track1, t0, simulate_streaming_tokens=True
                )
            )
        except Exception as exc:
            await send_json(ws, {"type": "research_status", "text": f"Error: {exc}"})


async def ws_client_handler(ws, *, mode: str, kb: LocalKnowledgeBase) -> None:
    peer = ws.remote_address
    providers = detect_available_providers()
    effective_mode = "demo" if (mode == "demo" or providers == ["demo"]) else mode
    print(f"[+] Phone connected from {peer} (mode={effective_mode}, providers={providers})")

    session = SessionState(mode=mode, kb=kb)
    await send_json(
        ws,
        {
            "type": "hello",
            "mode": effective_mode,
            "providers": providers,
            "kbChunks": len(kb.chunks),
        },
    )
    try:
        async for message in ws:
            if isinstance(message, (bytes, bytearray)):
                await handle_binary_opus(ws, session, bytes(message))
            else:
                await handle_text_message(ws, session, str(message))
    except websockets.ConnectionClosed:
        pass
    finally:
        for task in list(session.bg_tasks):
            task.cancel()
        print(f"[-] Phone disconnected: {peer}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="MemoMind PC Parallel Conversation Agent")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--mode",
        choices=("auto", "demo", "gemini", "openai", "deepgram"),
        default="auto",
        help="AI provider mode (default: auto-detect API keys, fallback to demo)",
    )
    args = parser.parse_args()

    kb = LocalKnowledgeBase(KB_DIR)
    providers = detect_available_providers()
    lan_ip = get_lan_ip()

    print("=" * 66)
    print(" MemoMind PC Parallel Conversation Agent")
    print(f" Listening on:   ws://{lan_ip}:{args.port}  (bind {args.host}:{args.port})")
    print(f" Knowledge Base: {len(kb.chunks)} chunks indexed from {KB_DIR}")
    print(f" Providers:      {', '.join(providers)} (selected mode: {args.mode})")
    if providers == ["demo"]:
        print(" Tip: Running in zero-key DEMO mode. Set GEMINI_API_KEY, OPENAI_API_KEY,")
        print("      or DEEPGRAM_API_KEY in PowerShell to enable live cloud STT + LLM.")
    print("=" * 66)

    async with websockets.serve(
        lambda ws: ws_client_handler(ws, mode=args.mode, kb=kb),
        args.host,
        args.port,
        max_size=2 * 1024 * 1024,
    ):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
