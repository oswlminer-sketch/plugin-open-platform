export const CONV_CMD_CHANNEL = 0x4341;   // 17217
export const CONV_STATE_CHANNEL = 0x4342; // 17218
export const CONV_PROTOCOL_VERSION = 1;

export const ConvOp = Object.freeze({
  SYNC_STATE: 1,
  UPDATE_TRANSLATION: 2,
  UPDATE_RESEARCH_STATUS: 3,
  PUSH_ANSWER_CARD: 4,
  CLEAR_HUD: 5,
});

export const ConvEvent = Object.freeze({
  ACK: 1,
  USER_ACTION: 2,
  CONNECTION: 3,
});

export const ConvAction = Object.freeze({
  NONE: 0,
  PIN_TOGGLED: 1,
  NEXT_CARD: 2,
  MIC_TOGGLE_REQ: 3,
  RESET_HUD: 4,
});

const encoder = new TextEncoder();

export function encodeConvCommand({ seqId, opcode, p1 = 0, p2 = 0, text = '', maxBytes = 318 }) {
  const utf8 = text ? encoder.encode(text).slice(0, maxBytes) : new Uint8Array(0);
  const pkt = new Uint8Array(8 + utf8.byteLength);
  const view = new DataView(pkt.buffer);
  pkt[0] = CONV_PROTOCOL_VERSION;
  pkt[1] = opcode & 0xff;
  pkt[2] = p1 & 0xff;
  pkt[3] = p2 & 0xff;
  view.setUint32(4, seqId >>> 0, false);
  if (utf8.byteLength > 0) pkt.set(utf8, 8);
  return pkt;
}

export function decodeConvUplink(message) {
  if (
    message?.channel !== CONV_STATE_CHANNEL ||
    !(message.data instanceof Uint8Array) ||
    message.data.byteLength !== 16
  ) {
    return null;
  }
  const d = message.data;
  if (d[0] !== CONV_PROTOCOL_VERSION) return null;
  const view = new DataView(d.buffer, d.byteOffset, d.byteLength);
  const flags = d[3];
  return {
    eventType: d[1],
    statusCode: d[2],
    pinned: (flags & 0x01) !== 0,
    micActive: (flags & 0x02) !== 0,
    wearing: (flags & 0x04) !== 0,
    charging: (flags & 0x08) !== 0,
    echoSeqId: view.getUint32(4, false),
    actionCode: d[8],
    viewedCardIndex: d[9],
    totalCards: d[10],
    queuedUnread: d[11],
    rxCount: d[12],
    batteryPercent: d[13],
  };
}

/**
 * Pack one PhoneSDK 16 kHz Opus AudioChunk + 20 ms frameLengths into a compact binary WS frame:
 * [0..3] 'OPUS' | [4..7] seq u32 | [8..9] dropped u16 | [10] flags | [11] frameCount N | [12..12+2N] frameLengths u16[] | Opus bytes
 */
export function packOpusWsFrame(chunk, pinned = false) {
  const data = chunk.data instanceof Uint8Array ? chunk.data : new Uint8Array(chunk.data ?? 0);
  const lengths = Array.isArray(chunk.frameLengths) && chunk.frameLengths.length > 0
    ? chunk.frameLengths.slice(0, 32)
    : [data.byteLength];
  const n = lengths.length;
  const headerLen = 12 + n * 2;
  const out = new Uint8Array(headerLen + data.byteLength);
  const view = new DataView(out.buffer);
  out[0] = 0x4f; // 'O'
  out[1] = 0x50; // 'P'
  out[2] = 0x55; // 'U'
  out[3] = 0x53; // 'S'
  view.setUint32(4, (chunk.sequence ?? 0) >>> 0, false);
  view.setUint16(8, Math.min(0xffff, chunk.droppedFrameCount ?? 0), false);
  out[10] = (chunk.discontinuity ? 0x01 : 0x00) | (pinned ? 0x02 : 0x00);
  out[11] = n;
  for (let i = 0; i < n; i += 1) {
    view.setUint16(12 + i * 2, lengths[i] & 0xffff, false);
  }
  out.set(data, headerLen);
  return out;
}
