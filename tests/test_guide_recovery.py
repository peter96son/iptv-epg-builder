import csv
import gzip
from datetime import datetime, timezone
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from src.guide_recovery import recover


@pytest.mark.parametrize("case", ["missing", "expired", "changed", "other", "fresh", "collision", "gap"])
def test_previous_schedule(tmp_path, case):
    now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)
    ch = SimpleNamespace(name="CPS USSR", group="USSR", tvg_id="Xcps-ussr")
    row = dict(playlist_name=ch.name, output_tvg_id=ch.tvg_id, source_id=ch.tvg_id,
               source="wrong" if case == "other" else "iptv-online-primary", confidence="100")
    with (tmp_path / "mapping.csv").open("w") as f:
        w = csv.DictWriter(f, fieldnames=row)
        w.writeheader()
        w.writerow(row)
    def show(start, stop):
        return f'<programme channel="{ch.tvg_id}" start="20261217{start}0000 +0000" stop="20261217{stop}0000 +0000"><title>Фильм</title></programme>'
    xml = show(17, 19)
    if case != "expired":
        xml += show(19, 21) + show(21, 23)
    (tmp_path / "epg.xml.gz").write_bytes(gzip.compress(f"<tv>{xml}</tv>".encode()))
    if case == "changed":
        row["source_id"] = "new"
    tv = ET.Element("tv")
    mappings = []
    if case in ("fresh", "gap"):
        mappings.append(dict(row, _channel_index=0))
        ET.SubElement(tv, "channel", id=ch.tvg_id)
        tv.append(ET.fromstring(show(20 if case == "fresh" else 21, 23)))
    channels = [ch, ch] if case == "collision" else [ch]
    result = recover(tmp_path, tv, channels, {ch.name: row}, {}, mappings, now)
    assert bool(result) == (case in ("missing", "gap"))
    if result:
        assert len(mappings) == len(tv.findall("channel")) == 1
        assert len(tv.findall("programme")) == 3
        assert mappings[0]["source"] == "iptv-online-primary"


def test_live_report_keeps_now_and_next_titles(tmp_path, monkeypatch):
    from src import epg_live_audit as audit
    monkeypatch.setattr(audit, "OUT", tmp_path)
    (tmp_path / "mapping.csv").write_text("playlist_name,output_tvg_id\nCPS USSR,cps-ussr\n")
    xml = """<tv>
    <programme channel="cps-ussr" start="20261217190000 +0000" stop="20261217210000 +0000"><title>Первый</title></programme>
    <programme channel="cps-ussr" start="20261217210000 +0000" stop="20261217230000 +0000"><title>Второй</title></programme>
    </tv>"""
    (tmp_path / "epg.xml.gz").write_bytes(gzip.compress(xml.encode()))
    result = audit.build(datetime(2026, 12, 17, 20, tzinfo=timezone.utc), strict=False)
    row = result["channels"][0]
    assert row["now"]["title"] == "Первый"
    assert row["next"]["title"] == "Второй"
