export const LINK_CMD_CHANNEL = 0x4c4b;   // 19531
export const LINK_STATE_CHANNEL = 0x4c4c; // 19532
export const LINK_PROTOCOL_VERSION = 1;

export const LinkOp = Object.freeze({
  PING: 1,
  SET_TOP_TRANSLATION: 2,
  SET_BOTTOM_ANSWER: 3,
  SET_PIN: 4,
});

export const LinkEvent = Object.freeze({
  ACK_PONG: 1,
  BUTTON: 2,
  CONNECTION: 3,
});

export const LinkStatus = Object.freeze({
  0: 'OK',
  1: 'PINNED_LOCKED',
  2: 'INVALID',
});

export const ButtonNames = Object.freeze({
  0: 'NONE',
  1: 'SINGLE_CLICK (Pin Toggle)',
  2: 'DOUBLE_CLICK (Glasses Ping)',
  3: 'TRIPLE_CLICK',
  4: 'LONG_PRESS (Reset)',
  5: 'DIRECTION_NAV',
});

const encoder = new TextEncoder();

export function encodeLinkCommand({ seqId, opcode, param = 0, text = '' }) {
  const utf8 = text ? encoder.encode(text).slice(0, 236) : new Uint8Array(0);
  const packet = new Uint8Array(8 + utf8.byteLength);
  const view = new DataView(packet.buffer);
  packet[0] = LINK_PROTOCOL_VERSION;
  packet[1] = opcode & 0xff;
  packet[2] = param & 0xff;
  packet[3] = 0;
  view.setUint32(4, seqId >>> 0, false);
  if (utf8.byteLength > 0) {
    packet.set(utf8, 8);
  }
  return packet;
}

export function decodeLinkTelemetry(message) {
  if (
    message?.channel !== LINK_STATE_CHANNEL ||
    !(message.data instanceof Uint8Array) ||
    message.data.byteLength !== 16
  ) {
    return null;
  }
  const d = message.data;
  if (d[0] !== LINK_PROTOCOL_VERSION) return null;
  const view = new DataView(d.buffer, d.byteOffset, d.byteLength);
  const flags = d[3];
  return {
    eventType: d[1],
    statusCode: d[2],
    statusName: LinkStatus[d[2]] ?? `ERR_${d[2]}`,
    pinned: (flags & 0x01) !== 0,
    wearing: (flags & 0x02) !== 0,
    charging: (flags & 0x04) !== 0,
    echoSeqId: view.getUint32(4, false),
    glassesMonotonicMs: view.getUint32(8, false),
    rxCount: d[12],
    btnCount: d[13],
    lastButtonCode: d[14],
    lastButtonName: ButtonNames[d[14]] ?? `BTN_${d[14]}`,
    batteryPercent: d[15],
  };
}
