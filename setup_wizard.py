#!/usr/bin/env python3
"""LoRa Mesh Dashboard setup wizard.

    python setup_wizard.py

Asks a few questions (with sensible defaults), can scan your LAN for
Meshtastic (TCP 4403) and MeshCore WiFi companion (TCP 5000) nodes and an
MQTT broker (TCP 1883), checks each address actually answers, writes .env,
and starts the dashboard with Docker. Standard library only; re-run any time
to change settings (your current .env values become the defaults).
"""
from __future__ import annotations

import concurrent.futures
import ipaddress
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"

PORTS = {"meshtastic": 4403, "meshcore": 5000, "mqtt": 1883}


# -- small helpers ----------------------------------------------------------

def say(msg: str = "") -> None:
    print(msg, flush=True)


def ask(prompt: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    try:
        val = input(f"{prompt}{hint}: ").strip()
    except EOFError:
        val = ""
    return val or default


def yes(prompt: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    val = ask(f"{prompt} ({d})").lower()
    return default if not val else val.startswith("y")


def port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def load_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def looks_like_meshcore(host: str) -> bool:
    """Send a companion 'device query' frame ('<' + len + 0x16 0x03) and expect
    a '>' reply frame. Routers often have port 5000 open for other things."""
    try:
        with socket.create_connection((host, PORTS["meshcore"]), timeout=1.5) as s:
            s.settimeout(1.5)
            s.sendall(b"<" + (2).to_bytes(2, "little") + b"\x16\x03")
            return s.recv(1) == b">"
    except OSError:
        return False


def local_subnet() -> ipaddress.IPv4Network | None:
    """Best guess at this machine's LAN /24 (no packets are sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
    except OSError:
        return None
    if ip.startswith("127.") or ip.startswith("169.254."):
        return None
    return ipaddress.ip_network(f"{ip}/24", strict=False)


def scan(net: ipaddress.IPv4Network) -> dict[str, list[str]]:
    say(f"  Scanning {net} for ports 4403 / 5000 / 1883 (about 10 seconds)...")
    found: dict[str, list[str]] = {k: [] for k in PORTS}
    jobs = [(str(h), name, port) for h in net.hosts() for name, port in PORTS.items()]

    def probe(job):
        host, name, port = job
        return (name, host) if port_open(host, port, 0.4) else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=128) as pool:
        for hit in pool.map(probe, jobs):
            if hit:
                found[hit[0]].append(hit[1])
    # Confirmed MeshCore nodes first; others kept (a node busy with the phone
    # app may not answer the handshake).
    mc = found["meshcore"]
    confirmed = [h for h in mc if looks_like_meshcore(h)]
    found["meshcore"] = confirmed + [h for h in mc if h not in confirmed]
    if confirmed:
        say(f"  MeshCore handshake answered by: {', '.join(confirmed)}")
    return found


def pick(kind: str, label: str, current: str, candidates: list[str]) -> str:
    port = PORTS[kind]
    if candidates:
        say(f"  Found {label} candidate(s): {', '.join(candidates)}")
        default = current if current in candidates else candidates[0]
    else:
        default = current
    host = ask(f"{label} address (blank = don't use)", default)
    if host:
        if port_open(host, port):
            say(f"  OK: {host}:{port} answers.")
        else:
            say(f"  Warning: {host}:{port} didn't answer right now. That's fine if the")
            say("  node is asleep or off; the dashboard keeps retrying. Saving it anyway.")
    return host


# -- the wizard -------------------------------------------------------------

def main() -> int:
    say("LoRa Mesh Dashboard setup")
    say("=" * 26)
    say("Press Enter to accept the value in [brackets]. Ctrl+C quits without saving.\n")

    cur = load_env()

    found: dict[str, list[str]] = {k: [] for k in PORTS}
    net = local_subnet()
    if net and yes("Scan your local network for mesh nodes and an MQTT broker?"):
        found = scan(net)
    say()

    say("1) Meshtastic node (needs WiFi enabled on the node; TCP API port 4403)")
    meshtastic = pick("meshtastic", "Meshtastic node", cur.get("MESHTASTIC_HOST", ""), found["meshtastic"])
    say()

    say("2) MeshCore node (WiFi companion firmware; TCP port 5000)")
    say("   Note: it accepts one client at a time, so the phone app and the")
    say("   dashboard take turns (there's a 'Release to phone' button).")
    meshcore = pick("meshcore", "MeshCore node", cur.get("MESHCORE_HOST", ""), found["meshcore"])
    say()

    say("3) MQTT broker (optional). Used for the Meshtastic JSON uplink and for")
    say("   Home Assistant sensors/notifications. If the broker runs on this same")
    say("   computer in Docker, 'host.docker.internal' is usually right.")
    mqtt_default = cur.get("MQTT_HOST") or (found["mqtt"][0] if found["mqtt"] else "host.docker.internal")
    if found["mqtt"]:
        say(f"  Found broker candidate(s): {', '.join(found['mqtt'])}")
    mqtt_host = ask("MQTT broker address (blank = don't use)", mqtt_default)
    mqtt_port = ask("MQTT port", cur.get("MQTT_PORT", "1883")) if mqtt_host else "1883"
    mqtt_user = ask("MQTT username (blank = none)", cur.get("MQTT_USERNAME", "")) if mqtt_host else ""
    mqtt_pass = ask("MQTT password", cur.get("MQTT_PASSWORD", "")) if mqtt_user else ""
    say()

    say("4) Optional: your approximate location, used only by the 'prune far-away")
    say("   repeaters' tool when the node isn't advertising its own position.")
    lat = ask("Latitude (blank = skip)", cur.get("HOME_LAT", ""))
    lon = ask("Longitude", cur.get("HOME_LON", "")) if lat else ""
    say()

    port = ask("5) Web port for the dashboard", cur.get("DASHBOARD_PORT", "8090"))
    say()

    if not (meshtastic or meshcore or mqtt_host):
        say("Nothing to connect to; the dashboard would be empty. Run again when a node is on WiFi.")
        return 1

    lines = [
        "# Written by setup_wizard.py. Re-run it, or edit by hand.",
        f"MESHTASTIC_HOST={meshtastic}",
        f"MESHCORE_HOST={meshcore}",
        f"MQTT_HOST={mqtt_host}",
        f"MQTT_PORT={mqtt_port}",
        f"MQTT_USERNAME={mqtt_user}",
        f"MQTT_PASSWORD={mqtt_pass}",
        f"HOME_LAT={lat}",
        f"HOME_LON={lon}",
        f"DASHBOARD_PORT={port}",
    ]
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    say(f"Saved {ENV}")

    docker = shutil.which("docker")
    if not docker:
        say("\nDocker wasn't found. Install Docker Desktop (Windows/Mac) or Docker Engine")
        say("(Linux), then run:  docker compose up -d --build")
        return 0
    if yes("\nBuild and start the dashboard now with Docker?"):
        r = subprocess.run([docker, "compose", "up", "-d", "--build"], cwd=ROOT)
        if r.returncode != 0:
            say("\nDocker reported an error (above). Is Docker Desktop running?")
            return r.returncode
        say(f"\nDone. Open http://localhost:{port}")
        say("Sources show 'connecting' for a few seconds, then go green.")
    else:
        say("\nWhen ready:  docker compose up -d --build")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\nCancelled; nothing saved.")
        sys.exit(130)
