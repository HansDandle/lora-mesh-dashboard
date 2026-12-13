"""Publish MeshCore (Board 2) status to Home Assistant over MQTT.

Uses HA's MQTT discovery, so the entities appear on their own:
  binary_sensor.mesh_board_2_online, sensor.mesh_board_2_battery (V),
  sensor.mesh_last_messages (latest channel posts, for voice), and
  sensor.mesh_last_mention.
Mentions of our own node (@[Name]) are also published as an event on
lora/meshcore/mention, which an HA automation turns into a phone push.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import paho.mqtt.client as mqtt

from .state import DashboardState

log = logging.getLogger(__name__)

_BASE = "lora/meshcore"
_DEVICE = {"identifiers": ["lora_dashboard_board2"], "name": "Mesh Board 2",
           "manufacturer": "Heltec", "model": "V3 MeshCore companion"}


class HaPublisher:
    def __init__(self, state: DashboardState, host: str, port: int = 1883,
                 username: str = "", password: str = ""):
        self.state = state
        self.host, self.port = host, port
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="lora-dashboard-ha")
        if username:
            self.client.username_pw_set(username, password)
        self.client.will_set(f"{_BASE}/availability", "offline", retain=True)
        self.client.on_connect = self._on_connect
        self.client.reconnect_delay_set(min_delay=5, max_delay=120)
        self._task: asyncio.Task | None = None
        self._seen_ids: set[tuple] = set()   # (time, from, text) already scanned
        self._primed = False

    def start(self) -> None:
        if not self.host:
            return
        try:
            self.client.connect_async(self.host, self.port, keepalive=60)
            self.client.loop_start()
        except Exception as exc:
            log.warning("HA MQTT publisher: %s", exc)
            return
        self._task = asyncio.get_event_loop().create_task(self._loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
        try:
            self.client.publish(f"{_BASE}/availability", "offline", retain=True)
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:
            pass

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            return
        disc = "homeassistant"
        common = {"device": _DEVICE, "availability_topic": f"{_BASE}/availability"}
        configs = {
            f"{disc}/binary_sensor/mesh_board2/online/config": {
                "name": "Online", "unique_id": "mesh_board2_online",
                "object_id": "mesh_board_2_online",
                "state_topic": f"{_BASE}/state", "value_template": "{{ 'ON' if value_json.online else 'OFF' }}",
                "payload_on": "ON", "payload_off": "OFF", "device_class": "connectivity"},
            f"{disc}/sensor/mesh_board2/battery/config": {
                "name": "Battery", "unique_id": "mesh_board2_battery_v",
                "object_id": "mesh_board_2_battery",
                "state_topic": f"{_BASE}/state", "value_template": "{{ value_json.voltage }}",
                "unit_of_measurement": "V", "device_class": "voltage",
                "state_class": "measurement"},
            f"{disc}/sensor/mesh_board2/last_messages/config": {
                "name": "Last messages", "unique_id": "mesh_board2_last_messages",
                "object_id": "mesh_last_messages", "icon": "mdi:message-text",
                "state_topic": f"{_BASE}/messages", "value_template": "{{ value_json.summary }}",
                "json_attributes_topic": f"{_BASE}/messages",
                "json_attributes_template": "{{ {'recent': value_json.recent} | tojson }}"},
            f"{disc}/sensor/mesh_board2/last_mention/config": {
                "name": "Last mention", "unique_id": "mesh_board2_last_mention",
                "object_id": "mesh_last_mention", "icon": "mdi:at",
                "state_topic": f"{_BASE}/mention", "value_template": "{{ value_json.text[:250] }}",
                "json_attributes_topic": f"{_BASE}/mention"},
        }
        for topic, cfg in configs.items():
            client.publish(topic, json.dumps({**common, **cfg}), retain=True)
        client.publish(f"{_BASE}/availability", "online", retain=True)

    async def _loop(self) -> None:
        last_msgs = None
        while True:
            try:
                snap = self.state.snapshot()
                mc = snap["meshcore"]
                src = snap["sources"].get("meshcore", {})
                me = mc["self"]
                self.client.publish(f"{_BASE}/state", json.dumps({
                    "online": bool(src.get("connected")),
                    "voltage": me.get("voltage"),
                }), retain=True)

                msgs = mc["channel_messages"]
                rx = [m for m in msgs if m.get("direction") == "rx"]
                recent = [{"channel": m.get("channel"), "from": m.get("from"),
                           "text": m.get("text"), "time": m.get("time")} for m in rx[-5:]]
                summary = " | ".join(f"{m['from']}: {m['text']}" for m in reversed(recent[-3:]))
                payload = json.dumps({"summary": summary[:250] or "no messages", "recent": recent})
                if payload != last_msgs:
                    self.client.publish(f"{_BASE}/messages", payload, retain=True)
                    last_msgs = payload

                self._check_mentions(msgs, (me.get("name") or "").strip())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("HA publish failed: %s", exc)
            await asyncio.sleep(10)

    def _check_mentions(self, msgs, my_name: str) -> None:
        # The first pass only records what's already in the log (no replayed pushes).
        tag = f"@[{my_name}]".lower() if my_name else None
        for m in msgs:
            key = (m.get("time"), m.get("from"), m.get("text"))
            if key in self._seen_ids:
                continue
            self._seen_ids.add(key)
            if not self._primed or not tag or m.get("direction") != "rx":
                continue
            if tag in (m.get("text") or "").lower():
                ev = {"from": m.get("from"), "channel": m.get("channel"),
                      "text": m.get("text"), "time": m.get("time") or time.time()}
                self.client.publish(f"{_BASE}/mention", json.dumps(ev), retain=True)
        self._primed = True
        if len(self._seen_ids) > 5000:
            self._seen_ids = {(m.get("time"), m.get("from"), m.get("text")) for m in msgs}
