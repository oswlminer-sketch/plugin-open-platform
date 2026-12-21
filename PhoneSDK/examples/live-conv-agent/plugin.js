import { createGMPlugin } from './vendor/gm-plugin-web-sdk.esm.js';
import {
  CONV_CMD_CHANNEL,
  ConvAction,
  ConvEvent,
  ConvOp,
  decodeConvUplink,
  encodeConvCommand,
  packOpusWsFrame,
} from './protocol.js';

const gm = createGMPlugin();
const PARTIAL_THROTTLE_MS = 95;

const el = (id) => document.getElementById(id);
const ui = {
  badge: el('stream-badge'),
  notice: el('notice'),
  wsUrl: el('ws-url'),
  yourLang: el('your-lang'),
  speakerLang: el('speaker-lang'),
  btnWs: el('btn-ws'),
  btnMic: el('btn-mic'),
  mirrorTop: el('mirror-top'),
  mirrorStatus: el('mirror-status'),
  mirrorBottom: el('mirror-bottom'),
  btnPin: el('btn-pin'),
  btnClear: el('btn-clear'),
  simPreset: el('sim-preset'),
  simCustom: el('sim-custom'),
  btnSimSend: el('btn-sim-send'),
  statGlasses: el('stat-glasses'),
  statWs: el('stat-ws'),
  statAudio: el('stat-audio'),
  statHud: el('stat-hud'),
  log: el('log'),
};

let bridgeReady = false;
let deviceConnected = false;
let browserPreview = false;
let audioSupported = false;
let pinned = false;
let micSession = null;
let micGeneration = 0;
let chunksSent = 0;
let droppedFrames = 0;
let seqId = 0;
let ws = null;
let subscriptionId = null;
let offMessage = null;
let offConnection = null;

// Coalesced Bluetooth send queue so fast LLM token streams never flood BT
let btSendChain = Promise.resolve();
let lastPartialSentAt = 0;
let pendingPartialTimer = null;
let latestPartialText = null;

function log(line) {
  const ts = new Date().toISOString().slice(11, 23);
  ui.log.textContent = `[${ts}] ${line}\n` + ui.log.textContent.slice(0, 4800);
}

function setNotice(msg, tone = '') {
  ui.notice.textContent = msg;
  ui.notice.className = `notice${tone ? ` ${tone}` : ''}`;
}

function nextSeq() {
  seqId = (seqId + 1) >>> 0;
  if (seqId === 0) seqId = 1;
  return seqId;
}

function wsOpen() {
  return Boolean(ws && ws.readyState === WebSocket.OPEN);
}

function updateUi() {
  const canHud = bridgeReady && (browserPreview || deviceConnected);
  const streaming = Boolean(micSession);

  ui.badge.textContent = streaming ? 'MIC LIVE (40ms OPUS)' : wsOpen() ? 'AGENT CONNECTED' : 'STANDBY';
  ui.badge.className = `badge${streaming ? ' live' : ''}`;

  ui.btnWs.textContent = wsOpen() ? 'Disconnect PC Agent' : 'Connect PC Agent';
  ui.btnWs.className = wsOpen() ? '' : 'primary';

  ui.btnMic.disabled = !wsOpen() || !bridgeReady || (!audioSupported && !browserPreview);
  ui.btnMic.textContent = streaming ? 'Stop Glasses Mic' : 'Start Glasses Mic (40ms Opus)';
  ui.btnMic.className = streaming ? 'danger' : 'primary';

  ui.btnPin.disabled = !canHud;
  ui.btnPin.textContent = pinned ? 'Unpin Answer (Currently PINNED)' : 'Pin Answer Zone';
  ui.btnClear.disabled = !canHud;
  ui.btnSimSend.disabled = !wsOpen();

  ui.statGlasses.textContent = browserPreview
    ? 'Browser Sim'
    : deviceConnected
      ? 'Connected'
      : 'Disconnected';
  ui.statWs.textContent = wsOpen() ? 'Online' : 'Disconnected';
}

function enqueueGlassesCmd(opcode, { p1 = 0, p2 = 0, text = '', maxBytes = 318 } = {}) {
  if (!bridgeReady || (!deviceConnected && !browserPreview)) return Promise.resolve();
  if (browserPreview) return Promise.resolve();
  const pkt = encodeConvCommand({ seqId: nextSeq(), opcode, p1, p2, text, maxBytes });
  btSendChain = btSendChain
    .then(() => gm.plugin.sendMessage(CONV_CMD_CHANNEL, pkt))
    .catch((err) => log(`BT SEND WARN: ${err.message}`));
  return btSendChain;
}

function pushTranslationToGlasses(text, isFinal) {
  ui.mirrorTop.textContent = text;
  if (isFinal) {
    if (pendingPartialTimer) {
      clearTimeout(pendingPartialTimer);
      pendingPartialTimer = null;
    }
    latestPartialText = null;
    lastPartialSentAt = performance.now();
    void enqueueGlassesCmd(ConvOp.UPDATE_TRANSLATION, { p1: 1, text, maxBytes: 216 });
    return;
  }
  latestPartialText = text;
  const elapsed = performance.now() - lastPartialSentAt;
  if (elapsed >= PARTIAL_THROTTLE_MS && !pendingPartialTimer) {
    lastPartialSentAt = performance.now();
    latestPartialText = null;
    void enqueueGlassesCmd(ConvOp.UPDATE_TRANSLATION, { p1: 0, text, maxBytes: 216 });
  } else if (!pendingPartialTimer) {
    pendingPartialTimer = setTimeout(() => {
      pendingPartialTimer = null;
      if (latestPartialText !== null) {
        const pendingText = latestPartialText;
        latestPartialText = null;
        lastPartialSentAt = performance.now();
        void enqueueGlassesCmd(ConvOp.UPDATE_TRANSLATION, { p1: 0, text: pendingText, maxBytes: 216 });
      }
    }, Math.max(20, PARTIAL_THROTTLE_MS - elapsed));
  }
}

function handleAgentWsMessage(raw) {
  let msg;
  try {
    msg = JSON.parse(String(raw));
  } catch {
    return;
  }

  if (msg.type === 'hello') {
    log(`AGENT READY -> mode=${msg.mode} providers=[${(msg.providers || []).join(', ')}]`);
    setNotice(`Connected to PC Agent (${msg.mode} mode)`, 'success');
    return;
  }

  if (msg.type === 'audio_ack') {
    ui.statAudio.textContent = `${chunksSent} chunks (${msg.rmsDb ?? 'ok'})`;
    return;
  }

  if (msg.type === 'translation') {
    const prefix = msg.sourceLang ? `[${msg.sourceLang}→${ui.yourLang.value}] ` : '';
    pushTranslationToGlasses(`${prefix}${msg.text}${msg.isFinal ? '' : ' …'}`, Boolean(msg.isFinal));
    if (msg.isFinal) {
      log(`TRACK 1 FINAL (${msg.latencyMs ?? '?'}ms): ${msg.text}`);
    }
    return;
  }

  if (msg.type === 'research_status') {
    const statusLine = `AGENT: ${msg.text}`;
    ui.mirrorStatus.textContent = statusLine;
    void enqueueGlassesCmd(ConvOp.UPDATE_RESEARCH_STATUS, { text: statusLine, maxBytes: 92 });
    log(`TRACK 2 RESEARCH -> ${msg.text}`);
    return;
  }

  if (msg.type === 'answer_card') {
    const cardBody = msg.gloss
      ? `${msg.answer}\n[Meaning: ${msg.gloss}]`
      : String(msg.answer ?? '');
    const statusLine = msg.sources?.length
      ? `READY (${msg.sourceLang || 'Reply'} · ${msg.sources.join(', ')})`
      : `READY (${msg.sourceLang || 'Reply'})`;
    ui.mirrorStatus.textContent = statusLine;
    if (!pinned) {
      ui.mirrorBottom.textContent = cardBody;
    }
    void enqueueGlassesCmd(ConvOp.UPDATE_RESEARCH_STATUS, { text: statusLine, maxBytes: 92 });
    void enqueueGlassesCmd(ConvOp.PUSH_ANSWER_CARD, { text: cardBody, maxBytes: 316 });
    log(`TRACK 2 ANSWER (${msg.latencyMs ?? '?'}ms) -> ${msg.answer}`);
  }
}

function sendWsConfig() {
  if (!wsOpen()) return;
  ws.send(
    JSON.stringify({
      type: 'config',
      yourLang: ui.yourLang.value.trim() || 'English',
      speakerLang: ui.speakerLang.value.trim() || 'Auto-Detect',
    })
  );
}

function connectWs() {
  if (wsOpen()) {
    void stopMicCapture();
    ws.close();
    return;
  }
  const url = ui.wsUrl.value.trim();
  if (!url.startsWith('ws://') && !url.startsWith('wss://')) {
    setNotice('Enter a valid ws:// or wss:// URL', 'error');
    return;
  }
  try {
    localStorage.setItem('memomind.agent.wsUrl', url);
  } catch {}
  setNotice(`Connecting to ${url}…`);
  ws = new WebSocket(url);
  ws.binaryType = 'arraybuffer';

  ws.addEventListener('open', () => {
    log(`WS OPEN -> ${url}`);
    sendWsConfig();
    updateUi();
  });
  ws.addEventListener('message', (ev) => handleAgentWsMessage(ev.data));
  ws.addEventListener('close', () => {
    log('WS CLOSED');
    ws = null;
    void stopMicCapture();
    updateUi();
  });
  ws.addEventListener('error', () => {
    setNotice(`Could not reach ${url}. Start pc_agent/server.py on your PC & check firewall port 8765.`, 'error');
  });
}

async function startMicCapture() {
  if (micSession || !wsOpen()) return;
  const gen = ++micGeneration;
  chunksSent = 0;
  droppedFrames = 0;
  sendWsConfig();

  if (browserPreview) {
    micSession = { stop: async () => {} };
    updateUi();
    setNotice('Browser Studio active: use the Utterance Simulator below to test the agent.', 'success');
    return;
  }

  try {
    const session = await gm.audio.openCapture({ profile: 'interactive' });
    if (gen !== micGeneration) {
      await session.stop().catch(() => {});
      return;
    }
    micSession = session;
    ws.send(JSON.stringify({ type: 'stream_start', resolved: session.resolvedOptions ?? {} }));
    void enqueueGlassesCmd(ConvOp.SYNC_STATE, { p1: 1, p2: 0 });
    updateUi();
    setNotice('Live 40ms Opus glasses mic streaming to PC Agent.', 'success');
    log(`MIC OPEN -> ${JSON.stringify(session.resolvedOptions ?? {})}`);

    const reader = session.stream.getReader();
    try {
      while (gen === micGeneration && micSession === session) {
        const { value: chunk, done } = await reader.read();
        if (done || gen !== micGeneration) break;
        chunksSent += 1;
        droppedFrames += chunk.droppedFrameCount ?? 0;
        if (wsOpen()) {
          ws.send(packOpusWsFrame(chunk, pinned));
        }
        if (chunksSent % 12 === 1) {
          ui.statAudio.textContent = `${chunksSent} chunks (${chunk.queueLatencyMs ?? 0}ms q, drop:${droppedFrames})`;
        }
      }
    } finally {
      reader.releaseLock?.();
    }
  } catch (err) {
    micSession = null;
    updateUi();
    setNotice(`Mic capture failed: ${err.message}`, 'error');
    log(`MIC ERROR -> ${err.code || ''} ${err.message}`);
  }
}

async function stopMicCapture() {
  const session = micSession;
  if (!session) return;
  micGeneration += 1;
  micSession = null;
  updateUi();
  try {
    await session.stop();
  } catch {}
  if (wsOpen()) {
    ws.send(JSON.stringify({ type: 'stream_stop' }));
  }
  void enqueueGlassesCmd(ConvOp.SYNC_STATE, { p1: 0, p2: 0 });
  log('MIC STOPPED');
}

function handleGlassesUplink(up) {
  pinned = up.pinned;
  ui.statHud.textContent = `${pinned ? 'PINNED' : 'LIVE'} | Card ${up.totalCards ? up.viewedCardIndex + 1 : 0}/${up.totalCards}${up.queuedUnread ? ` (+${up.queuedUnread})` : ''}`;
  updateUi();

  if (up.eventType === ConvEvent.USER_ACTION) {
    if (up.actionCode === ConvAction.PIN_TOGGLED) {
      log(`TEMPLE 1x -> Answer Zone ${pinned ? 'PINNED' : 'UNPINNED'}`);
    } else if (up.actionCode === ConvAction.NEXT_CARD) {
      log(`TEMPLE 2x -> Cycled to Card ${up.viewedCardIndex + 1}/${up.totalCards}`);
    } else if (up.actionCode === ConvAction.MIC_TOGGLE_REQ) {
      log('TEMPLE 3x -> Toggling Glasses Mic Stream');
      if (micSession) void stopMicCapture();
      else void startMicCapture();
    } else if (up.actionCode === ConvAction.RESET_HUD) {
      log('TEMPLE HOLD -> HUD Reset');
    }
  }
}

ui.btnWs.addEventListener('click', connectWs);
ui.btnMic.addEventListener('click', () => {
  if (micSession) void stopMicCapture();
  else void startMicCapture();
});
ui.btnPin.addEventListener('click', () => {
  pinned = !pinned;
  void enqueueGlassesCmd(ConvOp.SYNC_STATE, {
    p1: micSession ? 1 : 0,
    p2: pinned ? 2 : 1,
  });
  updateUi();
});
ui.btnClear.addEventListener('click', () => {
  pinned = false;
  ui.mirrorTop.textContent = 'Cleared.';
  ui.mirrorStatus.textContent = 'AGENT: Idle';
  ui.mirrorBottom.textContent = 'Researched reply will appear here.';
  void enqueueGlassesCmd(ConvOp.CLEAR_HUD);
  updateUi();
});
ui.btnSimSend.addEventListener('click', () => {
  if (!wsOpen()) return;
  sendWsConfig();
  const utterance = ui.simCustom.value.trim() || ui.simPreset.value;
  log(`SIM UTTERANCE -> "${utterance}"`);
  ws.send(
    JSON.stringify({
      type: 'simulate_utterance',
      text: utterance,
      yourLang: ui.yourLang.value.trim() || 'English',
      speakerLang: ui.speakerLang.value.trim() || 'Auto-Detect',
    })
  );
});

async function init() {
  try {
    const saved = localStorage.getItem('memomind.agent.wsUrl');
    if (saved) ui.wsUrl.value = saved;
  } catch {}

  updateUi();
  try {
    await gm.ready();
    offMessage = gm.plugin.onMessage((msg) => {
      const up = decodeConvUplink(msg);
      if (up) handleGlassesUplink(up);
    });
    offConnection = gm.device.onConnection((ev) => {
      deviceConnected = ev.connected === true;
      if (!deviceConnected) void stopMicCapture();
      updateUi();
    });
    subscriptionId = (await gm.device.subscribeEvents(['connection'])).subscriptionId;

    const caps = await gm.runtime.getCapabilities().catch(() => ({}));
    audioSupported = Boolean(caps?.audio);

    let transport = 'unknown';
    try {
      const info = await gm.device.getInfo();
      transport = String(info.transport ?? 'unknown').toLowerCase();
      deviceConnected = info.connected === true;
    } catch {
      deviceConnected = true;
    }
    browserPreview = transport === 'studio';
    bridgeReady = true;
    updateUi();
    void enqueueGlassesCmd(ConvOp.SYNC_STATE, { p1: 0, p2: 0 });
    setNotice('Bridge ready. Connect to PC Agent (ws://192.168.1.138:8765) to begin.', 'success');
    log(`INIT OK -> transport=${transport} audioCap=${audioSupported}`);
  } catch (err) {
    setNotice(`Bridge init failed: ${err.message}`, 'error');
    log(`INIT ERR -> ${err.message}`);
  }
}

window.addEventListener('pagehide', () => {
  if (pendingPartialTimer) clearTimeout(pendingPartialTimer);
  void stopMicCapture();
  if (ws) ws.close();
  offMessage?.();
  offConnection?.();
  if (subscriptionId) void gm.device.unsubscribeEvents(subscriptionId).catch(() => {});
  gm.close();
});

void init();
