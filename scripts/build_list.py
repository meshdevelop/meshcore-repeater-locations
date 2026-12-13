#!/usr/bin/env python3
"""Build the MeshCore repeater location list from the public MeshCore map.

Fetches https://map.meshcore.io/api/v1/nodes, keeps the repeaters and room
servers in and around the Netherlands on the NL frequency that the map has
seen in the last 30 days, and writes:

- repeaters.bin  compact sorted list for repeater firmware (format below)
- repeaters.csv  the same entries, readable, for checking by hand (prefix,
                 coordinates, last seen; no names or full keys)
- version.txt    one line, so a device can tell whether the list changed
                 without downloading it
- index.html     a small landing page
- geo/<circle>/  CLI lines for geofence prefix lists (see geo_prefixes.py), for
                 the circles in circles.json

Only the Python standard library is used.

File format (version 1, all integers little-endian):

    header, 32 bytes
      0  4  magic          b"MCRL"
      4  1  format         1
      5  1  prefix_len     3 (bytes of public key per entry)
      6  2  flags          0
      8  4  generated      uint32, Unix time the list was built
     12  4  count          uint32, number of entries
     16  4  lat_min        int32, microdegrees
     20  4  lat_max        int32, microdegrees
     24  4  lon_min        int32, microdegrees
     28  4  lon_max        int32, microdegrees
    entries, count x 7 bytes, sorted by (prefix, lat, lon)
      0  3  prefix         first 3 bytes of the public key
      3  2  lat            uint16, lat_min + lat * (lat_max - lat_min) / 65535
      5  2  lon            uint16, lon_min + lon * (lon_max - lon_min) / 65535
    trailer, 4 bytes
      crc32                uint32, zlib CRC-32 of everything before it

Several entries can share a prefix (different repeaters whose keys start with
the same bytes); they are adjacent in the file.

version.txt holds one line:

    MCRL <format> <generated> <count> <file_crc32> <content_crc32>

``file_crc32`` is the trailer of repeaters.bin. ``content_crc32`` covers only
the entries (and the box), so it stays the same when the list did not change,
whatever the build time; the workflow uses it to skip publishing.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import struct
import sys
import time
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import geo_prefixes

MAP_NODES_URL = "https://map.meshcore.io/api/v1/nodes"
USER_AGENT = "meshcore-repeater-locations (+https://github.com/meshdevelop/meshcore-repeater-locations)"

MAGIC = b"MCRL"
FORMAT_VERSION = 1
PREFIX_LEN = 3
HEADER = struct.Struct("<4sBBHIIiiii")
ENTRY = struct.Struct("<3sHH")
TRAILER = struct.Struct("<I")
QMAX = 65535

# The Netherlands plus about 150 km. Latitude/longitude in degrees.
BOX = (49.5, 55.0, 1.5, 9.5)  # lat_min, lat_max, lon_min, lon_max

NL_FREQ_MHZ = 869.618
FREQ_TOLERANCE_MHZ = 0.05
FORWARDING_TYPES = {2, 3}  # repeater, room server
MAX_AGE_DAYS = 30
MIN_COUNT_RATIO = 0.8  # refuse to publish if the list shrinks by more than 20%
CIRCLES_FILE = Path(__file__).resolve().parent.parent / "circles.json"


@dataclass(frozen=True)
class Node:
    public_key: str  # 64 lowercase hex characters
    name: str
    lat: float
    lon: float
    updated: int  # Unix time the map last saw this node


@dataclass(frozen=True)
class Entry:
    prefix: bytes
    qlat: int
    qlon: int


def _parse_time(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _is_hex_key(key: Any) -> bool:
    if not isinstance(key, str) or len(key) != 64:
        return False
    try:
        bytes.fromhex(key)
    except ValueError:
        return False
    return True


def select_nodes(
    nodes: list[dict[str, Any]],
    now: int,
    box: tuple[float, float, float, float] = BOX,
    freq_mhz: float = NL_FREQ_MHZ,
    max_age_days: int = MAX_AGE_DAYS,
) -> list[Node]:
    """Repeaters and room servers in the box, on the frequency, seen recently.

    A node with no frequency on the map is kept (it may well be on ours).
    A node with no date is left out: its age can't be checked. When a key
    occurs more than once, the most recently seen entry wins.
    """
    lat_min, lat_max, lon_min, lon_max = box
    oldest = now - max_age_days * 86400
    chosen: dict[str, Node] = {}
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") not in FORWARDING_TYPES:
            continue
        key = node.get("public_key")
        if not _is_hex_key(key):
            continue
        lat, lon = node.get("adv_lat"), node.get("adv_lon")
        if isinstance(lat, bool) or isinstance(lon, bool):
            continue
        if not isinstance(lat, int | float) or not isinstance(lon, int | float):
            continue
        if lat == 0 and lon == 0:
            continue
        if not (lat_min <= lat <= lat_max and lon_min <= lon <= lon_max):
            continue
        freq = (node.get("params") or {}).get("freq")
        if isinstance(freq, int | float) and freq > 0 and abs(freq - freq_mhz) > FREQ_TOLERANCE_MHZ:
            continue
        updated = _parse_time(node.get("updated_date")) or _parse_time(node.get("last_advert"))
        if updated is None or updated < oldest:
            continue
        key = key.lower()
        name = node.get("adv_name")
        candidate = Node(key, name if isinstance(name, str) else "", float(lat), float(lon), updated)
        previous = chosen.get(key)
        if previous is None or candidate.updated > previous.updated:
            chosen[key] = candidate
    return sorted(chosen.values(), key=lambda n: (n.public_key, n.lat, n.lon))


def _micro(deg: float) -> int:
    return round(deg * 1_000_000)


def quantize(value: float, lo: float, hi: float) -> int:
    q = round((value - lo) / (hi - lo) * QMAX)
    return max(0, min(QMAX, q))


def dequantize(q: int, lo: float, hi: float) -> float:
    return lo + q * (hi - lo) / QMAX


def _box_degrees(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """The box as stored in the header (microdegrees), back in degrees."""
    return tuple(_micro(v) / 1_000_000 for v in box)  # type: ignore[return-value]


def make_entries(nodes: list[Node], box: tuple[float, float, float, float] = BOX) -> list[Entry]:
    lat_min, lat_max, lon_min, lon_max = _box_degrees(box)
    entries = [
        Entry(
            bytes.fromhex(n.public_key[: 2 * PREFIX_LEN]),
            quantize(n.lat, lat_min, lat_max),
            quantize(n.lon, lon_min, lon_max),
        )
        for n in nodes
    ]
    entries.sort(key=lambda e: (e.prefix, e.qlat, e.qlon))
    return entries


def _content_bytes(entries: list[Entry], box: tuple[float, float, float, float]) -> bytes:
    body = b"".join(ENTRY.pack(e.prefix, e.qlat, e.qlon) for e in entries)
    return struct.pack("<iiii", *(_micro(v) for v in box)) + body


def content_crc(entries: list[Entry], box: tuple[float, float, float, float] = BOX) -> int:
    return zlib.crc32(_content_bytes(entries, box)) & 0xFFFFFFFF


def encode(entries: list[Entry], generated: int, box: tuple[float, float, float, float] = BOX) -> bytes:
    lat_min, lat_max, lon_min, lon_max = (_micro(v) for v in box)
    header = HEADER.pack(
        MAGIC, FORMAT_VERSION, PREFIX_LEN, 0, generated, len(entries), lat_min, lat_max, lon_min, lon_max
    )
    body = b"".join(ENTRY.pack(e.prefix, e.qlat, e.qlon) for e in entries)
    data = header + body
    return data + TRAILER.pack(zlib.crc32(data) & 0xFFFFFFFF)


@dataclass(frozen=True)
class DecodedList:
    generated: int
    box: tuple[float, float, float, float]
    entries: list[tuple[str, float, float]]  # prefix hex, lat, lon


def decode(data: bytes) -> DecodedList:
    """Reference decoder; raises ValueError on anything malformed."""
    if len(data) < HEADER.size + TRAILER.size:
        raise ValueError("file too short")
    (crc,) = TRAILER.unpack_from(data, len(data) - TRAILER.size)
    if zlib.crc32(data[: -TRAILER.size]) & 0xFFFFFFFF != crc:
        raise ValueError("checksum mismatch")
    magic, fmt, prefix_len, _flags, generated, count, *box_micro = HEADER.unpack_from(data, 0)
    if magic != MAGIC:
        raise ValueError("not a repeater location list")
    if fmt != FORMAT_VERSION or prefix_len != PREFIX_LEN:
        raise ValueError(f"unsupported format {fmt} / prefix length {prefix_len}")
    if len(data) != HEADER.size + count * ENTRY.size + TRAILER.size:
        raise ValueError("length does not match entry count")
    lat_min, lat_max, lon_min, lon_max = (v / 1_000_000 for v in box_micro)
    entries = []
    previous = None
    for i in range(count):
        prefix, qlat, qlon = ENTRY.unpack_from(data, HEADER.size + i * ENTRY.size)
        if previous is not None and prefix < previous:
            raise ValueError("entries not sorted by prefix")
        previous = prefix
        entries.append(
            (prefix.hex(), dequantize(qlat, lat_min, lat_max), dequantize(qlon, lon_min, lon_max))
        )
    return DecodedList(generated, (lat_min, lat_max, lon_min, lon_max), entries)


def version_line(data: bytes, entries: list[Entry], generated: int, box=BOX) -> str:
    (file_crc,) = TRAILER.unpack_from(data, len(data) - TRAILER.size)
    return (
        f"MCRL {FORMAT_VERSION} {generated} {len(entries)} "
        f"{file_crc:08x} {content_crc(entries, box):08x}\n"
    )


@dataclass(frozen=True)
class PublishedVersion:
    count: int
    content_crc: int


def parse_version_line(text: str) -> PublishedVersion | None:
    """Count and content checksum of a published version.txt, or None if unreadable."""
    parts = text.split()
    if len(parts) != 6 or parts[0] != "MCRL":
        return None
    try:
        return PublishedVersion(int(parts[3]), int(parts[5], 16))
    except ValueError:
        return None


def check_shrink(new_count: int, previous: PublishedVersion | None, min_ratio: float = MIN_COUNT_RATIO) -> None:
    """Raise when the list shrank too much against the published one (a map glitch)."""
    if new_count == 0:
        raise ValueError("no repeaters selected; refusing to publish an empty list")
    if previous is not None and new_count < previous.count * min_ratio:
        raise ValueError(
            f"list shrank from {previous.count} to {new_count} entries "
            f"(more than {round((1 - min_ratio) * 100)}%); refusing to publish"
        )


def write_csv(path: Path, nodes: list[Node], box=BOX) -> None:
    """Prefix, coordinates as stored in repeaters.bin, and last-seen date.

    Names and full public keys are left out on purpose: the firmware doesn't
    need them, and the list should publish no more than it has to.
    """
    lat_min, lat_max, lon_min, lon_max = _box_degrees(box)
    rows = []
    for n in nodes:
        qlat, qlon = quantize(n.lat, lat_min, lat_max), quantize(n.lon, lon_min, lon_max)
        rows.append((n.public_key[: 2 * PREFIX_LEN], qlat, qlon, n.updated))
    rows.sort()
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["prefix", "lat", "lon", "last_seen_utc"])
        for prefix, qlat, qlon, updated in rows:
            lat = dequantize(qlat, lat_min, lat_max)
            lon = dequantize(qlon, lon_min, lon_max)
            seen = datetime.fromtimestamp(updated, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            writer.writerow([prefix, f"{lat:.5f}", f"{lon:.5f}", seen])


def _geo_index(summaries: list[geo_prefixes.Summary]) -> str:
    if not summaries:
        return ""
    items = []
    for s in summaries:
        c = s.circle
        name = html.escape(c.name)
        where = f"{c.km:g} km around {c.lat:.5f},{c.lon:.5f}"
        if s.error:
            items.append(f"<li>{name} ({where}): not published, {html.escape(s.error)}</li>")
            continue
        older = [x for x in s.updates_from if x not in ("00000000", s.crc)]
        updates = ", ".join(f"<a href=\"geo/{name}/from-{x}.txt\">{x}</a>" for x in reversed(older)) or "none yet"
        items.append(
            f"<li><b>{name}</b> ({where}): {s.count} prefixes, crc <code>{s.crc}</code>. "
            f"<a href=\"geo/{name}/load.txt\">load.txt</a> (initial load); "
            f"update from crc: {updates}</li>"
        )
    return (
        "<h2>Geofence prefix lists</h2>\n"
        "<p>For repeaters with the meshdevelop geofence firmware that judge with a prefix list "
        "(no Wi-Fi or not enough memory for repeaters.bin). Send the lines of a file as CLI commands. "
        "<code>filter geo prefix</code> shows the repeater's count and crc: with an empty list use "
        "<code>load.txt</code> (or <code>from-00000000.txt</code>), otherwise "
        "<code>from-&lt;crc&gt;.txt</code> for its crc, or <code>load.txt</code> if there is none. "
        "The last line of each file is <code>filter geo prefix</code>; its reply should show the crc below.</p>\n"
        "<ul>\n" + "\n".join(items) + "\n</ul>\n"
    )


def write_index(path: Path, count: int, generated: int, geo: list[geo_prefixes.Summary] | None = None) -> None:
    when = datetime.fromtimestamp(generated, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    path.write_text(
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<title>MeshCore repeater locations</title></head><body>\n"
        "<h1>MeshCore repeater locations</h1>\n"
        f"<p>{count} repeaters and room servers in and around the Netherlands, built {html.escape(when)}.</p>\n"
        "<ul>\n"
        "<li><a href=\"repeaters.bin\">repeaters.bin</a> (for repeater firmware)</li>\n"
        "<li><a href=\"repeaters.csv\">repeaters.csv</a> (readable)</li>\n"
        "<li><a href=\"version.txt\">version.txt</a></li>\n"
        "</ul>\n"
        + _geo_index(geo or [])
        + "<p>Data: <a href=\"https://map.meshcore.io/\">MeshCore Map</a>, licensed under "
        "<a href=\"https://creativecommons.org/licenses/by/4.0/\">CC BY 4.0</a>. "
        "Changed: only repeaters and room servers in a fixed area around the Netherlands on 869.618 MHz, "
        "seen in the last 30 days; public keys shortened to 3-byte prefixes and coordinates rounded. "
        "This list is published under CC BY 4.0 as well. "
        "Not affiliated with or endorsed by the MeshCore Map.</p>\n"
        "<p>Format and code (MIT): "
        "<a href=\"https://github.com/meshdevelop/meshcore-repeater-locations\">GitHub</a>.</p>\n"
        "</body></html>\n",
        encoding="utf-8",
    )


def fetch_nodes(url: str = MAP_NODES_URL, timeout: float = 120) -> list[dict[str, Any]]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, list):
        raise ValueError("map API did not return a list of nodes")
    return data


def build(
    nodes: list[dict[str, Any]],
    out_dir: Path,
    previous: PublishedVersion | None,
    now: int,
    circles: list[geo_prefixes.Circle] | None = None,
    previous_geo: Path | None = None,
) -> bool:
    """Write the site files to ``out_dir``. Returns True when the content changed,
    the list itself or one of the geofence prefix lists."""
    selected = select_nodes(nodes, now)
    check_shrink(len(selected), previous)
    entries = make_entries(selected)
    changed = previous is None or content_crc(entries) != previous.content_crc
    data = encode(entries, now)
    decode(data)  # self-check before anything is written
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "repeaters.bin").write_bytes(data)
    (out_dir / "version.txt").write_text(version_line(data, entries, now), encoding="ascii")
    write_csv(out_dir / "repeaters.csv", selected)
    points = decode(data).entries  # coordinates exactly as the firmware reads them
    summaries, geo_changed = geo_prefixes.build(points, circles or [], previous_geo, out_dir, now)
    write_index(out_dir / "index.html", len(entries), now, summaries)
    return changed or geo_changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=Path("site"), help="output directory")
    parser.add_argument("--input", type=Path, help="read nodes from this JSON file instead of the map API")
    parser.add_argument("--previous", type=Path, help="the currently published version.txt, if any")
    parser.add_argument("--circles", type=Path, default=CIRCLES_FILE, help="geofence circles (circles.json)")
    parser.add_argument("--previous-geo", type=Path,
                        help="directory with the published geo/<circle>/history.json files, if any")
    parser.add_argument("--github-output", type=Path, help="append changed=true|false here (GITHUB_OUTPUT)")
    args = parser.parse_args(argv)

    previous = None
    if args.previous and args.previous.is_file():
        previous = parse_version_line(args.previous.read_text(encoding="ascii", errors="replace"))

    nodes = json.loads(args.input.read_text(encoding="utf-8")) if args.input else fetch_nodes()
    try:
        circles = geo_prefixes.load_circles(args.circles) if args.circles.is_file() else []
        changed = build(nodes, args.out, previous, int(time.time()), circles, args.previous_geo)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    count = len(decode((args.out / "repeaters.bin").read_bytes()).entries)
    print(f"{len(nodes)} nodes on the map, {count} in the list, {'changed' if changed else 'unchanged'}")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
