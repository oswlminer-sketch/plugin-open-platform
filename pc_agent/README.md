# MemoMind PC Parallel Conversation Agent (`pc_agent/`)

Supports **two deployment modes**:
1. **Direct Windows PC ↔ Physical Glasses over Bluetooth (`direct_bt_glasses.py`)** — **No Phone App or `Developer Workspace` required!** Uses retail firmware's built-in GM Bluetooth commands (`0x7033` SPP / `0x2021` BLE GATT), built-in Native Translation/Teleprompter/Notification HUD (`0x03`/`0x04`/`0x05`), and built-in `16 kHz` Opus Mic stream (`0x2024` SPP).
2. **Paired Custom Plugins (`server.py` + `live-conv-agent.mmpkg` + `live_conv_agent.gmp`)** — For Desktop Studio simulator or whitelisted Phone App `Developer Workspace`.

---

## Mode A: Direct PC ↔ Physical Glasses over Bluetooth (No Phone App)

1. Disconnect the glasses from your phone's Bluetooth, put the glasses **on your head** (unfolded and awake), and pair/connect them in **Windows Settings → Bluetooth & devices**.
2. Run in PowerShell (`D:\Code\Memo`):

```powershell
cd D:\Code\Memo
git pull origin main
py -m pip install -r pc_agent\requirements.txt

# Optional: enable live cloud STT + LLM + RAG (otherwise starts in zero-key Demo Mode)
# $env:GEMINI_API_KEY = "your-gemini-key"
# $env:OPENAI_API_KEY = "your-openai-key"
# $env:DEEPGRAM_API_KEY = "your-deepgram-key"

py pc_agent\direct_bt_glasses.py
```

* As soon as it connects, your physical lenses will display **`[PC AGENT ONLINE]`**, and your PowerShell console will show real firmware info, battery %, and an interactive prompt (`1`, `2`, `3`, `p` to pin/unpin, or type any foreign-language question) alongside live glasses microphone capture!
* Helpful flags:
  * `py pc_agent\direct_bt_glasses.py --list-devices` — list paired Windows Bluetooth devices & MAC addresses
  * `py pc_agent\direct_bt_glasses.py --address AA:BB:CC:DD:EE:FF` — target a specific MAC address
  * `py pc_agent\direct_bt_glasses.py --hud notification` (or `--hud teleprompter`) — switch retail HUD display mode

---

## Mode B: Phone Relay / Desktop Studio Server (`server.py`)

```powershell
cd D:\Code\Memo
py -m pip install -r pc_agent\requirements.txt
py pc_agent\server.py
```

## Adding Your Own Local Notes / Knowledge Base
Drop any `.md`, `.txt`, or `.json` files into `pc_agent/knowledge_base/`. Both `direct_bt_glasses.py` and `server.py` index them automatically at startup and search them in `<2 ms`.
