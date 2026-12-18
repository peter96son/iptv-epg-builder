from __future__ import annotations
import csv
import gzip, json, os, shutil, time
import xml.etree.ElementTree as ET
import tempfile
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import load_sources, load_aliases, load_id_fixes, load_json
from .matcher import Matcher
from .playlist import PlaylistChannel, parse_m3u
from .reports import write_csv, write_status
from .utils import fetch_bytes, fetch_to_file, convert_xmltv_timestamp, is_real_tvg_id, xmltv_programme_is_usable
from .xmltv import XMLTVSource
from .state import load_json as load_state_json, save_json
from .playlist_diff import snapshot_channels, compare_snapshots
from .dashboard import build_markdown, build_html
from .research import build_unmatched_family_reports, build_russian_cis_unmatched_reports
from .region import region_for_group
from .channel_diagnostics import load_watchlist, build_channel_diagnostics
from .accuracy import load_accuracy_overrides, build_accuracy_audit
from .metadata_enrichment import enrich_metadata
from .metadata_backfill import backfill_tree

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"

def _feed_channel_id(source, binding_id):
    if binding_id in source.channels:
        return binding_id
    if source.name == "iptv-online-primary" and binding_id:
        # IPTV.online switched from X-prefixed IDs to bare IDs in December 2026.
        alternate = binding_id[1:] if binding_id.startswith("X") else "X" + binding_id
        if alternate in source.channels:
            return alternate
    return None


def _source_url(source: dict) -> str:
    return source.get("url") or source.get("xmltv") or source.get("epg_url") or ""

def _source_name(source: dict, index: int) -> str:
    return source.get("name") or source.get("id") or f"source-{index}"

def _group_allowed(channel_group: str, source: dict) -> bool:
    groups = source.get("groups") or source.get("group_scope") or []
    return not groups or channel_group in groups

# Only RU/EN groups get extra EPG. Provider EPG is still used for every channel.
FOREIGN_GROUPS = {
    'Литва', 'Латвия', 'Эстония', 'Германия', 'Израиль',
    'Италия', 'Испания', 'Польша', 'Грузия', 'Молдова',
    'Болгария', 'Чехия', 'Казахстан', 'Узбекистан',
    'BE & NL', 'SkyLink',
}

def _rescue_eligible(channel) -> bool:
    return channel.group.strip() not in FOREIGN_GROUPS

def _clone_channel(source_elem, out_id: str, display_name: str):
    elem = deepcopy(source_elem)
    elem.set("id", out_id)
    dn = ET.Element("display-name")
    dn.text = display_name
    elem.insert(0, dn)
    return elem


def _is_temporary_ocr_binding(row):
    source = (row.get("source") or "").strip().lower()
    source_id = (row.get("source_id") or "").strip().lower()
    output_id = (row.get("output_tvg_id") or "").strip().lower()
    return (
        source == "live-ocr"
        or source_id.startswith("xliveocr-")
        or output_id.startswith("xliveocr-")
    )


def _is_evidence_quarantined_binding(row):
    return (row.get("method") or "").strip().lower() == "evidence-quarantined"


def _append_schedule_targets(channels):
    """Add watched EPG-only channels absent from the source playlist.

    These rows carry no stream URL. Their IDs match the actual Worker playlist,
    so the guide can include custom channels even when the provider M3U omits
    them from the playlist used by the builder.
    """
    path = ROOT / "data" / "schedule_targets.csv"
    if not path.exists():
        return channels
    existing = {(ch.name or "").strip().casefold() for ch in channels}
    added = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            name = (row.get("playlist_name") or "").strip()
            tvg_id = (row.get("playlist_tvg_id") or "").strip()
            group = (row.get("group") or "").strip()
            if not name or not tvg_id or name.casefold() in existing:
                continue
            added.append(PlaylistChannel(name, tvg_id, name, group))
            existing.add(name.casefold())
    if added:
        print(f"[schedule-targets] added EPG-only channels={len(added)}", flush=True)
    return channels + added


def build():
    OUTPUT.mkdir(exist_ok=True)
    playlist_url = os.environ.get("PLAYLIST_URL", "").strip()
    if not playlist_url:
        raise SystemExit("PLAYLIST_URL GitHub secret is missing.")

    priorities = load_json("priorities.json")
    timezone_name = priorities.get("timezone", "America/Los_Angeles")
    timezone = ZoneInfo(timezone_name)
    sources = load_sources()
    matcher = Matcher(load_aliases())
    id_fixes = load_id_fixes()

    playlist_text = fetch_bytes(playlist_url, timeout=60).decode("utf-8", "replace")
    channels = parse_m3u(playlist_text)
    if not channels:
        raise SystemExit("Playlist is empty or could not be parsed.")

    previous_snapshot_path = OUTPUT / "playlist-snapshot.json"
    previous_snapshot = load_state_json(previous_snapshot_path, [])
    current_snapshot = snapshot_channels(channels)
    playlist_changes = compare_snapshots(previous_snapshot, current_snapshot) if previous_snapshot else {
        "added_count": len(channels),
        "removed_count": 0,
        "renamed_count": 0,
        "stream_url_changed_count": 0,
        "group_changed_count": 0,
        "added": current_snapshot,
        "removed": [],
        "renamed": [],
        "stream_url_changed": [],
        "group_changed": [],
    }

    # Playlist collapse protection.
    if previous_snapshot:
        previous_count = len(previous_snapshot)
        current_count = len(current_snapshot)
        collapse_threshold = 0.15
        if previous_count >= 100 and current_count < previous_count * (1 - collapse_threshold):
            raise SystemExit(
                f"SAFETY STOP: playlist collapsed from {previous_count} to {current_count} channels."
            )

    # Keep explicitly watched custom channels in the EPG even if they are
    # absent from PLAYLIST_URL. Snapshot only the real playlist above.
    channels = _append_schedule_targets(channels)

    # Previous published mapping is the persistent channel -> EPG binding.
    # Do not overwrite a binding merely because the feed is temporarily offline.
    pinned = {}
    evidence_quarantined = set()
    pinned_path = ROOT / "data" / "epg-bindings.csv"
    if pinned_path.exists():
        with pinned_path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                channel_name = (row.get("playlist_name") or "").strip()
                source_name = (row.get("source") or "").strip()
                source_id = (row.get("source_id") or "").strip()
                if channel_name and source_name and source_id:
                    if _is_evidence_quarantined_binding(row):
                        evidence_quarantined.add(channel_name)
                        continue
                    if not _is_temporary_ocr_binding(row):
                        pinned[channel_name] = row
    print(f"[sticky-epg] existing bindings={len(pinned)}", flush=True)
    unresolved = set(range(len(channels)))
    tv = ET.Element("tv", {"generator-info-name": "iptv-epg-builder"})
    emitted_channel_ids = set()
    mappings = []
    source_stats = []
    loaded_sources = []
    confidence_counts = defaultdict(int)
    baseline_matched = 0
    baseline_groups = defaultdict(int)
    final_groups = defaultdict(int)
    programme_count = 0
    programme_counts_by_output = defaultdict(int)
    usable_programme_counts_by_output = defaultdict(int)

    # v11.1: source failures must not consume the entire GitHub job.
    source_timeout_cap = max(5, int(os.environ.get("EPG_SOURCE_TIMEOUT_CAP", "45") or 45))
    source_retries_cap = max(1, int(os.environ.get("EPG_SOURCE_RETRIES_CAP", "2") or 2))
    source_deadline_seconds = max(60, int(os.environ.get("EPG_SOURCE_DEADLINE_SECONDS", "1200") or 1200))
    source_deadline = time.monotonic() + source_deadline_seconds

    for source_index, source_cfg in enumerate(sources):
        if time.monotonic() >= source_deadline:
            print(
                f"[sources] phase deadline reached after {source_deadline_seconds}s; "
                f"continuing with {len(loaded_sources)} loaded sources",
                flush=True,
            )
            source_stats.append({
                "source": "__source_phase__",
                "status": "deadline",
                "matched": 0,
                "error": f"source phase deadline {source_deadline_seconds}s reached",
            })
            break
        if source_cfg.get("enabled", True) is False:
            continue
        url = _source_url(source_cfg)
        if not url:
            continue
        name = _source_name(source_cfg, source_index)
        # Existing channels only consult their pinned source; new RU/EN
        # channels can still be discovered by the usual matcher.
        candidates = [
            i for i in unresolved
            if (name == "iptv-online-primary" or not channels[i].name.upper().startswith("CPS "))
            and (
                (
                    channels[i].name in pinned
                    and pinned[channels[i].name]["source"] == name
                )
                or (
                    channels[i].name not in pinned
                    and channels[i].name not in evidence_quarantined
                    and (source_index == 0 or _rescue_eligible(channels[i]))
                    and _group_allowed(channels[i].group, source_cfg)
                )
            )
        ]
        if not candidates:
            continue

        print(f"[{name}] downloading; candidates={len(candidates)}", flush=True)
        source_path = None
        owned_path = False
        try:
            shared_dir = os.environ.get('EPG_RECOVERY_SOURCE_CACHE', '').strip()
            persistent_path = None
            if source_cfg.get("cache_fallback"):
                persistent_path = ROOT / ".cache" / "epg" / f"{name}.bin"
            if persistent_path is None and shared_dir:
                persistent_path = Path(shared_dir) / f"{name}.bin"
            owned_path = persistent_path is None
            if owned_path:
                fd, temp_name = tempfile.mkstemp(prefix="epg-source-", suffix=".bin")
                os.close(fd)
                source_path = Path(temp_name)
            else:
                source_path = persistent_path
            remaining_source_time = max(1, source_deadline - time.monotonic())
            fetch_to_file(
                url,
                source_path,
                timeout=min(int(source_cfg.get("timeout", 180)), source_timeout_cap),
                retries=min(int(source_cfg.get("retries", 4)), source_retries_cap),
                cache_bust_on_retry=bool(source_cfg.get("cache_bust_on_retry", False)),
                stale_if_error_seconds=int(source_cfg.get("stale_if_error_seconds", 0)),
                deadline_seconds=remaining_source_time,
            )
            # Share exactly these bytes with the second pass; never re-download.
            if shared_dir and persistent_path is not None and Path(shared_dir).resolve() != persistent_path.parent.resolve():
                shared = Path(shared_dir)
                shared.mkdir(parents=True, exist_ok=True)
                temp_shared = shared / f".{name}.bin.tmp"
                shutil.copyfile(source_path, temp_shared)
                os.replace(temp_shared, shared / f'{name}.bin')
            source = XMLTVSource(name, source_path, owned_path=owned_path).index(deadline=source_deadline)
            loaded_sources.append((source_index, source_cfg, name, source))
        except Exception as exc:
            if owned_path and source_path is not None:
                try:
                    source_path.unlink()
                except OSError:
                    pass
            print(f"[{name}] FAILED: {exc}", flush=True)
            source_stats.append({"source": name, "status": "failed", "matched": 0, "error": str(exc)})
            continue

        matches = {}
        by_source_id = defaultdict(list)
        for i in candidates:
            saved = pinned.get(channels[i].name)
            if saved is not None:
                sid = _feed_channel_id(source, saved["source_id"])
                method = "sticky" if sid else "sticky-missing"
                try:
                    confidence = int(saved.get("confidence") or 90)
                except (ValueError, TypeError):
                    confidence = 90
            else:
                sid, method, confidence = matcher.match(channels[i], source, source_cfg, allow_family=False)
            if sid:
                # Keep the stable ID for the registry and binding audit. Read
                # programmes using the ID actually present in this XMLTV file.
                binding_id = saved["source_id"] if saved is not None else sid
                matches[i] = (binding_id, method, confidence)
                by_source_id[sid].append(i)

        if not matches:
            source_stats.append({"source": name, "status": "ok", "matched": 0})
            continue

        output_ids_for_source_id = defaultdict(list)
        for sid, indices in by_source_id.items():
            for i in indices:
                ch = channels[i]
                out_id = id_fixes.get(ch.name) or (ch.tvg_id if is_real_tvg_id(ch.tvg_id) else matches[i][0])
                if out_id not in output_ids_for_source_id[sid]:
                    output_ids_for_source_id[sid].append(out_id)
                if out_id not in emitted_channel_ids:
                    tv.append(_clone_channel(source.channels[sid], out_id, ch.name))
                    emitted_channel_ids.add(out_id)

        wanted_source_ids = set(output_ids_for_source_id)
        for programme in source.fresh_programmes(wanted_source_ids):
            sid = programme.get("channel", "")
            for out_id in output_ids_for_source_id.get(sid, []):
                p = deepcopy(programme)
                p.set("channel", out_id)
                for attr in ("start", "stop"):
                    if p.get(attr):
                        p.set(attr, convert_xmltv_timestamp(p.get(attr), timezone_name))
                programme_counts_by_output[out_id] += 1
                if xmltv_programme_is_usable(programme.get("start", ""), programme.get("stop", "")):
                    usable_programme_counts_by_output[out_id] += 1
                tv.append(p)
                programme_count += 1

        if source_index == 0:
            baseline_matched = len(matches)
            for i in matches:
                baseline_groups[channels[i].group] += 1

        source_confidences = []
        for i, (sid, method, confidence) in matches.items():
            ch = channels[i]
            output_tvg_id = id_fixes.get(ch.name) or (ch.tvg_id if is_real_tvg_id(ch.tvg_id) else sid)
            final_groups[ch.group] += 1
            mappings.append({
                "playlist_name": ch.name,
                "playlist_tvg_id": ch.tvg_id,
                "output_tvg_id": output_tvg_id,
                "group": ch.group,
                "region": region_for_group(ch.group),
                "source": name,
                "source_id": sid,
                "method": method,
                "confidence": confidence,
                "_channel_index": i,
            })
            confidence_counts[str(confidence)] += 1
            source_confidences.append(confidence)
            unresolved.discard(i)

        source_stats.append({
            "source": name, "status": "ok", "matched": len(matches),
            "avg_confidence": round(sum(source_confidences) / len(source_confidences), 1) if source_confidences else 0.0,
        })
        print(f"[{name}] matched={len(matches)} remaining={len(unresolved)}", flush=True)

    # v3.1 recovery: run regional family matching only AFTER every legacy
    # v2.1-compatible source has had its chance. This makes family matching
    # additive: it can recover an otherwise-unmatched channel but can never
    # steal it from a later exact ID/name/alias match.
    family_recovered_total = 0
    family_recovered_by_source = defaultdict(int)
    for source_index, source_cfg, name, source in loaded_sources:
        # Family matching is discovery-only; never reassign a pinned channel.
        candidates = [i for i in unresolved if channels[i].name not in pinned
                      and channels[i].name not in evidence_quarantined
                      and not channels[i].name.upper().startswith("CPS ")
                      and _rescue_eligible(channels[i])
                      and _group_allowed(channels[i].group, source_cfg)]
        if not candidates:
            continue

        matches = {}
        by_source_id = defaultdict(list)
        for i in candidates:
            sid, method, confidence = matcher.match_family(channels[i], source, source_cfg)
            if sid:
                matches[i] = (sid, method, confidence)
                by_source_id[sid].append(i)
        if not matches:
            continue

        # Determine output IDs and emit channel metadata for any genuinely new
        # XMLTV ID. Shared HD/SD variants may intentionally use an existing ID.
        output_ids_for_source_id = defaultdict(list)
        for sid, indices in by_source_id.items():
            for i in indices:
                ch = channels[i]
                out_id = id_fixes.get(ch.name) or (ch.tvg_id if is_real_tvg_id(ch.tvg_id) else sid)
                if out_id not in output_ids_for_source_id[sid]:
                    output_ids_for_source_id[sid].append(out_id)
                if out_id not in emitted_channel_ids:
                    tv.append(_clone_channel(source.channels[sid], out_id, ch.name))
                    emitted_channel_ids.add(out_id)

        # Only append schedule data for output IDs that do not already have a
        # usable schedule from a stronger legacy match.
        ids_needing_programmes = {
            sid: [out_id for out_id in out_ids if usable_programme_counts_by_output.get(out_id, 0) == 0]
            for sid, out_ids in output_ids_for_source_id.items()
        }
        wanted_source_ids = {sid for sid, out_ids in ids_needing_programmes.items() if out_ids}
        if wanted_source_ids:
            for programme in source.fresh_programmes(wanted_source_ids):
                sid = programme.get("channel", "")
                for out_id in ids_needing_programmes.get(sid, []):
                    p = deepcopy(programme)
                    p.set("channel", out_id)
                    for attr in ("start", "stop"):
                        if p.get(attr):
                            p.set(attr, convert_xmltv_timestamp(p.get(attr), timezone_name))
                    programme_counts_by_output[out_id] += 1
                    if xmltv_programme_is_usable(programme.get("start", ""), programme.get("stop", "")):
                        usable_programme_counts_by_output[out_id] += 1
                    tv.append(p)
                    programme_count += 1

        accepted = 0
        for i, (sid, method, confidence) in matches.items():
            ch = channels[i]
            output_tvg_id = id_fixes.get(ch.name) or (ch.tvg_id if is_real_tvg_id(ch.tvg_id) else sid)
            if usable_programme_counts_by_output.get(output_tvg_id, 0) <= 0:
                continue
            final_groups[ch.group] += 1
            mappings.append({
                "playlist_name": ch.name,
                "playlist_tvg_id": ch.tvg_id,
                "output_tvg_id": output_tvg_id,
                "group": ch.group,
                "region": region_for_group(ch.group),
                "source": name,
                "source_id": sid,
                "method": method,
                "confidence": confidence,
                "_channel_index": i,
            })
            confidence_counts[str(confidence)] += 1
            unresolved.discard(i)
            accepted += 1

        if accepted:
            family_recovered_total += accepted
            family_recovered_by_source[name] += accepted
            print(f"[{name}] family-recovered={accepted} remaining={len(unresolved)}", flush=True)

    if family_recovered_by_source:
        for stat in source_stats:
            recovered = family_recovered_by_source.get(stat.get("source", ""), 0)
            if recovered:
                stat["family_recovered"] = recovered
                stat["matched"] = int(stat.get("matched", 0)) + recovered

    from .guide_recovery import recover
    recovered_names = []
    for row, programmes in recover(OUTPUT, tv, channels, pinned, id_fixes, mappings, datetime.now(timezone)):
        idx = row["_channel_index"]
        if idx in unresolved:
            unresolved.remove(idx)
            final_groups[row["group"]] += 1
            confidence_counts[str(row["confidence"])] += 1
        cid = row["output_tvg_id"]
        emitted_channel_ids.add(cid)
        programme_count += len(programmes)
        programme_counts_by_output[cid] += len(programmes)
        usable_programme_counts_by_output[cid] += sum(
            xmltv_programme_is_usable(p.get("start"), p.get("stop")) for p in programmes
        )
        recovered_names.append(row["playlist_name"])
    print(f"[recovery] restored={len(recovered_names)}", flush=True)

    # v4.0 accuracy policy: do not invent schedules for channels without a
    # verified programme source. DITV and similar FAST/cinema channels remain
    # unmatched until a real schedule is found.

    # Accuracy gate runs before post-build validation.  A mapping can have
    # perfectly fresh programmes and still be wrong (wrong country/feed).
    source_cfg_by_name = {
        _source_name(cfg, idx): cfg for idx, cfg in enumerate(sources)
        if cfg.get("enabled", True) is not False
    }
    accuracy_overrides = load_accuracy_overrides()
    accuracy_rows, accuracy_quarantine, accuracy_counts = build_accuracy_audit(
        mappings, source_cfg_by_name, accuracy_overrides
    )
    quarantined_keys = {
        (r.get("playlist_name", ""), r.get("source", ""), r.get("source_id", ""))
        for r in accuracy_quarantine
    }
    if accuracy_quarantine:
        kept = []
        for row in mappings:
            key = (row.get("playlist_name", ""), row.get("source", ""), row.get("source_id", ""))
            if key not in quarantined_keys:
                kept.append(row)
                continue
            idx = row.get("_channel_index")
            if isinstance(idx, int):
                unresolved.add(idx)
                final_groups[channels[idx].group] -= 1
        mappings = kept
        print(f"[accuracy] quarantined={len(accuracy_quarantine)} remaining={len(unresolved)}", flush=True)

    # v1.9 post-build validation. A mapping is publishable only when the
    # final output ID actually received a current/upcoming programme. This is
    # intentionally independent of the matching method and catches cases where
    # a channel looked matched but a player would still show "No programme".
    postbuild_validation = []
    valid_mappings = []
    postbuild_gaps = []
    for row in mappings:
        out_id = row.get("output_tvg_id", "")
        programme_n = int(programme_counts_by_output.get(out_id, 0))
        usable_n = int(usable_programme_counts_by_output.get(out_id, 0))
        validated = programme_n > 0 and usable_n > 0
        audit = {
            "playlist_name": row.get("playlist_name", ""),
            "output_tvg_id": out_id,
            "group": row.get("group", ""),
            "region": row.get("region", ""),
            "source": row.get("source", ""),
            "source_id": row.get("source_id", ""),
            "method": row.get("method", ""),
            "confidence": row.get("confidence", 0),
            "programmes": programme_n,
            "usable_programmes": usable_n,
            "validated": validated,
        }
        postbuild_validation.append(audit)
        if validated:
            valid_mappings.append(row)
        else:
            idx = row.get("_channel_index")
            if isinstance(idx, int):
                unresolved.add(idx)
                final_groups[channels[idx].group] -= 1
            postbuild_gaps.append(audit)

    mappings = valid_mappings
    matched_total = len(channels) - len(unresolved)
    if programme_count == 0:
        raise SystemExit("SAFETY STOP: generated zero fresh programmes.")

    # v11.2.1: source matching/programme extraction is complete. Release raw
    # XMLTV payloads (including small < spill-threshold sources) before metadata
    # enrichment so they do not stay resident for the rest of the build.
    released_sources = 0
    for _src in loaded_sources:
        try:
            _src.release()
            released_sources += 1
        except Exception:
            pass
    print(f"[sources] released raw payloads for {released_sources} sources", flush=True)

    # v12.1: backfill and apply metadata on the current in-memory tree.
    backfill_budget=max(0,int(os.environ.get("BACKFILL_HTTP_BUDGET","5000") or 5000))
    if backfill_budget:
        print(f"[builder] in-memory backfill start; http-budget={backfill_budget}",flush=True)
        backfill_report=backfill_tree(tv,mappings,ROOT,OUTPUT,budget=backfill_budget)
    else:
        # Metadata backfill runs in its own workflow. Do not scan its queue
        # on every regular EPG update; apply cached metadata below instead.
        backfill_report={"http_spent":0,"remaining":None}
        print("[builder] metadata backfill skipped (separate workflow)",flush=True)
    print(
        f"[builder] in-memory backfill complete; http_spent={backfill_report.get('http_spent',0)}; "
        f"remaining={backfill_report.get('remaining',0)}",
        flush=True,
    )

    old_http=os.environ.get("METADATA_MAX_HTTP_REQUESTS")
    old_titles=os.environ.get("METADATA_MAX_TITLES")
    old_multi=os.environ.get("METADATA_MULTI_FALLBACK")
    try:
        os.environ["METADATA_MAX_HTTP_REQUESTS"]="0"
        os.environ["METADATA_MAX_TITLES"]="0"
        os.environ["METADATA_MULTI_FALLBACK"]="0"
        metadata_report=enrich_metadata(tv,mappings,ROOT,OUTPUT)
    finally:
        for k,v in (
            ("METADATA_MAX_HTTP_REQUESTS",old_http),
            ("METADATA_MAX_TITLES",old_titles),
            ("METADATA_MULTI_FALLBACK",old_multi),
        ):
            if v is None:
                os.environ.pop(k,None)
            else:
                os.environ[k]=v

    metadata_summary=metadata_report.get("summary",{})
    print(
        f"[builder] local metadata apply complete; enriched={metadata_summary.get('programmes_enriched',0)}; "
        f"sqlite_titles={metadata_summary.get('sqlite_title_entries',0)}",
        flush=True,
    )

    status_path = OUTPUT / "status.json"
    if status_path.exists():
        try:
            previous = json.loads(status_path.read_text(encoding="utf-8"))
            previous_programmes = int(previous.get("programmes", 0))
            max_drop = float(priorities.get("safety", {}).get("max_programme_drop_fraction", 0.40))
            if previous_programmes >= 1000 and programme_count < previous_programmes * (1 - max_drop):
                raise SystemExit(
                    f"SAFETY STOP: programme count fell from {previous_programmes} to {programme_count}."
                )
        except json.JSONDecodeError:
            pass

    tmp = OUTPUT / "epg.xml"
    ET.ElementTree(tv).write(tmp, encoding="utf-8", xml_declaration=True)
    with tmp.open("rb") as src, (OUTPUT / "epg.xml.gz").open("wb") as raw:
        with gzip.GzipFile(filename="epg.xml", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as dst:
            shutil.copyfileobj(src, dst)
    tmp.unlink()

    unmatched = [{
        "playlist_name": channels[i].name,
        "playlist_tvg_id": channels[i].tvg_id,
        "group": channels[i].group,
        "region": region_for_group(channels[i].group),
    } for i in sorted(unresolved)]

    family_report = build_unmatched_family_reports(unmatched, OUTPUT)
    russian_cis_report = build_russian_cis_unmatched_reports(unmatched, OUTPUT)
    unmatched_family_count = len(family_report.get("families", []))
    top_unmatched_families = [
        {
            "family": row.get("family"),
            "channels": row.get("channels", 0),
            "dummy_no_epg_ids": row.get("dummy_no_epg_ids", 0),
        }
        for row in family_report.get("families", [])[:20]
    ]

    added_by_group = {
        group: final_groups[group] - baseline_groups[group]
        for group in set(final_groups) | set(baseline_groups)
    }
    movie_groups = ["Кино", "Кино 4K", "Кинозалы", "Кинозалы UA"]
    movie_baseline = sum(baseline_groups[g] for g in movie_groups)
    movie_final = sum(final_groups[g] for g in movie_groups)

    group_coverage = {}
    playlist_group_totals = defaultdict(int)
    for ch in channels:
        playlist_group_totals[ch.group or "(без категории)"] += 1
    for group, total in sorted(playlist_group_totals.items()):
        base_n = baseline_groups[group]
        final_n = final_groups[group]
        group_coverage[group] = {
            "total": total,
            "baseline": base_n,
            "final": final_n,
            "added": final_n - base_n,
            "final_pct": round((final_n / total * 100), 1) if total else 0.0,
        }

    status = {
        "builder_version": "13.11",
        "generated_at": datetime.now(timezone).isoformat(),
        "timezone": timezone_name,
        "playlist_channels": len(channels),
        "baseline_matched_channels": baseline_matched,
        "final_matched_channels": matched_total,
        "added_by_fallback_channels": matched_total - baseline_matched,
        "unmatched_channels": len(unresolved),
        "postbuild_validated_channels": len(mappings),
        "postbuild_gap_channels": len(postbuild_gaps),
        "region_aware_matching": True,
        "regional_family_matching": True,
        "regional_family_matching_mode": "second-pass-only",
        "family_recovered_channels": family_recovered_total,
        "ditv_fallback_channels": 0,
        "ditv_fallback_mode": "disabled-real-epg-only",
        "accuracy_audit": {
            "mode": "quarantine-obvious-wrong-mappings",
            "audited_channels": len(accuracy_rows),
            "quarantined_channels": len(accuracy_quarantine),
            "status_counts": accuracy_counts,
        },
        "metadata_enrichment": metadata_summary,
        "confidence_counts": dict(sorted(confidence_counts.items(), key=lambda kv: -int(kv[0]))),
        "unmatched_family_count": unmatched_family_count,
        "russian_cis_unmatched_candidates": russian_cis_report.get("candidate_channels", 0),
        "russian_cis_unsafe_candidates": russian_cis_report.get("requires_manual_or_dedicated_epg", 0),
        "top_unmatched_families": top_unmatched_families,
        "recovered_from_previous": recovered_names,
        "programmes": programme_count,
        "sources": source_stats,
        "baseline_by_group": dict(baseline_groups),
        "final_by_group": dict(final_groups),
        "added_by_group": added_by_group,
        "group_totals": dict(playlist_group_totals),
        "group_coverage": group_coverage,
        "movie_priority": {
            "groups": movie_groups,
            "baseline": movie_baseline,
            "final": movie_final,
            "added": movie_final - movie_baseline,
        },
    }

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if repo:
        public_epg_url = f"https://raw.githubusercontent.com/{repo}/main/output/epg.xml.gz"
        public_mapping_url = f"https://raw.githubusercontent.com/{repo}/main/output/uhf-mapping.json"
    else:
        public_epg_url = os.environ.get(
            "PUBLIC_EPG_URL",
            "https://raw.githubusercontent.com/peter96son/iptv-epg-builder/main/output/epg.xml.gz",
        ).strip()
        public_mapping_url = ""

    # Publish only safe metadata. Never publish the provider M3U or stream URLs.
    uhf_mapping = {
        "generated_at": status.get("generated_at"),
        "epg_url": public_epg_url,
        "channels": {
            row["playlist_name"]: row["output_tvg_id"]
            for row in mappings
            if row.get("playlist_name") and row.get("output_tvg_id")
        },
    }
    save_json(OUTPUT / "uhf-mapping.json", uhf_mapping)

    # Delete a legacy public playlist created by v1.2/v1.3.
    legacy_public_playlist = OUTPUT / "playlist-uhf.m3u"
    if legacy_public_playlist.exists():
        legacy_public_playlist.unlink()

    status["uhf_delivery"] = {
        "mode": "cloudflare-worker",
        "epg_url": public_epg_url,
        "mapping_url": public_mapping_url,
        "public_playlist_published": False,
    }

    status["playlist_changes"] = {
        k: v for k, v in playlist_changes.items()
        if k.endswith("_count")
    }

    # Historical run summary.
    history_path = OUTPUT / "history.json"
    history = load_state_json(history_path, [])
    history.append({
        "generated_at": status.get("generated_at"),
        "playlist_channels": status.get("playlist_channels"),
        "baseline_matched_channels": status.get("baseline_matched_channels"),
        "final_matched_channels": status.get("final_matched_channels"),
        "added_by_fallback_channels": status.get("added_by_fallback_channels"),
        "unmatched_channels": status.get("unmatched_channels"),
        "programmes": status.get("programmes"),
        "sources": [
            {"source": s.get("source"), "status": s.get("status"), "matched": s.get("matched", 0)}
            for s in status.get("sources", [])
        ],
    })
    history = history[-180:]

    # Source cumulative ranking.
    source_totals = {}
    for run in history:
        for s in run.get("sources", []):
            name = s.get("source", "")
            if not name:
                continue
            row = source_totals.setdefault(name, {"runs": 0, "total_added": 0, "successful_runs": 0})
            row["runs"] += 1
            row["total_added"] += int(s.get("matched", 0) or 0)
            if s.get("status") == "ok":
                row["successful_runs"] += 1
    status["source_history_ranking"] = [
        {"source": name, **vals}
        for name, vals in sorted(source_totals.items(), key=lambda kv: -kv[1]["total_added"])
    ]

    # v11 metadata enrichment report. The SQLite database itself remains in
    # .cache and is never published in output/. No API secrets are written.
    save_json(OUTPUT / "metadata-enrichment.json", metadata_report)
    write_csv(OUTPUT / "metadata-enrichment.csv", metadata_report.get("rows", []),
              ["channel_id", "title", "year", "type", "status", "source", "imdb_id", "imdb_rating", "imdb_votes", "detail"])

    # v4.0 accuracy reports. These are intentionally separate from post-build
    # freshness validation: a channel may have fresh programmes from the wrong feed.
    save_json(OUTPUT / "accuracy-audit.json", {
        "generated_at": status.get("generated_at"),
        "audited_channels": len(accuracy_rows),
        "quarantined_channels": len(accuracy_quarantine),
        "status_counts": accuracy_counts,
        "channels": accuracy_rows,
    })
    write_csv(OUTPUT / "accuracy-audit.csv", accuracy_rows,
              ["playlist_name", "playlist_tvg_id", "output_tvg_id", "group", "region", "source", "source_id", "method", "confidence", "accuracy_status", "accuracy_reason", "evidence_url", "quarantine"])
    write_csv(OUTPUT / "accuracy-quarantine.csv", accuracy_quarantine,
              ["playlist_name", "playlist_tvg_id", "output_tvg_id", "group", "region", "source", "source_id", "method", "confidence", "accuracy_status", "accuracy_reason", "evidence_url", "quarantine"])

    # Persist post-build validation before dashboards.
    save_json(OUTPUT / "postbuild-validation.json", {
        "generated_at": status.get("generated_at"),
        "validated_channels": len(mappings),
        "gap_channels": len(postbuild_gaps),
        "channels": postbuild_validation,
    })
    write_csv(OUTPUT / "postbuild-validation.csv", postbuild_validation,
              ["playlist_name", "output_tvg_id", "group", "region", "source", "source_id", "method", "confidence", "programmes", "usable_programmes", "validated"])
    write_csv(OUTPUT / "postbuild-gaps.csv", postbuild_gaps,
              ["playlist_name", "output_tvg_id", "group", "region", "source", "source_id", "method", "confidence", "programmes", "usable_programmes", "validated"])

    # v2.1 targeted channel diagnostics. This makes player-visible EPG issues
    # inspectable without manually opening the compressed XMLTV file.
    watchlist = load_watchlist(ROOT / "data" / "channel-watchlist.json")
    channel_diagnostics = build_channel_diagnostics(
        tv, mappings, watchlist, OUTPUT / "channel-diagnostics.json",
        generated_at=status.get("generated_at", ""),
    )
    status["channel_diagnostics"] = {
        "watchlist_channels": channel_diagnostics.get("watchlist_channels", 0),
        "problem_channels": sum(
            1 for row in channel_diagnostics.get("channels", [])
            if row.get("status") != "ok"
        ),
    }

    # Remove internal bookkeeping before public diagnostics.
    for row in mappings:
        row.pop("_channel_index", None)

    # Persist diagnostics and dashboards.
    save_json(OUTPUT / "playlist-changes.json", playlist_changes)
    save_json(previous_snapshot_path, current_snapshot)
    save_json(history_path, history)
    (OUTPUT / "dashboard.md").write_text(build_markdown(status, playlist_changes, history), encoding="utf-8")
    (OUTPUT / "dashboard.html").write_text(build_html(status, playlist_changes, history), encoding="utf-8")

    write_status(status_path, status)
    # Persist newly discovered bindings without deleting existing ones.
    # A temporary source failure must never erase a verified binding.
    registry_path = ROOT / "data" / "epg-bindings.csv"
    binding_fields = [
        "playlist_name", "playlist_tvg_id", "output_tvg_id",
        "group", "region", "source", "source_id",
        "method", "confidence"
    ]

    existing_bindings = {}
    if registry_path.exists():
        with registry_path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                key = (row.get("playlist_name") or "").strip()
                if key and row.get("source") and row.get("source_id"):
                    if not _is_temporary_ocr_binding(row):
                        existing_bindings[key] = row

    added_bindings = 0
    for row in mappings:
        key = (row.get("playlist_name") or "").strip()
        if key and key not in existing_bindings:
            if _is_temporary_ocr_binding(row):
                continue
            existing_bindings[key] = row
            added_bindings += 1

    registry_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="",
        dir=registry_path.parent, delete=False
    ) as f:
        writer = csv.DictWriter(f, fieldnames=binding_fields)
        writer.writeheader()
        for row in existing_bindings.values():
            writer.writerow({k: row.get(k, "") for k in binding_fields})
        temporary_registry = f.name

    os.replace(temporary_registry, registry_path)
    print(
        f"[sticky-epg] retained={len(existing_bindings)} "
        f"new={added_bindings}",
        flush=True
    )

    write_csv(OUTPUT / "mapping.csv", mappings,
              ["playlist_name", "playlist_tvg_id", "output_tvg_id", "group", "region", "source", "source_id", "method", "confidence"])
    write_csv(OUTPUT / "unmatched.csv", unmatched,
              ["playlist_name", "playlist_tvg_id", "group", "region"])


    print(json.dumps(status, ensure_ascii=False, indent=2), flush=True)
    return status
