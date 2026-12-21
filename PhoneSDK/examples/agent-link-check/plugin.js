import { createGMPlugin } from './vendor/gm-plugin-web-sdk.esm.js';
import {
  LINK_CMD_CHANNEL,
  LinkEvent,
  LinkOp,
  decodeLinkTelemetry,
  encodeLinkCommand,
} from './protocol.js';

const gm = createGMPlugin();
const TIMEOUT_MS = 3000;

const el = (id) => document.getElementById(id);
const ui = {
  notice: el('notice'),
  runtimeMode: el('runtime-mode'),
  deviceStatus: el('device-status'),
  lastRtt: el('last-rtt'),
  rttStats: el('rtt-stats'),
  pinState: el('pin-state'),
  glassesMeta: el('glasses-meta'),
  btnPing: el('btn-ping'),
  btnBurst: el('btn-burst'),
  btnPin: el('btn-pin'),
  topInput: el('top-input'),
  btnSendTop: el('btn-send-top'),
  bottomInput: el('bottom-input'),
  btnSendBottom: el('btn-send-bottom'),
  wsUrl: el('ws-url'),
  btnWsConnect: el('btn-ws-connect'),
  btnWsPing: el('btn-ws-ping'),
  wsStatus: el('ws-status'),
  logBox: el('log-box'),
};

let bridgeReady = false;
let deviceConnected = false;
let browserPreview = false;
let desktopPreview = false;
let busy = false;
let pinned = false;
let seqId = 0;
let simRxCount = 0;
let subscriptionId = null;
let offMessage = null;
let offConnection = null;
let ws = null;
let wsPingSentAt = 0;

const pending = new Map();
const rttSamples = [];

function appendLog(line) {
  const stamp = new Date().toISOString().slice(11, 23);
  ui.logBox.textContent = `[${stamp}] ${line}\n` + ui.logBox.textContent.slice(0, 4500);
}

function setNotice(text, tone = '') {
  ui.notice.textContent = text;
  ui.notice.className = `notice${tone ? ` ${tone}` : ''}`;
}

function nextSeq() {
  seqId = (seqId + 1) >>> 0;
  if (seqId === 0) seqId = 1;
  return seqId;
}

function updateControls() {
  const canSend = bridgeReady && (browserPreview || deviceConnected) && !busy;
  ui.btnPing.disabled = !canSend;
  ui.btnBurst.disabled = !canSend;
  ui.btnPin.disabled = !canSend;
  ui.btnSendTop.disabled = !canSend;
  ui.btnSendBottom.disabled = !canSend;
  ui.deviceStatus.textContent = browserPreview
    ? 'Simulated (Browser)'
    : deviceConnected
      ? 'Connected'
      : 'Disconnected';
  ui.pinState.textContent = pinned ? 'PINNED (Locked)' : 'LIVE (Unlocked)';
  ui.btnWsPing.disabled = !(ws && ws.readyState === WebSocket.OPEN);
}

function recordRtt(ms) {
  rttSamples.push(ms);
  if (rttSamples.length > 30) rttSamples.shift();
  const min = Math.min(...rttSamples);
  const max = Math.max(...rttSamples);
  const avg = rttSamples.reduce((a, b) => a + b, 0) / rttSamples.length;
  ui.lastRtt.textContent = `${ms.toFixed(1)} ms`;
  ui.rttStats.textContent = `${avg.toFixed(1)} / ${min.toFixed(0)} / ${max.toFixed(0)} ms`;
}

function handleTelemetry(telemetry) {
  pinned = telemetry.pinned;
  ui.glassesMeta.textContent = `RX:${telemetry.rxCount} | BTN:${telemetry.btnCount} | BAT:${telemetry.batteryPercent}%`;
  updateControls();

  if (telemetry.eventType === LinkEvent.BUTTON) {
    appendLog(`GLASSES UPLINK -> Button: ${telemetry.lastButtonName} (pin=${pinned})`);
    setNotice(`Glasses input received: ${telemetry.lastButtonName}`, 'success');
    return;
  }

  if (telemetry.eventType === LinkEvent.CONNECTION) {
    appendLog(`GLASSES SYNC -> Connected (BAT ${telemetry.batteryPercent}%)`);
    return;
  }

  const waiter = pending.get(telemetry.echoSeqId);
  if (waiter) {
    clearTimeout(waiter.timer);
    pending.delete(telemetry.echoSeqId);
    const rttMs = performance.now() - waiter.sentAt;
    recordRtt(rttMs);
    waiter.resolve({ telemetry, rttMs });
  }
}

async function sendToGlasses(opcode, { param = 0, text = '' } = {}) {
  const id = nextSeq();
  const sentAt = performance.now();

  if (browserPreview) {
    simRxCount = (simRxCount + 1) & 0xff;
    if (opcode === LinkOp.SET_PIN) pinned = param !== 0;
    const statusCode = opcode === LinkOp.SET_BOTTOM_ANSWER && pinned ? 1 : 0;
    const rttMs = performance.now() - sentAt;
    recordRtt(rttMs);
    const telemetry = {
      statusCode,
      statusName: statusCode === 1 ? 'PINNED_LOCKED' : 'OK',
      pinned,
      rxCount: simRxCount,
      btnCount: 0,
      batteryPercent: 100,
    };
    ui.glassesMeta.textContent = `RX:${simRxCount} | BTN:0 | SIM`;
    updateControls();
    return { telemetry, rttMs };
  }

  const packet = encodeLinkCommand({ seqId: id, opcode, param, text });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`GLASSES_ACK_TIMEOUT (${TIMEOUT_MS}ms)`));
    }, TIMEOUT_MS);
    pending.set(id, { resolve, reject, timer, sentAt });

    gm.plugin.sendMessage(LINK_CMD_CHANNEL, packet).catch((err) => {
      clearTimeout(timer);
      pending.delete(id);
      reject(err);
    });
  });
}

async function runAction(label, fn) {
  if (busy) return;
  busy = true;
  updateControls();
  try {
    await fn();
  } catch (err) {
    appendLog(`ERROR [${label}]: ${err.message}`);
    setNotice(`${label} failed: ${err.message}`, 'error');
  } finally {
    busy = false;
    updateControls();
  }
}

ui.btnPing.addEventListener('click', () =>
  runAction('Ping', async () => {
    const { telemetry, rttMs } = await sendToGlasses(LinkOp.PING);
    appendLog(`PING #${seqId} -> ACK (${telemetry.statusName}) in ${rttMs.toFixed(1)} ms`);
    setNotice(`Bluetooth round-trip OK: ${rttMs.toFixed(1)} ms`, 'success');
  })
);

ui.btnBurst.addEventListener('click', () =>
  runAction('10x Burst', async () => {
    const burst = [];
    for (let i = 0; i < 10; i += 1) {
      const { rttMs } = await sendToGlasses(LinkOp.PING);
      burst.push(rttMs);
    }
    const avg = burst.reduce((a, b) => a + b, 0) / burst.length;
    appendLog(`10x BURST -> avg=${avg.toFixed(1)}ms min=${Math.min(...burst).toFixed(1)}ms max=${Math.max(...burst).toFixed(1)}ms`);
    setNotice(`10/10 packets ACKed — Avg BT RTT: ${avg.toFixed(1)} ms`, 'success');
  })
);

ui.btnPin.addEventListener('click', () =>
  runAction('Toggle Pin', async () => {
    const nextPin = pinned ? 0 : 1;
    const { telemetry, rttMs } = await sendToGlasses(LinkOp.SET_PIN, { param: nextPin });
    appendLog(`SET_PIN(${nextPin}) -> pin=${telemetry.pinned} (${rttMs.toFixed(1)} ms)`);
    setNotice(telemetry.pinned ? 'Bottom Answer Zone PINNED' : 'Bottom Answer Zone LIVE', 'success');
  })
);

ui.btnSendTop.addEventListener('click', () =>
  runAction('Send Top Zone', async () => {
    const text = ui.topInput.value.trim() || '(empty)';
    const { rttMs } = await sendToGlasses(LinkOp.SET_TOP_TRANSLATION, { text });
    appendLog(`TOP ZONE (${rttMs.toFixed(1)} ms) -> "${text}"`);
    setNotice(`Top Translation Zone updated (${rttMs.toFixed(1)} ms)`, 'success');
  })
);

ui.btnSendBottom.addEventListener('click', () =>
  runAction('Send Bottom Zone', async () => {
    const text = ui.bottomInput.value.trim() || '(empty)';
    const { telemetry, rttMs } = await sendToGlasses(LinkOp.SET_BOTTOM_ANSWER, { text });
    if (telemetry.statusCode === 1) {
      appendLog(`BOTTOM ZONE SKIPPED (PINNED on glasses) [${rttMs.toFixed(1)} ms]`);
      setNotice('Glasses Answer Zone is PINNED — unpin on temple or phone to overwrite.', 'error');
    } else {
      appendLog(`BOTTOM ZONE (${rttMs.toFixed(1)} ms) -> "${text}"`);
      setNotice(`Bottom Answer Zone updated (${rttMs.toFixed(1)} ms)`, 'success');
    }
  })
);

ui.btnWsConnect.addEventListener('click', () => {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.close();
    return;
  }
  const url = ui.wsUrl.value.trim();
  if (!url.startsWith('ws://') && !url.startsWith('wss://')) {
    setNotice('Enter a valid ws:// or wss:// PC Agent URL', 'error');
    return;
  }
  ui.wsStatus.textContent = `Connecting to ${url}…`;
  try {
    ws = new WebSocket(url);
  } catch (err) {
    ui.wsStatus.textContent = `WS error: ${err.message}`;
    return;
  }
  ws.addEventListener('open', () => {
    ui.wsStatus.textContent = `PC WebSocket: Connected (${url})`;
    ui.btnWsConnect.textContent = 'Disconnect PC WS';
    appendLog(`PC WS CONNECTED -> ${url}`);
    updateControls();
  });
  ws.addEventListener('message', async (ev) => {
    const wsRtt = wsPingSentAt ? performance.now() - wsPingSentAt : 0;
    let payload;
    try {
      payload = JSON.parse(String(ev.data));
    } catch {
      payload = { top: String(ev.data) };
    }
    appendLog(`PC WS RX (${wsRtt.toFixed(1)} ms) -> ${JSON.stringify(payload)}`);
    if (bridgeReady && (browserPreview || deviceConnected)) {
      if (payload.top) {
        await sendToGlasses(LinkOp.SET_TOP_TRANSLATION, { text: payload.top }).catch(() => {});
      }
      if (payload.bottom) {
        await sendToGlasses(LinkOp.SET_BOTTOM_ANSWER, { text: payload.bottom }).catch(() => {});
      }
      const totalMs = wsPingSentAt ? performance.now() - wsPingSentAt : wsRtt;
      setNotice(`End-to-End PC → Phone → Glasses ACK: ${totalMs.toFixed(1)} ms`, 'success');
    }
  });
  ws.addEventListener('close', () => {
    ui.wsStatus.textContent = 'PC WebSocket: Disconnected';
    ui.btnWsConnect.textContent = 'Connect PC WS';
    ws = null;
    updateControls();
  });
  ws.addEventListener('error', () => {
    appendLog('PC WS ERROR -> Check PC IP, port 8765, firewall, and network permission');
  });
});

ui.btnWsPing.addEventListener('click', () => {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  wsPingSentAt = performance.now();
  ws.send(JSON.stringify({ type: 'ping', clientTs: Date.now() }));
});

async function initialize() {
  updateControls();
  try {
    await gm.ready();
    offMessage = gm.plugin.onMessage((msg) => {
      const telemetry = decodeLinkTelemetry(msg);
      if (telemetry) handleTelemetry(telemetry);
    });
    offConnection = gm.device.onConnection((ev) => {
      deviceConnected = ev.connected === true;
      appendLog(`CONNECTION EVENT -> connected=${deviceConnected}`);
      updateControls();
    });
    subscriptionId = (await gm.device.subscribeEvents(['connection'])).subscriptionId;

    let transport = 'unknown';
    try {
      const info = await gm.device.getInfo();
      transport = String(info.transport ?? 'unknown').toLowerCase();
      deviceConnected = info.connected === true;
    } catch {
      deviceConnected = true;
    }

    browserPreview = transport === 'studio';
    desktopPreview = transport === 'desktop-simulator' || transport.includes('simulator');
    ui.runtimeMode.textContent = browserPreview
      ? 'Browser Studio'
      : desktopPreview
        ? 'Desktop Studio'
        : 'MemoMind App';

    bridgeReady = true;
    updateControls();
    appendLog(`BRIDGE READY -> runtime=${ui.runtimeMode.textContent}, connected=${deviceConnected}`);
    setNotice('Bridge ready. Tap "Ping Glasses" to verify connectivity & latency.', 'success');

    if (deviceConnected || browserPreview) {
      const { rttMs } = await sendToGlasses(LinkOp.PING);
      appendLog(`INITIAL PING -> ${rttMs.toFixed(1)} ms`);
    }
  } catch (err) {
    bridgeReady = false;
    updateControls();
    setNotice(`Bridge initialization failed: ${err.message}`, 'error');
    appendLog(`INIT ERROR: ${err.message}`);
  }
}

window.addEventListener('pagehide', () => {
  for (const waiter of pending.values()) {
    clearTimeout(waiter.timer);
    waiter.reject(new Error('PAGE_CLOSED'));
  }
  pending.clear();
  if (ws) ws.close();
  offMessage?.();
  offConnection?.();
  if (subscriptionId) void gm.device.unsubscribeEvents(subscriptionId).catch(() => {});
  gm.close();
});

void initialize();
