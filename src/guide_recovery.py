"""Reuse published programmes only in gaps of the same pinned schedule."""
import csv
import gzip
import xml.etree.ElementTree as ET
from collections import defaultdict, Counter
from datetime import timedelta

from .utils import parse_xmltv_datetime, is_real_tvg_id
from .region import region_for_group


def interval(p):
    start, end = (parse_xmltv_datetime(p.get(k, "")) for k in ("start", "stop"))
    if start and end and start < end:
        return start, end


def recover(output, tv, channels, pinned, fixes, mappings, now):
    previous = output / "mapping.csv"
    xml = output / "epg.xml.gz"
    if not previous.exists() or not xml.exists():
        return []
    occupied = defaultdict(list)
    current = set()
    for p in tv:
        if p.tag == "programme" and (span := interval(p)):
            cid = p.get("channel")
            occupied[cid].append(span)
            if span[0] <= now < span[1]:
                current.add(cid)

    with previous.open(encoding="utf-8-sig", newline="") as f:
        old = list(csv.DictReader(f))
    counts = Counter(r["output_tvg_id"] for r in old)
    by_id = {r["output_tvg_id"]: r for r in old}
    live = {r["_channel_index"]: r for r in mappings}
    owners = defaultdict(set)
    candidates = {}
    for i, ch in enumerate(channels):
        pin = pinned.get(ch.name)
        cid = fixes.get(ch.name) or (ch.tvg_id if is_real_tvg_id(ch.tvg_id)
                                      else (pin or {}).get("source_id"))
        owners[live[i]["output_tvg_id"] if i in live else cid].add(i)
        if not pin or cid in current or counts[cid] != 1:
            continue
        row = by_id[cid]
        if any(row[k] != pin[k] for k in ("playlist_name", "source", "source_id")):
            continue
        if ch.name.upper().startswith("CPS ") and row["source"] != "iptv-online-primary":
            continue
        candidates[cid] = i
    wanted = {cid for cid, i in candidates.items() if owners[cid] == {i}}
    if not wanted:
        return []
    schedules = defaultdict(list)
    with gzip.open(xml) as f:
        events = ET.iterparse(f, events=("start", "end"))
        _, root = next(events)
        for event, p in events:
            if event == "end" and p.tag in ("channel", "programme"):
                cid = p.get("channel")
                if cid in wanted and (p.findtext("title") or "").strip():
                    span = interval(p)
                    if span and span[1] > now - timedelta(days=7):
                        schedules[cid].append((span, p))
                root.clear()

    restored = []
    declared = {p.get("id") for p in tv if p.tag == "channel"}
    for cid, entries in schedules.items():
        i = candidates[cid]
        ch = channels[i]
        accepted = []
        for (a, b), p in sorted(entries, key=lambda item: item[0]):
            if accepted and a < accepted[-1][0]:
                continue
            if any(a < end and b > start for start, end in occupied[cid]):
                continue
            accepted.append((b, a, p))
        if not any(a <= now < b for b, a, _ in accepted):
            continue
        if cid not in declared:
            node = ET.SubElement(tv, "channel", id=cid)
            ET.SubElement(node, "display-name").text = ch.name
        if i not in live:
            row = dict(by_id[cid], playlist_tvg_id=ch.tvg_id, group=ch.group,
                       region=region_for_group(ch.group), _channel_index=i)
            mappings.append(row)
        else:
            row = live[i]
        row["method"] = "sticky-recovered"
        programmes = [p for _, _, p in accepted]
        tv.extend(programmes)
        restored.append((row, programmes))
    if restored:
        # Preserve chronological order for players reading XMLTV sequentially.
        ids = {row["output_tvg_id"] for row, _ in restored}
        other = []
        merged = []
        for node in tv:
            if node.tag == "programme" and node.get("channel") in ids:
                merged.append(node)
            else:
                other.append(node)
        merged.sort(key=lambda p: (p.get("channel"), parse_xmltv_datetime(p.get("start")) or now))
        tv[:] = other + merged
    return restored
