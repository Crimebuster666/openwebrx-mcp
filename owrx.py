"""WebSocket client for OpenWebRX+ (same protocol as openwebrx.js, tested with v1.2.133)."""
import asyncio
import json
import math
import os
import re
import shlex
import subprocess
import time
from collections import deque
from pathlib import Path

import websockets

HERE = Path(__file__).parent


def setting(name, default=None):
    """Environment variable OPENWEBRX_<NAME>, then config.json next to this file, then default."""
    value = os.environ.get("OPENWEBRX_" + name.upper())
    if value is None:
        path = HERE / "config.json"
        if path.exists():
            value = json.loads(path.read_text(encoding="utf-8")).get(name)
    return default if value in (None, "") else value


URL = setting("url", "http://localhost:8073/")
SSH_TARGET = setting("ssh")  # user@host, optional
SSH_KEY = setting("ssh_key")  # private key file, optional
SETTINGS_PATH = setting("settings", "/var/lib/openwebrx/settings.json")


def host_command(*args):
    """Command that runs on the OpenWebRX host: over SSH if configured, else locally."""
    if not SSH_TARGET:
        return list(args)
    key = ["-i", os.path.expanduser(SSH_KEY)] if SSH_KEY else []
    return ["ssh", *key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_TARGET, shlex.join(args)]


HANDSHAKE = "SERVER DE CLIENT client=openwebrx.js type=receiver"

# OpenWebRX+ bot protection can ban the IP for hours after rapid switches or reconnects.
PROFILE_GAP = float(setting("profile_gap", 11))
CONNECT_GAP = float(setting("connect_gap", 11))
# Disconnect after this, so the receiver hardware is released.
IDLE_TIMEOUT = float(setting("idle", 300))

ALIASES = {"fm": "nfm", "aprs": "packet", "pocsag": "page", "flex": "page", "rtty": "rtty170"}


class OwrxError(Exception):
    pass


def ws_url(url):
    return re.sub(r"^http", "ws", url.rstrip("/")) + "/ws/"


def load_profiles():
    path = HERE / "profiles.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def covers(center, rate, freq):
    return abs(freq - center) <= rate * 0.48  # the outermost edges are filtered away by the stick


def detect_running_group(profiles):
    """Which SDR group holds the hardware right now? None = unknown, "" = none."""
    try:
        r = subprocess.run(host_command("pgrep", "-af", "_connector"), capture_output=True,
                           text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 1:
        return ""
    if r.returncode != 0:
        return None
    freqs = {int(f) for f in re.findall(r" -f (\d+)", r.stdout)}
    groups = {p["sdr"] for p in profiles if p["center"] in freqs}
    return groups.pop() if len(groups) == 1 else None


class OpenWebRX:
    def __init__(self, url=URL, profiles=None, running_group=detect_running_group):
        self.url = ws_url(url)
        self.profiles = load_profiles() if profiles is None else profiles
        self.running_group = running_group
        self.ws = None
        self.reader = None
        self.idle_task = None
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.messages = deque(maxlen=500)
        self.seq = 0
        self.read_seq = 0
        self.last_connect = -1e9
        self.last_profile_change = -1e9
        self.last_use = time.monotonic()
        self.frequency = None  # requested frequency in Hz
        self.mode = None       # requested mode
        self._reset()

    def _reset(self):
        self.config, self.modes, self.names = {}, {}, {}
        self.server = None
        self.clients = None
        self.smeter = None
        self.error = None
        self.dsp_started = False

    # ---------------------------------------------------------------- connection

    @property
    def connected(self):
        return self.reader is not None and not self.reader.done()

    async def connect(self):
        self.last_use = time.monotonic()
        if self.connected:
            return
        await self.close()
        await asyncio.sleep(max(0, self.last_connect + CONNECT_GAP - time.monotonic()))
        self.last_connect = time.monotonic()
        self._reset()
        try:
            # OpenWebRX answers pings with an empty pong; websockets would drop us after ~40 s.
            self.ws = await websockets.connect(self.url, max_size=None, open_timeout=10, ping_interval=None)
            await self.ws.send(HANDSHAKE)
            await self._send("connectionproperties", params={"output_rate": 12000, "hd_output_rate": 48000})
        except (OSError, TimeoutError, websockets.WebSocketException) as e:
            raise OwrxError(f"OpenWebRX not reachable ({self.url}): {e}")
        self.reader = asyncio.create_task(self._read())
        self.idle_task = asyncio.create_task(self._idle())
        if not await self._wait(lambda: self.server and self.modes and self.clients is not None, 10):
            problem = self.error or "no answer to the handshake"
            await self.close()
            raise OwrxError(f"Handshake failed: {problem}")
        await self._wait(lambda: "center_freq" in self.config, 3)

    async def close(self):
        for task in (self.reader, self.idle_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        self.reader = self.idle_task = None
        if self.ws:
            ws, self.ws = self.ws, None
            await ws.close()

    async def _idle(self):
        while time.monotonic() - self.last_use < IDLE_TIMEOUT:
            await asyncio.sleep(min(10, IDLE_TIMEOUT))
        await self.close()

    async def _send(self, kind, **fields):
        await self.ws.send(json.dumps({"type": kind, **fields}))

    async def _wait(self, condition, timeout):
        deadline = time.monotonic() + timeout
        while not condition():
            left = deadline - time.monotonic()
            if left <= 0 or (self.reader and self.reader.done()):
                return False
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), min(left, 0.5))
            except TimeoutError:
                pass
        return True

    # ---------------------------------------------------------------- receiving

    async def _read(self):
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    continue  # audio and waterfall
                if raw.startswith("CLIENT DE SERVER"):
                    self.server = raw[17:]
                else:
                    self._handle(json.loads(raw))
                self.changed.set()
        except (websockets.WebSocketException, OSError) as e:
            self.error = f"Connection lost: {e}"
        finally:
            self.changed.set()

    def _handle(self, msg):
        kind, value = msg.get("type"), msg.get("value")
        if kind == "config":
            self.config.update(value)
        elif kind == "modes":
            self.modes = {m["modulation"]: m for m in value}
        elif kind == "profiles":
            self.names = {p["id"]: p["name"] for p in value}
        elif kind == "clients":
            self.clients = value
        elif kind == "smeter":
            self.smeter = value
        elif kind in ("secondary_demod", "metadata", "bands", "dial_frequencies",
                      "log_message", "sdr_error", "demodulator_error", "backoff"):
            if kind in ("sdr_error", "demodulator_error", "backoff"):
                self.error = value if kind != "backoff" else msg.get("reason")
                value = self.error
            self.seq += 1
            self.messages.append({"seq": self.seq, "time": time.strftime("%H:%M:%S"),
                                  "type": kind, "data": value})

    # ---------------------------------------------------------------- control

    def window(self):
        c = self.config
        if c.get("center_freq") and c.get("samp_rate"):
            return c["center_freq"], c["samp_rate"]
        return None

    async def join_running(self):
        """Attach to the group that is already running. Changes nothing for other users."""
        if self.window():
            return
        group = await asyncio.to_thread(self.running_group, self.profiles)
        if group:
            await self._send("setsdr", params={"sdr": group})
            await self._wait(self.window, 15)

    def usable(self, freq):
        """Does the running profile serve this frequency? An HF window without direct sampling
        covers it on paper but receives nothing useful."""
        window = self.window()
        if not window or not covers(*window, freq):
            return False
        here = (self.config.get("sdr_id"), self.config.get("profile_id"))
        return all(p.get("tunable", True) for p in self.profiles if (p["sdr"], p["profile"]) == here)

    async def _switch_profile(self, freq):
        candidates = [p for p in self.profiles
                      if p.get("tunable", True) and covers(p["center"], p["rate"], freq)]
        if not candidates:
            hint = "" if self.profiles else " (no profiles.json: run sync_profiles.py, or use select_profile)"
            raise OwrxError(f"No profile covers {freq} Hz{hint}.")
        here = self.config.get("sdr_id")
        best = min(candidates, key=lambda p: (p["sdr"] != here, abs(p["center"] - freq)))
        await self._activate(best["sdr"], best["profile"], best["name"], best["center"])
        return best["name"]

    async def _activate(self, sdr, profile, name, center=None):
        if sdr != self.config.get("sdr_id"):
            # Groups can share one stick: starting a second group while somebody uses the first
            # fails, and OpenWebRX then drops it until it is restarted.
            running = await asyncio.to_thread(self.running_group, self.profiles)
            if running != sdr and (self.clients or 1) > 1:
                raise OwrxError(
                    f"This needs SDR group '{sdr}' to start, but {self.clients - 1} other client(s) "
                    "are still connected (e.g. a browser tab). Close them and try again.")
        await asyncio.sleep(max(0, self.last_profile_change + PROFILE_GAP - time.monotonic()))
        self.last_profile_change = time.monotonic()
        self.error = None
        await self._send("selectprofile", params={"profile": f"{sdr}|{profile}"})

        def arrived():
            return (self.config.get("sdr_id") == sdr
                    and self.config.get("profile_id") == profile
                    and self.config.get("center_freq") is not None
                    and center in (None, self.config["center_freq"]))

        if not await self._wait(arrived, 25):
            raise OwrxError(f"Profile '{name}' did not become active. "
                            f"{self.error or 'Hardware busy, profile locked or profiles.json outdated.'}")

    async def list_profiles(self):
        async with self.lock:
            await self.connect()
            known = {f"{p['sdr']}|{p['profile']}": p for p in self.profiles}
            result = []
            for key, name in self.names.items():
                entry = {"profile": key, "name": name}
                if p := known.get(key):
                    entry["range_hz"] = [int(p["center"] - p["rate"] * 0.48), int(p["center"] + p["rate"] * 0.48)]
                result.append(entry)
            return {"profiles": result, "other_clients": (self.clients or 1) - 1}

    async def select_profile(self, profile):
        """Switch by profile id or unique part of its name; needs no profiles.json."""
        async with self.lock:
            await self.connect()
            await self.join_running()
            wanted = profile.strip().lower()
            hits = [k for k, n in self.names.items() if wanted in (k.lower(), n.lower())]
            hits = hits or [k for k, n in self.names.items() if wanted and wanted in n.lower()]
            if len(hits) != 1:
                raise OwrxError(f"'{profile}' matches {len(hits)} profiles. Use list_profiles.")
            sdr, _, pid = hits[0].partition("|")
            await self._activate(sdr, pid, self.names[hits[0]])
            self.frequency = None
            self.mode = None
            await self._apply()
            await self._wait(lambda: self.smeter is not None, 4)
            return self._status()

    def resolve_mode(self, mode):
        key = mode.strip().lower()
        key = ALIASES.get(key, key)
        if key not in self.modes:
            raise OwrxError(f"Unknown mode '{mode}'. Available: {', '.join(self.modes)}")
        return self.modes[key]

    async def _apply(self):
        """Send our own demodulator (offset, filter, mode) to the server."""
        window = self.window()
        if not window:
            return
        center = window[0]
        freq = self.frequency
        if freq is None or not covers(center, window[1], freq):
            freq = center + self.config.get("start_offset_freq", 0)
        mode = self.resolve_mode(self.mode or self.config.get("start_mod", "nfm"))
        digital = mode.get("type") == "digimode"
        carrier = (mode.get("underlying") or ["usb"])[0] if digital else mode["modulation"]
        bandpass = mode.get("bandpass") or self.modes.get(carrier, {}).get("bandpass") or {}
        params = {
            "offset_freq": int(freq - center),
            "mod": carrier,
            "low_cut": bandpass.get("low_cut"),
            "high_cut": bandpass.get("high_cut"),
            "squelch_level": -150,
            "secondary_mod": mode["modulation"] if digital else False,
        }
        if digital:
            params["secondary_offset_freq"] = 1000
        self.smeter = None
        await self._send("dspcontrol", params=params)
        if not self.dsp_started:
            await self._send("dspcontrol", action="start")
            self.dsp_started = True

    async def set_frequency(self, freq):
        if freq <= 0:
            raise OwrxError("Frequency must be positive.")
        async with self.lock:
            await self.connect()
            await self.join_running()
            switched = None
            if not self.usable(freq):
                switched = await self._switch_profile(freq)
            self.frequency = freq
            await self._apply()
            await self._wait(lambda: self.smeter is not None, 4)
            result = self._status()
            if switched:
                result["profile_switched"] = (f"Switched to profile '{switched}'. This also affects "
                                              "all other users of this SDR group.")
            return result

    async def set_modulation(self, mode):
        async with self.lock:
            await self.connect()
            self.mode = self.resolve_mode(mode)["modulation"]
            await self.join_running()
            await self._apply()
            await self._wait(lambda: self.smeter is not None, 4)
            return self._status()

    async def status(self):
        async with self.lock:
            await self.connect()
            await self.join_running()
            if self.window() and not self.dsp_started:
                await self._apply()
            await self._wait(lambda: self.smeter is not None, 4)
            return self._status()

    def _status(self):
        window = self.window()
        profile_key = f"{self.config.get('sdr_id')}|{self.config.get('profile_id')}"
        freq = None
        if window:
            freq = self.frequency
            if freq is None or not covers(*window, freq):
                freq = window[0] + self.config.get("start_offset_freq", 0)
        level = None
        if self.smeter and self.smeter > 0:
            level = round(10 * math.log10(self.smeter), 1)
        result = {
            "connected": self.connected,
            "server": self.server,
            "frequency_hz": freq,
            "modulation": self.mode or self.config.get("start_mod"),
            "smeter_dbfs": level,
            "profile": self.names.get(profile_key),
            "tunable_without_profile_switch_hz":
                [int(window[0] - window[1] * 0.48), int(window[0] + window[1] * 0.48)] if window else None,
            "other_clients": (self.clients or 1) - 1,
        }
        if not window:
            result["hint"] = self.error or "No SDR active yet. set_frequency or select_profile starts one."
        return result

    async def read(self, seconds):
        seconds = max(1, min(int(seconds), 120))
        async with self.lock:
            await self.connect()
            await self.join_running()
            if self.window() and not self.dsp_started:
                await self._apply()
        start = self.seq
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and self.connected:
            self.last_use = time.monotonic()
            await asyncio.sleep(min(left, 1))
        new = [m for m in self.messages if m["seq"] > self.read_seq]
        self.read_seq = self.seq
        strip = lambda m: {k: v for k, v in m.items() if k != "seq"}
        return {
            "listened_seconds": seconds,
            "status": self._status(),
            "messages": [strip(m) for m in new if m["seq"] > start],
            "earlier_unread": [strip(m) for m in new if m["seq"] <= start][-100:],
        }
