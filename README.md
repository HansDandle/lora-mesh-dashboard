# LoRa Mesh Dashboard

A self-hosted web dashboard for your own **MeshCore** and **Meshtastic**
nodes. One page shows both networks side by side: messages, channels,
contacts on a map, signal and battery history. It also plugs into
**Home Assistant**, so you get phone pushes when someone @mentions you and
can ask your voice assistant for the latest mesh messages.

It runs in Docker on any always-on machine on your LAN (PC, Pi, NAS) and
talks to the nodes over WiFi, so no USB cables or phone are needed.

## Features

**MeshCore** (WiFi companion firmware)
- Channel chat with **newest-first** history and **unread badges** per channel
- Click a sender's name to **@mention** them; click a `#hashtag` in any post
  to **join that channel**; type `#name` in the join box; ✕ to leave
- **Who heard me** (toggle): a line under your own posts listing which
  repeaters re-broadcast it, with SNR (from decrypted RF-log echoes)
- Direct messages, contact list and **contact map**, CSV export
- **Prune** stale or far-away repeaters from the node's contact table
- Set radio parameters, send adverts, import a phone-app database export
- **Release to phone** button: the WiFi companion takes one client at a
  time, so the dashboard hands the slot to the phone app and takes it back
- Charts: battery voltage (with charging / draining trend), heard SNR/RSSI,
  packets heard per minute
- Everything is logged to SQLite and survives restarts

**Meshtastic**
- Node list with SNR/RSSI/hops, messages, send
- Reads the node over TCP (WiFi) and/or the MQTT JSON uplink, deduplicating
  messages that arrive both ways

**Home Assistant** (optional, over MQTT discovery): online sensor, battery,
last messages (voice-friendly), @mention events for phone pushes.
See [docs/home-assistant.md](docs/home-assistant.md).

## Quick start

You need **Docker** (Docker Desktop on Windows/Mac, Docker Engine on Linux)
and **Python 3** (only for the setup wizard).

```bash
git clone https://github.com/HansDandle/lora-mesh-dashboard
cd lora-mesh-dashboard
python setup_wizard.py
```

The wizard:
1. offers to **scan your LAN** for Meshtastic (TCP 4403), MeshCore (TCP 5000,
   confirmed with a protocol handshake) and an MQTT broker (TCP 1883),
2. asks for anything it didn't find, and checks each address answers,
3. writes `.env`,
4. builds and starts the container.

Then open **http://localhost:8090** (or the port you chose). Each source
shows *connecting* for a few seconds and then goes green. Re-run the wizard
any time; your current settings become the defaults.

**Without the wizard:** copy `.env.example` to `.env`, fill it in, then run
`docker compose up -d --build`.

## What your nodes need

### MeshCore node: WiFi companion firmware

The dashboard talks to MeshCore's **companion** firmware over TCP, so the
node needs a **WiFi companion** build (not the BLE or USB companion, and not
repeater or room-server firmware). Stock MeshCore has WiFi companion targets
for ESP32 boards, for example `Heltec_v3_companion_radio_wifi`. Your WiFi
name and password are compiled in:

```bash
git clone https://github.com/meshcore-dev/MeshCore && cd MeshCore
# set WIFI_SSID / WIFI_PWD for the env in variants/<board>/platformio.ini, then
pio run -e Heltec_v3_companion_radio_wifi -t upload
```

Give the node a **DHCP reservation** in your router so its address doesn't
change. The MeshCore phone app can still connect over WiFi (TCP, port 5000);
press the dashboard's *Release to phone* button first.

#### Optional: power-save firmware for solar or battery nodes

WiFi draws about 80-100 mA around the clock, which flattens a small solar
setup. [firmware/power-save.patch](firmware/power-save.patch) (against
MeshCore `companion-v1.18.0`, Heltec V3) keeps LoRa always on but:
- runs WiFi in **5-minute windows every 30 minutes** on battery,
- stays fully on while charging, and for 30 minutes after power-up or reset,
- hibernates below 3.40 V to protect the cell,
- adds **over-the-air updates** and a `set wifi.hold <mins>` command (the
  dashboard queues one for the node's next WiFi window).

Details, thresholds and the OTA script: [docs/meshcore-power-save.md](docs/meshcore-power-save.md).

```bash
cd MeshCore && git checkout companion-v1.18.0
git apply ../lora-mesh-dashboard/firmware/power-save.patch
MC_WIFI_SSID='<wifi>' MC_WIFI_PWD='<password>' pio run -e Heltec_v3_companion_radio_wifi_ps -t upload
```

### Meshtastic node

Any Meshtastic node with **WiFi enabled** works; the dashboard uses its TCP
API on port 4403. Optionally also enable the **MQTT JSON uplink** to your
broker, so messages keep flowing even when another client holds the TCP
connection:

```bash
meshtastic --set network.wifi_enabled true --set network.wifi_ssid '<wifi>' --set network.wifi_psk '<password>'
meshtastic --set mqtt.enabled true --set mqtt.address <broker-ip> --set mqtt.json_enabled true
```

Like MeshCore, Meshtastic's TCP API serves one client at a time; the
dashboard has a pause button to free it for the phone app.

## Configuration

All settings live in `.env` (written by the wizard). Empty means that source
is off.

| Variable | Meaning | Default |
|---|---|---|
| `MESHTASTIC_HOST` | Meshtastic node address (TCP 4403) | empty |
| `MESHCORE_HOST` | MeshCore WiFi companion address | empty |
| `MESHCORE_PORT` | MeshCore TCP port | `5000` |
| `MQTT_HOST` | MQTT broker. From inside Docker, `host.docker.internal` reaches a broker on the same machine | `host.docker.internal` |
| `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD` | Broker port and login | `1883`, none |
| `HOME_LAT`, `HOME_LON` | Fallback location for the far-repeater prune | empty |
| `DASHBOARD_PORT` | Web port on the host | `8090` |

Data (message log, history, contacts) is kept in the Docker volume `lora-data`.

## Updating

```bash
git pull
docker compose up -d --build
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| MeshCore shows *connection refused* | The phone app holds the node's single TCP slot (close it, or use *Release to phone* and re-enable later), or the node isn't running WiFi companion firmware |
| MeshCore shows *WiFi asleep (power save)* | Power-save firmware on battery; it reconnects at the next window. Plugging in power or pressing reset wakes it for 30 minutes |
| Meshtastic *connection refused* | The phone app is connected over WiFi; the dashboard yields and retries |
| MQTT can't connect from Docker on Windows | Use `host.docker.internal`, not the PC's LAN IP (WSL2 can't hairpin to it) |
| No Home Assistant entities | HA's MQTT integration must use the same broker, with discovery on |
| A `#channel` isn't clickable | Only `#words` in channel posts are linked, not in direct messages |

Logs: `docker logs lora-dashboard`.

## Development

```bash
cd dashboard
pip install -r requirements.txt
MESHCORE_HOST=<ip> python -m uvicorn app.main:app --reload --port 8080
```

Backend: FastAPI (`dashboard/app/`), one source module per network,
in-memory state persisted to SQLite and pushed to the browser over a
websocket (`/ws`). Frontend: plain HTML, JS and CSS (`dashboard/static/`),
no build step.

### HTTP API

| Method | Path | |
|---|---|---|
| GET | `/api/status` | Source connection states |
| GET | `/api/nodes`, `/api/messages`, `/api/messages/recent` | Meshtastic data, combined recent messages |
| POST | `/api/send` | Meshtastic message |
| POST | `/api/meshcore/send` | MeshCore direct message `{to, text}` |
| POST | `/api/meshcore/channel/send` | Channel post `{idx, text}` |
| POST | `/api/meshcore/channel/join` | Join a `#hashtag` channel `{name}` |
| POST | `/api/meshcore/channel/{idx}/leave` | Leave a channel |
| POST | `/api/meshcore/pause`, `/api/meshcore/resume` | Release or reclaim the TCP slot |
| POST | `/api/meshcore/advert`, `/radio`, `/prune`, `/import` | Node tools |
| GET, POST | `/api/meshcore/wifi_hold` | Power-save firmware WiFi hold `{minutes}` |
| GET | `/api/meshcore/contacts`, `/api/meshcore/contacts.csv` | Contacts |

## License

MIT. The firmware patch modifies MeshCore, which is also MIT licensed.
