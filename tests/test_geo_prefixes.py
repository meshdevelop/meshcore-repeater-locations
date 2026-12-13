"""Tests for scripts/geo_prefixes.py: the geofence prefix lists and their CLI lines."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import build_list as bl  # noqa: E402
import geo_prefixes as gp  # noqa: E402

AMS = gp.Circle("amsterdam-15", 52.37, 4.90, 15.0)
IN = (52.37, 4.90)        # the centre
IN2 = (52.40, 4.95)       # ~4.6 km away
OUT = (53.2766, 6.6936)   # Ten Boer, ~160 km away
NOW = 1_796_169_600


def points(*items):
    return [(p, lat, lon) for p, (lat, lon) in items]


class TestDistance:
    def test_matches_the_firmware(self):
        # GeoFence::distanceKm, Amsterdam to Ten Boer
        assert gp.km(52.37, 4.90, 53.2766, 6.6936) == pytest.approx(157.111516, abs=1e-6)
        assert gp.km(52.37, 4.90, 52.37, 4.90) == 0


class TestEntries:
    def test_inside_only_with_flags(self):
        pts = points(
            ("aa0101", IN), ("aa0202", IN2), ("aa0299", OUT),   # aa02 shared on 2 bytes
            ("bb0303", IN), ("bb0303", OUT),                     # bb0303 shared on 3 bytes
            ("cc0101", OUT),
        )
        assert gp.prefix_entries(pts, AMS) == ["AA0101", "AA0202:2", "BB0303:3"]

    def test_duplicate_inside_counts_once(self):
        assert gp.prefix_entries(points(("aa0101", IN), ("aa0101", IN2)), AMS) == ["AA0101"]

    def test_too_many(self):
        pts = [(f"{i:04x}00", *IN) for i in range(gp.MAX_ENTRIES + 1)]
        with pytest.raises(gp.TooManyPrefixes):
            gp.prefix_entries(pts, AMS)
        assert len(gp.prefix_entries(pts[:-1], AMS)) == gp.MAX_ENTRIES

    def test_crc_matches_the_firmware(self):
        # GeoFencePrefix::List::crc() for the same three entries
        assert gp.crc(["AA0101", "AA0202:2", "BB0303:3"]) == 0x16F40913
        assert gp.crc([]) == 0


class TestLines:
    def test_load(self):
        lines = gp.load_lines(["AA0101", "AA0202:2"])
        assert lines == [
            "filter geo prefix clear",
            "filter geo prefix add AA0101 AA0202:2",
            "filter geo prefix",
        ]

    def test_lines_fit_a_lora_command(self):
        entries = [f"{i:04X}00:3" for i in range(gp.MAX_ENTRIES)]
        lines = gp.load_lines(entries)
        assert len(lines) == 2 + (gp.MAX_ENTRIES + gp.PER_LINE - 1) // gp.PER_LINE
        assert max(len(l) for l in lines) < gp.MAX_LINE
        old = [f"{i:04X}01" for i in range(gp.MAX_ENTRIES)]
        assert max(len(l) for l in gp.update_lines(old, entries)) < gp.MAX_LINE

    def test_update(self):
        old = ["AA0101", "AA0202", "BB0303:3"]
        new = ["AA0101", "AA0202:2", "CC0404"]
        assert gp.update_lines(old, new) == [
            "filter geo prefix remove BB0303",
            "filter geo prefix add AA0202:2 CC0404",
            "filter geo prefix",
        ]

    def test_update_with_nothing_to_do(self):
        assert gp.update_lines(["AA0101"], ["AA0101"]) == ["filter geo prefix"]

    def test_update_from_empty_is_adds_only(self):
        assert gp.update_lines([], ["AA0101"]) == ["filter geo prefix add AA0101", "filter geo prefix"]


class TestHistory:
    def test_appends_only_a_change(self):
        h = gp.update_history(None, AMS, ["AA0101"], NOW)
        h = gp.update_history(h, AMS, ["AA0101"], NOW + 86400)
        assert len(h["builds"]) == 1
        h = gp.update_history(h, AMS, ["AA0101", "BB0202"], NOW + 2 * 86400)
        assert [b["entries"] for b in h["builds"]] == [["AA0101"], ["AA0101", "BB0202"]]
        assert h["builds"][-1]["crc"] == f"{gp.crc(['AA0101', 'BB0202']):08x}"

    def test_keeps_the_last_builds(self):
        h = None
        for i in range(gp.KEEP_BUILDS + 5):
            h = gp.update_history(h, AMS, [f"AA{i:04X}"], NOW + i)
        assert len(h["builds"]) == gp.KEEP_BUILDS
        assert h["builds"][-1]["entries"] == [f"AA{gp.KEEP_BUILDS + 4:04X}"]

    def test_a_moved_circle_starts_over(self):
        h = gp.update_history(None, AMS, ["AA0101"], NOW)
        moved = gp.Circle("amsterdam-15", 52.0, 4.90, 15.0)
        h = gp.update_history(h, moved, ["BB0101"], NOW + 1)
        assert [b["entries"] for b in h["builds"]] == [["BB0101"]]

    def test_unreadable_history_is_ignored(self):
        assert gp.read_history(Path("/nonexistent/history.json")) is None
        assert gp.parse_history("not json") is None
        assert gp.parse_history(json.dumps({"builds": "x"})) is None


class TestBuild:
    def test_writes_the_files(self, tmp_path):
        prev = tmp_path / "prev"
        old = gp.update_history(None, AMS, ["AA0101", "DD0101"], NOW - 86400)
        (prev / AMS.name).mkdir(parents=True)
        (prev / AMS.name / "history.json").write_text(json.dumps(old))

        out = tmp_path / "site"
        pts = points(("aa0101", IN), ("aa0202", IN2), ("cc0101", OUT))
        summaries, changed = gp.build(pts, [AMS], prev, out, NOW)
        assert changed
        d = out / "geo" / AMS.name
        assert (d / "load.txt").read_text().splitlines() == [
            "filter geo prefix clear", "filter geo prefix add AA0101 AA0202", "filter geo prefix"]
        old_crc = f"{gp.crc(['AA0101', 'DD0101']):08x}"
        new_crc = f"{gp.crc(['AA0101', 'AA0202']):08x}"
        assert (d / f"from-{old_crc}.txt").read_text().splitlines() == [
            "filter geo prefix remove DD0101", "filter geo prefix add AA0202", "filter geo prefix"]
        assert (d / f"from-{new_crc}.txt").read_text().splitlines() == ["filter geo prefix"]
        assert (d / "from-00000000.txt").read_text().splitlines()[0] == "filter geo prefix add AA0101 AA0202"
        assert json.loads((d / "history.json").read_text())["builds"][-1]["crc"] == new_crc
        assert summaries[0].count == 2 and summaries[0].crc == new_crc
        assert old_crc in summaries[0].updates_from

    def test_unchanged(self, tmp_path):
        pts = points(("aa0101", IN))
        prev = tmp_path / "prev"
        (prev / AMS.name).mkdir(parents=True)
        (prev / AMS.name / "history.json").write_text(json.dumps(gp.update_history(None, AMS, ["AA0101"], NOW)))
        _, changed = gp.build(pts, [AMS], prev, tmp_path / "site", NOW + 1)
        assert not changed

    def test_no_previous_history_counts_as_changed(self, tmp_path):
        _, changed = gp.build(points(("aa0101", IN)), [AMS], None, tmp_path / "site", NOW)
        assert changed

    def test_too_many_keeps_the_old_history(self, tmp_path):
        prev = tmp_path / "prev"
        (prev / AMS.name).mkdir(parents=True)
        old = gp.update_history(None, AMS, ["AA0101"], NOW - 86400)
        (prev / AMS.name / "history.json").write_text(json.dumps(old))
        pts = [(f"{i:04x}00", *IN) for i in range(gp.MAX_ENTRIES + 1)]
        summaries, changed = gp.build(pts, [AMS], prev, tmp_path / "site", NOW)
        d = tmp_path / "site" / "geo" / AMS.name
        assert not changed
        assert summaries[0].error
        assert "more than 256" in (d / "error.txt").read_text()
        assert json.loads((d / "history.json").read_text()) == old
        assert not (d / "load.txt").exists()


class TestCircles:
    def test_the_repository_file(self):
        circles = gp.load_circles(Path(__file__).resolve().parent.parent / "circles.json")
        assert circles == [gp.Circle("amsterdam-15", 52.37, 4.90, 15.0)]

    def test_bad_names_are_refused(self, tmp_path):
        f = tmp_path / "c.json"
        f.write_text(json.dumps({"../x": [52, 4, 15]}))
        with pytest.raises(ValueError):
            gp.load_circles(f)


class TestWithBuildList:
    def test_build_publishes_the_circles(self, tmp_path):
        nodes = [
            {"public_key": "aa0101" + "0" * 58, "type": 2, "adv_lat": IN[0], "adv_lon": IN[1],
             "params": {"freq": 869.618}, "updated_date": "2026-11-30T12:00:00Z"},
            {"public_key": "cc0101" + "0" * 58, "type": 2, "adv_lat": OUT[0], "adv_lon": OUT[1],
             "params": {"freq": 869.618}, "updated_date": "2026-11-30T12:00:00Z"},
        ]
        prev = bl.PublishedVersion(2, 0)
        changed = bl.build(nodes, tmp_path, prev, NOW, circles=[AMS], previous_geo=None)
        assert changed
        assert (tmp_path / "geo" / AMS.name / "load.txt").read_text().splitlines()[1] == "filter geo prefix add AA0101"
        assert "amsterdam-15" in (tmp_path / "index.html").read_text()
