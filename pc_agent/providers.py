"""Pluggable Track 1 (Fast STT + Translation) and Track 2 (Research + Original-Lang Reply) providers.

Uses pure Python stdlib HTTPS requests so only `pip install websockets` is required on Windows.
Supports:
  - GEMINI_API_KEY   (Gemini 2.5 Flash native audio/ogg + JSON structured output)
  - OPENAI_API_KEY   (Whisper / gpt-4o-mini-transcribe + gpt-4o-mini)
  - DEEPGRAM_API_KEY (Deepgram Nova-3 native audio/ogg STT, paired with Gemini or OpenAI LLM)
  - Built-in Demo/Test mode when no API keys are set or `--mode demo` is passed.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass

from knowledge import RetrievedSnippet


@dataclass(frozen=True)
class Track1Result:
    source_text: str
    source_lang: str
    translated_text: str
    needs_research: bool
    search_query: str


@dataclass(frozen=True)
class Track2Answer:
    answer_in_source_lang: str
    meaning_gloss: str
    source_lang: str
    sources_used: list[str]


def detect_available_providers() -> list[str]:
    found: list[str] = []
    if os.environ.get("DEEPGRAM_API_KEY"):
        found.append("deepgram")
    if os.environ.get("GEMINI_API_KEY"):
        found.append("gemini")
    if os.environ.get("OPENAI_API_KEY"):
        found.append("openai")
    found.append("demo")
    return found


def _post_json(url: str, payload: dict, headers: dict[str, str], timeout: float = 8.0) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_json_object(raw_text: str) -> dict:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    return json.loads(cleaned)


# ---------------------------------------------------------------------------
# Cloud Audio STT + Fast Translation (Track 1)
# ---------------------------------------------------------------------------

def _deepgram_stt_ogg(ogg_bytes: bytes, api_key: str) -> tuple[str, str]:
    url = "https://api.deepgram.com/v1/listen?model=nova-3&smart_format=true&detect_language=true"
    req = urllib.request.Request(
        url,
        data=ogg_bytes,
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": "audio/ogg",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    channel = (data.get("results", {}).get("channels") or [{}])[0]
    alt = (channel.get("alternatives") or [{}])[0]
    transcript = str(alt.get("transcript") or "").strip()
    detected = str(channel.get("detected_language") or "auto").upper()
    return transcript, detected


def _openai_stt_ogg(ogg_bytes: bytes, api_key: str) -> str:
    boundary = f"----MemoMindBoundary{uuid.uuid4().hex}"
    parts = [
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="model"\r\n\r\n'
        "gpt-4o-mini-transcribe\r\n",
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="speech.ogg"\r\n'
        "Content-Type: audio/ogg\r\n\r\n",
    ]
    body = (
        parts[0].encode("utf-8")
        + parts[1].encode("utf-8")
        + ogg_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("text") or "").strip()


def _llm_json(prompt: str, *, mode: str, audio_ogg: bytes | None = None) -> dict:
    gemini_key = os.environ.get("GEMINI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    if (mode in ("auto", "gemini", "deepgram")) and gemini_key:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash:generateContent?key={urllib.parse.quote(gemini_key)}"
        )
        parts: list[dict] = []
        if audio_ogg is not None:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "audio/ogg",
                        "data": base64.b64encode(audio_ogg).decode("ascii"),
                    }
                }
            )
        parts.append({"text": prompt})
        resp = _post_json(
            url,
            {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "temperature": 0.2,
                    "responseMimeType": "application/json",
                },
            },
            headers={},
            timeout=7.5,
        )
        cand = (resp.get("candidates") or [{}])[0]
        text = ((cand.get("content", {}).get("parts") or [{}])[0]).get("text", "{}")
        return _extract_json_object(text)

    if (mode in ("auto", "openai", "deepgram")) and openai_key:
        resp = _post_json(
            "https://api.openai.com/v1/chat/completions",
            {
                "model": "gpt-4o-mini",
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "Return compact valid JSON only."},
                    {"role": "user", "content": prompt},
                ],
            },
            headers={"Authorization": f"Bearer {openai_key}"},
            timeout=7.5,
        )
        text = resp["choices"][0]["message"]["content"]
        return _extract_json_object(text)

    raise RuntimeError("No cloud LLM key configured (GEMINI_API_KEY or OPENAI_API_KEY)")


def run_track1_from_text(
    utterance: str,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str,
) -> Track1Result:
    if mode == "demo" or not (os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENAI_API_KEY")):
        return _demo_track1(utterance, your_lang=your_lang)

    prompt = (
        f"You are a low-latency real-time conversation translator.\n"
        f"Wearer's display language: {your_lang}\n"
        f"Speaker's hint language: {speaker_lang}\n"
        f"Utterance: {utterance!r}\n\n"
        "Return JSON with exact keys:\n"
        '  "source_lang": short detected language name (e.g. "JA", "ES", "FR", "EN"),\n'
        f'  "translated_text": natural concise translation in {your_lang},\n'
        '  "needs_research": boolean (true if the speaker asked a question, requested facts/numbers, or made a verifiable claim),\n'
        '  "search_query": concise English search query to look up the answer (empty string if needs_research is false).'
    )
    data = _llm_json(prompt, mode=mode)
    return Track1Result(
        source_text=utterance,
        source_lang=str(data.get("source_lang") or "AUTO"),
        translated_text=str(data.get("translated_text") or utterance),
        needs_research=bool(data.get("needs_research", True)),
        search_query=str(data.get("search_query") or utterance),
    )


def run_track1_from_ogg(
    ogg_bytes: bytes,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str,
) -> Track1Result | None:
    dg_key = os.environ.get("DEEPGRAM_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    if mode == "demo" or not (dg_key or gemini_key or openai_key):
        return Track1Result(
            source_text="500台を注文した場合、最短の納期と単価はどうなりますか？",
            source_lang="JA",
            translated_text="[Demo Mic Trigger] If we order 500 units, what is the earliest lead time and unit price?",
            needs_research=True,
            search_query="500 units lead time unit pricing",
        )

    # Path A: Deepgram Nova-3 STT -> fast LLM translation/intent
    if dg_key and (gemini_key or openai_key) and mode in ("auto", "deepgram"):
        transcript, _ = _deepgram_stt_ogg(ogg_bytes, dg_key)
        if not transcript:
            return None
        return run_track1_from_text(
            transcript, your_lang=your_lang, speaker_lang=speaker_lang, mode=mode
        )

    # Path B: Gemini 2.5 Flash direct single-hop audio/ogg -> translation + intent
    if gemini_key and mode in ("auto", "gemini"):
        prompt = (
            f"Transcribe this speech audio and translate it into {your_lang} (speaker hint: {speaker_lang}). "
            "If there is no intelligible speech, set source_text to empty string.\n"
            "Return JSON with exact keys: source_text, source_lang, translated_text, needs_research (bool), search_query (English)."
        )
        data = _llm_json(prompt, mode="gemini", audio_ogg=ogg_bytes)
        src = str(data.get("source_text") or "").strip()
        if not src:
            return None
        return Track1Result(
            source_text=src,
            source_lang=str(data.get("source_lang") or "AUTO"),
            translated_text=str(data.get("translated_text") or src),
            needs_research=bool(data.get("needs_research", False)),
            search_query=str(data.get("search_query") or src),
        )

    # Path C: OpenAI audio transcription -> gpt-4o-mini translation + intent
    if openai_key:
        transcript = _openai_stt_ogg(ogg_bytes, openai_key)
        if not transcript:
            return None
        return run_track1_from_text(
            transcript, your_lang=your_lang, speaker_lang=speaker_lang, mode="openai"
        )

    return None


# ---------------------------------------------------------------------------
# Track 2: Answer Synthesis in the Speaker's Original Language
# ---------------------------------------------------------------------------

def synthesize_track2_answer(
    track1: Track1Result,
    snippets: list[RetrievedSnippet],
    *,
    your_lang: str,
    mode: str,
) -> Track2Answer:
    sources = sorted({s.source for s in snippets}) or ["llm"]
    if mode == "demo" or not (os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENAI_API_KEY")):
        return _demo_track2(track1, snippets, your_lang=your_lang)

    context_block = "\n\n".join(f"[{s.source}] {s.text}" for s in snippets) or "(No external snippets matched; answer from general knowledge if certain, or state briefly what needs checking.)"
    prompt = (
        "You are a smart-glasses teleprompter assistant helping the wearer reply in a live conversation.\n"
        f"Speaker's utterance ({track1.source_lang}): {track1.source_text!r}\n"
        f"Translation ({your_lang}): {track1.translated_text!r}\n\n"
        f"Retrieved verified facts:\n{context_block}\n\n"
        "Write a natural, spoken-style reply IN THE SPEAKER'S ORIGINAL LANGUAGE "
        f"({track1.source_lang}) that the wearer can read aloud off a 600x350 smart-glasses HUD.\n"
        "Keep it strictly under 28 words (1-2 crisp sentences). Include a very short meaning gloss "
        f"in {your_lang} (under 12 words) so the wearer knows what they are saying.\n"
        'Return JSON with exact keys: "answer_in_source_lang", "meaning_gloss".'
    )
    data = _llm_json(prompt, mode=mode)
    return Track2Answer(
        answer_in_source_lang=str(data.get("answer_in_source_lang") or ""),
        meaning_gloss=str(data.get("meaning_gloss") or ""),
        source_lang=track1.source_lang,
        sources_used=sources,
    )


# ---------------------------------------------------------------------------
# Zero-Key Built-in Demo / Test Mode
# ---------------------------------------------------------------------------

def _demo_track1(utterance: str, *, your_lang: str) -> Track1Result:
    u = utterance.strip()
    if any("\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff" for ch in u):
        return Track1Result(
            source_text=u,
            source_lang="JA",
            translated_text="If we order 500 units, what is the earliest lead time and unit price?",
            needs_research=True,
            search_query="500 units lead time unit pricing",
        )
    if "¿" in u or any(w in u.lower() for w in ("cuál", "batería", "gafas", "pantalla")):
        return Track1Result(
            source_text=u,
            source_lang="ES",
            translated_text="What is the battery life of MemoMind One glasses and the display resolution?",
            needs_research=True,
            search_query="MemoMind One battery life HUD display resolution 600 350",
        )
    if any(w in u.lower() for w in ("quelles", "banque", "taux", "bonjour", "combien")):
        return Track1Result(
            source_text=u,
            source_lang="FR",
            translated_text="What is the latest update on Bank of Canada policy interest rates?",
            needs_research=True,
            search_query="Bank of Canada policy interest rate latest announcement",
        )
    return Track1Result(
        source_text=u,
        source_lang="EN",
        translated_text=f"[{your_lang}] {u}",
        needs_research=("?" in u or len(u.split()) >= 4),
        search_query=u,
    )


def _demo_track2(
    track1: Track1Result,
    snippets: list[RetrievedSnippet],
    *,
    your_lang: str,
) -> Track2Answer:
    sources = sorted({s.source for s in snippets}) or ["demo"]
    joined = " ".join(s.text for s in snippets)

    if track1.source_lang == "JA":
        return Track2Answer(
            answer_in_source_lang="500台でしたら単価420米ドル（送料込）、発注確定から7営業日で出荷可能です。",
            meaning_gloss="$420 USD/unit incl. freight, ships in 7 business days.",
            source_lang="JA",
            sources_used=sources,
        )
    if track1.source_lang == "ES":
        return Track2Answer(
            answer_in_source_lang="La pantalla es de 600×350 píxeles con 16 niveles de verde, y la batería dura de 12 a 14 horas.",
            meaning_gloss="600x350 16-level green HUD; 12-14 hr battery (45m recharge).",
            source_lang="ES",
            sources_used=sources,
        )
    if track1.source_lang == "FR":
        fact_hint = snippets[0].text[:110] + "…" if snippets else "Vérifiez le dernier communiqué officiel."
        return Track2Answer(
            answer_in_source_lang="Nous suivons de près le taux directeur actuel de la Banque du Canada avant notre décision.",
            meaning_gloss=f"Monitoring current BoC rate ({fact_hint})",
            source_lang="FR",
            sources_used=sources,
        )
    summary = joined[:140] + "…" if joined else "Confirmed from local reference notes."
    return Track2Answer(
        answer_in_source_lang=f"Based on our specs: {summary}",
        meaning_gloss=f"Verified via {', '.join(sources)} ({your_lang})",
        source_lang=track1.source_lang,
        sources_used=sources,
    )
