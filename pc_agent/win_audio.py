"""Zero-dependency Windows 10/11 16 kHz PCM microphone capture via stdlib ctypes + winmm.dll.

Works out-of-the-box on Python 3.8..3.14+ (64-bit & 32-bit Windows) without PyAudio or PortAudio wheels.
Provides:
  - list_windows_mics(): Enumerate Windows waveIn audio capture devices.
  - pcm16_to_wav_bytes(): Wrap 16-bit mono PCM bytes into an in-memory RIFF/WAVE container.
  - pcm16_rms(): Fast pure-Python RMS energy calculation for speech VAD & level meter.
  - WindowsPCMMicStream: Async generator yielding 100 ms (3200-byte) 16 kHz 16-bit mono PCM chunks.
"""

from __future__ import annotations

import array
import asyncio
import ctypes
import math
import platform
import struct
from dataclasses import dataclass

WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_PCM = 1
CALLBACK_NULL = 0x00000000
WHDR_DONE = 0x00000001
WHDR_PREPARED = 0x00000002


@dataclass(frozen=True)
class WindowsMicDevice:
    device_id: int
    name: str
    channels: int


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes in a standard 44-byte RIFF/WAVE header."""
    byte_rate = sample_rate * channels * 2
    block_align = channels * 2
    data_size = len(pcm_bytes)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        WAVE_FORMAT_PCM,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        16,
        b"data",
        data_size,
    )
    return header + pcm_bytes


def pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute root-mean-square amplitude (0..32768) of 16-bit little-endian PCM samples."""
    if len(pcm_bytes) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: len(pcm_bytes) & ~1])
    if not samples:
        return 0.0
    # Sample every 2nd frame for ultra-fast <0.1ms Python calculation on 1600 samples
    step = 2 if len(samples) >= 800 else 1
    total = 0
    count = 0
    for i in range(0, len(samples), step):
        s = samples[i]
        total += s * s
        count += 1
    return math.sqrt(total / max(1, count))


def rms_level_bar(rms: float, width: int = 8) -> str:
    """Render a compact ASCII/Unicode VU meter bar from RMS amplitude."""
    # Typical speech RMS is ~350..4500 on 16-bit PCM
    norm = min(1.0, math.log10(max(1.0, rms / 40.0)) / 2.2) if rms > 40 else 0.0
    filled = int(round(norm * width))
    return "█" * filled + "·" * (width - filled)


if platform.system() == "Windows":

    class _WAVEFORMATEX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", ctypes.c_uint16),
            ("nChannels", ctypes.c_uint16),
            ("nSamplesPerSec", ctypes.c_uint32),
            ("nAvgBytesPerSec", ctypes.c_uint32),
            ("nBlockAlign", ctypes.c_uint16),
            ("wBitsPerSample", ctypes.c_uint16),
            ("cbSize", ctypes.c_uint16),
        ]

    class _WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_void_p),
            ("dwBufferLength", ctypes.c_uint32),
            ("dwBytesRecorded", ctypes.c_uint32),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", ctypes.c_uint32),
            ("dwLoops", ctypes.c_uint32),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    class _WAVEINCAPSW(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wMid", ctypes.c_uint16),
            ("wPid", ctypes.c_uint16),
            ("vDriverVersion", ctypes.c_uint32),
            ("szPname", ctypes.c_wchar * 32),
            ("dwFormats", ctypes.c_uint32),
            ("wChannels", ctypes.c_uint16),
            ("wReserved1", ctypes.c_uint16),
        ]

    _winmm = ctypes.windll.winmm

    _winmm.waveInGetNumDevs.argtypes = []
    _winmm.waveInGetNumDevs.restype = ctypes.c_uint32

    _winmm.waveInGetDevCapsW.argtypes = [
        ctypes.c_size_t,
        ctypes.POINTER(_WAVEINCAPSW),
        ctypes.c_uint32,
    ]
    _winmm.waveInGetDevCapsW.restype = ctypes.c_uint32

    _winmm.waveInOpen.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_uint32,
        ctypes.POINTER(_WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        ctypes.c_uint32,
    ]
    _winmm.waveInOpen.restype = ctypes.c_uint32

    _winmm.waveInPrepareHeader.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_WAVEHDR),
        ctypes.c_uint32,
    ]
    _winmm.waveInPrepareHeader.restype = ctypes.c_uint32

    _winmm.waveInUnprepareHeader.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_WAVEHDR),
        ctypes.c_uint32,
    ]
    _winmm.waveInUnprepareHeader.restype = ctypes.c_uint32

    _winmm.waveInAddBuffer.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_WAVEHDR),
        ctypes.c_uint32,
    ]
    _winmm.waveInAddBuffer.restype = ctypes.c_uint32

    _winmm.waveInStart.argtypes = [ctypes.c_void_p]
    _winmm.waveInStart.restype = ctypes.c_uint32

    _winmm.waveInReset.argtypes = [ctypes.c_void_p]
    _winmm.waveInReset.restype = ctypes.c_uint32

    _winmm.waveInClose.argtypes = [ctypes.c_void_p]
    _winmm.waveInClose.restype = ctypes.c_uint32


def list_windows_mics() -> list[WindowsMicDevice]:
    """List available Windows microphone input devices."""
    if platform.system() != "Windows":
        return []
    count = _winmm.waveInGetNumDevs()
    out: list[WindowsMicDevice] = []
    for idx in range(count):
        caps = _WAVEINCAPSW()
        rc = _winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
        if rc == 0:
            out.append(
                WindowsMicDevice(
                    device_id=idx,
                    name=caps.szPname.strip() or f"Microphone {idx}",
                    channels=max(1, int(caps.wChannels)),
                )
            )
    return out


def pick_preferred_pc_mic(
    mics: list[WindowsMicDevice],
    *,
    avoid_bluetooth_hfp: bool = True,
) -> int:
    """Choose the best Windows microphone ID (preferring PC/webcam/array mic when playing audio)."""
    if not mics:
        return WAVE_MAPPER
    if avoid_bluetooth_hfp:
        bt_keywords = ("hands-free", "headset", "memomind", "aphrodite", "bthhfenum")
        for m in mics:
            if not any(k in m.name.lower() for k in bt_keywords):
                return m.device_id
    return mics[0].device_id


class WindowsPCMMicStream:
    """Polled multi-buffer winmm 16 kHz mono 16-bit PCM capture stream (no C thread callbacks)."""

    def __init__(
        self,
        device_id: int = WAVE_MAPPER,
        *,
        sample_rate: int = 16000,
        chunk_ms: int = 100,
        num_buffers: int = 10,
    ) -> None:
        self.device_id = device_id
        self.sample_rate = sample_rate
        self.chunk_bytes = int(sample_rate * 2 * chunk_ms / 1000)
        self.num_buffers = num_buffers
        self._hwi = ctypes.c_void_p(None)
        self._buffers: list[ctypes.Array] = []
        self._headers: list[_WAVEHDR] = []
        self._next_idx = 0
        self._opened = False

    def open(self) -> None:
        if platform.system() != "Windows":
            raise RuntimeError("WindowsPCMMicStream is only supported on Windows")
        wfx = _WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=1,
            nSamplesPerSec=self.sample_rate,
            nAvgBytesPerSec=self.sample_rate * 2,
            nBlockAlign=2,
            wBitsPerSample=16,
            cbSize=0,
        )
        rc = _winmm.waveInOpen(
            ctypes.byref(self._hwi),
            ctypes.c_uint32(self.device_id),
            ctypes.byref(wfx),
            0,
            0,
            CALLBACK_NULL,
        )
        if rc != 0:
            raise RuntimeError(f"waveInOpen failed with MMRESULT={rc} (check Windows Microphone Privacy settings)")

        hdr_size = ctypes.sizeof(_WAVEHDR)
        self._buffers = []
        self._headers = []
        for _ in range(self.num_buffers):
            buf = (ctypes.c_char * self.chunk_bytes)()
            hdr = _WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
            hdr.dwBufferLength = self.chunk_bytes
            hdr.dwBytesRecorded = 0
            hdr.dwFlags = 0
            rc_prep = _winmm.waveInPrepareHeader(self._hwi, ctypes.byref(hdr), hdr_size)
            if rc_prep != 0:
                self.close()
                raise RuntimeError(f"waveInPrepareHeader failed with MMRESULT={rc_prep}")
            rc_add = _winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), hdr_size)
            if rc_add != 0:
                self.close()
                raise RuntimeError(f"waveInAddBuffer failed with MMRESULT={rc_add}")
            self._buffers.append(buf)
            self._headers.append(hdr)

        rc_start = _winmm.waveInStart(self._hwi)
        if rc_start != 0:
            self.close()
            raise RuntimeError(f"waveInStart failed with MMRESULT={rc_start}")
        self._next_idx = 0
        self._opened = True

    async def chunks(self):
        """Yield 100 ms raw 16-bit PCM byte chunks continuously until cancelled or closed."""
        if not self._opened:
            self.open()
        hdr_size = ctypes.sizeof(_WAVEHDR)
        try:
            while self._opened:
                hdr = self._headers[self._next_idx]
                if not (hdr.dwFlags & WHDR_DONE):
                    await asyncio.sleep(0.025)
                    continue
                recorded = int(hdr.dwBytesRecorded)
                raw = ctypes.string_at(hdr.lpData, recorded) if recorded > 0 else b""
                hdr.dwBytesRecorded = 0
                hdr.dwFlags &= ~WHDR_DONE
                _winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), hdr_size)
                self._next_idx = (self._next_idx + 1) % self.num_buffers
                if raw:
                    yield raw
        finally:
            self.close()

    def close(self) -> None:
        self._opened = False
        if self._hwi and self._hwi.value:
            hdr_size = ctypes.sizeof(_WAVEHDR)
            try:
                _winmm.waveInReset(self._hwi)
            except Exception:
                pass
            for hdr in self._headers:
                if hdr.dwFlags & WHDR_PREPARED:
                    try:
                        _winmm.waveInUnprepareHeader(self._hwi, ctypes.byref(hdr), hdr_size)
                    except Exception:
                        pass
            try:
                _winmm.waveInClose(self._hwi)
            except Exception:
                pass
            self._hwi = ctypes.c_void_p(None)
        self._headers.clear()
        self._buffers.clear()
