"""Turn a MeshCore message path into a chain of repeaters on the map.

A flood packet's path lists every repeater it passed through, first hop
first, but each one only as the first 1-4 bytes of its public key (usually
1 byte). With a few hundred repeaters logged, one-byte prefixes often match
several of them. We pick the chain of candidates that makes the shortest
plausible radio route from the sender (when we know where they are) to us,
and flag every hop where that was a choice rather than a certainty.
"""
from __future__ import annotations

import math
from typing import Any, Optional

# A LoRa hop much longer than this is very unlikely; past it, distance costs
# extra so the resolver prefers a chain of realistic hops.
_PLAUSIBLE_KM = 80.0
_LONG_HOP_PENALTY = 4.0


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = 6371.0
    p = math.pi / 180
    dla = (b[0] - a[0]) * p
    dlo = (b[1] - a[1]) * p
    h = (math.sin(dla / 2) ** 2
         + math.cos(a[0] * p) * math.cos(b[0] * p) * math.sin(dlo / 2) ** 2)
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def _cost(a: tuple[float, float], b: tuple[float, float]) -> float:
    d = haversine_km(a, b)
    return d + max(0.0, d - _PLAUSIBLE_KM) * _LONG_HOP_PENALTY


def _located(c: dict[str, Any]) -> Optional[tuple[float, float]]:
    lat, lon = c.get("lat"), c.get("lon")
    if lat is None or lon is None or (abs(lat) < 0.01 and abs(lon) < 0.01):
        return None
    return (float(lat), float(lon))


def split_path(path_hex: str, size: int) -> list[str]:
    step = 2 * size
    return [path_hex[i:i + step].lower() for i in range(0, len(path_hex), step)]


def resolve_route(path_hex: str, size: int, contacts: list[dict[str, Any]],
                  sender: Optional[str] = None,
                  home: Optional[tuple[float, float]] = None) -> dict[str, Any]:
    hashes = split_path(path_hex, size)
    repeaters = [c for c in contacts if c.get("type") == 2]

    # Sender location, by name (channel posts carry only the name).
    sender_info = None
    if sender:
        for c in contacts:
            if (c.get("name") or "").lower() == sender.lower() and _located(c):
                sender_info = {"name": c.get("name"), "lat": c["lat"], "lon": c["lon"]}
                break

    hops: list[dict[str, Any]] = []
    for h in hashes:
        # Only repeaters forward packets; fall back to any contact type for
        # older logs where a repeater's type wasn't recorded.
        cands = [c for c in repeaters if (c.get("key") or "").lower().startswith(h)]
        if not cands:
            cands = [c for c in contacts if (c.get("key") or "").lower().startswith(h)]
        hops.append({"hash": h, "all": cands,
                     "located": [c for c in cands if _located(c)]})

    # Viterbi over the hops that have located candidates: minimise total route
    # length from sender (if located) to home (if known).
    start = (sender_info["lat"], sender_info["lon"]) if sender_info else None
    idx = [i for i, hp in enumerate(hops) if hp["located"]]
    choice: dict[int, dict[str, Any]] = {}
    if idx:
        prev_cost: list[float] = []
        back: list[list[int]] = []
        first = hops[idx[0]]["located"]
        prev_cost = [(_cost(start, _located(c)) if start else 0.0) for c in first]
        back.append([-1] * len(first))
        for k in range(1, len(idx)):
            cur = hops[idx[k]]["located"]
            prv = hops[idx[k - 1]]["located"]
            costs, ptrs = [], []
            for c in cur:
                best, arg = math.inf, 0
                for j, p in enumerate(prv):
                    v = prev_cost[j] + _cost(_located(p), _located(c))
                    if v < best:
                        best, arg = v, j
                costs.append(best)
                ptrs.append(arg)
            prev_cost = costs
            back.append(ptrs)
        last = hops[idx[-1]]["located"]
        final = [prev_cost[j] + (_cost(_located(c), home) if home else 0.0)
                 for j, c in enumerate(last)]
        j = min(range(len(final)), key=final.__getitem__)
        for k in range(len(idx) - 1, -1, -1):
            choice[idx[k]] = hops[idx[k]]["located"][j]
            j = back[k][j]

    out_hops: list[dict[str, Any]] = []
    for i, hp in enumerate(hops):
        c = choice.get(i)
        if c is None and len(hp["all"]) == 1:
            c = hp["all"][0]
        entry: dict[str, Any] = {
            "hash": hp["hash"],
            "candidates": len(hp["all"]),
            # True when this hop was one of several matching repeaters.
            "guess": len(hp["all"]) > 1,
            "name": c.get("name") if c else None,
            "key": c.get("key") if c else None,
            "lat": None,
            "lon": None,
        }
        loc = _located(c) if c else None
        if loc:
            entry["lat"], entry["lon"] = loc
        if len(hp["all"]) > 1:
            entry["others"] = [x.get("name") for x in hp["all"] if x is not c][:6]
        out_hops.append(entry)

    # Leg distances between consecutive located points, sender -> ... -> home.
    pts: list[tuple[float, float]] = []
    if start:
        pts.append(start)
    pts += [(h["lat"], h["lon"]) for h in out_hops if h["lat"] is not None]
    if home:
        pts.append(home)
    total = sum(haversine_km(pts[i], pts[i + 1]) for i in range(len(pts) - 1))

    return {
        "hops": out_hops,
        "sender": sender_info,
        "home": {"lat": home[0], "lon": home[1]} if home else None,
        "total_km": round(total, 1) if len(pts) > 1 else None,
    }
