#!/usr/bin/env python3
"""Geofence prefix lists: CLI lines for repeaters without the full list.

Repeaters that can't hold or download repeaters.bin (nRF52 boards such as the
SenseCAP Solar, ESP32 builds without Wi-Fi) judge paths with a prefix list
instead: the 3-byte prefixes of the repeaters inside the geofence circle,
entered by CLI (`filter geo prefix add`, firmware meshdevelop/
meshcore-repeater-geofence). For every circle in circles.json, each build
publishes under geo/<name>/:

- load.txt          clear the list and add every prefix (an initial load)
- from-<crc>.txt    bring a repeater whose `filter geo prefix` reports <crc> up
                    to date: removes, then adds; one file per recent build, and
                    from-00000000.txt for an empty list
- history.json      the prefix lists of the last builds, which the next build
                    reads back from the site to make the from-<crc> files
- error.txt         only when the circle holds more than 256 repeaters; the
                    history is kept and no command files are published

A prefix gets a flag when a repeater outside the circle looks the same in a path:
  :2  an outside repeater shares its first 2 bytes (mixed on 2-byte paths)
  :3  an outside repeater shares all 3 bytes (mixed on 2- and 3-byte paths)

Every file ends with `filter geo prefix`, whose reply shows the count and CRC
to compare with the index page. Distances and the CRC are computed exactly as
the firmware does, from the coordinates as stored in repeaters.bin.

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import math
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_ENTRIES = 256      # GeoFencePrefix::MAX_ENTRIES
PER_LINE = 12          # entries per CLI line
MAX_LINE = 150         # a CLI command sent over LoRa must stay under ~150 characters
KEEP_BUILDS = 30       # distinct prefix lists kept in history.json
EARTH_RADIUS_KM = 6371.0
MIXED2, MIXED3 = 0x01, 0x02
HISTORY_FORMAT = 1
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


@dataclass(frozen=True)
class Circle:
    name: str
    lat: float
    lon: float
    km: float


@dataclass
class Summary:
    circle: Circle
    count: int = 0
    crc: str = ""
    updates_from: list[str] = field(default_factory=list)
    error: str = ""


class TooManyPrefixes(ValueError):
    pass


def load_circles(path: Path) -> list[Circle]:
    """circles.json: {"<name>": [lat, lon, km], ...}; names become directory names."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected an object of name: [lat, lon, km]")
    circles = []
    for name, value in data.items():
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError(f"{path}: bad circle name {name!r} (lowercase letters, digits, '-')")
        if not (isinstance(value, list) and len(value) == 3 and all(isinstance(v, int | float) for v in value)):
            raise ValueError(f"{path}: {name}: expected [lat, lon, km]")
        lat, lon, km_ = (float(v) for v in value)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < km_ <= 500):
            raise ValueError(f"{path}: {name}: out of range")
        circles.append(Circle(name, lat, lon, km_))
    return circles


def km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """GeoFence::distanceKm in the firmware, step for step."""
    rad = math.pi / 180.0
    d_lat = (lat2 - lat1) * rad
    d_lon = (lon2 - lon1) * rad
    a = (math.sin(d_lat / 2) ** 2
         + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(d_lon / 2) ** 2)
    return EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def prefix_entries(points: list[tuple[str, float, float]], circle: Circle) -> list[str]:
    """Sorted entries ("AABBCC", "AABBCC:2", "AABBCC:3") for the repeaters inside.

    points: (prefix hex, lat, lon), as decoded from repeaters.bin.
    """
    inside, outside = set(), set()
    for prefix, lat, lon in points:
        p = prefix.upper()
        (inside if km(circle.lat, circle.lon, lat, lon) <= circle.km else outside).add(p)
    if len(inside) > MAX_ENTRIES:
        raise TooManyPrefixes(
            f"{len(inside)} repeaters inside {circle.name}, more than {MAX_ENTRIES}: use a smaller radius")
    out2 = {p[:4] for p in outside}
    entries = []
    for p in sorted(inside):
        if p in outside:
            entries.append(p + ":3")
        elif p[:4] in out2:
            entries.append(p + ":2")
        else:
            entries.append(p)
    return entries


def _flags(entry: str) -> int:
    return {"": 0, ":2": MIXED2, ":3": MIXED3}[entry[6:]]


def crc(entries: list[str]) -> int:
    """GeoFencePrefix::List::crc(): CRC-32 over (prefix, flags) in order; 0 when empty."""
    c = 0
    for e in entries:
        c = zlib.crc32(bytes.fromhex(e[:6]) + bytes([_flags(e)]), c)
    return c & 0xFFFFFFFF


def _chunked(command: str, items: list[str]) -> list[str]:
    return [f"{command} {' '.join(items[i:i + PER_LINE])}" for i in range(0, len(items), PER_LINE)]


def load_lines(entries: list[str]) -> list[str]:
    return ["filter geo prefix clear", *_chunked("filter geo prefix add", entries), "filter geo prefix"]


def update_lines(old: list[str], new: list[str]) -> list[str]:
    """Removes first (so the list never passes 256 on the way), then new or re-flagged prefixes."""
    old_by_prefix = {e[:6]: e for e in old}
    new_prefixes = {e[:6] for e in new}
    removes = [p for p in sorted(old_by_prefix) if p not in new_prefixes]
    adds = [e for e in new if old_by_prefix.get(e[:6]) != e]
    return [*_chunked("filter geo prefix remove", removes), *_chunked("filter geo prefix add", adds),
            "filter geo prefix"]


def parse_history(text: str) -> dict[str, Any] | None:
    try:
        h = json.loads(text)
    except ValueError:
        return None
    if not isinstance(h, dict) or h.get("format") != HISTORY_FORMAT or not isinstance(h.get("builds"), list):
        return None
    for b in h["builds"]:
        if not (isinstance(b, dict) and isinstance(b.get("entries"), list) and isinstance(b.get("crc"), str)):
            return None
    return h


def read_history(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    return parse_history(path.read_text(encoding="utf-8", errors="replace"))


def _same_circle(h: dict[str, Any], circle: Circle) -> bool:
    return h.get("circle") == [circle.lat, circle.lon, circle.km]


def update_history(h: dict[str, Any] | None, circle: Circle, entries: list[str], generated: int) -> dict[str, Any]:
    """Adds this build's list when it differs from the last one; keeps KEEP_BUILDS.

    A circle that moved or changed radius starts a new history: lists for
    another circle can't be updated into this one.
    """
    if h is None or not _same_circle(h, circle):
        h = {"format": HISTORY_FORMAT, "circle": [circle.lat, circle.lon, circle.km], "builds": []}
    builds = list(h["builds"])
    this_crc = f"{crc(entries):08x}"
    if not builds or builds[-1]["crc"] != this_crc:
        builds.append({"generated": generated, "crc": this_crc, "entries": entries})
    return {**h, "builds": builds[-KEEP_BUILDS:]}


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def build(
    points: list[tuple[str, float, float]],
    circles: list[Circle],
    previous_dir: Path | None,
    out_dir: Path,
    generated: int,
) -> tuple[list[Summary], bool]:
    """Writes geo/<name>/ for each circle. Returns the summaries, and whether any
    circle's prefix list differs from the published one."""
    summaries, changed = [], False
    for circle in circles:
        d = out_dir / "geo" / circle.name
        d.mkdir(parents=True, exist_ok=True)
        previous = read_history(previous_dir / circle.name / "history.json" if previous_dir else None)
        summary = Summary(circle)
        try:
            entries = prefix_entries(points, circle)
        except TooManyPrefixes as exc:
            summary.error = str(exc)
            (d / "error.txt").write_text(str(exc) + "\n", encoding="utf-8")
            if previous is not None:  # carry it forward, so updates can resume later
                (d / "history.json").write_text(json.dumps(previous, separators=(",", ":")), encoding="utf-8")
            summaries.append(summary)
            continue

        history = update_history(previous, circle, entries, generated)
        if previous is None or previous.get("builds", [])[-1:] != history["builds"][-1:]:
            changed = True
        current = history["builds"][-1]
        _write_lines(d / "load.txt", load_lines(entries))
        olds = {"00000000": []}
        olds.update({b["crc"]: b["entries"] for b in history["builds"]})
        for old_crc, old_entries in olds.items():
            _write_lines(d / f"from-{old_crc}.txt", update_lines(old_entries, entries))
        (d / "history.json").write_text(json.dumps(history, separators=(",", ":")), encoding="utf-8")
        summary.count = len(entries)
        summary.crc = current["crc"]
        summary.updates_from = sorted(olds)
        summaries.append(summary)
    return summaries, changed
