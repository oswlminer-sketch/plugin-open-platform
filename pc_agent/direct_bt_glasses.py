#!/usr/bin/env python3
"""Direct Windows PC <-> Physical MemoMind Glasses Bridge (No Phone App or Developer Workspace required).

Connects your Windows PC directly to paired MemoMind glasses over Bluetooth:
  1. Auto-discovers your paired MemoMind glasses via Windows PnP + BLE scan.
  2. Connects to the GM Command link via Classic Bluetooth SPP (UUID 0x7033, stdlib AF_BLUETOOTH)
     with automatic BLE GATT fallback (0x2021 / 0x2022 via bleak).
  3. Verifies GM Heartbeat, prints real firmware version & battery %, and lights up your physical
     glasses HUD using the retail firmware's built-in Native Translation / Notification HUD services.
  4. Connects to the Glasses Opus Microphone SPP stream (UUID 0x2024, 16 kHz 20 ms Opus frames)
     and runs the parallel Track 1 (Fast Translation) + Track 2 (Local Docs + Web Research ->
     Speaker's Original Language) pipeline directly onto your lenses!
  5. Also provides an interactive PowerShell prompt ([1]/[2]/[3] or type any foreign question)
     so you can test HUD updates anytime even in a quiet room.

Usage on Windows (inside D:\\Code\\Memo):
    py -m pip install -r pc_agent\\requirements.txt
    py pc_agent\\direct_bt_glasses.py
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import getpass
import json
import platform
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from gm_wire import (
    GMMessage,
    GMReassembler,
    REC_NEGOTIATE_COMPACT,
    REC_START_DEFAULT,
    REC_STOP,
    RecordingStreamParser,
    UUID_BLE_GM_NOTIFY,
    UUID_BLE_GM_WRITE,
    UUID_SPP_GM_COMMAND,
    UUID_SPP_LEGACY_FALLBACK,
    UUID_SPP_RECORDING,
    build_audio_config,
    build_device_info,
    build_device_status,
    build_heartbeat,
    build_notification_push,
    build_notification_switch,
    build_teleprompter_display_update,
    build_teleprompter_start,
    build_teleprompter_stop,
    build_teleprompter_text,
    build_translation_rec_source,
    build_translation_start,
    build_translation_stop,
    build_translation_update,
)
from gemini_live import GeminiLiveAudioSession
from knowledge import LocalKnowledgeBase, live_web_search
from ogg_opus import wrap_opus_frames_to_ogg
from providers import (
    ENV_PATH,
    Track1Result,
    detect_available_providers,
    has_live_audio_provider,
    run_track1_from_audio,
    run_track1_from_text,
    save_key_to_local_dotenv,
    synthesize_track2_answer,
)
from win_audio import (
    WAVE_MAPPER,
    WindowsPCMMicStream,
    list_windows_mics,
    pcm16_rms,
    pcm16_to_wav_bytes,
    pick_preferred_pc_mic,
    rms_level_bar,
)

HERE = Path(__file__).resolve().parent
KB_DIR = HERE / "knowledge_base"

GLASSES_KEYWORDS = ("memo", "mind", "glass", "xgimi", "one", "aphrodite", "gm")


@dataclass(frozen=True)
class DiscoveredBTDevice:
    name: str
    mac: str
    kind: str  # 'classic' or 'ble'
    present: bool = True


def _format_mac(hex12: str) -> str:
    h = re.sub(r"[^0-9A-Fa-f]", "", hex12).upper()
    if len(h) != 12:
        return hex12
    return ":".join(h[i : i + 2] for i in range(0, 12, 2))


def discover_windows_paired_bt() -> list[DiscoveredBTDevice]:
    """Query Windows PnP for paired Classic Bluetooth & BLE devices without extra drivers."""
    if platform.system() != "Windows":
        return []
    ps_script = (
        "Get-PnpDevice -Class Bluetooth | "
        "Where-Object { $_.InstanceId -match 'DEV_[0-9A-Fa-f]{12}' } | "
        "Select-Object FriendlyName, InstanceId, Status | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=6.0,
            check=False,
        )
        raw = proc.stdout.strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
    except Exception:
        return []

    by_key: dict[tuple[str, str], DiscoveredBTDevice] = {}
    for row in parsed:
        inst = str(row.get("InstanceId") or "")
        name = str(row.get("FriendlyName") or "Unknown").strip()
        status = str(row.get("Status") or "")
        m = re.search(r"DEV_([0-9A-Fa-f]{12})", inst)
        if not m:
            continue
        mac = _format_mac(m.group(1))
        kind = "ble" if "BTHLE" in inst.upper() else "classic"
        present = status.upper() == "OK"
        key = (mac, kind)
        prev = by_key.get(key)
        if prev is None or (present and not prev.present):
            by_key[key] = DiscoveredBTDevice(name=name, mac=mac, kind=kind, present=present)

    devices = list(by_key.values())
    devices.sort(
        key=lambda d: (
            not any(k in d.name.lower() for k in GLASSES_KEYWORDS),
            not d.present,
            0 if d.kind == "classic" else 1,
            d.name.lower(),
        )
    )
    return devices


def query_windows_rfcomm_channels(mac: str) -> dict[str, int]:
    """Use built-in Windows 10/11 WinRT SDP in PowerShell to enumerate all RFCOMM UUIDs -> channel numbers."""
    if platform.system() != "Windows":
        return {}
    hex_mac = re.sub(r"[^0-9A-Fa-f]", "", mac)
    if len(hex_mac) != 12:
        return {}

    ps_script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
}})[0]
function Await($WinRtTask, $ResultType) {{
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(4500) | Out-Null
    return $netTask.Result
}}
[Windows.Devices.Bluetooth.BluetoothDevice,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Bluetooth.BluetoothCacheMode,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Bluetooth.Rfcomm.RfcommServiceId,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null
[Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult,Windows.Devices.Bluetooth,ContentType=WindowsRuntime] | Out-Null
$dev = Await ([Windows.Devices.Bluetooth.BluetoothDevice]::FromBluetoothAddressAsync([uint64]"0x{hex_mac}")) ([Windows.Devices.Bluetooth.BluetoothDevice])
$out = @{{}}
if ($null -ne $dev) {{
    $all = Await ($dev.GetRfcommServicesAsync([Windows.Devices.Bluetooth.BluetoothCacheMode]::Uncached)) ([Windows.Devices.Bluetooth.Rfcomm.RfcommDeviceServicesResult])
    foreach ($svc in $all.Services) {{
        $out[$svc.ServiceId.Uuid.ToString()] = $svc.ConnectionServiceName
    }}
}}
$out | ConvertTo-Json -Compress
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=8.0,
            check=False,
        )
        raw = proc.stdout.strip()
        if not raw:
            return {}
        data = json.loads(raw)
        result: dict[str, int] = {}
        for uuid_str, svc_name in data.items():
            # WinRT ConnectionServiceName for RFCOMM is typically the decimal channel string e.g. "2" or "#2"
            m = re.search(r"(\d+)", str(svc_name))
            if m:
                ch = int(m.group(1))
                if 1 <= ch <= 30:
                    result[uuid_str.lower()] = ch
        return result
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Abstract GM Command Transport (Classic SPP RFCOMM or BLE GATT)
# ---------------------------------------------------------------------------

# Firmware-originated unsolicited command pairs that are never synchronous command ACKs
ASYNC_GLASSES_EVENTS = frozenset(
    {
        (0x01, 0x66),  # screenshot upload chunk
        (0x03, 0x16),  # local translation pause/resume temple trigger
        (0x04, 0x03),  # teleprompter page up/down request
        (0x0F, 0x29),  # running plugin bt_send() uplink
        (0x10, 0x02),  # HOGP scan result
        (0x10, 0x04),  # HOGP GATT async result/notify
        (0x10, 0x05),  # HOGP GATT capability list fragment
        (0x10, 0x06),  # HOGP HID key/raw event
        (0x10, 0x07),  # HOGP link state
        (0x10, 0x0A),  # HOGP HID descriptor fragment
    }
)


class BaseGMTransport:
    name: str = "base"
    frame_bytes: int = 512

    def __init__(self) -> None:
        self._event_seq = 0
        self._pending: dict[tuple[int, int, int], asyncio.Future[GMMessage]] = {}
        self._frag_ack_waiter: asyncio.Future[bool] | None = None
        self._no_ack_commands: set[tuple[int, int]] = set()
        self._send_lock = asyncio.Lock()
        self.closed_remotely = False
        self.on_async_message = None

    def next_event_id(self) -> int:
        # Allocate 128..247 (0x80..0xF7): avoids small firmware-originated event IDs (1, 2, 3...)
        # and never embeds 0xFA inside the envelope header.
        self._event_seq = (self._event_seq + 1) % 120
        return 128 + self._event_seq

    def _fail_all_pending(self, exc: Exception) -> None:
        if self._frag_ack_waiter and not self._frag_ack_waiter.done():
            self._frag_ack_waiter.set_exception(exc)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    def _dispatch_incoming(self, msg: GMMessage) -> None:
        # Only treat an empty 9-byte GM packet as intermediate fragment flow-control
        # WHILE a multi-fragment transmit is actively waiting for a non-final fragment ACK.
        if msg.is_empty_body and self._frag_ack_waiter and not self._frag_ack_waiter.done():
            self._frag_ack_waiter.set_result(True)
            return

        if (msg.service, msg.command) not in ASYNC_GLASSES_EVENTS:
            exact_key = (msg.event_id, msg.service, msg.command)
            fut = self._pending.pop(exact_key, None)
            if fut is None:
                # Match same event_id (e.g. generic error dispatch) or event_id==0 ACK for same (svc, cmd)
                for k, candidate_fut in list(self._pending.items()):
                    ev, svc, cmd = k
                    if ev == msg.event_id or (
                        msg.event_id == 0 and svc == msg.service and cmd == msg.command
                    ):
                        fut = self._pending.pop(k, None)
                        break
            if fut is not None and not fut.done():
                fut.set_result(msg)
                return

        if callable(self.on_async_message):
            self.on_async_message(msg)

    async def _write_physical_frame(self, frame: bytes) -> None:
        raise NotImplementedError

    async def _transmit_frames_locked(
        self, frames_builder
    ) -> tuple[tuple[int, int, int], asyncio.Future[GMMessage]]:
        if self.closed_remotely:
            raise ConnectionError(f"{self.name} disconnected")
        ev_id = self.next_event_id()
        frames = frames_builder(ev_id, self.frame_bytes)
        service = frames[0][5]
        command = frames[0][6]
        key = (ev_id, service, command)
        loop = asyncio.get_running_loop()
        resp_fut: asyncio.Future[GMMessage] = loop.create_future()
        self._pending[key] = resp_fut

        for idx, frame in enumerate(frames):
            is_non_final = idx < len(frames) - 1
            if is_non_final:
                self._frag_ack_waiter = loop.create_future()
            await self._write_physical_frame(frame)
            if is_non_final:
                await asyncio.wait_for(self._frag_ack_waiter, timeout=2.0)
        return key, resp_fut

    async def request(
        self,
        frames_builder,
        *,
        timeout: float = 3.0,
    ) -> GMMessage:
        async with self._send_lock:
            key = None
            try:
                key, resp_fut = await self._transmit_frames_locked(frames_builder)
                return await asyncio.wait_for(resp_fut, timeout=timeout)
            finally:
                if key is not None:
                    self._pending.pop(key, None)
                self._frag_ack_waiter = None

    async def send_fire_or_ack(
        self,
        frames_builder,
        *,
        first_ack_timeout: float = 0.55,
    ) -> GMMessage | None:
        """Send a HUD/notification command that may be one-way (no GM ACK) on retail firmware.

        On the first send of (service, command), waits briefly (0.55s) to detect if firmware sends
        an ACK. If it times out (as Notification push 05/01 commonly does), marks (service, command)
        as fire-and-forget so future HUD updates stream in <15ms without ever throwing TimeoutError.
        """
        async with self._send_lock:
            key = None
            try:
                key, resp_fut = await self._transmit_frames_locked(frames_builder)
                svc_cmd = (key[1], key[2])
                wait_s = 0.02 if svc_cmd in self._no_ack_commands else first_ack_timeout
                try:
                    return await asyncio.wait_for(resp_fut, timeout=wait_s)
                except (asyncio.TimeoutError, TimeoutError):
                    self._no_ack_commands.add(svc_cmd)
                    return None
            finally:
                if key is not None:
                    self._pending.pop(key, None)
                self._frag_ack_waiter = None

    async def close(self) -> None:
        pass


class SPPGMTransport(BaseGMTransport):
    """Classic Bluetooth RFCOMM SPP transport using Python's built-in AF_BLUETOOTH socket."""

    def __init__(self, sock: socket.socket, mac: str, channel: int) -> None:
        super().__init__()
        self.sock = sock
        self.sock.setblocking(False)
        self.mac = mac
        self.channel = channel
        self.name = f"Classic-SPP ({mac} ch {channel})"
        self.frame_bytes = 512
        self._reassembler = GMReassembler(stream_ceiling=512)
        self._reader_task: asyncio.Task | None = None
        self._closing = False

    def start(self) -> None:
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                data = await loop.sock_recv(self.sock, 2048)
                if not data:
                    if not self._closing:
                        self.closed_remotely = True
                        self._fail_all_pending(ConnectionError("Glasses closed Classic SPP socket"))
                    break
                try:
                    for msg in self._reassembler.feed_stream_bytes(data):
                        self._dispatch_incoming(msg)
                except Exception as exc:
                    print(f"  [SPP Parser Note] Reassembly reset after unexpected data: {exc}")
                    self._reassembler.reset()
        except asyncio.CancelledError:
            pass
        except OSError as exc:
            if not self._closing:
                self.closed_remotely = True
                self._fail_all_pending(ConnectionError(f"SPP socket disconnected: {exc}"))

    async def _write_physical_frame(self, frame: bytes) -> None:
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(self.sock, frame)

    async def close(self) -> None:
        self._closing = True
        if self._reader_task:
            self._reader_task.cancel()
        try:
            self.sock.close()
        except OSError:
            pass


class BLEGMTransport(BaseGMTransport):
    """BLE GATT transport (0x2021 write / 0x2022 notify) using bleak."""

    def __init__(self, client, address: str, write_limit: int) -> None:
        super().__init__()
        self.client = client
        self.name = f"BLE-GATT ({address}, write_limit={write_limit}B)"
        self.frame_bytes = max(20, min(512, write_limit))
        self._reassembler = GMReassembler(stream_ceiling=512)

    def _on_disconnect(self, _client) -> None:
        self.closed_remotely = True
        self._fail_all_pending(ConnectionError("Glasses BLE GATT link disconnected"))

    def _on_notify(self, _sender, data: bytearray) -> None:
        raw = bytes(data)
        try:
            msg = self._reassembler.accept_physical_frame(raw)
            if msg is not None:
                self._dispatch_incoming(msg)
        except ValueError:
            for m in self._reassembler.feed_stream_bytes(raw):
                self._dispatch_incoming(m)

    async def _write_physical_frame(self, frame: bytes) -> None:
        if not getattr(self.client, "is_connected", True):
            self.closed_remotely = True
            raise ConnectionError("BLE client is no longer connected")
        await self.client.write_gatt_char(UUID_BLE_GM_WRITE, frame, response=True)

    async def close(self) -> None:
        try:
            await self.client.stop_notify(UUID_BLE_GM_NOTIFY)
        except Exception:
            pass
        try:
            await self.client.disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Auto-Connect Helpers (SPP RFCOMM + BLE GATT Fallback)
# ---------------------------------------------------------------------------

def _open_rfcomm_blocking(mac: str, channel: int, timeout: float = 2.2) -> socket.socket:
    if not hasattr(socket, "AF_BLUETOOTH") or not hasattr(socket, "BTPROTO_RFCOMM"):
        raise RuntimeError("Python build lacks socket.AF_BLUETOOTH / BTPROTO_RFCOMM")
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    sock.settimeout(timeout)
    try:
        sock.connect((mac, channel))
        return sock
    except OSError:
        sock.close()
        raise


async def try_connect_spp_command(
    mac: str,
    sdp_channels: dict[str, int],
    explicit_channel: int | None = None,
) -> tuple[SPPGMTransport | None, int | None]:
    candidates: list[int] = []
    if explicit_channel is not None:
        candidates.append(explicit_channel)
    for uuid_key in (UUID_SPP_GM_COMMAND, UUID_SPP_LEGACY_FALLBACK):
        ch = sdp_channels.get(uuid_key.lower())
        if ch and ch not in candidates:
            candidates.append(ch)

    rec_ch = sdp_channels.get(UUID_SPP_RECORDING.lower())
    # Also try any other advertised vendor RFCOMM channels from SDP before blind probing
    for uuid_key, ch in sdp_channels.items():
        if ch != rec_ch and ch not in candidates:
            candidates.append(ch)

    if not candidates:
        for ch in range(1, 10):
            if ch != rec_ch:
                candidates.append(ch)

    for ch in candidates:
        try:
            sock = await asyncio.to_thread(_open_rfcomm_blocking, mac, ch, 1.8)
        except Exception:
            continue
        transport = SPPGMTransport(sock, mac, ch)
        transport.start()
        try:
            resp = await transport.request(
                lambda ev, fb: build_heartbeat(ev, fb),
                timeout=1.5,
            )
            if resp.status_code() == 0:
                return transport, ch
        except Exception:
            pass
        await transport.close()
    return None, None


async def try_connect_ble_command(target_mac_or_name: str | None) -> BLEGMTransport | None:
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        print("  [BLE] bleak not installed; run: py -m pip install bleak")
        return None

    print("  [BLE] Scanning for MemoMind BLE GATT service (0x2021 / 0x2022)...")
    devices = await BleakScanner.discover(timeout=4.0)
    chosen = None
    norm_target = (target_mac_or_name or "").lower()

    for dev in devices:
        dname = (dev.name or "").lower()
        daddr = (dev.address or "").lower()
        if norm_target and (norm_target == daddr or norm_target in dname):
            chosen = dev
            break
        if not norm_target and any(k in dname for k in GLASSES_KEYWORDS):
            chosen = dev
            break

    address = chosen.address if chosen else target_mac_or_name
    if not address or ":" not in address:
        return None

    transport_holder: list[BLEGMTransport] = []

    def _handle_ble_disc(c) -> None:
        if transport_holder:
            transport_holder[0]._on_disconnect(c)

    client = BleakClient(address, timeout=8.0, disconnected_callback=_handle_ble_disc)
    try:
        await client.connect()
        # Verify 0x2021 and 0x2022 exist
        write_char = client.services.get_characteristic(UUID_BLE_GM_WRITE)
        notify_char = client.services.get_characteristic(UUID_BLE_GM_NOTIFY)
        if write_char is None or notify_char is None:
            await client.disconnect()
            return None

        mtu = getattr(client, "mtu_size", 23) or 23
        max_write = getattr(write_char, "max_write_without_response_size", None) or (mtu - 3)
        write_limit = max(20, min(512, int(max_write), int(mtu) - 3))
        transport = BLEGMTransport(client, address, write_limit=write_limit)
        transport_holder.append(transport)

        # CRITICAL (BLUETOOTH_DEVELOPER_GUIDE.md #3): Subscribe to 0x2022 BEFORE writing commands!
        await client.start_notify(UUID_BLE_GM_NOTIFY, transport._on_notify)
        await asyncio.sleep(0.15)

        resp = await transport.request(lambda ev, fb: build_heartbeat(ev, fb), timeout=2.5)
        if resp.status_code() == 0:
            return transport
    except Exception as exc:
        print(f"  [BLE] Connection attempt to {address} failed: {exc}")
    try:
        await client.disconnect()
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Built-in Retail Firmware HUD Controller
# ---------------------------------------------------------------------------

class NativeHUDController:
    """Drives retail MemoMind glasses HUD using built-in Translation (0x03), Teleprompter (0x04), or Notification (0x05)."""

    def __init__(self, transport: BaseGMTransport, preferred_mode: str = "translation") -> None:
        self.transport = transport
        self.preferred_mode = preferred_mode
        self.mode = preferred_mode
        self.conversation_submode = False
        self.active = False
        self._teleprompter_primed = False
        self._notif_seq = 1

    async def _try_start_translation(self) -> str | None:
        # Try official WIRE_EXAMPLES.md simultaneous translation (03/01) first, then conversation (03/05)
        reasons: list[str] = []
        for conv_flag, label in ((False, "03/01 simultaneous"), (True, "03/05 conversation")):
            for attempt in range(2):
                try:
                    resp = await self.transport.request(
                        lambda ev, fb, cf=conv_flag: build_translation_start(
                            ev, "Live Agent", conversation_mode=cf, frame_bytes=fb
                        ),
                        timeout=2.0,
                    )
                    code = resp.status_code()
                    if code == 0:
                        self.mode = "translation"
                        self.conversation_submode = conv_flag
                        self.active = True
                        # Best-effort hint: glasses front mic source (03/0C), non-fatal
                        try:
                            await self.transport.send_fire_or_ack(
                                lambda ev, fb: build_translation_rec_source(
                                    ev, from_phone=False, omni=False, frame_bytes=fb
                                ),
                                first_ack_timeout=0.35,
                            )
                        except Exception:
                            pass
                        return f"translation ({label})"
                    if code in (7, 8) and attempt == 0:
                        await asyncio.sleep(0.25)
                        continue
                    reasons.append(f"{label} -> {resp.status_summary()}")
                    break
                except Exception as exc:
                    reasons.append(f"{label} -> {type(exc).__name__}")
                    break
            await asyncio.sleep(0.1)
        if reasons:
            print(f"  [HUD] Translation start responses: {'; '.join(reasons)}")
        return None

    async def _try_start_teleprompter(self) -> str | None:
        reasons: list[str] = []
        for scene_val, slabel in ((1, "actual"), (0, "preview")):
            try:
                resp = await self.transport.request(
                    lambda ev, fb, sv=scene_val: build_teleprompter_start(
                        ev, scene=sv, frame_bytes=fb
                    ),
                    timeout=2.0,
                )
                if resp.status_code() == 0:
                    self.mode = "teleprompter"
                    self._teleprompter_primed = False
                    self.active = True
                    return f"teleprompter (04/01 {slabel})"
                reasons.append(f"04/01({slabel}) -> {resp.status_summary()}")
            except Exception as exc:
                reasons.append(f"04/01({slabel}) -> {type(exc).__name__}")
        if reasons:
            print(f"  [HUD] Teleprompter start responses: {'; '.join(reasons)}")
        return None

    async def start(self) -> str:
        if self.mode == "translation":
            desc = await self._try_start_translation()
            if desc:
                return desc
            print("  [HUD] Trying persistent Teleprompter HUD (04/01) next...")
            desc = await self._try_start_teleprompter()
            if desc:
                return desc
            print("  [HUD] Falling back to Notification cards (05/01). (Tip: put glasses on head & press 'm' to retry persistent HUD!)")
            self.mode = "notification"

        elif self.mode == "teleprompter":
            desc = await self._try_start_teleprompter()
            if desc:
                return desc
            print("  [HUD] Falling back to Notification cards (05/01).")
            self.mode = "notification"

        # Ensure notification switch (05/03) is enabled on the glasses (non-fatal)
        try:
            await self.transport.send_fire_or_ack(
                lambda ev, fb: build_notification_switch(ev, True, frame_bytes=fb),
                first_ack_timeout=0.45,
            )
        except Exception:
            pass
        self.mode = "notification"
        self.active = True
        return "notification (05/01)"

    async def update_dual_zone(
        self,
        top_translation: str,
        bottom_original_answer: str,
        *,
        is_final: bool = True,
        notif_header: str | None = None,
        extra_lines: list[str] | None = None,
    ) -> None:
        if not self.active:
            return
        try:
            if self.mode == "translation":
                await self.transport.send_fire_or_ack(
                    lambda ev, fb: build_translation_update(
                        ev,
                        top_translation,
                        bottom_original_answer,
                        is_final=is_final,
                        conversation_mode=self.conversation_submode,
                        frame_bytes=fb,
                    ),
                    first_ack_timeout=0.55,
                )
            elif self.mode == "teleprompter":
                lines = extra_lines or [f"EN: {top_translation}", f">> {bottom_original_answer}"]
                await self.transport.send_fire_or_ack(
                    lambda ev, fb: build_teleprompter_text(ev, lines, frame_bytes=fb),
                    first_ack_timeout=0.55,
                )
                if not self._teleprompter_primed:
                    self._teleprompter_primed = True
                    await self.transport.send_fire_or_ack(
                        lambda ev, fb: build_teleprompter_display_update(
                            ev, display_mode=1, percentage=0, frame_bytes=fb
                        ),
                        first_ack_timeout=0.45,
                    )
            else:
                if not is_final:
                    return
                nid = self._notif_seq
                self._notif_seq += 1
                if notif_header:
                    title_str = notif_header[:64]
                    body_str = (
                        f"{top_translation}\n({bottom_original_answer})"
                        if bottom_original_answer
                        else top_translation
                    )[:210]
                else:
                    title_str = top_translation[:64]
                    body_str = bottom_original_answer[:190]
                await self.transport.send_fire_or_ack(
                    lambda ev, fb: build_notification_push(
                        ev,
                        title=title_str,
                        content=body_str,
                        notif_id=nid,
                        frame_bytes=fb,
                    ),
                    first_ack_timeout=0.55,
                )
        except Exception as exc:
            print(f"  [HUD Warning] Failed to push HUD frame ({self.mode}): {exc}")

    async def switch_mode(self, target_mode: str) -> str:
        await self.stop()
        self.mode = target_mode
        return await self.start()

    async def stop(self) -> None:
        if not self.active:
            return
        self.active = False
        try:
            if self.mode == "translation":
                await self.transport.send_fire_or_ack(
                    lambda ev, fb: build_translation_stop(
                        ev, conversation_mode=self.conversation_submode, frame_bytes=fb
                    ),
                    first_ack_timeout=0.6,
                )
            elif self.mode == "teleprompter":
                await self.transport.send_fire_or_ack(
                    lambda ev, fb: build_teleprompter_stop(ev, frame_bytes=fb),
                    first_ack_timeout=0.6,
                )
        except Exception:
            pass


async def heartbeat_keepalive_loop(transport: BaseGMTransport, interval: float = 8.0) -> None:
    """Keep the Bluetooth GM command session alive while idle between utterances."""
    try:
        while not transport.closed_remotely:
            await asyncio.sleep(interval)
            if transport.closed_remotely:
                break
            try:
                await transport.request(lambda ev, fb: build_heartbeat(ev, fb), timeout=2.0)
            except Exception:
                if transport.closed_remotely:
                    print("\n  [BT Warning] Glasses Bluetooth link disconnected! Put glasses on head and restart script.")
                    break
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# Local GEMINI_API_KEY Setup Helper (Runs locally on Windows PowerShell)
# ---------------------------------------------------------------------------

def ensure_local_api_key_interactive(mode: str, mic_pref: str) -> None:
    """Check if GEMINI_API_KEY exists locally; prompt once in local PowerShell if missing."""
    if mode == "demo" or mic_pref == "none" or has_live_audio_provider():
        return
    if not sys.stdin or not sys.stdin.isatty():
        return

    print("\n" + "!" * 68)
    print(" [GEMINI_API_KEY Needed for Live Audio Transcription & Translation]")
    print("   No GEMINI_API_KEY found in environment or local pc_agent/.env.")
    print(f"   Paste your Google AI Studio GEMINI_API_KEY below to save locally")
    print(f"   to {ENV_PATH} (gitignored), or press Enter for offline text demo:")
    print("!" * 68)
    try:
        raw = getpass.getpass("  Paste GEMINI_API_KEY (AIza..., hidden) > ").strip()
    except Exception:
        raw = input("  Paste GEMINI_API_KEY (AIza...) > ").strip()

    if not raw:
        print("  [Note] Continuing without GEMINI_API_KEY (console text presets 1/2/3/f still work).")
        return

    key_val = raw.split("=", 1)[1].strip().strip('"').strip("'") if "=" in raw else raw
    save_key_to_local_dotenv("GEMINI_API_KEY", key_val)
    print(f"  [OK] Saved GEMINI_API_KEY locally to {ENV_PATH}!")


# ---------------------------------------------------------------------------
# Dual Audio Capture: Gemini Live WebSocket (16kHz PCM) + Glasses 0x2024 Opus
# ---------------------------------------------------------------------------

async def probe_recording_rfcomm_channel(
    mac: str,
    *,
    sdp_map: dict[str, int],
    exclude_channel: int | None,
    cmd_transport: BaseGMTransport,
) -> int | None:
    """Locate the 0x2024 Opus recording RFCOMM channel without disrupting active links."""
    rec_ch = sdp_map.get(UUID_SPP_RECORDING.lower())
    if rec_ch and rec_ch != exclude_channel:
        return rec_ch

    try:
        await cmd_transport.request(
            lambda ev, fb: build_audio_config(ev, enc_enabled=True, frame_bytes=fb),
            timeout=2.0,
        )
    except Exception:
        pass

    candidate_channels = [
        ch for ch in sdp_map.values() if ch != exclude_channel
    ] or [ch for ch in range(1, 7) if ch != exclude_channel]

    loop = asyncio.get_running_loop()
    for ch in candidate_channels:
        if cmd_transport.closed_remotely:
            return None
        try:
            sock = await asyncio.to_thread(_open_rfcomm_blocking, mac, ch, 1.2)
        except Exception:
            continue
        sock.setblocking(False)
        try:
            await loop.sock_sendall(sock, REC_NEGOTIATE_COMPACT)
            reply = await asyncio.wait_for(loop.sock_recv(sock, 64), timeout=0.6)
            if len(reply) >= 2 and reply[0] == 0x52 and reply[1] in (0x13, 0x11, 0x92):
                sock.close()
                return ch
        except Exception:
            pass
        try:
            sock.close()
        except OSError:
            pass
    return None


async def run_windows_pcm_mic_loop(
    device_id: int,
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    *,
    your_lang: str,
    speaker_lang: str,
    provider_mode: str,
    live_engine: str,
    state: dict,
) -> None:
    """Stream 16 kHz mono PCM from Windows mic into Gemini Live API WebSocket (with Flash-Lite fallback)."""
    mics = list_windows_mics()
    chosen_id = pick_preferred_pc_mic(mics, avoid_bluetooth_hfp=True) if device_id < 0 else device_id
    chosen_name = next((m.name for m in mics if m.device_id == chosen_id), f"Device {chosen_id}")

    print(f"\n  [PC Mic] Opening Windows 16kHz microphone: [{chosen_id}] {chosen_name}")
    if len(mics) > 1:
        others = ", ".join(f"[{m.device_id}] {m.name}" for m in mics)
        print(f"  [PC Mic] Available Windows mics: {others} (type 'mic' + Enter to switch)")

    stream = WindowsPCMMicStream(device_id=chosen_id, sample_rate=16000, chunk_ms=100)
    try:
        stream.open()
    except Exception as exc:
        print(f"  [PC Mic Error] Could not open Windows microphone: {exc}")
        return

    mode_banner = (
        f"LIVE {speaker_lang.upper()} -> {your_lang.upper()} SUBTITLES"
        if state.get("translate_only")
        else f"PARALLEL {speaker_lang.upper()} TRANSLATION + RESEARCH"
    )
    print(f"  [PC Mic] LIVE ({mode_banner})! Play your {speaker_lang} video near the mic now...")

    async def _on_live_ws_subtitle(t1: Track1Result, is_final: bool, t0: float) -> None:
        await run_dual_track_to_hud(
            t1,
            t0,
            hud,
            kb,
            your_lang=your_lang,
            mode=provider_mode,
            state=state,
            is_final=is_final,
        )

    # Attempt persistent Gemini Live API WebSocket streaming first (`gemini-4-live-translate` / `gemini-transcribe-live-1`)
    ws_session: GeminiLiveAudioSession | None = None
    ws_task: asyncio.Task | None = None
    ws_strategies: list[str] = []
    if provider_mode != "demo" and has_live_audio_provider() and live_engine != "flash-lite":
        if live_engine == "live-translate":
            ws_strategies = ["translate"]
        elif live_engine == "transcribe-live":
            ws_strategies = ["transcribe"]
        else:
            # 'auto': try dedicated gemini-4-live-translate first, then sub-420ms gemini-transcribe-live-1
            ws_strategies = ["translate", "transcribe"]

    def _start_next_ws_strategy() -> None:
        nonlocal ws_session, ws_task
        if not ws_strategies:
            ws_session = None
            ws_task = None
            return
        strat = ws_strategies.pop(0)
        ws_session = GeminiLiveAudioSession(
            strategy=strat,
            speaker_lang=state.get("speaker_lang", speaker_lang),
            your_lang=your_lang,
            on_subtitle=_on_live_ws_subtitle,
            state=state,
        )
        ws_task = asyncio.create_task(ws_session.run())

    _start_next_ws_strategy()

    pre_roll: collections.deque[bytes] = collections.deque(maxlen=2)
    active_chunks: list[bytes] = []
    silence_chunks = 0
    noise_floor = 110.0
    sem = asyncio.Semaphore(2)
    warned_no_key = False
    vu_tick = 0

    try:
        async for pcm_chunk in stream.chunks():
            rms = pcm16_rms(pcm_chunk)
            vu_tick += 1

            # Check if an active Gemini Live WebSocket session is running or needs strategy fallback
            if ws_task is not None:
                if ws_task.done():
                    ok = False
                    try:
                        ok = bool(ws_task.result())
                    except Exception:
                        ok = False
                    if not ok:
                        _start_next_ws_strategy()
                        if ws_task is None:
                            print("  [Gemini] Using gemini-3.5-flash-lite rolling audio/wav chunks.")
                if ws_session is not None and ws_task is not None and not ws_task.done():
                    ws_session.feed_pcm16_16khz(pcm_chunk)
                    if vu_tick % 6 == 0 and rms >= 160:
                        print(f"\r  [Gemini Live Mic {rms_level_bar(rms)}] streaming 16kHz PCM...", end="", flush=True)
                    continue

            # Fallback / 'flash-lite' path: rolling 1.0-2.4s WAV chunks -> gemini-3.5-flash-lite
            threshold = max(165.0, min(650.0, noise_floor * 2.15))
            is_speech = rms >= threshold

            if not active_chunks and not is_speech:
                noise_floor = 0.94 * noise_floor + 0.06 * max(50.0, rms)
                pre_roll.append(pcm_chunk)
                continue

            if is_speech:
                if not active_chunks and pre_roll:
                    active_chunks.extend(pre_roll)
                    pre_roll.clear()
                active_chunks.append(pcm_chunk)
                silence_chunks = 0
            else:
                active_chunks.append(pcm_chunk)
                silence_chunks += 1

            max_chunks = 24 if state.get("translate_only") else 32
            if (len(active_chunks) >= 11 and silence_chunks >= 3) or len(active_chunks) >= max_chunks:
                raw_pcm = b"".join(active_chunks)
                dur_s = len(raw_pcm) / 32000.0
                pre_roll.clear()
                if silence_chunks == 0 and active_chunks:
                    pre_roll.append(active_chunks[-1])
                active_chunks.clear()
                silence_chunks = 0

                if provider_mode != "demo" and not has_live_audio_provider():
                    if not warned_no_key:
                        warned_no_key = True
                        print(
                            f"\n  [!] Heard {dur_s:.1f}s audio [{rms_level_bar(rms)}], but GEMINI_API_KEY is not set!"
                            f"\n      Save GEMINI_API_KEY in {ENV_PATH} and restart."
                        )
                    continue

                if sem.locked():
                    continue
                seq_id = state["next_audio_seq"]
                state["next_audio_seq"] = seq_id + 1
                wav_bytes = pcm16_to_wav_bytes(raw_pcm, sample_rate=16000)
                bar = rms_level_bar(rms)
                print(f"\r  [Audio {bar}] {dur_s:.1f}s {speaker_lang} -> Gemini Flash-Lite...", end="", flush=True)

                asyncio.create_task(
                    handle_audio_utterance_to_hud(
                        wav_bytes,
                        mime_type="audio/wav",
                        seq_id=seq_id,
                        sem=sem,
                        hud=hud,
                        kb=kb,
                        your_lang=your_lang,
                        speaker_lang=state.get("speaker_lang", speaker_lang),
                        mode=provider_mode,
                        state=state,
                    )
                )
    except asyncio.CancelledError:
        pass
    finally:
        if ws_session is not None:
            ws_session.close()
        if ws_task is not None:
            ws_task.cancel()
        stream.close()


async def start_and_run_audio_capture(
    mic_pref: str,
    mic_device_id: int,
    mac: str | None,
    explicit_rec_channel: int | None,
    sdp_map: dict[str, int],
    used_cmd_ch: int | None,
    cmd_transport: BaseGMTransport,
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    *,
    your_lang: str,
    speaker_lang: str,
    provider_mode: str,
    live_engine: str,
    state: dict,
) -> None:
    if mic_pref == "none":
        return

    # Gemini Live API (`gemini-4-live-translate` / `gemini-transcribe-live-1`) streams raw 16kHz PCM
    # over a persistent WebSocket for lowest latency; prefer Windows 16kHz PCM when live_engine != 'flash-lite'.
    prefer_pcm_for_live_ws = (
        platform.system() == "Windows"
        and mic_pref == "auto"
        and live_engine != "flash-lite"
    )

    if (
        not prefer_pcm_for_live_ws
        and mic_pref in ("auto", "glasses")
        and isinstance(cmd_transport, SPPGMTransport)
        and mac
    ):
        rec_ch = explicit_rec_channel or await probe_recording_rfcomm_channel(
            mac, sdp_map=sdp_map, exclude_channel=used_cmd_ch, cmd_transport=cmd_transport
        )
        if rec_ch and rec_ch != used_cmd_ch:
            ok = await run_spp_opus_mic_loop(
                mac,
                rec_ch,
                cmd_transport,
                hud,
                kb,
                your_lang=your_lang,
                speaker_lang=speaker_lang,
                provider_mode=provider_mode,
                state=state,
            )
            if ok or mic_pref == "glasses":
                return
        elif mic_pref == "glasses":
            print("\n  [Mic] Recording SPP (0x2024) channel not detected on glasses.")
            return

    if platform.system() == "Windows":
        if mic_pref == "auto":
            print("\n  [Mic] Streaming Windows 16kHz Microphone -> Gemini Live API (type 'mic' to switch)...")
        await run_windows_pcm_mic_loop(
            mic_device_id,
            hud,
            kb,
            your_lang=your_lang,
            speaker_lang=speaker_lang,
            provider_mode=provider_mode,
            live_engine=live_engine,
            state=state,
        )
    else:
        print("\n  [Mic Note] Direct audio fallback requires Windows winmm or Classic SPP 0x2024.")


async def run_spp_opus_mic_loop(
    mac: str,
    rec_channel: int,
    cmd_transport: BaseGMTransport,
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    *,
    your_lang: str,
    speaker_lang: str,
    provider_mode: str,
    state: dict,
) -> bool:
    print(f"\n  [Glasses Mic] Configuring glasses ENC microphone (GM 01/2F)...")
    try:
        cfg_resp = await cmd_transport.request(
            lambda ev, fb: build_audio_config(ev, enc_enabled=True, frame_bytes=fb),
            timeout=2.5,
        )
        print(f"  [Glasses Mic] GM 01/2F -> {cfg_resp.status_summary()}")
    except Exception as exc:
        print(f"  [Glasses Mic] GM 01/2F warning: {exc}")

    try:
        rec_sock = await asyncio.to_thread(_open_rfcomm_blocking, mac, rec_channel, 2.5)
    except Exception as exc:
        print(f"  [Glasses Mic] Could not open Recording SPP channel {rec_channel}: {exc}")
        return False

    rec_sock.setblocking(False)
    loop = asyncio.get_running_loop()
    parser = RecordingStreamParser(compact_mode=True)
    sem = asyncio.Semaphore(2)
    warned_no_key = False

    print(f"  [Glasses Mic] Connected to Recording SPP ({mac} ch {rec_channel}). Negotiating 40B Opus...")
    try:
        await loop.sock_sendall(rec_sock, REC_NEGOTIATE_COMPACT)
        try:
            neg_bytes = await asyncio.wait_for(loop.sock_recv(rec_sock, 256), timeout=0.8)
            parser.feed(neg_bytes)
        except (asyncio.TimeoutError, TimeoutError):
            parser.compact_mode = False
            print("  [Glasses Mic] No 52 13 compact reply within 800ms; using 49B legacy frame layout.")

        await loop.sock_sendall(rec_sock, REC_START_DEFAULT)
        print(
            f"  [Glasses Mic] LIVE (Opus -> gemini-3.5-flash-lite)! "
            f"Tip: type 'mic' -> PC mic to use WebSocket gemini-4-live-translate."
        )

        active_frames: list[bytes] = []
        quiet_frames = 0
        window_frames = 115 if state.get("translate_only") else 145

        while True:
            chunk = await loop.sock_recv(rec_sock, 2048)
            if not chunk:
                break
            frames = parser.feed(chunk)
            if not frames:
                continue

            non_dtx = any(len(f.rstrip(b"\x00")) >= 18 for f in frames)
            if non_dtx:
                active_frames.extend(frames)
                quiet_frames = 0
            elif active_frames:
                quiet_frames += len(frames)
                active_frames.extend(frames)

            if (len(active_frames) >= 45 and quiet_frames >= 12) or len(active_frames) >= window_frames:
                utterance = active_frames[:]
                active_frames.clear()
                quiet_frames = 0

                if provider_mode != "demo" and not has_live_audio_provider():
                    if not warned_no_key:
                        warned_no_key = True
                        print(
                            f"\n  [!] Receiving glasses Opus mic audio, but GEMINI_API_KEY is not set!"
                            f"\n      Save GEMINI_API_KEY in {ENV_PATH} and restart."
                        )
                    continue

                if sem.locked():
                    continue
                seq_id = state["next_audio_seq"]
                state["next_audio_seq"] = seq_id + 1
                ogg_bytes = wrap_opus_frames_to_ogg(utterance)

                asyncio.create_task(
                    handle_audio_utterance_to_hud(
                        ogg_bytes,
                        mime_type="audio/ogg",
                        seq_id=seq_id,
                        sem=sem,
                        hud=hud,
                        kb=kb,
                        your_lang=your_lang,
                        speaker_lang=state.get("speaker_lang", speaker_lang),
                        mode=provider_mode,
                        state=state,
                    )
                )
        return True
    except asyncio.CancelledError:
        try:
            await loop.sock_sendall(rec_sock, REC_STOP)
            await asyncio.sleep(0.15)
        except Exception:
            pass
        return True
    except Exception as exc:
        print(f"  [Glasses Mic] Stream ended: {exc}")
        return False
    finally:
        try:
            rec_sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Live Subtitle Mode + Parallel Track 2 Research -> Physical Glasses HUD
# ---------------------------------------------------------------------------

async def run_dual_track_to_hud(
    track1: Track1Result,
    t0: float,
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    *,
    your_lang: str,
    mode: str,
    state: dict,
    seq_id: int | None = None,
    is_final: bool = True,
) -> None:
    if seq_id is not None:
        if seq_id < state.get("latest_applied_seq", 0):
            return
        state["latest_applied_seq"] = seq_id

    t1_ms = int((time.perf_counter() - t0) * 1000)
    translate_only = bool(state.get("translate_only", False))

    if is_final:
        state["prev_context"] = track1.translated_text

    if translate_only:
        prev_en = state.get("prev_en_subtitle", "")
        curr_en = track1.translated_text
        curr_src = track1.source_text
        if is_final:
            state["prev_en_subtitle"] = curr_en
        state["last_top"] = curr_en
        state["last_bottom"] = curr_src

        if is_final:
            print(f"\n  [{track1.source_lang}->{your_lang} · {t1_ms}ms] {curr_en}")
            if curr_src and not curr_src.startswith("["):
                print(f"     ({track1.source_lang}: {curr_src})")
        else:
            print(f"\r  [Live {track1.source_lang}->{your_lang}] {curr_en[:72]}", end="", flush=True)

        tp_lines = (
            [f"   {prev_en}", f">> {curr_en}", f"({track1.source_lang}: {curr_src[:80]})"]
            if prev_en
            else [f">> {curr_en}", f"({track1.source_lang}: {curr_src[:80]})"]
        )
        await hud.update_dual_zone(
            curr_en,
            curr_src,
            is_final=is_final,
            notif_header=f"{track1.source_lang} → {your_lang} Live",
            extra_lines=tp_lines,
        )
        return

    top_line = f"[{track1.source_lang}->{your_lang}] {track1.translated_text}"
    state["last_top"] = top_line
    if not is_final:
        await hud.update_dual_zone(top_line, state.get("last_bottom", "Listening..."), is_final=False)
        return

    print(f"\n  [Track 1 · {t1_ms}ms] {top_line}")

    current_bottom = state.get("last_bottom", "Listening...")
    if track1.needs_research and track1.search_query and not state.get("pinned"):
        status_bottom = f"[Researching: {track1.search_query[:40]}...]"
        await hud.update_dual_zone(top_line, status_bottom, is_final=False)
    else:
        await hud.update_dual_zone(top_line, current_bottom, is_final=True)

    if not (track1.needs_research and track1.search_query):
        return

    local_hits = kb.search(f"{track1.search_query} {track1.source_text}", top_k=3)
    answer = await asyncio.to_thread(
        synthesize_track2_answer,
        track1,
        local_hits,
        your_lang=your_lang,
        mode=mode,
    )
    t2_ms = int((time.perf_counter() - t0) * 1000)
    formatted_bottom = (
        f"{answer.answer_in_source_lang}  [{answer.meaning_gloss}]"
        if answer.meaning_gloss
        else answer.answer_in_source_lang
    )
    print(f"  [Track 2 · {t2_ms}ms] {formatted_bottom} (sources: {answer.sources_used})")

    if state.get("pinned"):
        print("  [PINNED] Kept previous answer locked on HUD; press 'p' + Enter to unpin.")
        state["queued_bottom"] = formatted_bottom
        return

    state["last_bottom"] = formatted_bottom
    await hud.update_dual_zone(top_line, formatted_bottom, is_final=True)


async def handle_audio_utterance_to_hud(
    audio_bytes: bytes,
    *,
    mime_type: str,
    seq_id: int,
    sem: asyncio.Semaphore,
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    your_lang: str,
    speaker_lang: str,
    mode: str,
    state: dict,
) -> None:
    async with sem:
        t0 = time.perf_counter()
        try:
            track1 = await asyncio.to_thread(
                run_track1_from_audio,
                audio_bytes,
                mime_type=mime_type,
                your_lang=your_lang,
                speaker_lang=speaker_lang,
                mode=mode,
                translate_only=bool(state.get("translate_only", False)),
                prev_context=str(state.get("prev_context", "")),
            )
        except Exception as exc:
            print(f"\n  [Track 1 Audio Error] {exc}")
            return
        if track1 is None or not track1.translated_text:
            return
        await run_dual_track_to_hud(
            track1,
            t0,
            hud,
            kb,
            your_lang=your_lang,
            mode=mode,
            state=state,
            seq_id=seq_id,
        )


# ---------------------------------------------------------------------------
# Interactive CLI + Main Entry
# ---------------------------------------------------------------------------

PRESETS = {
    "f": "Bonjour à tous ! Aujourd'hui dans cette vidéo, nous analysons pourquoi les lunettes connectées transforment la traduction en temps réel.",
    "1": "500台を注文した場合、最短の納期と単価はどうなりますか？",
    "2": "¿Cuál es la duración de la batería de las gafas MemoMind One y qué resolución tiene la pantalla?",
    "3": "Quelles sont les dernières nouvelles sur les taux directeurs de la Banque du Canada ?",
}


async def interactive_console_loop(
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str,
    state: dict,
    restart_mic_cb=None,
) -> None:
    cur_mode_label = (
        "LIVE SUBTITLES ONLY (Fast Video Translation)"
        if state.get("translate_only")
        else "TRANSLATION + GEMINI 4 HYDROGEN RESEARCH"
    )
    print("\n" + "-" * 68)
    print(f" INTERACTIVE GLASSES CONSOLE | Mode: {cur_mode_label}")
    print(f" Language: {state.get('speaker_lang', speaker_lang)} -> {your_lang}")
    print("   f   -> Test instant French -> English video subtitle card")
    print("   t   -> Toggle [LIVE TRANSLATE ONLY] <-> [TRANSLATE + RESEARCH AGENT]")
    print("   mic -> Switch microphone (Windows PC Mic [Gemini Live WS] <-> Glasses Opus Mic)")
    print("   m   -> Retry / switch HUD mode (translation -> teleprompter -> notification)")
    print("   r   -> Re-display current subtitle/card on lenses")
    print("   p   -> Toggle PIN / UNPIN on the Bottom Answer line")
    print("   1/2/3 -> Test JA / ES / FR research questions | q -> Quit")
    print("   Or type ANY French sentence and press Enter!")
    print("-" * 68)

    hud_cycle = ("translation", "teleprompter", "notification")

    while True:
        try:
            line = await asyncio.to_thread(input, "\nGlasses> ")
        except (EOFError, KeyboardInterrupt):
            break
        cmd = line.strip()
        if not cmd:
            continue
        low = cmd.lower()
        if low in ("q", "quit", "exit"):
            break
        if low == "t":
            state["translate_only"] = not state.get("translate_only", False)
            label = (
                "LIVE SUBTITLES ONLY (Fast Video Translation)"
                if state["translate_only"]
                else "TRANSLATION + GEMINI 4 HYDROGEN RESEARCH (Answers in Original Language)"
            )
            print(f"  [Mode] Switched to: {label}")
            continue
        if low == "mic" and callable(restart_mic_cb):
            mics = list_windows_mics()
            print("  Available Audio Inputs:")
            for m in mics:
                print(f"    {m.device_id} -> Windows 16kHz PCM Mic (Gemini Live WebSocket): {m.name}")
            print("    g -> Glasses built-in Opus SPP Microphone (0x2024 -> Gemini 3.5 Flash-Lite)")
            sel = (await asyncio.to_thread(input, "  Select input [0 / g]: ")).strip().lower()
            if sel == "g":
                await restart_mic_cb("glasses", -1)
            elif sel.isdigit():
                await restart_mic_cb("pc", int(sel))
            else:
                await restart_mic_cb("pc", -1)
            continue
        if low == "r":
            await hud.update_dual_zone(
                state.get("last_top", "Ready"),
                state.get("last_bottom", "Listening..."),
                is_final=True,
                notif_header=(
                    f"{state.get('speaker_lang', speaker_lang)[:2].upper()} → {your_lang} Live"
                    if state.get("translate_only")
                    else None
                ),
            )
            print(f"  [HUD] Re-pushed current card via {hud.mode}.")
            continue
        if low == "m":
            next_idx = (hud_cycle.index(hud.mode) + 1) % len(hud_cycle) if hud.mode in hud_cycle else 0
            target = "translation" if hud.mode == "notification" else hud_cycle[next_idx]
            desc = await hud.switch_mode(target)
            print(f"  [HUD] Active HUD mode is now: {desc}")
            await hud.update_dual_zone(
                state.get("last_top", "Ready"),
                state.get("last_bottom", "Listening..."),
                is_final=True,
                notif_header=(
                    f"{state.get('speaker_lang', speaker_lang)[:2].upper()} → {your_lang} Live"
                    if state.get("translate_only")
                    else None
                ),
            )
            continue
        if low == "p":
            state["pinned"] = not state.get("pinned", False)
            print(f"  Answer Lock is now: {'PINNED' if state['pinned'] else 'LIVE'}")
            if not state["pinned"] and state.get("queued_bottom"):
                state["last_bottom"] = state.pop("queued_bottom")
                await hud.update_dual_zone(
                    state.get("last_top", "Ready"), state["last_bottom"], is_final=True
                )
            continue

        utterance = PRESETS.get(low if low in PRESETS else cmd, cmd)
        t0 = time.perf_counter()
        try:
            track1 = await asyncio.to_thread(
                run_track1_from_text,
                utterance,
                your_lang=your_lang,
                speaker_lang=state.get("speaker_lang", speaker_lang),
                mode=mode,
                translate_only=bool(state.get("translate_only", False)),
                prev_context=str(state.get("prev_context", "")),
            )
            await run_dual_track_to_hud(
                track1, t0, hud, kb, your_lang=your_lang, mode=mode, state=state
            )
        except Exception as exc:
            print(f"  [Error] {exc}")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Direct Windows PC <-> MemoMind Glasses Live Translator & Agent (Pure Gemini Stack)"
    )
    parser.add_argument("--address", help="Bluetooth MAC address (AA:BB:CC:DD:EE:FF), auto-detected if omitted")
    parser.add_argument("--cmd-channel", type=int, help="Explicit RFCOMM channel for GM commands")
    parser.add_argument("--rec-channel", type=int, help="Explicit RFCOMM channel for Opus mic recording")
    parser.add_argument("--hud", choices=("translation", "teleprompter", "notification"), default="translation")
    parser.add_argument("--your-lang", default="English")
    parser.add_argument("--speaker-lang", default="French")
    parser.add_argument("--french", action="store_true", help="Pin speaker language to French (fr-FR)")
    parser.add_argument(
        "--translate-only",
        action="store_true",
        help="Fast live video subtitle mode (French -> English translation first, no Track 2 research)",
    )
    parser.add_argument(
        "--live-engine",
        choices=("auto", "live-translate", "transcribe-live", "flash-lite"),
        default="auto",
        help=(
            "Gemini live audio engine: "
            "'live-translate' (gemini-4-live-translate WS), "
            "'transcribe-live' (gemini-transcribe-live-1 WS + gemini-3.5-flash-lite), "
            "'flash-lite' (gemini-3.5-flash-lite chunked audio), or 'auto'"
        ),
    )
    parser.add_argument(
        "--mic",
        choices=("auto", "pc", "glasses", "none"),
        default="auto",
        help="Audio input: 'pc' (Windows 16kHz PCM -> Gemini Live WS), 'glasses' (0x2024 Opus), or 'auto'",
    )
    parser.add_argument("--mic-device", type=int, default=-1, help="Explicit Windows waveIn microphone index")
    parser.add_argument("--mode", choices=("gemini", "demo"), default="gemini")
    parser.add_argument("--no-mic", action="store_true", help="Alias for --mic none")
    parser.add_argument("--list-devices", action="store_true", help="List paired Bluetooth & Mic devices and exit")
    args = parser.parse_args(argv)

    if args.french:
        args.speaker_lang = "French"
    mic_pref = "none" if args.no_mic else args.mic

    kb = LocalKnowledgeBase(KB_DIR)

    if args.list_devices:
        paired = discover_windows_paired_bt()
        print("Paired Bluetooth devices:")
        for idx, d in enumerate(paired, 1):
            print(f"  [{idx}] {d.name}  ({d.mac}, {d.kind}, active={d.present})")
        mics = list_windows_mics()
        print("\nWindows Microphones:")
        for m in mics:
            print(f"  [{m.device_id}] {m.name} ({m.channels} ch)")
        return 0

    ensure_local_api_key_interactive(args.mode, mic_pref)
    providers = detect_available_providers()

    print("=" * 68)
    print(" MemoMind Direct PC <-> Glasses Live Translator (Google Gemini)")
    print(
        f" Pair: {args.speaker_lang} -> {args.your_lang} | "
        f"Mode: {'LIVE SUBTITLES ONLY' if args.translate_only else 'TRANSLATE + RESEARCH'} | "
        f"Engine: {args.live_engine}"
    )
    print(f" Gemini Models:  {', '.join(providers)}")
    print(" [Audio Tip] If playing a French video on THIS PC, set Windows Speaker Output")
    print("             to your PC Speakers (not the glasses) so the mic hears it clearly!")
    print("=" * 68)

    paired = discover_windows_paired_bt()
    target_mac = _format_mac(args.address) if args.address else None
    if not target_mac and paired:
        print("\nPaired Bluetooth devices found on Windows:")
        for idx, d in enumerate(paired[:8], 1):
            marker = " <-- auto-selected" if idx == 1 else ""
            print(f"  [{idx}] {d.name}  ({d.mac}, {d.kind}, active={d.present}){marker}")
        top = paired[0]
        if any(k in top.name.lower() for k in GLASSES_KEYWORDS):
            classic_match = next(
                (d for d in paired if d.kind == "classic" and d.name == top.name),
                top,
            )
            target_mac = classic_match.mac
        else:
            choice = (await asyncio.to_thread(
                input, "\nEnter device number [1] or MAC address (AA:BB:CC:DD:EE:FF): "
            )).strip()
            if not choice:
                target_mac = paired[0].mac
            elif choice.isdigit() and 1 <= int(choice) <= len(paired):
                target_mac = paired[int(choice) - 1].mac
            else:
                target_mac = _format_mac(choice)

    transport: BaseGMTransport | None = None
    sdp_map: dict[str, int] = {}
    used_cmd_ch: int | None = None

    if target_mac:
        print(f"\n[1/4] Querying SDP RFCOMM services on {target_mac}...")
        sdp_map = await asyncio.to_thread(query_windows_rfcomm_channels, target_mac)
        if sdp_map:
            print(f"  SDP UUID->Channel map: {sdp_map}")
        print(f"[2/4] Connecting GM Command link over Classic Bluetooth SPP...")
        transport, used_cmd_ch = await try_connect_spp_command(
            target_mac, sdp_map, explicit_channel=args.cmd_channel
        )

    if transport is None:
        print("[2/4] Classic SPP did not respond; trying BLE GATT (0x2021 / 0x2022)...")
        transport = await try_connect_ble_command(target_mac)

    if transport is None:
        print("\n[!] Could not reach GM Command service on the glasses.")
        print("    Checklist:")
        print("      1. Put the glasses ON your head (unfolded & awake) and disconnect Phone Bluetooth.")
        print("      2. Confirm Windows Settings -> Bluetooth & devices shows the glasses Connected.")
        print("      3. Re-run with --list-devices or pass --address AA:BB:CC:DD:EE:FF explicitly.")
        return 1

    def _on_glasses_async(msg: GMMessage) -> None:
        if (msg.service, msg.command) == (0x03, 0x16):
            print(f"\n  [Glasses Event] Translation temple toggle: {msg.status_code()}")
        elif (msg.service, msg.command) == (0x04, 0x03):
            print(f"\n  [Glasses Event] Teleprompter page request: {msg.tlvs}")

    transport.on_async_message = _on_glasses_async
    print(f"  [OK] Connected via {transport.name} (Heartbeat STATUS = 0)!")

    print("[3/4] Reading glasses device information & status...")
    try:
        info_msg = await transport.request(lambda ev, fb: build_device_info(ev, fb))
        status_msg = await transport.request(lambda ev, fb: build_device_status(ev, fb))
        info_obj = info_msg.first_json_or_string()
        status_obj = status_msg.first_json_or_string()
        print(f"  Device Info:   {info_obj}")
        print(f"  Device Status: {status_obj}")
        if isinstance(status_obj, dict) and status_obj.get("dnd"):
            print("  [Tip] Do-Not-Disturb (dnd) is ON on the glasses; notifications may be suppressed.")
    except Exception as exc:
        print(f"  Status query note: {exc}")

    print(f"[4/4] Opening native '{args.hud}' HUD on physical glasses...")
    hud = NativeHUDController(transport, preferred_mode=args.hud)
    active_hud_desc = await hud.start()
    print(f"  [OK] HUD active using {active_hud_desc}!")

    state = {
        "pinned": False,
        "translate_only": bool(args.translate_only),
        "speaker_lang": args.speaker_lang,
        "prev_context": "",
        "prev_en_subtitle": "",
        "next_audio_seq": 1,
        "latest_applied_seq": 0,
        "last_top": f"Ready — {args.speaker_lang} -> {args.your_lang} (Gemini Live)",
        "last_bottom": "En attente de la vidéo en français... (Play French video now!)",
    }
    await hud.update_dual_zone(
        state["last_top"],
        state["last_bottom"],
        is_final=True,
        notif_header=f"{args.speaker_lang[:2].upper()} → {args.your_lang} Live" if args.translate_only else None,
    )
    print(f"  >>> Look into your glasses lenses — '{args.speaker_lang} -> {args.your_lang}' is LIVE! <<<")

    keepalive_task = asyncio.create_task(heartbeat_keepalive_loop(transport, interval=8.0))
    mic_task: asyncio.Task | None = None

    async def _restart_mic(new_pref: str, new_dev_id: int) -> None:
        nonlocal mic_task
        if mic_task and not mic_task.done():
            mic_task.cancel()
            try:
                await mic_task
            except (asyncio.CancelledError, Exception):
                pass
        mic_task = asyncio.create_task(
            start_and_run_audio_capture(
                new_pref,
                new_dev_id,
                target_mac,
                args.rec_channel,
                sdp_map,
                used_cmd_ch,
                transport,
                hud,
                kb,
                your_lang=args.your_lang,
                speaker_lang=args.speaker_lang,
                provider_mode=args.mode,
                live_engine=args.live_engine,
                state=state,
            )
        )

    if mic_pref != "none":
        await _restart_mic(mic_pref, args.mic_device)

    try:
        await interactive_console_loop(
            hud,
            kb,
            your_lang=args.your_lang,
            speaker_lang=args.speaker_lang,
            mode=args.mode,
            state=state,
            restart_mic_cb=_restart_mic,
        )
    finally:
        keepalive_task.cancel()
        if mic_task:
            mic_task.cancel()
        await hud.stop()
        await transport.close()
        print("Disconnected cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
