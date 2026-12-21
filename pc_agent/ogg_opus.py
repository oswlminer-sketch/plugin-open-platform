"""Pure-Python unpacker & RFC 7845 Ogg Opus muxer for MemoMind 16 kHz 20 ms frames."""

from __future__ import annotations

import struct
from dataclasses import dataclass

# Precompute direct (non-reflected) Ogg CRC-32 table (polynomial 0x04C11DB7)
_OGG_CRC_TABLE: list[int] = []
for _i in range(256):
    _r = _i << 24
    for _ in range(8):
        if _r & 0x80000000:
            _r = ((_r << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
        else:
            _r = (_r << 1) & 0xFFFFFFFF
    _OGG_CRC_TABLE.append(_r)


def ogg_crc32(data: bytes | bytearray | memoryview) -> int:
    crc = 0
    table = _OGG_CRC_TABLE
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ table[((crc >> 24) ^ byte) & 0xFF]
    return crc


@dataclass(frozen=True)
class UnpackedOpusChunk:
    sequence: int
    dropped_frames: int
    discontinuity: bool
    pinned: bool
    frames: list[bytes]


def unpack_ws_opus_frame(raw: bytes) -> UnpackedOpusChunk | None:
    """Parse binary WS frame created by packOpusWsFrame() in PhoneSDK."""
    if len(raw) < 14 or raw[:4] != b"OPUS":
        return None
    seq, dropped, flags, count = struct.unpack(">IHBB", raw[4:12])
    header_end = 12 + count * 2
    if count == 0 or len(raw) < header_end:
        return None
    lengths = struct.unpack(f">{count}H", raw[12:header_end])
    frames: list[bytes] = []
    offset = header_end
    for frame_len in lengths:
        if frame_len == 0 or offset + frame_len > len(raw):
            break
        frames.append(raw[offset : offset + frame_len])
        offset += frame_len
    if not frames:
        return None
    return UnpackedOpusChunk(
        sequence=seq,
        dropped_frames=dropped,
        discontinuity=bool(flags & 0x01),
        pinned=bool(flags & 0x02),
        frames=frames,
    )


def _make_ogg_page(
    packets: list[bytes],
    *,
    header_type: int,
    granule_pos: int,
    serial: int,
    page_seq: int,
) -> bytes:
    lacing = bytearray()
    body = bytearray()
    for pkt in packets:
        rem = len(pkt)
        while rem >= 255:
            lacing.append(255)
            rem -= 255
        lacing.append(rem)
        body.extend(pkt)
    if len(lacing) > 255:
        raise ValueError("Too many lacing segments for a single Ogg page")

    header = bytearray(
        struct.pack(
            "<4sBBQIIIB",
            b"OggS",
            0,
            header_type,
            granule_pos,
            serial,
            page_seq,
            0,
            len(lacing),
        )
    )
    header.extend(lacing)
    header.extend(body)
    crc = ogg_crc32(header)
    struct.pack_into("<I", header, 22, crc)
    return bytes(header)


def wrap_opus_frames_to_ogg(frames: list[bytes], sample_rate: int = 16000) -> bytes:
    """Wrap raw 20 ms mono Opus packets into an RFC 7845 Ogg Opus stream in memory."""
    serial = 0x4D454D4F  # 'MEMO'
    out = bytearray()

    # Page 0: OpusHead (version=1, channels=1, pre_skip=312 @ 48kHz, input_rate=16000)
    opus_head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 312, sample_rate, 0, 0)
    out.extend(
        _make_ogg_page([opus_head], header_type=0x02, granule_pos=0, serial=serial, page_seq=0)
    )

    # Page 1: OpusTags
    vendor = b"MemoMindOpenPlatform"
    opus_tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    out.extend(
        _make_ogg_page([opus_tags], header_type=0x00, granule_pos=0, serial=serial, page_seq=1)
    )

    # Audio pages: up to 25 frames (500 ms) per Ogg page; 20 ms = 960 samples @ 48 kHz granule
    page_seq = 2
    granule = 0
    batch_size = 25
    for idx in range(0, len(frames), batch_size):
        batch = frames[idx : idx + batch_size]
        granule += len(batch) * 960
        is_last = idx + batch_size >= len(frames)
        out.extend(
            _make_ogg_page(
                batch,
                header_type=0x04 if is_last else 0x00,
                granule_pos=granule,
                serial=serial,
                page_seq=page_seq,
            )
        )
        page_seq += 1

    return bytes(out)
