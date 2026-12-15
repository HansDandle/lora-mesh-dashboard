"""MeshCore node (Board 2) over WiFi/TCP companion, via the `meshcore` lib.

Unlike the Meshtastic library (blocking, runs in a thread), meshcore is
asyncio-native, so this source runs as a task on the FastAPI event loop.
MeshCore allows multiple simultaneous companion connections, so the phone
app and this dashboard can both talk to the node at once.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

from .state import DashboardState

log = logging.getLogger("meshcore_source")

_RECONNECT_SECS = 15
_REFRESH_SECS = 30
# Contention-aware auto-yield: Board 2's WiFi firmware is effectively
# single-client (last connection wins), so the phone and the dashboard fight
# over one slot. A healthy session the phone isn't touching lasts far longer
# than _CONTEND_SECS; a phone actively reclaiming kills our session in a few
# seconds. After _CONTEND_THRESHOLD consecutive short sessions we assume the
# phone has it and back off for _YIELD_SECS (probing once per interval) instead
# of kicking the phone every reconnect. We reclaim automatically once a probe
# holds steady (phone disconnected).
_CONTEND_SECS = 25
_CONTEND_THRESHOLD = 2
_YIELD_SECS = 120
# Consecutive unanswered refreshes before the session is treated as dead.
_MAX_MISSES = 2
# How long after a channel post repeater echoes count as "heard me".
_ECHO_SECS = 90

# Fallback home location (HOME_LAT / HOME_LON env) for the distance prune when
# the node hasn't advertised its own position. Unset = distance rule unavailable.
def _home_fallback() -> tuple[float, float] | None:
    import os
    try:
        return (float(os.environ["HOME_LAT"]), float(os.environ["HOME_LON"]))
    except (KeyError, ValueError):
        return None


_HOME_FALLBACK = _home_fallback()


def _haversine_km(a: tuple[float, float], lat: float, lon: float) -> float:
    R = 6371.0
    p = math.pi / 180
    dla = (lat - a[0]) * p
    dlo = (lon - a[1]) * p
    h = (math.sin(dla / 2) ** 2
         + math.cos(a[0] * p) * math.cos(lat * p) * math.sin(dlo / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


class MeshCoreSource:
    def __init__(self, state: DashboardState, host: str, port: int = 5000):
        self.state = state
        self.host = host
        self.port = port
        self.mc = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._channels: dict[int, str] = {}  # idx -> name, for tagging messages
        self._home: tuple[float, float] | None = None  # node's own advertised location
        # Serializes command I/O on the shared connection so a prune's
        # get_contacts/remove_contact can't interleave with the refresh loop.
        self._io_lock = asyncio.Lock()
        # Runtime "release the single TCP slot to the phone" toggle.
        self._paused = False
        self._wake = asyncio.Event()
        # Consecutive short-lived sessions — the signature of the phone holding
        # the slot. Drives the polite auto-yield backoff.
        self._short_sessions = 0
        # `set wifi.hold` waiting for Board 2's next WiFi window (power save).
        self.pending_hold_mins: int | None = None
        self.last_hold_reply: str | None = None
        # Our recent channel posts, waiting for repeaters to echo them back
        # ("who heard me"). Each: {"match": "Name: text", "msg": <log dict>, "t": ...}
        self._pending_tx: list[dict[str, Any]] = []
        self._contact_names: dict[str, str] = {}  # pubkey hex prefix -> name

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if not self.host:
            self.state.set_source_status(
                "meshcore", False,
                "disabled — set MESHCORE_HOST once Board 2 has WiFi",
            )
            return
        self._task = asyncio.create_task(self._run())

    def pause(self) -> None:
        """Release Board 2's single TCP companion slot (e.g. to the phone)."""
        self._paused = True
        self._wake.set()

    def resume(self) -> None:
        """Reclaim the connection for the dashboard."""
        self._paused = False
        self._short_sessions = 0  # user explicitly wants it back — probe now
        self._wake.set()

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def home(self) -> tuple[float, float] | None:
        """Board 2's advertised position, else the HOME_LAT/HOME_LON fallback."""
        return self._home or _HOME_FALLBACK

    async def _interruptible_sleep(self, secs: float) -> None:
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=secs)
        except asyncio.TimeoutError:
            pass

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        mc = self.mc
        if mc is not None:
            try:
                await mc.disconnect()
            except Exception:
                pass
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def send_text(self, to: str, text: str) -> None:
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node is not connected")
        from meshcore import EventType
        contact = mc.get_contact_by_name(to)
        if contact is None:
            # Not on the node's live list — re-add it from the durable contact
            # log so the firmware has a routing record, then send. (MeshCore
            # returns ERR_CODE_NOT_FOUND if you try to message a bare pubkey it
            # doesn't hold as a contact.)
            contact = await self._readd_from_log(to)
        result = await mc.commands.send_msg(contact, text)
        if getattr(result, "type", None) == EventType.ERROR:
            raise RuntimeError(f"send failed: {result.payload}")
        self.state.add_meshcore_message({
            "network": "meshcore", "direction": "tx",
            "from": "me", "to": to, "text": text,
        })

    async def send_channel(self, idx: int, text: str) -> None:
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node is not connected")
        from meshcore import EventType
        result = await mc.commands.send_chan_msg(int(idx), text)
        if getattr(result, "type", None) == EventType.ERROR:
            raise RuntimeError(f"send failed: {result.payload}")
        msg = {
            "network": "meshcore", "direction": "tx",
            "channel_idx": int(idx), "channel": self._channel_name(idx),
            "from": "me", "text": text, "heard": [],
        }
        self.state.add_meshcore_channel_message(msg)
        my_name = (self.state.snapshot()["meshcore"]["self"].get("name") or "").strip()
        if my_name:
            now = time.time()
            self._pending_tx = [p for p in self._pending_tx if now - p["t"] < _ECHO_SECS]
            self._pending_tx.append({"match": f"{my_name}: {text}", "msg": msg, "t": now})

    async def leave_channel(self, idx: int) -> None:
        """Clear a channel slot (blank name, zero key). Slot 0 (Public) is kept."""
        if int(idx) == 0:
            raise RuntimeError("the Public channel can't be removed")
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node is not connected")
        from meshcore import EventType
        r = await mc.commands.set_channel(int(idx), "", bytes(16))
        if getattr(r, "type", None) == EventType.ERROR:
            raise RuntimeError(f"set_channel failed: {r.payload}")
        await self._refresh_channels()

    async def join_channel(self, name: str, max_slots: int = 16) -> int:
        """Add a public #hashtag channel (key = sha256(name)[:16], the MeshCore
        convention) in the first free slot, or return its slot if already there."""
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node is not connected")
        name = name.strip()
        if not name.startswith("#"):
            name = "#" + name
        name = name.lower()
        for idx, existing in self._channels.items():
            if existing.lower() == name:
                return idx
        from meshcore import EventType
        free = None
        for i in range(max_slots):
            if i in self._channels:
                continue
            r = await mc.commands.get_channel(i)
            if getattr(r, "type", None) == EventType.ERROR:
                break  # past the node's last slot
            if not ((r.payload or {}).get("channel_name") or "").strip():
                free = i
                break
        if free is None:
            raise RuntimeError("no free channel slot on the node")
        r = await mc.commands.set_channel(free, name)
        if getattr(r, "type", None) == EventType.ERROR:
            raise RuntimeError(f"set_channel failed: {r.payload}")
        await self._refresh_channels(max_slots)
        return free

    def _channel_name(self, idx) -> str:
        if idx is None:
            return "?"
        return self._channels.get(int(idx), f"ch{idx}")

    async def prune_contacts(self, stale_days: float | None = None,
                             max_km: float | None = None,
                             apply: bool = False) -> dict[str, Any]:
        """Preview or apply a repeater-only contact prune.

        Candidates are type-2 (repeater) contacts that are either stale
        (last advert older than `stale_days`, or never re-heard) or farther
        than `max_km` from the node's own location. Companions and room
        servers are never touched. With apply=False it's a dry run.
        """
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node not connected (released to the phone?)")
        from meshcore import EventType
        if stale_days is None and max_km is None:
            raise RuntimeError("choose a stale-days and/or distance rule")
        async with self._io_lock:
            r = await mc.commands.get_contacts()
        cs = r.payload or {}
        home = self._home or _HOME_FALLBACK
        if home is None and max_km is not None:
            raise RuntimeError("distance rule needs a location: advertise one on the node, "
                               "or set HOME_LAT / HOME_LON")
        now = time.time()
        repeaters = 0
        candidates: list[dict[str, Any]] = []
        for key, c in cs.items():
            if c.get("type") != 2:
                continue  # only ever prune repeaters
            repeaters += 1
            name = c.get("adv_name") or str(key)[:8]
            la = c.get("last_advert") or c.get("adv_timestamp")
            reasons = []
            if stale_days is not None and ((not la) or (now - la) > stale_days * 86400):
                reasons.append("stale")
            dist = None
            lat, lon = c.get("adv_lat"), c.get("adv_lon")
            if max_km is not None and lat and lon and abs(lat) > 0.01:
                dist = _haversine_km(home, lat, lon)
                if dist > max_km:
                    reasons.append("far")
            if reasons:
                candidates.append({
                    "key": key, "name": name, "reasons": reasons,
                    "km": round(dist) if dist is not None else None,
                    "age_days": round((now - la) / 86400) if la else None,
                })
        candidates.sort(key=lambda x: (x["km"] if x["km"] is not None else -1), reverse=True)
        out = {
            "total": len(cs), "repeaters": repeaters,
            "candidates": len(candidates), "home": list(home) if home else None,
            "sample": candidates[:60], "removed": 0, "applied": False,
        }
        if apply and candidates:
            removed = failed = 0
            async with self._io_lock:
                for cand in candidates:
                    try:
                        rr = await mc.commands.remove_contact(bytes.fromhex(cand["key"]))
                        if getattr(rr, "type", None) == EventType.ERROR:
                            failed += 1
                        else:
                            removed += 1
                    except Exception:
                        failed += 1
                    await asyncio.sleep(0.1)
            out["removed"] = removed
            out["failed"] = failed
            out["applied"] = True
            await self._refresh_contacts()
        return out

    async def _readd_from_log(self, to: str):
        """Rebuild a node contact record from the DB log and add it back, so a
        contact that aged off the node (or was cleared by a reboot) becomes
        messageable again. Adds it as a flood contact (no cached path)."""
        row = None
        if self.state.persistence is not None:
            try:
                row = self.state.persistence.find_contact_by_name(to)
            except Exception:
                row = None
        if row is None:
            raise RuntimeError(f"no MeshCore contact named {to!r}")
        ctype = row.get("type")
        if ctype == 2:
            raise RuntimeError(f"{to!r} is a repeater, not a messageable contact")
        if ctype == 3:
            raise RuntimeError(
                f"{to!r} is a room server — join/post to the room, "
                "it's not a direct-message contact")
        data = row.get("data") or {}
        key = row.get("key") or data.get("public_key")
        if not key:
            raise RuntimeError(f"no public key on record for {to!r}")
        lat = row.get("lat") if row.get("lat") is not None else data.get("adv_lat")
        lon = row.get("lon") if row.get("lon") is not None else data.get("adv_lon")
        contact = {
            "public_key": key,
            "type": int(ctype or 1),
            "flags": 0,
            "out_path": "",
            "out_path_len": -1,            # -1 -> flood (no cached path)
            "out_path_hash_mode": 0,
            "adv_name": row.get("name") or to,
            "last_advert": int(data.get("last_advert") or 0),
            "adv_lat": float(lat or 0),
            "adv_lon": float(lon or 0),
        }
        from meshcore import EventType
        r = await self.mc.commands.add_contact(contact)
        if getattr(r, "type", None) == EventType.ERROR:
            raise RuntimeError(f"couldn't re-add {to!r}: {r.payload}")
        await self._refresh_contacts()
        live = self.mc.get_contact_by_name(to)
        return live if live is not None else contact

    async def send_advert(self, flood: bool = True) -> None:
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node not connected (released to the phone?)")
        await mc.commands.send_advert(flood)

    async def set_radio(self, freq: float, bw: float, sf: int, cr: int) -> None:
        mc = self.mc
        if mc is None:
            raise RuntimeError("MeshCore node not connected (released to the phone?)")
        from meshcore import EventType
        r = await mc.commands.set_radio(float(freq), float(bw), int(sf), int(cr))
        if getattr(r, "type", None) == EventType.ERROR:
            raise RuntimeError(f"set_radio failed: {r.payload}")
        await self._refresh_self()

    async def hold_wifi(self, minutes: int) -> bool:
        """Keep Board 2's WiFi window open (e.g. for an OTA update). If the
        board's WiFi is asleep, it's sent as soon as the next window connects.
        Returns whether it went out now."""
        self.pending_hold_mins = int(minutes)
        if self.mc is None:
            return False
        await self._send_pending_hold()
        return self.pending_hold_mins is None

    async def _send_pending_hold(self) -> None:
        mins, mc = self.pending_hold_mins, self.mc
        if mins is None or mc is None:
            return
        from meshcore import EventType
        async with self._io_lock:
            r = await mc.commands.run_cli_command(f"set wifi.hold {mins}")
        if getattr(r, "type", None) == EventType.ERROR:
            log.warning("wifi hold failed: %s", r.payload)
            return
        self.last_hold_reply = str(getattr(r, "payload", ""))
        self.pending_hold_mins = None
        log.info("board 2 wifi hold: %s", self.last_hold_reply)

    # -- connection loop ----------------------------------------------------

    async def _run(self) -> None:
        # auto_reconnect=False so a pause (or the phone taking the slot) lets
        # this loop cleanly release rather than the lib reconnecting under us.
        from meshcore import MeshCore, EventType
        while not self._stop.is_set():
            if self._paused:
                self.state.set_source_status(
                    "meshcore", False, "paused — Board 2 released to the phone/app")
                self._short_sessions = 0
                self._wake.clear()
                await self._wake.wait()  # until resume() or stop()
                continue
            connected_at: float | None = None
            reachable = False  # TCP connect worked; False means the board's WiFi is off
            try:
                self.state.set_source_status(
                    "meshcore", False, f"connecting to {self.host}:{self.port}")
                self.mc = await MeshCore.create_tcp(self.host, self.port, auto_reconnect=False)
                if self.mc is None:
                    raise ConnectionError(f"{self.host}:{self.port} unreachable")
                reachable = True

                self.mc.subscribe(EventType.CONTACT_MSG_RECV, self._on_message)
                chan = getattr(EventType, "CHANNEL_MSG_RECV", None)
                if chan is not None:
                    self.mc.subscribe(chan, self._on_channel_message)
                # Raw RF log: feeds the SNR chart and "who heard me" (repeater
                # echoes of our own channel posts, decrypted to match the text).
                self.mc.subscribe(EventType.RX_LOG_DATA, self._on_rx_log)
                try:
                    self.mc.set_decrypt_channel_logs(True)
                except Exception:
                    pass

                await self.mc.start_auto_message_fetching()
                async with self._io_lock:
                    await self._refresh_self()
                    await self._refresh_contacts()
                    await self._refresh_channels()
                connected_at = time.monotonic()
                self.state.set_source_status(
                    "meshcore", True, f"logging · {self.host}:{self.port}")
                await self._send_pending_hold()

                misses = 0
                while not self._stop.is_set() and not self._paused and self.mc.is_connected:
                    await self._interruptible_sleep(_REFRESH_SECS)
                    if self._stop.is_set() or self._paused:
                        break
                    async with self._io_lock:
                        answered = await self._refresh_self()
                        if answered:
                            await self._refresh_contacts()
                    # The power-save firmware drops WiFi without closing the
                    # socket, so a silent board is the only sign it's gone.
                    misses = 0 if answered else misses + 1
                    if misses >= _MAX_MISSES:
                        log.info("meshcore board stopped answering; reconnecting")
                        break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("meshcore connection error: %s", exc)
                self.state.set_source_status("meshcore", False, str(exc))
            finally:
                mc, self.mc = self.mc, None
                if mc is not None:
                    try:
                        await mc.disconnect()
                    except Exception:
                        pass
            if self._paused or self._stop.is_set():
                continue
            if not reachable:
                # Board 2's power-save firmware only brings WiFi up for a few
                # minutes each half hour on battery. Not phone contention, so
                # keep polling at the normal pace to catch the next window.
                self._short_sessions = 0
                self.state.set_source_status(
                    "meshcore", False,
                    "Board 2 WiFi asleep (power save) — reconnects at its next WiFi window")
                await self._interruptible_sleep(_RECONNECT_SECS)
                continue
            # Contention accounting: a session that held past _CONTEND_SECS means
            # we had the slot to ourselves; a short one means we're being kicked.
            session = (time.monotonic() - connected_at) if connected_at else 0.0
            if session >= _CONTEND_SECS:
                self._short_sessions = 0
            else:
                self._short_sessions += 1
            if self._short_sessions >= _CONTEND_THRESHOLD:
                self.state.set_source_status(
                    "meshcore", False,
                    "yielding to phone — will reclaim automatically when it disconnects")
                await self._interruptible_sleep(_YIELD_SECS)
            else:
                await self._interruptible_sleep(_RECONNECT_SECS)

    # -- event handlers -----------------------------------------------------

    async def _on_message(self, event) -> None:
        p = getattr(event, "payload", None) or {}
        self.state.add_meshcore_message({
            "network": "meshcore",
            "direction": "rx",
            "from": p.get("pubkey_prefix") or p.get("from") or "?",
            "text": p.get("text", ""),
        })

    async def _on_rx_log(self, event) -> None:
        p = getattr(event, "payload", None) or {}
        self.state.note_rx(p.get("snr"), p.get("rssi"))
        if not self._pending_tx or p.get("payload_type") != 0x05:
            return
        text = p.get("message")
        if not text:
            return
        now = time.time()
        self._pending_tx = [x for x in self._pending_tx if now - x["t"] < _ECHO_SECS]
        for pend in self._pending_tx:
            if pend["match"] != text:
                continue
            path = p.get("path") or ""
            size = p.get("path_hash_size") or 1
            last = path[-2 * size:] if path else ""
            via = self._contact_names.get(last.lower(), last or "direct")
            heard = pend["msg"].setdefault("heard", [])
            if not any(h["via"] == via for h in heard):
                heard.append({"via": via, "snr": p.get("snr"), "hops": p.get("path_len")})
                self.state.touch("meshcore_channel", pend["msg"])
            break

    async def _on_channel_message(self, event) -> None:
        p = getattr(event, "payload", None) or {}
        idx = p.get("channel_idx")
        text = p.get("text", "")
        # Channel packets carry no sender pubkey; the sender's node prepends its
        # own name as "Name: message". Split it out for display.
        sender = None
        if ": " in text:
            head, rest = text.split(": ", 1)
            if head and len(head) <= 32:
                sender, text = head, rest
        # path_len: 0..62 = hops, 255 = direct/flood (no cached path).
        plen = p.get("path_len")
        hops = plen if isinstance(plen, int) and 0 <= plen < 63 else None
        msg = {
            "network": "meshcore",
            "direction": "rx",
            "channel_idx": idx,
            "channel": self._channel_name(idx),
            "from": sender or "(unnamed)",
            "text": text,
            "hops": hops,
            "sender_time": p.get("sender_timestamp"),
        }
        # The repeaters it came through, first hop first, each as a short
        # public-key prefix. The library attaches it when it can match this
        # message to the raw RF log (channel decryption on); keep it so the
        # dashboard can draw the route on the map.
        path = p.get("path")
        mode = p.get("path_hash_mode")
        if (hops and isinstance(path, str) and isinstance(mode, int) and 0 <= mode <= 3
                and len(path) == hops * (mode + 1) * 2):
            msg["path"] = path.lower()
            msg["path_hash_size"] = mode + 1
        self.state.add_meshcore_channel_message(msg)

    # -- refreshers ---------------------------------------------------------

    async def _refresh_self(self) -> bool:
        """Refresh node info and battery. Returns whether the board answered."""
        from meshcore import EventType
        mc = self.mc
        if mc is None:
            return False
        answered = False
        try:
            r = await mc.commands.send_appstart()
            if getattr(r, "type", None) != EventType.ERROR:
                info = r.payload or {}
                lat, lon = info.get("adv_lat"), info.get("adv_lon")
                if lat and lon and abs(lat) > 0.01:
                    self._home = (lat, lon)
                self.state.set_meshcore_self({
                    "name": info.get("name") or info.get("adv_name"),
                    "public_key": info.get("public_key"),
                    "radio_freq": info.get("radio_freq"),
                    "radio_bw": info.get("radio_bw"),
                    "radio_sf": info.get("radio_sf"),
                    "radio_cr": info.get("radio_cr"),
                    "tx_power": info.get("tx_power"),
                })
        except Exception as exc:
            log.debug("appstart failed: %s", exc)
        try:
            b = await mc.commands.get_bat()
            if getattr(b, "type", None) != EventType.ERROR:
                answered = True
                bat = b.payload or {}
                level = bat.get("level")
                fields: dict[str, Any] = {}
                # MeshCore reports the battery as millivolts, not a percent.
                if isinstance(level, (int, float)) and level > 100:
                    fields["voltage"] = round(level / 1000, 2)
                    fields["battery"] = max(0, min(100, round((level - 3300) / 9)))
                elif level is not None:
                    fields["battery"] = level
                if bat.get("voltage") is not None:
                    fields["voltage"] = bat.get("voltage")
                if fields:
                    self.state.set_meshcore_self(fields)
        except Exception as exc:
            log.debug("get_bat failed: %s", exc)
        return answered

    async def _refresh_contacts(self) -> None:
        from meshcore import EventType
        mc = self.mc
        if mc is None:
            return
        try:
            r = await mc.commands.get_contacts()
        except Exception as exc:
            log.debug("get_contacts failed: %s", exc)
            return
        if getattr(r, "type", None) == EventType.ERROR:
            return
        contacts = r.payload or {}
        out: list[dict[str, Any]] = []
        for key, c in contacts.items():
            out.append({
                "key": key,
                "name": c.get("adv_name") or c.get("name") or str(key)[:8],
                "public_key": c.get("public_key"),
                "last_advert": c.get("last_advert") or c.get("adv_timestamp"),
                "type": c.get("type"),
                "adv_lat": c.get("adv_lat"),
                "adv_lon": c.get("adv_lon"),
                # cached routing path length: 0 = heard direct, N = N hops,
                # <0 = flood (no path yet). Surfaced as "hops" on the map.
                "path_len": c.get("out_path_len"),
            })
        self.state.set_meshcore_contacts(out)
        # Path hashes are the first 1/2/4 bytes of a repeater's public key.
        # Repeaters (type 2) win a collision, since only they appear in paths.
        names: dict[str, str] = {}
        for c in sorted(out, key=lambda c: c.get("type") == 2):
            pk = (c.get("public_key") or c.get("key") or "").lower()
            for n in (2, 4, 8):
                if len(pk) >= n:
                    names[pk[:n]] = c["name"]
        self._contact_names = names

    async def _refresh_channels(self, max_slots: int = 16) -> None:
        """Read the node's channel slots. Channels rarely change, so this runs
        once per connect. Only names are surfaced — secrets stay on the node."""
        from meshcore import EventType
        mc = self.mc
        if mc is None:
            return
        chans: dict[int, str] = {}
        out: list[dict[str, Any]] = []
        for i in range(max_slots):
            try:
                r = await mc.commands.get_channel(i)
            except Exception:
                break
            if getattr(r, "type", None) == EventType.ERROR:
                continue
            p = r.payload or {}
            name = (p.get("channel_name") or "").strip()
            if not name:
                continue  # empty slot
            chans[i] = name
            out.append({"idx": i, "name": name})
        self._channels = chans
        self.state.set_meshcore_channels(out)
