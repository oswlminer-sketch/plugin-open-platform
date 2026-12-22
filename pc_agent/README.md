# MemoMind PC Parallel Conversation Agent (`pc_agent/` — Pure Google Gemini Stack)

Exclusively powered by **Google Gemini** (`GEMINI_API_KEY`):
- **Live Streaming Speech Translation (`BidiGenerateContent` WebSocket):** `gemini-4-live-translate` (simultaneous French `inputTranscription` + English `outputTranscription` with built-in wearable echo handling).
- **Sub-420 ms Text-Only Streaming STT Cascade (`--live-engine transcribe-live`):** `gemini-transcribe-live-1` WebSocket + `gemini-3.5-flash-lite`.
- **Direct Glasses `0x2024` Opus `audio/ogg` & Fast Multimodal Fallback:** `gemini-3.5-flash-lite`.
- **Track 2 Grounded Research & Original-Language Reply:** `gemini-4-hydrogen` with native **Gemini Grounding with Google Search** + local `pc_agent/knowledge_base/` RAG.

Supports **two deployment modes**:
1. **Direct Windows PC ↔ Physical Glasses over Bluetooth (`live_french_translate.py` / `direct_bt_glasses.py`)** — **No Phone App or `Developer Workspace` required!**
2. **Paired Custom Plugins (`server.py` + `live-conv-agent.mmpkg` + `live_conv_agent.gmp`)** — For Desktop Studio simulator or whitelisted Phone App `Developer Workspace`.

---

## Mode A: Direct PC ↔ Physical Glasses Live French → English Translation

1. Put the MemoMind glasses **on your head** (unfolded and awake) and ensure they are connected in **Windows Settings → Bluetooth & devices**.
2. If playing a French video **on the same PC**, set Windows Speaker Output to **PC Speakers** (not the glasses) so the microphone hears the video clearly.
3. Run in PowerShell (`D:\Code\Memo`):

```powershell
cd D:\Code\Memo
git pull origin main
py -m pip install -r pc_agent\requirements.txt

# Set once in PowerShell (or paste when prompted — saved locally to gitignored pc_agent\.env):
$env:GEMINI_API_KEY = "AIza..."

# Start live French -> English video subtitles on your lenses:
py pc_agent\live_french_translate.py --mic pc
```

### Engine & Microphone Flags
- `--live-engine live-translate` — Force persistent WebSocket `gemini-4-live-translate` (default in `auto` on PC mic)
- `--live-engine transcribe-live` — Force sub-420 ms text-only `gemini-transcribe-live-1` + `gemini-3.5-flash-lite`
- `--live-engine flash-lite` — Use chunked `gemini-3.5-flash-lite`
- `--mic pc` / `--mic glasses` / `--mic auto` — Select Windows `16 kHz` PCM mic or Glasses `0x2024` Opus SPP mic

---

## Mode B: Phone Relay / Desktop Studio Server (`server.py`)

```powershell
cd D:\Code\Memo
py pc_agent\server.py
```

## Adding Your Own Local Notes / Knowledge Base
Drop any `.md`, `.txt`, or `.json` files into `pc_agent/knowledge_base/`. They are indexed automatically at startup (`<2 ms` search) alongside Gemini's Google Search grounding.
