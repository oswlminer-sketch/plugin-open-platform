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
from knowledge import LocalKnowledgeBase, live_web_search
from ogg_opus import wrap_opus_frames_to_ogg
from providers import (
    Track1Result,
    detect_available_providers,
    run_track1_from_ogg,
    run_track1_from_text,
    synthesize_track2_answer,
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
                lines = [f"TR: {top_translation}", f">> {bottom_original_answer}"]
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
                await self.transport.send_fire_or_ack(
                    lambda ev, fb: build_notification_push(
                        ev,
                        title=top_translation[:64],
                        content=bottom_original_answer[:180],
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
# Direct Glasses Opus Microphone Capture Task (SPP 0x2024)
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

    # Prefer other advertised RFCOMM channels from SDP if present; only probe 1..6 if SDP was empty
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


async def start_and_run_spp_mic(
    mac: str,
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
    state: dict,
) -> None:
    rec_ch = explicit_rec_channel or await probe_recording_rfcomm_channel(
        mac, sdp_map=sdp_map, exclude_channel=used_cmd_ch, cmd_transport=cmd_transport
    )
    if not rec_ch or rec_ch == used_cmd_ch:
        print("\n  [Mic Note] Recording SPP (0x2024) channel not advertised on this link; use interactive console (1/2/3/type) or --rec-channel <N>.")
        return
    await run_spp_opus_mic_loop(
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
) -> None:
    print(f"\n  [Mic] Configuring glasses ENC microphone (GM 01/2F)...")
    try:
        cfg_resp = await cmd_transport.request(
            lambda ev, fb: build_audio_config(ev, enc_enabled=True, frame_bytes=fb),
            timeout=2.5,
        )
        print(f"  [Mic] GM 01/2F -> {cfg_resp.status_summary()}")
    except Exception as exc:
        print(f"  [Mic] GM 01/2F warning: {exc}")

    try:
        rec_sock = await asyncio.to_thread(_open_rfcomm_blocking, mac, rec_channel, 2.5)
    except Exception as exc:
        print(f"  [Mic] Could not open Recording SPP channel {rec_channel}: {exc}")
        return

    rec_sock.setblocking(False)
    loop = asyncio.get_running_loop()
    parser = RecordingStreamParser(compact_mode=True)

    print(f"  [Mic] Connected to Recording SPP ({mac} ch {rec_channel}). Negotiating compact 40B Opus...")
    try:
        await loop.sock_sendall(rec_sock, REC_NEGOTIATE_COMPACT)
        # Wait up to 800 ms for 52 13 response (AUDIO_PROTOCOL.md)
        try:
            neg_bytes = await asyncio.wait_for(loop.sock_recv(rec_sock, 256), timeout=0.8)
            parser.feed(neg_bytes)
        except (asyncio.TimeoutError, TimeoutError):
            parser.compact_mode = False
            print("  [Mic] No 52 13 compact reply within 800ms; using 49B legacy frame layout.")

        await loop.sock_sendall(rec_sock, REC_START_DEFAULT)
        print("  [Mic] Glasses microphone LIVE! Speak to trigger parallel translation + research.")

        active_frames: list[bytes] = []
        silence_frames = 0
        demo_cooldown_until = 0.0

        while True:
            chunk = await loop.sock_recv(rec_sock, 2048)
            if not chunk:
                break
            frames = parser.feed(chunk)
            if not frames:
                continue

            # Simple variance/non-zero activity check on 40-byte CBR/VBR Opus payload
            unique_bytes = len(set(frames[0]))
            is_speech = unique_bytes >= 14

            if is_speech:
                active_frames.extend(frames)
                silence_frames = 0
            elif active_frames:
                silence_frames += len(frames)
                active_frames.extend(frames)

            if (len(active_frames) >= 35 and silence_frames >= 18) or len(active_frames) >= 160:
                utterance = active_frames[:]
                active_frames.clear()
                silence_frames = 0

                providers = detect_available_providers()
                if provider_mode == "demo" or providers == ["demo"]:
                    if time.monotonic() < demo_cooldown_until:
                        continue
                    demo_cooldown_until = time.monotonic() + 6.0

                asyncio.create_task(
                    handle_opus_utterance_to_hud(
                        utterance,
                        hud,
                        kb,
                        your_lang=your_lang,
                        speaker_lang=speaker_lang,
                        mode=provider_mode,
                        state=state,
                    )
                )
    except asyncio.CancelledError:
        try:
            await loop.sock_sendall(rec_sock, REC_STOP)
            await asyncio.sleep(0.15)
        except Exception:
            pass
    except Exception as exc:
        print(f"  [Mic] Stream ended: {exc}")
    finally:
        try:
            rec_sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Parallel Track 1 + Track 2 Pipeline -> Direct Physical Glasses HUD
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
) -> None:
    top_line = f"[{track1.source_lang}->{your_lang}] {track1.translated_text}"
    state["last_top"] = top_line
    t1_ms = int((time.perf_counter() - t0) * 1000)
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
    web_hits = []
    if len(local_hits) < 2 or local_hits[0].score < 3.0:
        web_hits = await asyncio.to_thread(live_web_search, track1.search_query, 2, 1.5)

    answer = await asyncio.to_thread(
        synthesize_track2_answer,
        track1,
        (local_hits + web_hits)[:4],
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


async def handle_opus_utterance_to_hud(
    opus_frames: list[bytes],
    hud: NativeHUDController,
    kb: LocalKnowledgeBase,
    *,
    your_lang: str,
    speaker_lang: str,
    mode: str,
    state: dict,
) -> None:
    t0 = time.perf_counter()
    ogg_bytes = wrap_opus_frames_to_ogg(opus_frames)
    try:
        track1 = await asyncio.to_thread(
            run_track1_from_ogg,
            ogg_bytes,
            your_lang=your_lang,
            speaker_lang=speaker_lang,
            mode=mode,
        )
    except Exception as exc:
        print(f"  [Track 1 Audio Error] {exc}")
        return
    if track1 is None or not track1.translated_text:
        return
    await run_dual_track_to_hud(
        track1, t0, hud, kb, your_lang=your_lang, mode=mode, state=state
    )


# ---------------------------------------------------------------------------
# Interactive CLI + Main Entry
# ---------------------------------------------------------------------------

PRESETS = {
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
) -> None:
    print("\n" + "-" * 68)
    print(" INTERACTIVE GLASSES CONSOLE (Type & press Enter anytime):")
    print("   1 -> Test Japanese B2B pricing/lead-time question (Local Docs RAG)")
    print("   2 -> Test Spanish MemoMind One specs question (Local Docs RAG)")
    print("   3 -> Test French Bank of Canada question (Live Web Search)")
    print("   r -> Re-display current card on lenses (handy if notification auto-hid)")
    print("   m -> Retry / switch HUD mode (translation -> teleprompter -> notification)")
    print("   p -> Toggle PIN / UNPIN on the Bottom Answer line")
    print("   q -> Quit cleanly and close HUD session")
    print("   Or type ANY sentence/question in any language and press Enter!")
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
        if low == "r":
            await hud.update_dual_zone(
                state.get("last_top", "Ready"),
                state.get("last_bottom", "Listening..."),
                is_final=True,
            )
            print(f"  [HUD] Re-pushed current card via {hud.mode}.")
            continue
        if low == "m":
            next_idx = (hud_cycle.index(hud.mode) + 1) % len(hud_cycle) if hud.mode in hud_cycle else 0
            # Always try 'translation' first if currently on notification fallback, otherwise cycle
            target = "translation" if hud.mode == "notification" else hud_cycle[next_idx]
            desc = await hud.switch_mode(target)
            print(f"  [HUD] Active HUD mode is now: {desc}")
            await hud.update_dual_zone(
                state.get("last_top", "Ready"),
                state.get("last_bottom", "Listening..."),
                is_final=True,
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

        utterance = PRESETS.get(cmd, cmd)
        t0 = time.perf_counter()
        try:
            track1 = await asyncio.to_thread(
                run_track1_from_text,
                utterance,
                your_lang=your_lang,
                speaker_lang=speaker_lang,
                mode=mode,
            )
            await run_dual_track_to_hud(
                track1, t0, hud, kb, your_lang=your_lang, mode=mode, state=state
            )
        except Exception as exc:
            print(f"  [Error] {exc}")


async def main() -> int:
    parser = argparse.ArgumentParser(description="Direct Windows PC <-> MemoMind Glasses Bluetooth Agent")
    parser.add_argument("--address", help="Bluetooth MAC address (AA:BB:CC:DD:EE:FF), auto-detected if omitted")
    parser.add_argument("--cmd-channel", type=int, help="Explicit RFCOMM channel for GM commands")
    parser.add_argument("--rec-channel", type=int, help="Explicit RFCOMM channel for Opus mic recording")
    parser.add_argument("--hud", choices=("translation", "teleprompter", "notification"), default="translation")
    parser.add_argument("--your-lang", default="English")
    parser.add_argument("--speaker-lang", default="Auto-Detect")
    parser.add_argument("--mode", choices=("auto", "demo", "gemini", "openai", "deepgram"), default="auto")
    parser.add_argument("--no-mic", action="store_true", help="Skip opening 0x2024 Opus mic SPP stream")
    parser.add_argument("--list-devices", action="store_true", help="List paired Bluetooth devices and exit")
    args = parser.parse_args()

    kb = LocalKnowledgeBase(KB_DIR)
    providers = detect_available_providers()

    print("=" * 68)
    print(" MemoMind Direct PC <-> Glasses Bluetooth Bridge (No Phone App)")
    print(f" Knowledge Base: {len(kb.chunks)} chunks | AI Providers: {', '.join(providers)}")
    print("=" * 68)

    paired = discover_windows_paired_bt()
    if args.list_devices:
        for idx, d in enumerate(paired, 1):
            print(f"  [{idx}] {d.name}  ({d.mac}, {d.kind}, active={d.present})")
        return 0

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

    # Query real firmware info & battery status
    print("[3/4] Reading glasses device information & status...")
    try:
        info_msg = await transport.request(lambda ev, fb: build_device_info(ev, fb))
        status_msg = await transport.request(lambda ev, fb: build_device_status(ev, fb))
        info_obj = info_msg.first_json_or_string()
        status_obj = status_msg.first_json_or_string()
        print(f"  Device Info:   {info_obj}")
        print(f"  Device Status: {status_obj}")
        if isinstance(status_obj, dict):
            if status_obj.get("dnd"):
                print("  [Tip] Do-Not-Disturb (dnd) is ON on the glasses; notifications may be suppressed.")
    except Exception as exc:
        print(f"  Status query note: {exc}")

    # Open native HUD and display immediate visual greeting on physical lenses!
    print(f"[4/4] Opening native '{args.hud}' HUD on physical glasses...")
    hud = NativeHUDController(transport, preferred_mode=args.hud)
    active_hud_desc = await hud.start()
    print(f"  [OK] HUD active using {active_hud_desc}!")

    state = {
        "pinned": False,
        "last_top": "[PC AGENT ONLINE] Direct Bluetooth link active",
        "last_bottom": "準備完了 — Press 1, 2, 3 in PowerShell or speak into glasses mic!",
    }
    await hud.update_dual_zone(state["last_top"], state["last_bottom"], is_final=True)
    print("  >>> Look into your glasses lenses — 'PC AGENT ONLINE' sent! <<<")

    keepalive_task = asyncio.create_task(heartbeat_keepalive_loop(transport, interval=8.0))

    # Start SPP 0x2024 Opus mic capture in background so interactive console opens immediately
    mic_task: asyncio.Task | None = None
    if not args.no_mic and isinstance(transport, SPPGMTransport) and target_mac:
        mic_task = asyncio.create_task(
            start_and_run_spp_mic(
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
                state=state,
            )
        )

    try:
        await interactive_console_loop(
            hud,
            kb,
            your_lang=args.your_lang,
            speaker_lang=args.speaker_lang,
            mode=args.mode,
            state=state,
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
