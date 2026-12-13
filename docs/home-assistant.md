# Home Assistant integration

If the dashboard has an MQTT broker configured (`MQTT_HOST`) and Home
Assistant uses the **same broker** with MQTT discovery on (the default), these
entities appear automatically under a device called **Mesh Board 2**:

| Entity | What it is |
|---|---|
| `binary_sensor.mesh_board_2_online` | Dashboard is connected to the MeshCore node |
| `sensor.mesh_board_2_battery` | Node battery voltage (V) |
| `sensor.mesh_last_messages` | Latest 3 channel posts as one line (attribute `recent` has the last 5 with channel/sender/time). Expose it to Assist and you can ask "any new mesh messages?" |
| `sensor.mesh_last_mention` | Latest post that @mentioned your node |

Nothing to install on the HA side. If they don't show up: check HA's MQTT
integration points at the same broker, and look for retained topics under
`homeassistant/+/mesh_board2/#` with any MQTT client.

## MQTT topics

| Topic | Payload |
|---|---|
| `lora/meshcore/state` (retained) | `{"online": true, "voltage": 3.95}` every 10 s |
| `lora/meshcore/messages` (retained) | `{"summary": "...", "recent": [...]}` |
| `lora/meshcore/mention` (retained) | `{"from", "channel", "text", "time"}`, published when a channel post contains `@[YourNodeName]` |
| `lora/meshcore/availability` | `online` / `offline` (last will) |

## Phone push when someone @mentions you

Save as `packages/mesh_board.yaml` (with `homeassistant: packages:` enabled)
or paste the automation into `automations.yaml`. Replace
`notify.mobile_app_your_phone` with your phone's notify service and the URL
with your dashboard's address.

```yaml
automation:
  - id: mesh_mention_push
    alias: Mesh - someone @mentioned me
    mode: queued
    triggers:
      - trigger: mqtt
        topic: lora/meshcore/mention
    conditions:
      # the topic is retained, so ignore the replay after an HA restart
      - condition: template
        value_template: "{{ (as_timestamp(now()) - (trigger.payload_json.time | float(0))) < 300 }}"
    actions:
      - action: notify.mobile_app_your_phone
        data:
          title: "Mesh: {{ trigger.payload_json.from }} ({{ trigger.payload_json.channel }})"
          message: "{{ trigger.payload_json.text }}"
          data:
            tag: mesh-mention
            clickAction: "http://YOUR-SERVER:8090/"

  - id: mesh_board_offline
    alias: Mesh - node offline
    mode: single
    triggers:
      - trigger: state
        entity_id: binary_sensor.mesh_board_2_online
        to: "off"
        for: { hours: 2 }
    actions:
      - action: notify.mobile_app_your_phone
        data:
          title: "Mesh node offline"
          message: "No contact for 2 hours (battery {{ states('sensor.mesh_board_2_battery') }} V)."
```

## Voice

Expose `sensor.mesh_last_messages` to your voice assistant (Settings →
Voice assistants → Expose). With an LLM conversation agent, "any new mesh
messages?" reads the summary back.
