# MemoMind PC Parallel Conversation Agent (`pc_agent/`)

Runs the dual-track real-time conversation pipeline on your Windows PC (`192.168.1.138:8765`), paired with:
- **Phone Relay:** `PhoneSDK/examples/live-conv-agent` (`PhoneSDK/dist/live-conv-agent-0.1.0.mmpkg`)
- **Glasses Dual-Zone HUD:** `GlassSDK/examples/live_conv_agent` (`GlassSDK/build-host/.build/live_conv_agent/live_conv_agent.gmp`)

## Quick Start on Windows (`D:\Code\Memo`)

```powershell
cd D:\Code\Memo
py -m pip install -r pc_agent\requirements.txt

# 1. Run immediately in zero-key Demo/Test Mode:
py pc_agent\server.py

# 2. Or enable live Cloud STT + Translation + Research by setting any key(s):
$env:GEMINI_API_KEY = "your-gemini-key"
# Optional alternatives:
# $env:OPENAI_API_KEY = "your-openai-key"
# $env:DEEPGRAM_API_KEY = "your-deepgram-key"
py pc_agent\server.py
```

If Windows Defender Firewall prompts when `python.exe` binds TCP port `8765`, allow **Private networks** so your phone on the same Wi-Fi can connect to `ws://192.168.1.138:8765`.

## Adding Your Own Local Notes / Knowledge Base
Drop any `.md`, `.txt`, or `.json` files into `pc_agent/knowledge_base/`. They are indexed automatically at server startup and searched in `<2 ms` whenever the speaker asks a question.

## Glasses Temple / BLE Ring Controls
- **1x Click:** Toggle **`PINNED` / `LIVE`** on the Bottom Answer Zone so incoming conversation never overwrites the answer while you are reading it aloud (new answers queue safely in a 3-card background ring buffer).
- **2x Click (or Ring Down/Right):** Cycle through the last 3 researched answer cards.
- **3x Click:** Hands-free pause/resume of the glasses `40 ms` Opus microphone stream.
- **Long Press:** Clear/reset HUD.
