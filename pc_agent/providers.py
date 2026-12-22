"""Pluggable Track 1 (Fast STT + Translation) and Track 2 (Research + Original-Lang Reply) providers.

Uses pure Python stdlib HTTPS requests so zero compiled C wheels are required on Windows Python 3.14.
Supports both Glasses 0x2024 Opus (`audio/ogg`) and Windows 16 kHz PCM (`audio/wav`) with:
  - GEMINI_API_KEY   (Gemini 2.5 Flash native audio + thinkingBudget=0 for sub-second subtitles)
  - OPENAI_API_KEY   (Single-hop /v1/audio/translations to English or gpt-4o-mini-transcribe + gpt-4o-mini)
  - DEEPGRAM_API_KEY (Deepgram Nova-3 language-pinned STT paired with Gemini or OpenAI translation)
  - Local pc_agent/.env auto-loading (gitignored) so keys stay strictly on your local PC.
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
from pathlib import Path

from knowledge import RetrievedSnippet

ENV_PATH = Path(__file__).resolve().parent / ".env"

LANG_TO_ISO = {
    "french": "fr",
    "fr": "fr",
    "français": "fr",
    "francais": "fr",
    "fr-fr": "fr",
    "fr-ca": "fr",
    "english": "en",
    "en": "en",
    "spanish": "es",
    "es": "es",
    "japanese": "ja",
    "ja": "ja",
    "german": "de",
    "de": "de",
    "italian": "it",
    "it": "it",
    "portuguese": "pt",
    "pt": "pt",
    "chinese": "zh",
    "zh": "zh",
    "korean": "ko",
    "ko": "ko",
}


def load_local_dotenv(dotenv_path: Path = ENV_PATH) -> None:
    """Load key=value pairs from local gitignored pc_agent/.env into os.environ if not already set."""
    if not dotenv_path.is_file():
        return
    try:
        for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key and val and not os.environ.get(key):
                os.environ[key] = val
    except Exception:
        pass


def save_key_to_local_dotenv(env_var: str, api_key: str, dotenv_path: Path = ENV_PATH) -> None:
    """Persist an API key locally in gitignored pc_agent/.env on the user's PC."""
    os.environ[env_var] = api_key
    existing: dict[str, str] = {}
    if dotenv_path.is_file():
        try:
            for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
                if "=" in raw_line and not raw_line.lstrip().startswith("#"):
                    k, v = raw_line.split("=", 1)
                    existing[k.strip()] = v.strip()
        except Exception:
            pass
    existing[env_var] = api_key
    lines = [f"{k}={v}" for k, v in existing.items()]
    dotenv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


load_local_dotenv()


def speaker_lang_iso(speaker_lang: str) -> str | None:
    norm = (speaker_lang or "").strip().lower()
    if not norm or "auto" in norm:
        return None
    return LANG_TO_ISO.get(norm)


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


def has_live_audio_provider() -> bool:
    load_local_dotenv()
    return bool(
        os.environ.get("GEMINI_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("DEEPGRAM_API_KEY")
    )


def detect_available_providers() -> list[str]:
    load_local_dotenv()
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


# Common Whisper/LLM silence hallucinations to filter out on quiet video pauses
_HALLUCINATION_PHRASES = frozenset(
    {
        "sous-titres réalisés para la communauté d'amara.org",
        "sous-titres réalisés par la communauté d'amara.org",
        "sous-titrage société radio-canada",
        "sous-titrage st' 501",
        "merci d'avoir regardé cette vidéo",
        "merci d'avoir regardé",
        "abonnez-vous",
        "subtitles by the amara.org community",
        "thank you for watching",
        "thanks for watching",
    }
)


def _is_silence_hallucination(text: str) -> bool:
    t = text.strip().lower().rstrip(".!?,")
    if not t or len(t) <= 1:
        return True
    return any(h in t for h in _HALLUCINATION_PHRASES)


# ---------------------------------------------------------------------------
# Cloud Audio STT + Fast Translation (Track 1)
# ---------------------------------------------------------------------------

def _deepgram_stt_audio(
    audio_bytes: bytes,
    api_key: str,
    *,
    mime_type: str = "audio/ogg",
    iso_lang: str | None = None,
) -> tuple[str, str]:
    lang_param = f"language={iso_lang}" if iso_lang else "detect_language=true"
    url = f"https://api.deepgram.com/v1/listen?model=nova-3&smart_format=true&{lang_param}"
    req = urllib.request.Request(
        url,
        data=audio_bytes,
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": mime_type,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    channel = (data.get("results", {}).get("channels") or [{}])[0]
    alt = (channel.get("alternatives") or [{}])[0]
    transcript = str(alt.get("transcript") or "").strip()
    detected = (iso_lang or str(channel.get("detected_language") or "auto")).upper()
    return transcript, detected


def _openai_multipart_audio(
    endpoint_url: str,
    audio_bytes: bytes,
    api_key: str,
    *,
    model: str,
    mime_type: str = "audio/ogg",
    iso_lang: str | None = None,
    prompt_hint: str = "",
) -> str:
    ext = "wav" if "wav" in mime_type else "ogg"
    boundary = f"----MemoMindBoundary{uuid.uuid4().hex}"
    fields: list[bytes] = []

    def _add_field(name: str, val: str) -> None:
        fields.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    _add_field("model", model)
    if iso_lang and endpoint_url.endswith("/transcriptions"):
        _add_field("language", iso_lang)
    if prompt_hint:
        _add_field("prompt", prompt_hint[-220:])

    file_hdr = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="speech.{ext}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8")

    body = b"".join(fields) + file_hdr + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        endpoint_url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6.5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("text") or "").strip()


def _llm_json(
    prompt: str,
    *,
    mode: str,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
) -> dict:
    gemini_key = os.environ.get("GEMINI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    if (mode in ("auto", "gemini", "deepgram")) and gemini_key:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash:generateContent?key={urllib.parse.quote(gemini_key)}"
        )
        parts: list[dict] = []
        if audio_bytes is not None:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": audio_mime,
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                }
            )
        parts.append({"text": prompt})
        resp = _post_json(
            url,
            {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                    # Disable reasoning latency so live subtitles return in ~450-750ms!
                    "thinkingConfig": {"thinkingBudget": 0},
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
                "temperature": 0.1,
                "max_tokens": 220,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "Return compact valid JSON only."},
                    {"role": "user", "content": prompt},
                ],
            },
            headers={"Authorization": f"Bearer {openai_key}"},
            timeout=7.0,
        )
        text = resp["choices"][0]["message"]["content"]
        return _extract_json_object(text)

    raise RuntimeError("No cloud LLM key configured (GEMINI_API_KEY or OPENAI_API_KEY)")


def _free_mymemory_translate(text: str, src_iso: str, dst_iso: str) -> str:
    """Fallback text translator when ONLY DEEPGRAM_API_KEY is configured without an LLM key."""
    q = urllib.parse.quote(text[:450])
    pair = urllib.parse.quote(f"{src_iso}|{dst_iso}")
    url = f"https://api.mymemory.translated.net/get?q={q}&langpair={pair}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MemoMindLiveAgent/1.0"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = str(data.get("responseData", {}).get("translatedText") or "").strip()
        return out or text
    except Exception:
        return text


def run_track1_from_text(
    utterance: str,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str,
    translate_only: bool = False,
    prev_context: str = "",
) -> Track1Result:
    load_local_dotenv()
    if mode == "demo" or not (os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENAI_API_KEY")):
        if os.environ.get("DEEPGRAM_API_KEY") and mode != "demo":
            src_iso = speaker_lang_iso(speaker_lang) or "fr"
            dst_iso = speaker_lang_iso(your_lang) or "en"
            tr = _free_mymemory_translate(utterance, src_iso, dst_iso)
            return Track1Result(
                source_text=utterance,
                source_lang=src_iso.upper(),
                translated_text=tr,
                needs_research=False,
                search_query="",
            )
        return _demo_track1(utterance, your_lang=your_lang)

    ctx_line = f"Previous subtitle context (for continuity only, do NOT repeat): {prev_context!r}\n" if prev_context else ""
    if translate_only:
        prompt = (
            f"Translate this live {speaker_lang} utterance naturally and concisely into {your_lang}.\n"
            f"{ctx_line}"
            f"Utterance: {utterance!r}\n"
            'Return JSON: {"source_lang": "FR", "translated_text": "..."}'
        )
        data = _llm_json(prompt, mode=mode)
        return Track1Result(
            source_text=utterance,
            source_lang=str(data.get("source_lang") or (speaker_lang_iso(speaker_lang) or "AUTO")).upper(),
            translated_text=str(data.get("translated_text") or utterance),
            needs_research=False,
            search_query="",
        )

    prompt = (
        f"You are a low-latency real-time conversation translator.\n"
        f"Wearer's display language: {your_lang}\n"
        f"Speaker's hint language: {speaker_lang}\n"
        f"{ctx_line}"
        f"Utterance: {utterance!r}\n\n"
        "Return JSON with exact keys:\n"
        '  "source_lang": short detected language code (e.g. "FR", "JA", "ES", "EN"),\n'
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


def run_track1_from_audio(
    audio_bytes: bytes,
    *,
    mime_type: str = "audio/ogg",
    your_lang: str = "English",
    speaker_lang: str = "French",
    mode: str = "auto",
    translate_only: bool = False,
    prev_context: str = "",
) -> Track1Result | None:
    """Transcribe & translate raw audio (`audio/ogg` Opus or `audio/wav` 16kHz PCM)."""
    load_local_dotenv()
    dg_key = os.environ.get("DEEPGRAM_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    iso_src = speaker_lang_iso(speaker_lang)
    iso_dst = speaker_lang_iso(your_lang) or "en"

    if mode == "demo":
        return Track1Result(
            source_text="Bienvenue à tous dans cette édition spéciale consacrée à l'économie et aux nouvelles technologies.",
            source_lang="FR",
            translated_text="[Demo Mode] Welcome everyone to this special edition focused on the economy and new technologies.",
            needs_research=not translate_only,
            search_query="" if translate_only else "French economy new technologies report",
        )

    if not (dg_key or gemini_key or openai_key):
        return None

    # Path A: Deepgram Nova-3 STT (~250ms, pinned to language=fr when French!) -> fast translation
    if dg_key and mode in ("auto", "deepgram"):
        transcript, detected = _deepgram_stt_audio(
            audio_bytes, dg_key, mime_type=mime_type, iso_lang=iso_src
        )
        if not transcript or _is_silence_hallucination(transcript):
            return None
        res = run_track1_from_text(
            transcript,
            your_lang=your_lang,
            speaker_lang=speaker_lang,
            mode=mode,
            translate_only=translate_only,
            prev_context=prev_context,
        )
        return Track1Result(
            source_text=res.source_text,
            source_lang=detected or res.source_lang,
            translated_text=res.translated_text,
            needs_research=res.needs_research,
            search_query=res.search_query,
        )

    # Path B: Gemini 2.5 Flash single-hop audio -> translation (thinkingBudget=0 -> ~450-750ms)
    if gemini_key and mode in ("auto", "gemini"):
        ctx_hint = (
            f"Previous subtitle for context continuity (do NOT repeat it): {prev_context!r}\n"
            if prev_context
            else ""
        )
        if translate_only:
            prompt = (
                f"Listen to this {speaker_lang} audio clip and translate only what is spoken in THIS clip "
                f"naturally and concisely into {your_lang}.\n"
                f"{ctx_hint}"
                "If the clip contains only silence, music, or unintelligible noise, return empty strings.\n"
                'Return JSON with exact keys: {"source_text": "...", "source_lang": "'
                + (iso_src or "FR").upper()
                + '", "translated_text": "..."}'
            )
        else:
            prompt = (
                f"Transcribe this {speaker_lang} speech audio and translate it into {your_lang}.\n"
                f"{ctx_hint}"
                "If there is no intelligible speech, set source_text to empty string.\n"
                "Return JSON with exact keys: source_text, source_lang, translated_text, needs_research (bool), search_query (English)."
            )
        data = _llm_json(prompt, mode="gemini", audio_bytes=audio_bytes, audio_mime=mime_type)
        src = str(data.get("source_text") or "").strip()
        tr = str(data.get("translated_text") or "").strip()
        if not src or not tr or _is_silence_hallucination(src):
            return None
        return Track1Result(
            source_text=src,
            source_lang=str(data.get("source_lang") or (iso_src or "FR")).upper(),
            translated_text=tr,
            needs_research=False if translate_only else bool(data.get("needs_research", False)),
            search_query="" if translate_only else str(data.get("search_query") or src),
        )

    # Path C: OpenAI audio -> single-hop /v1/audio/translations when translate_only -> English!
    if openai_key:
        if translate_only and iso_dst == "en":
            en_text = _openai_multipart_audio(
                "https://api.openai.com/v1/audio/translations",
                audio_bytes,
                openai_key,
                model="whisper-1",
                mime_type=mime_type,
                prompt_hint=prev_context,
            )
            if not en_text or _is_silence_hallucination(en_text):
                return None
            return Track1Result(
                source_text=f"[{(iso_src or 'FR').upper()} audio]",
                source_lang=(iso_src or "FR").upper(),
                translated_text=en_text,
                needs_research=False,
                search_query="",
            )

        transcript = _openai_multipart_audio(
            "https://api.openai.com/v1/audio/transcriptions",
            audio_bytes,
            openai_key,
            model="gpt-4o-mini-transcribe",
            mime_type=mime_type,
            iso_lang=iso_src,
            prompt_hint=prev_context,
        )
        if not transcript or _is_silence_hallucination(transcript):
            return None
        return run_track1_from_text(
            transcript,
            your_lang=your_lang,
            speaker_lang=speaker_lang,
            mode="openai",
            translate_only=translate_only,
            prev_context=prev_context,
        )

    return None


def run_track1_from_ogg(
    ogg_bytes: bytes,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str,
) -> Track1Result | None:
    """Backwards-compatible Ogg Opus entrypoint used by pc_agent/server.py."""
    return run_track1_from_audio(
        ogg_bytes,
        mime_type="audio/ogg",
        your_lang=your_lang,
        speaker_lang=speaker_lang,
        mode=mode,
    )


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
    load_local_dotenv()
    sources = sorted({s.source for s in snippets}) or ["llm"]
    if mode == "demo" or not (os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENAI_API_KEY")):
        return _demo_track2(track1, snippets, your_lang=your_lang)

    context_block = "\n\n".join(f"[{s.source}] {s.text}" for s in snippets) or (
        "(No external snippets matched; answer from general knowledge if certain, or state briefly what needs checking.)"
    )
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
# Zero-Key Built-in Demo / Test Mode (Interactive Text / Explicit --mode demo)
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
    if any(w in u.lower() for w in ("quelles", "banque", "taux", "bonjour", "combien", "bienvenue", "france")):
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
