#!/usr/bin/env python3
"""1-command launcher for Live French Video -> English HUD Subtitles on MemoMind Glasses.

Usage on Windows (inside D:\\Code\\Memo):
    py pc_agent\\live_french_translate.py
    py pc_agent\\live_french_translate.py --mic pc
"""

from __future__ import annotations

import asyncio
import sys

from direct_bt_glasses import main

if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(["--french", "--translate-only", *sys.argv[1:]])))
