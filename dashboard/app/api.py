from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import tempfile

from fastapi import (APIRouter, File, HTTPException, Request, UploadFile,
                     WebSocket, WebSocketDisconnect)
from fastapi.responses import Response
from pydantic import BaseModel, Field

log = logging.getLogger("api")
router = APIRouter()


class SendRequest(BaseModel):
    text: str = Field(min_length=1, max_length=200)


class MeshCoreSendRequest(BaseModel):
    to: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=200)


class PruneRequest(BaseModel):
    stale_days: float | None = Field(default=None, ge=1, le=3650)
    max_km: float | None = Field(default=None, ge=1, le=20000)
    apply: bool = False


class MeshCoreChannelSendRequest(BaseModel):
    idx: int = Field(ge=0, le=63)
    text: str = Field(min_length=1, max_length=200)


class MeshCoreChannelJoinRequest(BaseModel):
    name: str = Field(min_length=2, max_length=31, pattern=r"^#?[A-Za-z0-9_\-]+$")


class AdvertRequest(BaseModel):
    flood: bool = True


class RadioRequest(BaseModel):
    freq: float = Field(gt=400, lt=1000)
    bw: float = Field(gt=0, lt=1000)
    sf: int = Field(ge=5, le=12)
    cr: int = Field(ge=5, le=8)


@router.get("/api/status")
def status(request: Request):
    snap = request.app.state.dashboard.snapshot()
    return {"ok": True, "sources": snap["sources"], "reticulum": snap["reticulum"]}


@router.get("/api/nodes")
def nodes(request: Request):
    return request.app.state.dashboard.snapshot()["nodes"]


@router.get("/api/messages")
def messages(request: Request):
    return request.app.state.dashboard.snapshot()["messages"]


@router.get("/api/messages/all")
def all_messages(request: Request, limit: int = 50):
    """Received messages from every network (Meshtastic, MeshCore DMs and
    channels), oldest first, with sender names resolved where possible.
    Home Assistant reads ?limit=1 for its "last message" card."""
    snap = request.app.state.dashboard.snapshot()
    node_names = {n["id"]: n.get("name") or n.get("short_name")
                  for n in snap["nodes"] if n.get("id")}
    contacts = snap["meshcore"]["contacts"]

    def contact_name(prefix: str) -> str | None:
        # DMs carry only the sender's public-key prefix
        for c in contacts:
            key = c.get("public_key") or c.get("key") or ""
            if prefix and key.startswith(prefix):
                return c.get("name")
        return None

    def entry(m: dict, network: str, source: str, name: str | None) -> dict:
        return {
            "network": network,
            "source": source,
            "from": m.get("from"),
            "from_name": name or m.get("from") or "?",
            "text": m.get("text", ""),
            "time": m.get("time"),
            "direction": m.get("direction"),
        }

    out = [entry(m, "meshtastic", "Meshtastic", node_names.get(m.get("from")))
           for m in snap["messages"]]
    out += [entry(m, "meshcore", "MeshCore DM", contact_name(m.get("from", "")))
            for m in snap["meshcore"]["messages"]]
    out += [entry(m, "meshcore", f"MeshCore {m.get('channel') or 'channel'}", m.get("from"))
            for m in snap["meshcore"]["channel_messages"]]
    rx = sorted((m for m in out if m["direction"] == "rx"), key=lambda m: m["time"] or 0)
    return rx[-max(1, min(limit, 500)):]


@router.get("/api/messages/recent")
def recent_messages(request: Request, limit: int = 5):
    """Same as /api/messages/all, wrapped in an object: Home Assistant's REST
    sensor can only turn dict keys (not a bare list) into attributes."""
    return {"messages": all_messages(request, limit)}


@router.post("/api/send")
async def send(req: SendRequest, request: Request):
    source = request.app.state.meshtastic
    try:
        # sendText does blocking socket I/O; keep it off the event loop.
        await asyncio.to_thread(source.send_text, req.text)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        log.exception("send failed")
        raise HTTPException(status_code=502, detail=f"send failed: {exc}")
    return {"ok": True}


@router.post("/api/meshcore/send")
async def meshcore_send(req: MeshCoreSendRequest, request: Request):
    source = request.app.state.meshcore
    try:
        await source.send_text(req.to, req.text)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        log.exception("meshcore send failed")
        raise HTTPException(status_code=502, detail=f"send failed: {exc}")
    return {"ok": True}


@router.post("/api/meshcore/prune")
async def meshcore_prune(req: PruneRequest, request: Request):
    """Preview (apply=false) or apply a repeater-only contact prune."""
    try:
        res = await request.app.state.meshcore.prune_contacts(
            req.stale_days, req.max_km, req.apply)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        log.exception("meshcore prune failed")
        raise HTTPException(status_code=502, detail=f"prune failed: {exc}")
    return {"ok": True, **res}


@router.post("/api/meshcore/channel/send")
async def meshcore_channel_send(req: MeshCoreChannelSendRequest, request: Request):
    source = request.app.state.meshcore
    try:
        await source.send_channel(req.idx, req.text)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        log.exception("meshcore channel send failed")
        raise HTTPException(status_code=502, detail=f"send failed: {exc}")
    return {"ok": True}


@router.post("/api/meshcore/channel/{idx}/leave")
async def meshcore_channel_leave(idx: int, request: Request):
    source = request.app.state.meshcore
    try:
        await source.leave_channel(idx)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        log.exception("meshcore channel leave failed")
        raise HTTPException(status_code=502, detail=f"leave failed: {exc}")
    return {"ok": True}


@router.post("/api/meshcore/channel/join")
async def meshcore_channel_join(req: MeshCoreChannelJoinRequest, request: Request):
    """Add a public #hashtag channel to the node (or find it if already there)."""
    source = request.app.state.meshcore
    try:
        idx = await source.join_channel(req.name)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        log.exception("meshcore channel join failed")
        raise HTTPException(status_code=502, detail=f"join failed: {exc}")
    return {"ok": True, "idx": idx}


@router.post("/api/meshcore/pause")
async def meshcore_pause(request: Request):
    request.app.state.meshcore.pause()
    return {"ok": True, "paused": True}


@router.post("/api/meshcore/resume")
async def meshcore_resume(request: Request):
    request.app.state.meshcore.resume()
    return {"ok": True, "paused": False}


@router.post("/api/meshcore/advert")
async def meshcore_advert(req: AdvertRequest, request: Request):
    try:
        await request.app.state.meshcore.send_advert(req.flood)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"advert failed: {exc}")
    return {"ok": True}


@router.post("/api/meshcore/radio")
async def meshcore_radio(req: RadioRequest, request: Request):
    try:
        await request.app.state.meshcore.set_radio(req.freq, req.bw, req.sf, req.cr)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"set radio failed: {exc}")
    return {"ok": True}


class WifiHoldRequest(BaseModel):
    minutes: int = Field(60, ge=0, le=240)


@router.post("/api/meshcore/wifi_hold")
async def meshcore_wifi_hold(req: WifiHoldRequest, request: Request):
    """Board 2 power save: hold its WiFi on (0 releases). Queued until the
    board's next WiFi window if it's asleep."""
    mc = request.app.state.meshcore
    try:
        sent = await mc.hold_wifi(req.minutes)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"wifi hold failed: {exc}")
    return {"ok": True, "sent": sent, "pending_minutes": mc.pending_hold_mins,
            "reply": mc.last_hold_reply if sent else None}


@router.get("/api/meshcore/wifi_hold")
async def meshcore_wifi_hold_status(request: Request):
    mc = request.app.state.meshcore
    return {"pending_minutes": mc.pending_hold_mins, "last_reply": mc.last_hold_reply}


@router.post("/api/meshtastic/pause")
async def meshtastic_pause(request: Request):
    request.app.state.meshtastic.pause()
    return {"ok": True, "paused": True}


@router.post("/api/meshtastic/resume")
async def meshtastic_resume(request: Request):
    request.app.state.meshtastic.resume()
    return {"ok": True, "paused": False}


@router.get("/api/meshcore/contacts")
def meshcore_contacts(request: Request):
    """The durable contact log — every MeshCore contact ever seen, even ones
    later pruned off the node."""
    p = request.app.state.dashboard.persistence
    rows = p.load_contacts() if p is not None else []
    return {"count": len(rows), "contacts": rows}


@router.get("/api/meshcore/route")
def meshcore_route(request: Request, path: str, size: int = 1, sender: str | None = None):
    """Resolve a message's path (hex repeater-key prefixes, first hop first)
    to repeaters with locations, for drawing the route on the map."""
    from .routes import resolve_route
    path = path.strip().lower()
    if not (1 <= size <= 4) or not path or len(path) % (2 * size) or len(path) > 64 * 2 * size:
        raise HTTPException(status_code=400, detail="bad path")
    try:
        bytes.fromhex(path)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad path")
    p = request.app.state.dashboard.persistence
    contacts = p.load_contacts() if p is not None else []
    mc = getattr(request.app.state, "meshcore", None)
    home = getattr(mc, "home", None) if mc is not None else None
    return resolve_route(path, size, contacts, sender=sender, home=home)


@router.post("/api/meshcore/import")
async def meshcore_import(request: Request, file: UploadFile = File(...)):
    """Fold a MeshCore phone-app DB export into the dashboard's durable log."""
    from .phone_import import import_phone_db
    dash = request.app.state.dashboard
    if dash.persistence is None:
        raise HTTPException(status_code=503, detail="persistence not available")
    data = await file.read()
    if len(data) < 100 or data[:16] != b"SQLite format 3\x00":
        raise HTTPException(status_code=400, detail="not a SQLite database file")
    fd, tmp = tempfile.mkstemp(suffix=".db")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:
            counts = await asyncio.to_thread(import_phone_db, tmp, dash.persistence)
        except Exception as exc:
            log.exception("phone import failed")
            raise HTTPException(status_code=422, detail=f"import failed: {exc}")
        dash.reload_meshcore_history(dash.persistence)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return {"ok": True, **counts}


@router.get("/api/meshcore/contacts.csv")
def meshcore_contacts_csv(request: Request):
    p = request.app.state.dashboard.persistence
    rows = p.load_contacts() if p is not None else []
    cols = ["key", "name", "type", "first_seen", "last_seen", "last_advert", "lat", "lon"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([r.get(c) for c in cols])
    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=meshcore_contacts.csv"},
    )


@router.websocket("/ws")
async def ws(websocket: WebSocket):
    state = websocket.app.state.dashboard
    await websocket.accept()
    try:
        last_version = -1
        while True:
            snap = state.snapshot()
            if snap["version"] != last_version:
                last_version = snap["version"]
                await websocket.send_json(snap)
            # Wake on change, but also heartbeat so clients can detect
            # a dead backend even when nothing on the mesh is talking.
            try:
                await asyncio.wait_for(state.wait_for_change(), timeout=30)
            except asyncio.TimeoutError:
                last_version = -1  # force a resend as heartbeat
    except WebSocketDisconnect:
        pass
