# MeshCore repeater locations

A compact, daily-updated list of MeshCore repeater and room server locations in and
around the Netherlands, for firmware and tools that need to place a path hop on the
map, such as a repeater geofence filter.

Published at <https://meshdevelop.github.io/meshcore-repeater-locations/>:

| File | Use |
| --- | --- |
| [`repeaters.bin`](https://meshdevelop.github.io/meshcore-repeater-locations/repeaters.bin) | Compact list for firmware (format below) |
| [`repeaters.csv`](https://meshdevelop.github.io/meshcore-repeater-locations/repeaters.csv) | The same entries, readable: prefix, coordinates, last seen |
| [`version.txt`](https://meshdevelop.github.io/meshcore-repeater-locations/version.txt) | One line, to check for a new list without downloading it |
| [`geo/<circle>/`](https://meshdevelop.github.io/meshcore-repeater-locations/) | CLI lines for geofence prefix lists (see below) |

## What is in the list

Taken from the public [MeshCore map](https://map.meshcore.io/) (`/api/v1/nodes`):

- repeaters and room servers (map types 2 and 3) with a valid public key and a location
- inside latitude 49.5–55.0, longitude 1.5–9.5 (the Netherlands plus about 150 km)
- on 869.618 MHz ± 0.05 (the NL preset), or with no frequency on the map
- seen by the map in the last 30 days; nodes without a date are left out
- one entry per public key, the most recently seen one

Locations are whatever the repeater owners advertise. Some are deliberately rough.

## Data source and licence

The data comes from the [MeshCore Map](https://map.meshcore.io/), which is licensed
under [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/).

Changes made to it here:

- only repeaters and room servers, in the box, on the NL frequency, seen in the last 30 days
- one entry per public key
- public keys shortened to their first 3 bytes; names and full keys are not published
- coordinates rounded to the steps of the file format (about 10–15 m)

The published list (`repeaters.bin`, `repeaters.csv`, `version.txt`) is likewise licensed
under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). When you reuse it, credit
the MeshCore Map as the original source.

This project is not affiliated with or endorsed by the MeshCore Map or its maintainers.
Repeater owners can ask the MeshCore Map to remove their node; a removal reaches this
list with the next daily build.

The code in this repository is licensed under the MIT licence (see [`LICENSE`](LICENSE)).

## Geofence prefix lists

Repeaters with the [meshdevelop geofence firmware](https://github.com/meshdevelop/meshcore-repeater-geofence)
that can't hold or download `repeaters.bin` (nRF52 boards such as the SenseCAP Solar, ESP32
builds without Wi-Fi) judge paths with a prefix list instead: the 3-byte prefixes of the
repeaters inside the geofence circle, entered by CLI. For each circle in
[`circles.json`](circles.json) (`{"<name>": [lat, lon, km]}`), every build publishes in
`geo/<name>/`:

| File | Use |
| --- | --- |
| `load.txt` | Initial load: `filter geo prefix clear`, then the `add` lines |
| `from-<crc>.txt` | Update for a repeater whose `filter geo prefix` reports `<crc>`: `remove` lines, then `add` lines; one per recent build (up to 30), and `from-00000000.txt` for an empty list |
| `history.json` | The prefix lists of the recent builds, read back by the next build to make the update files |
| `error.txt` | Only when more than 256 repeaters are inside the circle; then no command files are published |

A prefix ends in `:2` when a repeater outside the circle shares its first 2 bytes, `:3` when it
shares all 3. Each line holds up to 12 entries, so it fits a CLI command sent over LoRa, and
every file ends with `filter geo prefix`: its reply shows the count and CRC, which should match
the ones on the [index page](https://meshdevelop.github.io/meshcore-repeater-locations/). If
there is no update file for the repeater's CRC (too old, or the list was edited by hand), use
`load.txt`. Distances and the CRC are computed as the firmware computes them, from the
coordinates as stored in `repeaters.bin`. For a circle that isn't published,
`scripts/geo_prefix_cmds.py` in the firmware repository makes the lines from `repeaters.csv`.

The code is in [`scripts/geo_prefixes.py`](scripts/geo_prefixes.py). Moving a circle or changing
its radius starts a new history, so update files only cover builds with the same circle.

## Updates

A GitHub Action builds the list every day at 12:41 UTC and can be started by hand.
It publishes only when the content changed. It refuses to publish when the map API
fails or the list shrinks by more than 20% compared with the published one, so a map
glitch never empties the list; the previous list stays online.

## `repeaters.bin` format (version 1)

All integers little-endian.

Header, 32 bytes:

| Offset | Size | Field | Value |
| --- | --- | --- | --- |
| 0 | 4 | magic | `MCRL` |
| 4 | 1 | format | `1` |
| 5 | 1 | prefix_len | `3` |
| 6 | 2 | flags | `0` |
| 8 | 4 | generated | uint32, Unix time of the build |
| 12 | 4 | count | uint32, number of entries |
| 16 | 4 | lat_min | int32, microdegrees |
| 20 | 4 | lat_max | int32, microdegrees |
| 24 | 4 | lon_min | int32, microdegrees |
| 28 | 4 | lon_max | int32, microdegrees |

Then `count` entries of 7 bytes, sorted by prefix (then latitude, then longitude):

| Offset | Size | Field |
| --- | --- | --- |
| 0 | 3 | first 3 bytes of the public key |
| 3 | 2 | uint16 latitude: `lat_min + value × (lat_max − lat_min) / 65535` |
| 5 | 2 | uint16 longitude: `lon_min + value × (lon_max − lon_min) / 65535` |

Then a 4-byte trailer: the zlib CRC-32 of everything before it.

Several repeaters can share a prefix; their entries are adjacent. A 1- or 2-byte path
hash matches every entry whose prefix starts with it, so look up the range, not a
single entry. With the box above, one step is about 10 m north–south and 14 m
east–west.

`scripts/build_list.py` contains a reference decoder (`decode()`).

## `version.txt`

One line:

```
MCRL <format> <generated> <count> <file_crc32> <content_crc32>
```

`file_crc32` equals the trailer of `repeaters.bin`: a device that stored the list
compares it and downloads only when it differs. `content_crc32` covers the box and
the entries only, so it does not change with the build time.

## Development

```
python -m pytest -q
python scripts/build_list.py --out site            # fetch the map and build
python scripts/build_list.py --input nodes.json    # build from a saved API response
```

Only the Python standard library is needed to build; the tests use pytest.
