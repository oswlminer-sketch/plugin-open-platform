"""Pure-Gemini Speech, Live Translation, and Grounded Research Providers for MemoMind Glasses.

Exclusively uses Google Gemini models (`GEMINI_API_KEY`):
  - Live Streaming Translation (WebSocket): `gemini-4-live-translate` (see gemini_live.py)
  - Live Streaming Transcription (WebSocket): `gemini-transcribe-live-1` + `gemini-3.5-flash-lite`
  - Fast Multimodal / Opus Ogg & Text Translation (REST): `gemini-3.5-flash-lite`
    (automatic fallback chain: `gemini-3.5-flash-lite` -> `gemini-3.8-flash` -> `gemini-3.1-flash-lite`)
  - Track 2 Grounded Research + Original-Language Reply: `gemini-4-hydrogen`
    (with native Gemini Grounding with Google Search + local knowledge base RAG)
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from knowledge import RetrievedSnippet

ENV_PATH = Path(__file__).resolve().parent / ".env"

# Recommended Dec 2026 Gemini model hierarchy
GEMINI_FAST_AUDIO_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
)

GEMINI_RESEARCH_MODELS = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
)

GEMINI_LIVE_TRANSLATE_MODEL = "gemini-4-live-translate"
GEMINI_LIVE_TRANSCRIBE_MODEL = "gemini-transcribe-live-1"

LANG_TO_BCP47 = {
    "french": "fr-FR",
    "fr": "fr-FR",
    "français": "fr-FR",
    "francais": "fr-FR",
    "fr-fr": "fr-FR",
    "fr-ca": "fr-CA",
    "english": "en-US",
    "en": "en-US",
    "en-us": "en-US",
    "spanish": "es-ES",
    "es": "es-ES",
    "japanese": "ja-JP",
    "ja": "ja-JP",
    "german": "de-DE",
    "de": "de-DE",
    "italian": "it-IT",
    "it": "it-IT",
    "portuguese": "pt-BR",
    "pt": "pt-BR",
    "chinese": "zh-CN",
    "zh": "zh-CN",
    "korean": "ko-KR",
    "ko": "ko-KR",
}

LANG_TO_SHORT = {k: v.split("-")[0] for k, v in LANG_TO_BCP47.items()}


def load_local_dotenv(dotenv_path: Path = ENV_PATH) -> None:
    """Load GEMINI_API_KEY from local gitignored pc_agent/.env into os.environ if not set."""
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
    """Persist GEMINI_API_KEY locally in gitignored pc_agent/.env on the user's PC."""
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


def get_gemini_api_key() -> str:
    load_local_dotenv()
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def has_live_audio_provider() -> bool:
    return bool(get_gemini_api_key())


def detect_available_providers() -> list[str]:
    if get_gemini_api_key():
        return [
            f"gemini-live ({GEMINI_LIVE_TRANSLATE_MODEL})",
            f"gemini-fast ({GEMINI_FAST_AUDIO_MODELS[0]})",
            f"gemini-research ({GEMINI_RESEARCH_MODELS[0]})",
        ]
    return ["demo (set GEMINI_API_KEY for live Gemini models)"]


def lang_to_bcp47(lang_name: str) -> str | None:
    norm = (lang_name or "").strip().lower()
    if not norm or "auto" in norm:
        return None
    return LANG_TO_BCP47.get(norm)


def lang_to_short_code(lang_name: str, default: str = "en") -> str:
    norm = (lang_name or "").strip().lower()
    if not norm or "auto" in norm:
        return default
    return LANG_TO_SHORT.get(norm, norm[:2])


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


def is_silence_hallucination(text: str) -> bool:
    t = text.strip().lower().rstrip(".!?,")
    if not t or len(t) <= 1:
        return True
    return any(h in t for h in _HALLUCINATION_PHRASES)


def _post_json(url: str, payload: dict, timeout: float = 8.0) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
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


# Remember first working model per tuple so fallback discovery only happens once per session
_WORKING_MODEL_CACHE: dict[tuple[str, ...], str] = {}


def _gemini_generate_json(
    prompt: str,
    *,
    model_candidates: tuple[str, ...] = GEMINI_FAST_AUDIO_MODELS,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
    use_google_search: bool = False,
    timeout: float = 7.5,
) -> tuple[dict, bool]:
    """Call Gemini generateContent with automatic model-tier fallback and zero thinking delay."""
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")

    cached = _WORKING_MODEL_CACHE.get(model_candidates)
    ordered = (cached, *[m for m in model_candidates if m != cached]) if cached else model_candidates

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

    last_err: Exception | None = None
    for model_id in ordered:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_id}:generateContent?key={urllib.parse.quote(api_key)}"
        )
        gen_cfg: dict = {
            "temperature": 0.1,
            "thinkingConfig": {"thinkingBudget": 0},
        }
        # Note: some Gemini endpoints disallow responseMimeType=application/json simultaneously with google_search tool
        if not use_google_search:
            gen_cfg["responseMimeType"] = "application/json"

        payload: dict = {
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
        }
        if use_google_search:
            payload["tools"] = [{"google_search": {}}]

        try:
            resp = _post_json(url, payload, timeout=timeout)
            cand = (resp.get("candidates") or [{}])[0]
            resp_parts = cand.get("content", {}).get("parts") or [{}]
            text_chunks = [str(p.get("text") or "") for p in resp_parts if p.get("text")]
            joined_text = "\n".join(text_chunks) or "{}"
            grounded = bool(cand.get("groundingMetadata"))
            parsed = _extract_json_object(joined_text)
            _WORKING_MODEL_CACHE[model_candidates] = model_id
            return parsed, grounded
        except urllib.error.HTTPError as http_exc:
            # Retry without thinkingConfig if a model rejects thinkingBudget=0, else try next candidate
            err_body = ""
            try:
                err_body = http_exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if http_exc.code == 400 and "thinking" in err_body.lower():
                payload["generationConfig"].pop("thinkingConfig", None)
                try:
                    resp = _post_json(url, payload, timeout=timeout)
                    cand = (resp.get("candidates") or [{}])[0]
                    resp_parts = cand.get("content", {}).get("parts") or [{}]
                    joined_text = "\n".join(str(p.get("text") or "") for p in resp_parts if p.get("text")) or "{}"
                    grounded = bool(cand.get("groundingMetadata"))
                    parsed = _extract_json_object(joined_text)
                    _WORKING_MODEL_CACHE[model_candidates] = model_id
                    return parsed, grounded
                except Exception as retry_exc:
                    last_err = retry_exc
                    continue
            last_err = RuntimeError(f"Gemini {model_id} HTTP {http_exc.code}: {err_body[:180]}")
            if http_exc.code in (400, 403, 404, 429):
                continue
            raise last_err from http_exc
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(f"All Gemini candidate models failed: {last_err}")


# ---------------------------------------------------------------------------
# Track 1: Ultra-Fast Gemini Translation & Transcription
# ---------------------------------------------------------------------------

def run_track1_from_text(
    utterance: str,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str = "gemini",
    translate_only: bool = False,
    prev_context: str = "",
) -> Track1Result:
    if mode == "demo" or not get_gemini_api_key():
        return _demo_track1(utterance, your_lang=your_lang)

    src_short = lang_to_short_code(speaker_lang, default="FR").upper()
    ctx_line = (
        f"Previous subtitle context (for continuity only, do NOT repeat): {prev_context!r}\n"
        if prev_context
        else ""
    )

    if translate_only:
        prompt = (
            f"Translate this live {speaker_lang} transcript naturally and concisely into {your_lang}.\n"
            f"{ctx_line}"
            f"Transcript: {utterance!r}\n"
            f'Return JSON only: {{"source_lang": "{src_short}", "translated_text": "..."}}'
        )
        data, _ = _gemini_generate_json(
            prompt, model_candidates=GEMINI_FAST_AUDIO_MODELS, timeout=5.5
        )
        return Track1Result(
            source_text=utterance,
            source_lang=str(data.get("source_lang") or src_short).upper(),
            translated_text=str(data.get("translated_text") or utterance),
            needs_research=False,
            search_query="",
        )

    prompt = (
        f"You are a low-latency real-time smart-glasses conversation translator.\n"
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
    data, _ = _gemini_generate_json(prompt, model_candidates=GEMINI_FAST_AUDIO_MODELS, timeout=6.5)
    return Track1Result(
        source_text=utterance,
        source_lang=str(data.get("source_lang") or src_short).upper(),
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
    mode: str = "gemini",
    translate_only: bool = False,
    prev_context: str = "",
) -> Track1Result | None:
    """Single-hop Gemini 3.5 Flash-Lite audio transcription + translation (`audio/ogg` Opus or `audio/wav`)."""
    if mode == "demo":
        return Track1Result(
            source_text="Bienvenue à tous dans cette édition spéciale consacrée à l'économie et aux nouvelles technologies.",
            source_lang="FR",
            translated_text="[Demo Mode] Welcome everyone to this special edition focused on the economy and new technologies.",
            needs_research=not translate_only,
            search_query="" if translate_only else "French economy new technologies report",
        )

    if not get_gemini_api_key():
        return None

    src_short = lang_to_short_code(speaker_lang, default="FR").upper()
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
            "If the clip contains only silence, background music, or unintelligible noise, return empty strings.\n"
            f'Return JSON with exact keys: {{"source_text": "...", "source_lang": "{src_short}", "translated_text": "..."}}'
        )
    else:
        prompt = (
            f"Transcribe this {speaker_lang} speech audio and translate it into {your_lang}.\n"
            f"{ctx_hint}"
            "If there is no intelligible speech, set source_text to empty string.\n"
            "Return JSON with exact keys: source_text, source_lang, translated_text, needs_research (bool), search_query (English)."
        )

    data, _ = _gemini_generate_json(
        prompt,
        model_candidates=GEMINI_FAST_AUDIO_MODELS,
        audio_bytes=audio_bytes,
        audio_mime=mime_type,
        timeout=7.5,
    )
    src = str(data.get("source_text") or "").strip()
    tr = str(data.get("translated_text") or "").strip()
    if not src or not tr or is_silence_hallucination(src):
        return None
    return Track1Result(
        source_text=src,
        source_lang=str(data.get("source_lang") or src_short).upper(),
        translated_text=tr,
        needs_research=False if translate_only else bool(data.get("needs_research", False)),
        search_query="" if translate_only else str(data.get("search_query") or src),
    )


def run_track1_from_ogg(
    ogg_bytes: bytes,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str = "gemini",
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
# Track 2: Gemini 4 Hydrogen Grounded Research + Original-Language Reply
# ---------------------------------------------------------------------------

def synthesize_track2_answer(
    track1: Track1Result,
    snippets: list[RetrievedSnippet],
    *,
    your_lang: str,
    mode: str = "gemini",
) -> Track2Answer:
    sources = sorted({s.source for s in snippets})
    if mode == "demo" or not get_gemini_api_key():
        return _demo_track2(track1, snippets, your_lang=your_lang)

    use_search_grounding = len(snippets) == 0 or snippets[0].score < 3.0
    context_block = "\n\n".join(f"[{s.source}] {s.text}" for s in snippets) or (
        "(Use Google Search grounding or verified knowledge to answer accurately.)"
    )
    prompt = (
        "You are a smart-glasses teleprompter assistant helping the wearer reply in a live conversation.\n"
        f"Speaker's utterance ({track1.source_lang}): {track1.source_text!r}\n"
        f"Translation ({your_lang}): {track1.translated_text!r}\n\n"
        f"Local knowledge-base facts:\n{context_block}\n\n"
        "Write a natural, spoken-style reply IN THE SPEAKER'S ORIGINAL LANGUAGE "
        f"({track1.source_lang}) that the wearer can read aloud off a 600x350 smart-glasses HUD.\n"
        "Keep it strictly under 28 words (1-2 crisp sentences). Include a very short meaning gloss "
        f"in {your_lang} (under 12 words) so the wearer knows what they are saying.\n"
        'Return ONLY a valid JSON object with exact keys: {"answer_in_source_lang": "...", "meaning_gloss": "..."}'
    )
    try:
        data, grounded = _gemini_generate_json(
            prompt,
            model_candidates=GEMINI_RESEARCH_MODELS,
            use_google_search=use_search_grounding,
            timeout=8.5,
        )
        if grounded and "google_search" not in sources:
            sources.append("gemini_google_search")
    except Exception:
        data, _ = _gemini_generate_json(
            prompt,
            model_candidates=GEMINI_FAST_AUDIO_MODELS,
            use_google_search=False,
            timeout=7.0,
        )
    if not sources:
        sources = ["gemini"]

    return Track2Answer(
        answer_in_source_lang=str(data.get("answer_in_source_lang") or ""),
        meaning_gloss=str(data.get("meaning_gloss") or ""),
        source_lang=track1.source_lang,
        sources_used=sources,
    )


# ---------------------------------------------------------------------------
# Offline Demo Fallback (Only used when --mode demo or no GEMINI_API_KEY)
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
    if any(w in u.lower() for w in ("quelles", "banque", "taux", "bonjour", "combien", "bienvenue", "france", "lunettes")):
        return Track1Result(
            source_text=u,
            source_lang="FR",
            translated_text="Hello everyone! Today in this video we analyze why smart glasses transform real-time translation.",
            needs_research=("?" in u or "banque" in u.lower()),
            search_query="Bank of Canada policy interest rate latest announcement" if "banque" in u.lower() else "",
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
        fact_hint = snippets[0].text[:95] + "…" if snippets else "Vérifié en direct."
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
