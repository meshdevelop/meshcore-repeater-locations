"""Tests for scripts/build_list.py, with sample nodes in the map API's format."""

import json
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import build_list as bl  # noqa: E402

NOW = 1_796_169_600  # fixed "now": 2026-12-02T00:00:00Z
RECENT = "2026-11-30T12:00:00Z"
OLD = "2026-09-01T12:00:00Z"
AMSTERDAM = (52.3676, 4.9041)
TEN_BOER = (53.2766, 6.6936)


def key(prefix: str, fill: str = "0") -> str:
    return (prefix + fill * 64)[:64]


def node(k, loc, *, type_=2, freq=869.618, updated=RECENT, name="Rptr", last_advert=None):
    n = {
        "public_key": k,
        "type": type_,
        "adv_name": name,
        "adv_lat": loc[0],
        "adv_lon": loc[1],
        "params": {"freq": freq},
    }
    if updated is not None:
        n["updated_date"] = updated
    if last_advert is not None:
        n["last_advert"] = last_advert
    return n


class TestSelect:
    def test_keeps_repeaters_and_room_servers(self):
        nodes = [
            node(key("aa"), AMSTERDAM, type_=2),
            node(key("bb"), AMSTERDAM, type_=3),
            node(key("cc"), AMSTERDAM, type_=1),  # companion
            node(key("dd"), AMSTERDAM, type_=4),  # sensor
        ]
        assert [n.public_key[:2] for n in bl.select_nodes(nodes, NOW)] == ["aa", "bb"]

    def test_rejects_bad_keys_and_locations(self):
        nodes = [
            node("short", AMSTERDAM),
            node("zz" * 32, AMSTERDAM),  # not hex
            node(key("a1"), (0, 0)),
            node(key("a2"), ("52", 4.9)),
            node(key("a3"), (True, 4.9)),
            node(key("a4"), TEN_BOER),
        ]
        assert [n.public_key[:2] for n in bl.select_nodes(nodes, NOW)] == ["a4"]

    def test_box(self):
        nodes = [
            node(key("01"), (49.4, 5.0)),  # south of the box
            node(key("02"), (55.1, 5.0)),  # north
            node(key("03"), (52.0, 1.4)),  # west
            node(key("04"), (52.0, 9.6)),  # east
            node(key("05"), (49.5, 1.5)),  # on the corner: inside
            node(key("06"), (51.05, 3.72)),  # Gent
            node(key("07"), (53.08, 8.80)),  # Bremen
        ]
        assert [n.public_key[:2] for n in bl.select_nodes(nodes, NOW)] == ["05", "06", "07"]

    def test_frequency(self):
        nodes = [
            node(key("01"), AMSTERDAM, freq=869.618),
            node(key("02"), AMSTERDAM, freq=869.65),  # within 0.05
            node(key("03"), AMSTERDAM, freq=868.1),
            node(key("04"), AMSTERDAM, freq=None),  # unknown: kept
            node(key("05"), AMSTERDAM, freq=0),
        ]
        assert [n.public_key[:2] for n in bl.select_nodes(nodes, NOW)] == ["01", "02", "04", "05"]

    def test_age(self):
        nodes = [
            node(key("01"), AMSTERDAM, updated=RECENT),
            node(key("02"), AMSTERDAM, updated=OLD),
            node(key("03"), AMSTERDAM, updated=None, last_advert=RECENT),
            node(key("04"), AMSTERDAM, updated=None),  # no date at all
            node(key("05"), AMSTERDAM, updated="not a date"),
        ]
        assert [n.public_key[:2] for n in bl.select_nodes(nodes, NOW)] == ["01", "03"]

    def test_duplicate_key_keeps_newest(self):
        k = key("ab")
        nodes = [
            node(k, AMSTERDAM, updated="2026-11-20T00:00:00Z", name="old"),
            node(k.upper(), TEN_BOER, updated="2026-11-29T00:00:00Z", name="new"),
            node(k, AMSTERDAM, updated="2026-11-25T00:00:00Z", name="mid"),
        ]
        selected = bl.select_nodes(nodes, NOW)
        assert len(selected) == 1
        assert selected[0].name == "new"
        assert selected[0].public_key == k


class TestEncoding:
    def test_round_trip_and_precision(self):
        nodes = bl.select_nodes(
            [node(key("abcdef"), AMSTERDAM), node(key("123456"), TEN_BOER), node(key("ffffff"), (49.5, 9.5))],
            NOW,
        )
        data = bl.encode(bl.make_entries(nodes), NOW)
        assert len(data) == bl.HEADER.size + 3 * 7 + 4
        decoded = bl.decode(data)
        assert decoded.generated == NOW
        assert decoded.box == bl.BOX
        by_prefix = {p: (lat, lon) for p, lat, lon in decoded.entries}
        for prefix, loc in [("abcdef", AMSTERDAM), ("123456", TEN_BOER), ("ffffff", (49.5, 9.5))]:
            lat, lon = by_prefix[prefix]
            # one quantisation step is under 10 m in latitude and 14 m in longitude
            assert abs(lat - loc[0]) < 0.0001
            assert abs(lon - loc[1]) < 0.00013

    def test_header_layout(self):
        data = bl.encode([], 1234)
        assert len(data) == 36
        magic, fmt, plen, flags, gen, count, la0, la1, lo0, lo1 = struct.unpack_from("<4sBBHIIiiii", data)
        assert (magic, fmt, plen, flags, gen, count) == (b"MCRL", 1, 3, 0, 1234, 0)
        assert (la0, la1, lo0, lo1) == (49_500_000, 55_000_000, 1_500_000, 9_500_000)

    def test_sorted_with_shared_prefixes(self):
        nodes = bl.select_nodes(
            [
                node(key("b13300", "1"), TEN_BOER),
                node(key("b13300", "2"), AMSTERDAM),
                node(key("0a0000"), AMSTERDAM),
            ],
            NOW,
        )
        decoded = bl.decode(bl.encode(bl.make_entries(nodes), NOW))
        assert [p for p, _, _ in decoded.entries] == ["0a0000", "b13300", "b13300"]
        # same prefix: ordered by latitude, Amsterdam before Ten Boer
        assert decoded.entries[1][1] < decoded.entries[2][1]

    def test_decode_rejects_damage(self):
        data = bytearray(bl.encode(bl.make_entries(bl.select_nodes([node(key("aa"), AMSTERDAM)], NOW)), NOW))
        broken = bytearray(data)
        broken[bl.HEADER.size] ^= 0xFF
        with pytest.raises(ValueError, match="checksum"):
            bl.decode(bytes(broken))
        with pytest.raises(ValueError):
            bl.decode(bytes(data[:-5]))
        with pytest.raises(ValueError, match="too short"):
            bl.decode(b"MCRL")

    def test_content_crc_ignores_build_time(self):
        entries = bl.make_entries(bl.select_nodes([node(key("aa"), AMSTERDAM)], NOW))
        assert bl.encode(entries, 1) != bl.encode(entries, 2)
        line1 = bl.version_line(bl.encode(entries, 1), entries, 1)
        line2 = bl.version_line(bl.encode(entries, 2), entries, 2)
        assert line1.split()[5] == line2.split()[5]
        assert line1.split()[4] != line2.split()[4]


class TestVersionAndSafety:
    def test_version_line_round_trip(self):
        entries = bl.make_entries(bl.select_nodes([node(key("aa"), AMSTERDAM), node(key("bb"), TEN_BOER)], NOW))
        data = bl.encode(entries, NOW)
        line = bl.version_line(data, entries, NOW)
        assert line.endswith("\n")
        parsed = bl.parse_version_line(line)
        assert parsed == bl.PublishedVersion(2, bl.content_crc(entries))

    @pytest.mark.parametrize("text", ["", "garbage", "MCRL 1 2 x y z", "MCRL 1 2 3 4"])
    def test_unreadable_version_line(self, text):
        assert bl.parse_version_line(text) is None

    def test_shrink_check(self):
        previous = bl.PublishedVersion(1000, 0)
        bl.check_shrink(800, previous)
        bl.check_shrink(5, None)
        with pytest.raises(ValueError, match="shrank"):
            bl.check_shrink(799, previous)
        with pytest.raises(ValueError, match="empty"):
            bl.check_shrink(0, None)


class TestBuild:
    def nodes(self):
        return [node(key("aa"), AMSTERDAM), node(key("bb"), TEN_BOER), node(key("cc"), (40.0, 5.0))]

    def test_writes_site(self, tmp_path):
        assert bl.build(self.nodes(), tmp_path, None, NOW) is True
        assert {p.name for p in tmp_path.iterdir()} == {"repeaters.bin", "repeaters.csv", "version.txt", "index.html"}
        assert len(bl.decode((tmp_path / "repeaters.bin").read_bytes()).entries) == 2
        rows = (tmp_path / "repeaters.csv").read_text().splitlines()
        assert rows[0] == "prefix,lat,lon,last_seen_utc"
        assert all(len(r.split(",")) == 4 for r in rows)
        assert "Rptr" not in (tmp_path / "repeaters.csv").read_text()
        index = (tmp_path / "index.html").read_text()
        assert "creativecommons.org/licenses/by/4.0" in index
        assert len(rows) == 3

    def test_unchanged_content(self, tmp_path):
        bl.build(self.nodes(), tmp_path / "a", None, NOW)
        published = bl.parse_version_line((tmp_path / "a" / "version.txt").read_text())
        assert bl.build(self.nodes(), tmp_path / "b", published, NOW + 3600) is False
        moved = self.nodes()
        moved[0]["adv_lat"] += 0.01
        assert bl.build(moved, tmp_path / "c", published, NOW + 3600) is True


    def test_main_refuses_big_shrink(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bl.time, "time", lambda: NOW)
        source = tmp_path / "nodes.json"
        source.write_text(json.dumps(self.nodes()))
        previous = tmp_path / "version.txt"
        previous.write_text("MCRL 1 0 100 00000000 00000000\n")
        out = tmp_path / "site"
        assert bl.main(["--input", str(source), "--out", str(out), "--previous", str(previous)]) == 1
        assert not out.exists()

    def test_main_reports_change(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bl.time, "time", lambda: NOW)
        source = tmp_path / "nodes.json"
        source.write_text(json.dumps(self.nodes()))
        gh = tmp_path / "gh_output"
        assert bl.main(["--input", str(source), "--out", str(tmp_path / "s1"), "--github-output", str(gh)]) == 0
        previous = tmp_path / "s1" / "version.txt"
        assert bl.main(
            ["--input", str(source), "--out", str(tmp_path / "s2"), "--previous", str(previous),
             "--previous-geo", str(tmp_path / "s1" / "geo"), "--github-output", str(gh)]
        ) == 0
        assert gh.read_text().splitlines() == ["changed=true", "changed=false"]
