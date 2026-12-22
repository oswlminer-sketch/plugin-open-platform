"""Byte-level MemoMind GM wire codec & 0x52 Opus recording stream parser.

Implements the public protocols documented in:
  - GlassSDK/docs/PROTOCOL.md
  - GlassSDK/docs/BLUETOOTH_DEVELOPER_GUIDE.md
  - GlassSDK/docs/DEVICE_BUSINESS_PROTOCOL.md
  - GlassSDK/docs/AUDIO_PROTOCOL.md

Contains NO executable GMP installer operations.
"""

from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass

MAX_LOGICAL_LEN = 80 * 1024
SPP_FRAME_CEILING = 512

# TLV Type IDs
TLV_BYTES = 0x01
TLV_STRING = 0x02
TLV_INT32 = 0x03
TLV_JSON = 0x05
TLV_STATUS = 0x06
TLV_INT16 = 0x07
TLV_INT8 = 0x08

# Bluetooth UUIDs
UUID_SPP_GM_COMMAND = "00007033-0000-1000-8000-00805f9b34fb"
UUID_SPP_LEGACY_FALLBACK = "00001101-0000-1000-8000-00805f9b34fb"
UUID_SPP_RECORDING = "00002024-0000-1000-8000-00805f9b34fb"

UUID_BLE_GM_SERVICE_LEGACY = "fb349b5f-8000-0080-0010-002020000000"
UUID_BLE_GM_WRITE = "00002021-0000-1000-8000-00805f9b34fb"
UUID_BLE_GM_NOTIFY = "00002022-0000-1000-8000-00805f9b34fb"


def tlv(kind: int, value: bytes) -> bytes:
    if len(value) > MAX_LOGICAL_LEN - 13:
        raise ValueError("TLV payload exceeds logical limit")
    return bytes([kind]) + len(value).to_bytes(3, "big") + value


def tlv_uint8(val: int) -> bytes:
    return tlv(TLV_INT8, bytes([val & 0xFF]))


def tlv_string(text: str) -> bytes:
    return tlv(TLV_STRING, text.encode("utf-8"))


def tlv_json(obj) -> bytes:
    encoded = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return tlv(TLV_JSON, encoded)


def encode_gm_frames(
    event_id: int,
    service: int,
    command: int,
    body: bytes = b"",
    *,
    frame_bytes: int = SPP_FRAME_CEILING,
) -> list[bytes]:
    """Encode a logical GM command into one or more checksummed physical frames."""
    if not 10 <= frame_bytes <= 512:
        raise ValueError("frame_bytes must be in 10..512")
    logical_len = len(body) + 9
    if logical_len > MAX_LOGICAL_LEN:
        raise ValueError("Logical GM packet too large")
    max_chunk = frame_bytes - 9
    chunks = [body[i : i + max_chunk] for i in range(0, len(body), max_chunk)] or [b""]
    if len(chunks) > 239:
        raise ValueError("GM packet requires >239 fragments; increase MTU or shorten payload")

    out: list[bytes] = []
    for idx, chunk in enumerate(chunks):
        head = 0xFA if idx == 0 else idx
        prefix = (
            bytes([head])
            + logical_len.to_bytes(3, "big")
            + bytes([event_id & 0xFF, service & 0xFF, command & 0xFF])
            + chunk
        )
        checksum = (sum(prefix) & 0xFFFF).to_bytes(2, "big")
        out.append(prefix + checksum)
    return out


def parse_physical_frame(packet: bytes) -> tuple[int, int, int, int, int, bytes]:
    """Validate and unpack one complete physical GM frame."""
    if not 9 <= len(packet) <= 512:
        raise ValueError(f"Invalid physical GM frame size: {len(packet)}")
    logical_len = int.from_bytes(packet[1:4], "big")
    if not len(packet) <= logical_len <= MAX_LOGICAL_LEN:
        raise ValueError(f"Invalid logical GM size: {logical_len}")
    expected_sum = sum(packet[:-2]) & 0xFFFF
    actual_sum = int.from_bytes(packet[-2:], "big")
    if expected_sum != actual_sum:
        raise ValueError(f"Bad GM checksum: expected 0x{expected_sum:04X}, got 0x{actual_sum:04X}")
    head = packet[0]
    if head != 0xFA and not 1 <= head <= 239:
        raise ValueError(f"Invalid GM fragment head: 0x{head:02X}")
    return head, logical_len, packet[4], packet[5], packet[6], packet[7:-2]


SYSTEM_STATUS_NAMES = {
    0: "OK",
    1: "GENERIC_ERROR",
    2: "INVALID_CMD",
    3: "INVALID_PARAM",
    4: "NO_MEM",
    5: "TIMEOUT",
    6: "NOT_SUPPORTED",
    7: "BUSY",
    8: "RETRY",
}


@dataclass(frozen=True)
class GMMessage:
    event_id: int
    service: int
    command: int
    body: bytes
    tlvs: list[tuple[int, bytes]]

    @property
    def is_empty_body(self) -> bool:
        return len(self.body) == 0

    def status_code(self) -> int | None:
        for kind, val in self.tlvs:
            if kind in (TLV_STATUS, TLV_INT8) and len(val) == 1:
                return val[0]
        if len(self.body) == 0:
            return 0
        return None

    def status_summary(self) -> str:
        code = self.status_code()
        if code is None:
            return f"tlvs={[k for k, _ in self.tlvs]} ({len(self.body)}B)"
        label = SYSTEM_STATUS_NAMES.get(code, f"CODE_{code}")
        extra = self.first_json_or_string()
        if extra is not None:
            return f"STATUS={code} ({label}: {extra})"
        return f"STATUS={code} ({label})"

    def first_json_or_string(self):
        for kind, val in self.tlvs:
            if kind in (TLV_JSON, TLV_STRING):
                text = val.rstrip(b"\x00").decode("utf-8", errors="replace")
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        return None


def decode_tlvs(body: bytes) -> list[tuple[int, bytes]]:
    items: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(body):
        if len(body) - pos < 4:
            raise ValueError("Truncated TLV header")
        kind = body[pos]
        size = int.from_bytes(body[pos + 1 : pos + 4], "big")
        pos += 4
        if pos + size > len(body):
            raise ValueError("Truncated TLV value")
        items.append((kind, body[pos : pos + size]))
        pos += size
    return items


class GMReassembler:
    """Reassembles logical GM messages from either BLE notifications or an SPP byte stream."""

    def __init__(self, stream_ceiling: int = SPP_FRAME_CEILING) -> None:
        self.stream_ceiling = stream_ceiling
        self._buf = bytearray()
        self._frag_identity: tuple[int, int, int, int] | None = None
        self._frag_next_idx = 0
        self._frag_body = bytearray()

    def reset(self) -> None:
        self._buf.clear()
        self._frag_identity = None
        self._frag_next_idx = 0
        self._frag_body.clear()

    def accept_physical_frame(self, frame: bytes) -> GMMessage | None:
        head, logical_len, event_id, service, command, chunk = parse_physical_frame(frame)
        needed_body = logical_len - 9

        if head == 0xFA:
            if len(chunk) == needed_body:
                self._frag_identity = None
                self._frag_body.clear()
                return GMMessage(event_id, service, command, chunk, decode_tlvs(chunk))
            self._frag_identity = (logical_len, event_id, service, command)
            self._frag_next_idx = 1
            self._frag_body = bytearray(chunk)
            return None

        if self._frag_identity is None or head != self._frag_next_idx:
            self._frag_identity = None
            self._frag_body.clear()
            return None
        if (logical_len, event_id, service, command) != self._frag_identity:
            self._frag_identity = None
            self._frag_body.clear()
            return None

        self._frag_body.extend(chunk)
        self._frag_next_idx += 1
        if len(self._frag_body) >= needed_body:
            full_body = bytes(self._frag_body[:needed_body])
            self._frag_identity = None
            self._frag_body.clear()
            return GMMessage(event_id, service, command, full_body, decode_tlvs(full_body))
        return None

    def feed_stream_bytes(self, data: bytes) -> list[GMMessage]:
        """Extract complete physical frames from an arbitrary RFCOMM/SPP socket read."""
        self._buf.extend(data)
        messages: list[GMMessage] = []

        while len(self._buf) >= 9:
            head = self._buf[0]
            valid_head = (head == 0xFA) or (
                self._frag_identity is not None and head == self._frag_next_idx
            )
            if not valid_head:
                # Resync to next 0xFA marker
                next_fa = self._buf.find(b"\xfa", 1)
                if next_fa == -1:
                    self._buf.clear()
                    break
                del self._buf[:next_fa]
                continue

            logical_len = int.from_bytes(self._buf[1:4], "big")
            if not 9 <= logical_len <= MAX_LOGICAL_LEN:
                del self._buf[0:1]
                continue

            if head == 0xFA:
                phys_len = min(logical_len, self.stream_ceiling)
            else:
                needed_total = logical_len - 9
                rem_body = needed_total - len(self._frag_body)
                phys_len = 9 + min(self.stream_ceiling - 9, max(0, rem_body))

            if len(self._buf) < phys_len:
                break

            candidate = bytes(self._buf[:phys_len])
            try:
                msg = self.accept_physical_frame(candidate)
            except ValueError:
                # False 0xFA byte inside noise; advance one byte and retry
                del self._buf[0:1]
                continue

            del self._buf[:phys_len]
            if msg is not None:
                messages.append(msg)

        if len(self._buf) > MAX_LOGICAL_LEN * 2:
            self.reset()
        return messages


# ---------------------------------------------------------------------------
# High-level Built-in Native Firmware Builders (No .gmp plugin required!)
# ---------------------------------------------------------------------------

def build_heartbeat(event_id: int, frame_bytes: int = 512) -> list[bytes]:
    return encode_gm_frames(event_id, 0x01, 0x01, b"", frame_bytes=frame_bytes)


def build_device_info(event_id: int, frame_bytes: int = 512) -> list[bytes]:
    return encode_gm_frames(event_id, 0x01, 0x02, b"", frame_bytes=frame_bytes)


def build_device_status(event_id: int, frame_bytes: int = 512) -> list[bytes]:
    return encode_gm_frames(event_id, 0x01, 0x06, b"", frame_bytes=frame_bytes)


def build_audio_config(event_id: int, enc_enabled: bool = True, frame_bytes: int = 512) -> list[bytes]:
    # Omit second pickup_mode TLV for maximum cross-firmware compatibility (AUDIO_PROTOCOL.md)
    noise_mode = 0 if enc_enabled else 1
    return encode_gm_frames(event_id, 0x01, 0x2F, tlv_uint8(noise_mode), frame_bytes=frame_bytes)


def build_translation_start(
    event_id: int,
    title: str = "Live Agent",
    *,
    conversation_mode: bool = False,
    frame_bytes: int = 512,
) -> list[bytes]:
    cmd = 0x05 if conversation_mode else 0x01
    return encode_gm_frames(event_id, 0x03, cmd, tlv_string(title), frame_bytes=frame_bytes)


def build_translation_rec_source(
    event_id: int,
    *,
    from_phone: bool = False,
    omni: bool = False,
    frame_bytes: int = 512,
) -> list[bytes]:
    # 03/0C: source (0 glasses / 1 phone), direction (0 front / 1 omni); phone requires omni
    src = 1 if from_phone else 0
    direction = 1 if (omni or from_phone) else 0
    return encode_gm_frames(
        event_id, 0x03, 0x0C, tlv_uint8(src) + tlv_uint8(direction), frame_bytes=frame_bytes
    )


def build_translation_update(
    event_id: int,
    top_translated_text: str,
    bottom_source_or_answer_text: str,
    *,
    is_final: bool = True,
    conversation_mode: bool = False,
    frame_bytes: int = 512,
) -> list[bytes]:
    if conversation_mode:
        cmd = 0x08 if is_final else 0x07
    else:
        cmd = 0x04 if is_final else 0x03
    # Firmware expects [translatedText, sourceText]
    body = tlv_json([top_translated_text, bottom_source_or_answer_text])
    return encode_gm_frames(event_id, 0x03, cmd, body, frame_bytes=frame_bytes)


def build_translation_stop(
    event_id: int,
    *,
    conversation_mode: bool = False,
    frame_bytes: int = 512,
) -> list[bytes]:
    if conversation_mode:
        return encode_gm_frames(event_id, 0x03, 0x06, tlv_uint8(0), frame_bytes=frame_bytes)
    return encode_gm_frames(event_id, 0x03, 0x02, b"", frame_bytes=frame_bytes)


def build_teleprompter_start(
    event_id: int,
    *,
    scene: int = 1,
    frame_bytes: int = 512,
) -> list[bytes]:
    # [width, height, cachePages, mode(1=manual), fontSize(1=small), lineWidth(2=medium), scene(0=preview/1=actual)]
    body = tlv_json([600, 350, 3, 1, 1, 2, scene])
    return encode_gm_frames(event_id, 0x04, 0x01, body, frame_bytes=frame_bytes)


def build_teleprompter_text(event_id: int, lines: list[str], frame_bytes: int = 512) -> list[bytes]:
    body = tlv_uint8(1) + tlv_json(lines)
    return encode_gm_frames(event_id, 0x04, 0x05, body, frame_bytes=frame_bytes)


def build_teleprompter_display_update(
    event_id: int,
    *,
    display_mode: int = 1,
    percentage: int = 0,
    frame_bytes: int = 512,
) -> list[bytes]:
    body = tlv_uint8(display_mode) + tlv_uint8(percentage) + tlv_json([0, 0])
    return encode_gm_frames(event_id, 0x04, 0x04, body, frame_bytes=frame_bytes)


def build_teleprompter_stop(event_id: int, frame_bytes: int = 512) -> list[bytes]:
    return encode_gm_frames(event_id, 0x04, 0x02, b"", frame_bytes=frame_bytes)


def build_notification_switch(
    event_id: int,
    enabled: bool = True,
    *,
    frame_bytes: int = 512,
) -> list[bytes]:
    return encode_gm_frames(event_id, 0x05, 0x03, tlv_uint8(1 if enabled else 0), frame_bytes=frame_bytes)


def build_notification_push(
    event_id: int,
    title: str,
    content: str,
    *,
    notif_id: int = 1,
    frame_bytes: int = 512,
) -> list[bytes]:
    local_ts = int(time.time() - time.timezone)
    payload = {
        "id": notif_id,
        "a": "MemoMind Agent",
        "type": 0,
        "ts": local_ts,
        "c": content,
        "ti": title,
        "pkg_name": "com.memomind.pc.agent",
    }
    return encode_gm_frames(event_id, 0x05, 0x01, tlv_uint8(1) + tlv_json(payload), frame_bytes=frame_bytes)


# ---------------------------------------------------------------------------
# 0x52 Raw Recording Stream Parser (AUDIO_PROTOCOL.md)
# ---------------------------------------------------------------------------

REC_NEGOTIATE_LEGACY = b"\x52\x12\x00"
REC_NEGOTIATE_COMPACT = b"\x52\x12\x01"
REC_START_DEFAULT = b"\x52\x01\x00"
REC_STOP = b"\x52\x00\x00"


class RecordingStreamParser:
    """Stateful byte-stream parser for SPP 0x2024 recording packets."""

    def __init__(self, compact_mode: bool = True) -> None:
        self.compact_mode = compact_mode
        self.negotiated = False
        self.started = False
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        """Feed arbitrary socket bytes and return extracted 40-byte 20 ms Opus frames."""
        self._buf.extend(data)
        opus_frames: list[bytes] = []

        while len(self._buf) >= 6:
            if self._buf[0] != 0x52:
                idx = self._buf.find(b"\x52", 1)
                if idx == -1:
                    self._buf.clear()
                    break
                del self._buf[:idx]
                continue

            cmd = self._buf[1]
            # 6-byte control notifications: 52 13 ... (format response) and 52 11 ... (start notification)
            if cmd == 0x13:
                if len(self._buf) < 6:
                    break
                effective_mode = self._buf[2]
                self.compact_mode = effective_mode == 0x01
                self.negotiated = True
                del self._buf[:6]
                continue

            if cmd == 0x11:
                if len(self._buf) < 6:
                    break
                self.started = True
                del self._buf[:6]
                continue

            if 0x90 <= cmd <= 0x94:
                if len(self._buf) < 12:
                    break
                frame_count = self._buf[6]
                valid_hdr = (
                    self._buf[2:4] == b"\x00\x00"
                    and self._buf[11] == 0xFF
                    and 1 <= frame_count <= 8
                )
                if not valid_hdr:
                    del self._buf[0:1]
                    continue

                stride = 40 if self.compact_mode else 49
                pkt_len = 12 + frame_count * stride
                if len(self._buf) < pkt_len:
                    break

                pkt = bytes(self._buf[:pkt_len])
                del self._buf[:pkt_len]

                # Route normal recording stream 0x92
                if cmd == 0x92:
                    malformed = False
                    batch: list[bytes] = []
                    for i in range(frame_count):
                        start = 12 + i * stride
                        if not self.compact_mode:
                            if pkt[start + 4] != 40:
                                malformed = True
                                break
                            start += 9
                        batch.append(pkt[start : start + 40])
                    if not malformed:
                        opus_frames.extend(batch)
                continue

            # Unrecognized byte after 0x52; advance by 1
            del self._buf[0:1]

        if len(self._buf) > 32768:
            self._buf.clear()
        return opus_frames
