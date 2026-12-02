"""将自动波形对轨后的独立原 WAV 写入多机位同步 NLE 交付文件。

支持三类标准同步交换文件：
- Final Cut Pro / Resolve 标准 FCPXML 1.8（相对路径 `<asset>` + 挂在 `<mc-clip>` 下的负 lane `<asset-clip>`）
- 剪映专业版 / CapCut FCPXML 1.8（绝对 `file://` URL `<asset>` + `<spine>` 负 lane `<asset-clip>`）
- Premiere Pro FCP7 / xmeml v4（`<media><audio>` 下按轨打包的 `<track>` + `<clipitem>`）

所有写入均遵守帧边界、单轨不重叠和媒体根目录边界约束。
"""
from __future__ import annotations

import csv
import os
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote


def _inside_roots(path: Path, roots: Sequence[Path]) -> bool:
    resolved = path.resolve()
    return any(resolved.is_relative_to(Path(root).resolve()) for root in roots)


def _relative_fcpxml_url(target: Path, xml_dir: Path) -> str:
    rel = os.path.relpath(str(target.resolve()), str(xml_dir.resolve())).replace(os.sep, "/")
    return quote(rel, safe="/:@-._~")


def _absolute_file_url(target: Path) -> str:
    resolved = str(target.resolve()).replace(os.sep, "/")
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    return "file://" + quote(resolved, safe="/:@-._~")


def _premiere_pathurl(target: Path) -> str:
    resolved = str(target.resolve()).replace(os.sep, "/")
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    return "file://localhost" + quote(resolved, safe="/:@-._~")


def _read_fcpxml_timebase(root: ET.Element) -> tuple[int, int]:
    """从 FCPXML `<format frameDuration="T/Ds">` 读取 (frame_ticks, frame_den)。"""
    for fmt in root.iter("format"):
        fd = str(fmt.get("frameDuration", "") or "").strip()
        if fd.endswith("s") and "/" in fd:
            num_s, den_s = fd[:-1].split("/", 1)
            try:
                num, den = int(num_s), int(den_s)
                if num > 0 and den > 0:
                    return num, den
            except ValueError:
                continue
    return 1000, 25000


def _collect_valid_entries(
    *,
    alignment: dict[str, Any],
    local_paths: dict[str, Path],
    inventory: dict[str, Any],
    roots: Sequence[Path],
) -> list[dict[str, Any]]:
    if not isinstance(alignment, dict) or alignment.get("status") != "confirmed":
        return []
    inv_by_id = {
        str(row.get("media_id", "")): row
        for row in (inventory.get("candidates") or [])
        if isinstance(row, dict) and row.get("media_id")
    }
    entries: list[dict[str, Any]] = []
    for raw in alignment.get("placements") or []:
        if not isinstance(raw, dict):
            continue
        media_id = str(raw.get("media_id", "") or "")
        path = local_paths.get(media_id)
        if not path or not path.is_file() or not _inside_roots(path, roots):
            continue
        if path.suffix.lower() != ".wav":
            continue
        at = raw.get("at")
        source = raw.get("source", 0)
        frames = raw.get("frames")
        if (
            type(at) is not int
            or type(source) is not int
            or type(frames) is not int
            or at < 0
            or source < 0
            or frames <= 0
        ):
            continue
        meta = inv_by_id.get(media_id, {})
        sample_rate = int(meta.get("sample_rate") or 48000)
        channels = max(1, int(meta.get("channels") or 1))
        sample_count = int(meta.get("sample_count") or 0)
        entries.append(
            {
                "media_id": media_id,
                "name": str(raw.get("name") or path.name),
                "track": str(raw.get("track") or "原录音_1"),
                "path": path.resolve(),
                "at": at,
                "source": source,
                "frames": frames,
                "sample_rate": sample_rate,
                "channels": channels,
                "sample_count": sample_count,
            }
        )
    entries.sort(key=lambda item: (item["track"], item["at"], item["source"], item["media_id"]))
    return entries


def _assign_negative_lanes(entries: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    """把各条音频按设备轨名归组分配到 -1, -2, ... 负 lane，保持同设备始终在同一轨。"""
    track_order: list[str] = []
    by_track: dict[str, list[dict[str, Any]]] = {}
    for item in entries:
        tname = str(item.get("track") or "原录音_1")
        if tname not in by_track:
            track_order.append(tname)
            by_track[tname] = []
        by_track[tname].append(item)

    assigned: list[tuple[int, dict[str, Any]]] = []
    next_lane_num = 1
    for tname in track_order:
        sub_lanes: list[tuple[int, int]] = []  # (lane_num, end_frame)
        for item in sorted(by_track[tname], key=lambda row: (row["at"], row["frames"], row["media_id"])):
            placed_lane: int | None = None
            for idx, (lane_num, end_frame) in enumerate(sub_lanes):
                if item["at"] >= end_frame:
                    sub_lanes[idx] = (lane_num, item["at"] + item["frames"])
                    placed_lane = -lane_num
                    break
            if placed_lane is None:
                lane_num = next_lane_num
                next_lane_num += 1
                sub_lanes.append((lane_num, item["at"] + item["frames"]))
                placed_lane = -lane_num
            assigned.append((placed_lane, item))
    return assigned


def _asset_duration_frames(item: dict[str, Any], rate: Fraction) -> int:
    if item["sample_count"] > 0 and item["sample_rate"] > 0:
        total = Fraction(item["sample_count"], item["sample_rate"]) * rate
        frames = total.numerator // total.denominator
        if frames >= item["source"] + item["frames"]:
            return frames
    return item["source"] + item["frames"]


def _inject_fcpxml(
    xml_path: Path,
    entries: list[dict[str, Any]],
    *,
    absolute_urls: bool,
    attach_to_mc_clip: bool,
) -> bool:
    if not xml_path.is_file() or not entries:
        return False
    tree = ET.parse(xml_path)
    root = tree.getroot()
    resources = root.find("resources")
    if resources is None:
        return False
    frame_ticks, frame_den = _read_fcpxml_timebase(root)
    rate = Fraction(frame_den, frame_ticks)

    # 先清理同一路径历史注入的 rec_asset_ 节点，确保幂等
    for existing in list(resources.findall("asset")):
        if str(existing.get("id", "")).startswith("rec_asset_"):
            resources.remove(existing)

    # 找到挂载容器：FCP 标准版挂在 <sequence><spine><mc-clip> 下；剪映版直接放在 <spine>
    target_parent: ET.Element | None = None
    for project in root.iter("project"):
        seq = project.find("sequence")
        if seq is None:
            continue
        spine = seq.find("spine")
        if spine is None:
            continue
        if attach_to_mc_clip:
            mc = spine.find("mc-clip")
            target_parent = mc if mc is not None else spine
        else:
            target_parent = spine
        break
    if target_parent is None:
        return False

    for child in list(target_parent.findall("asset-clip")):
        if str(child.get("ref", "")).startswith("rec_asset_"):
            target_parent.remove(child)

    # 注册独立原 WAV asset（每个 media_id 一份）
    asset_ids: dict[str, str] = {}
    asset_insert_idx = len(list(resources))
    for idx, child in enumerate(list(resources)):
        if child.tag == "media":
            asset_insert_idx = idx
            break
    for item in entries:
        mid = item["media_id"]
        if mid in asset_ids:
            continue
        aid = f"rec_asset_{len(asset_ids)}"
        asset_ids[mid] = aid
        dur_frames = _asset_duration_frames(item, rate)
        src = (
            _absolute_file_url(item["path"])
            if absolute_urls
            else _relative_fcpxml_url(item["path"], xml_path.parent)
        )
        asset = ET.Element(
            "asset",
            {
                "id": aid,
                "name": Path(item["name"]).stem,
                "src": src,
                "duration": f"{dur_frames * frame_ticks}/{frame_den}s",
                "start": f"0/{frame_den}s",
                "hasVideo": "0",
                "hasAudio": "1",
                "audioSources": "1",
                "audioChannels": str(item["channels"]),
                "audioRate": str(item["sample_rate"]),
            },
        )
        resources.insert(asset_insert_idx, asset)
        asset_insert_idx += 1

    # 按设备轨打包后的负 lane 写入 <asset-clip>
    for lane, item in _assign_negative_lanes(entries):
        tname = str(item.get("track") or "")
        role_sub = tname if tname and not tname.startswith("原录音") else "Recorder"
        clip = ET.Element(
            "asset-clip",
            {
                "name": Path(item["name"]).stem,
                "ref": asset_ids[item["media_id"]],
                "lane": str(lane),
                "offset": f"{item['at'] * frame_ticks}/{frame_den}s",
                "duration": f"{item['frames'] * frame_ticks}/{frame_den}s",
                "start": f"{item['source'] * frame_ticks}/{frame_den}s",
                "tcFormat": "NDF",
                "audioRole": f"dialogue.{role_sub}",
            },
        )
        target_parent.append(clip)

    ET.indent(tree, space="  ")
    tree.write(xml_path, encoding="utf-8", xml_declaration=True)
    return True


def _inject_premiere_xml(xml_path: Path, entries: list[dict[str, Any]]) -> bool:
    if not xml_path.is_file() or not entries:
        return False
    tree = ET.parse(xml_path)
    root = tree.getroot()
    sequence = next(root.iter("sequence"), None)
    if sequence is None:
        return False
    media = sequence.find("media")
    audio = media.find("audio") if media is not None else None
    rate_el = sequence.find("rate")
    if audio is None or rate_el is None:
        return False

    tb_text = (rate_el.findtext("timebase") or "25").strip()
    ntsc_text = (rate_el.findtext("ntsc") or "FALSE").strip()
    rate = Fraction(tb_text) if "/" in tb_text else Fraction(int(tb_text), 1)

    # 清理之前注入的原录音轨，确保幂等
    for track in list(audio.findall("track")):
        first_item = track.find("clipitem")
        if first_item is not None and str(first_item.get("id", "")).startswith("rec_"):
            audio.remove(track)

    by_lane: dict[int, list[dict[str, Any]]] = {}
    for lane, item in _assign_negative_lanes(entries):
        by_lane.setdefault(lane, []).append(item)

    for lane in sorted(by_lane.keys(), reverse=True):
        track_el = ET.SubElement(audio, "track")
        for idx, item in enumerate(by_lane[lane]):
            start_fr = item["at"]
            end_fr = item["at"] + item["frames"]
            in_fr = item["source"]
            out_fr = item["source"] + item["frames"]
            dur_fr = _asset_duration_frames(item, rate)
            stem = Path(item["name"]).stem
            cid = f"rec_a_{abs(lane)}_{idx}_{start_fr}_{end_fr}"
            fid = f"rec_file_{item['media_id']}_{idx}"

            clip = ET.SubElement(track_el, "clipitem", {"id": cid})
            ET.SubElement(clip, "name").text = stem
            ET.SubElement(clip, "start").text = str(start_fr)
            ET.SubElement(clip, "end").text = str(end_fr)
            ET.SubElement(clip, "in").text = str(in_fr)
            ET.SubElement(clip, "out").text = str(out_fr)
            c_rate = ET.SubElement(clip, "rate")
            ET.SubElement(c_rate, "timebase").text = tb_text
            ET.SubElement(c_rate, "ntsc").text = ntsc_text
            ET.SubElement(clip, "enabled").text = "TRUE"

            file_el = ET.SubElement(clip, "file", {"id": fid})
            ET.SubElement(file_el, "name").text = item["name"]
            ET.SubElement(file_el, "pathurl").text = _premiere_pathurl(item["path"])
            f_rate = ET.SubElement(file_el, "rate")
            ET.SubElement(f_rate, "timebase").text = tb_text
            ET.SubElement(f_rate, "ntsc").text = ntsc_text
            ET.SubElement(file_el, "duration").text = str(dur_fr)
            f_media = ET.SubElement(file_el, "media")
            f_audio = ET.SubElement(f_media, "audio")
            sc = ET.SubElement(f_audio, "samplecharacteristics")
            ET.SubElement(sc, "depth").text = "24"
            ET.SubElement(sc, "samplerate").text = str(item["sample_rate"])
            ET.SubElement(sc, "channelcount").text = str(item["channels"])

    ET.indent(tree, space="  ")
    body = ET.tostring(root, encoding="unicode")
    xml_path.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + body + "\n", encoding="utf-8")
    return True


def embed_aligned_recordings_in_deliveries(
    *,
    fcpxml: Path | None,
    capcut_fcpxml: Path | None,
    premiere_xml: Path | None,
    alignment: dict[str, Any] | None,
    local_paths: dict[str, Path],
    inventory: dict[str, Any],
    roots: Sequence[Path],
) -> dict[str, Any]:
    """把自动对齐完成的原 WAV 轨道写入各 NLE 同步交换文件。"""
    entries = _collect_valid_entries(
        alignment=alignment or {},
        local_paths=local_paths,
        inventory=inventory,
        roots=roots,
    )
    if not entries:
        return {
            "fcpxml": False,
            "capcut_fcpxml": False,
            "premiere_xml": False,
            "placement_count": 0,
        }
    return {
        "fcpxml": _inject_fcpxml(fcpxml, entries, absolute_urls=False, attach_to_mc_clip=True) if fcpxml else False,
        "capcut_fcpxml": _inject_fcpxml(capcut_fcpxml, entries, absolute_urls=True, attach_to_mc_clip=False) if capcut_fcpxml else False,
        "premiere_xml": _inject_premiere_xml(premiere_xml, entries) if premiere_xml else False,
        "placement_count": len(entries),
    }


AUDIT_CSV_FILENAME = "录音复核.csv"


def _audit_status_and_note(
    *,
    placed: bool,
    ev: dict[str, Any],
    inv_row: dict[str, Any],
    name_by_id: dict[str, str],
) -> tuple[str, str, str]:
    """Return ``(category_key, chinese_status, chinese_note)`` for one recording."""
    wf = ev.get("waveform") if isinstance(ev.get("waveform"), dict) else {}
    basis = str(wf.get("alignment_basis") or ev.get("alignment_basis") or "")
    reason = str(ev.get("reason") or wf.get("reason") or "")
    inv_status = str(inv_row.get("status") or "")

    if placed:
        if basis == "rod_cross_mic_refined":
            peers = wf.get("cross_mic_peers") or []
            peer_txt = "/".join(str(p) for p in peers) if peers else "同期录音"
            return "cross_mic", "已跨麦波形互证", f"机内麦较弱，已与 {peer_txt} 同期原 WAV 波形互证锁定"
        if basis == "rod_split_chain_propagated":
            src_id = str(wf.get("split_chain_source_media_id") or "")
            src_name = name_by_id.get(src_id, "")
            note = f"连续分卷按采样时长从 {src_name} 接力锁定" if src_name else "连续分卷按相邻波形锁定卷采样时长接力定位"
            return "split_chain", "已按分卷时钟锁定", note
        if basis == "rod_clock_propagated":
            anchors = wf.get("rod_anchors")
            note = f"弱声/环境音，按同设备刚杆时钟模型补全（{anchors}锚点）" if anchors else "弱声/环境音，按同设备刚杆时钟模型补全"
            return "clock_propagated", "已按设备时钟补全", note
        cams = wf.get("cameras") or []
        cam_txt = "、".join(str(c) for c in cams) if cams else ""
        if basis == "rod_anchor_verified":
            note = f"刚杆锚点波形校验通过（机位 {cam_txt}）" if cam_txt else "刚杆锚点波形校验通过"
        elif basis == "rod_waveform_refined":
            note = f"刚杆窄窗波形精锁（机位 {cam_txt}）" if cam_txt else "刚杆窄窗波形精锁"
        else:
            note = f"波形校验通过（机位 {cam_txt}）" if cam_txt else "波形校验通过"
        return "waveform_verified", "已波形精锁", note

    if reason == "empty_audio_file" or inv_status == "invalid_or_empty_audio":
        return "empty_audio", "未上轨-空文件无采样", "物理文件 0 字节或仅含文件头，无有效音频采样"
    if reason == "unsupported_or_unreadable_audio" or inv_status == "unsupported_or_unreadable_audio":
        return "unreadable", "未上轨-文件无法读取", "音频文件损坏或格式不支持解码"
    if reason in {"outside_active_camera_coverage", "original_range_outside_master"} or basis in {
        "rod_outside_camera_coverage",
        "rod_split_chain_outside_camera",
    }:
        src_id = str(ev.get("split_chain_source_media_id") or wf.get("split_chain_source_media_id") or "")
        src_name = name_by_id.get(src_id, "")
        if basis == "rod_split_chain_outside_camera" and src_name:
            return "outside_camera", "未上轨-无机位画面", f"由连续分卷 {src_name} 确认全段无任何机位开机"
        if reason == "original_range_outside_master":
            return "outside_camera", "未上轨-无机位画面", "录制时段早于开拍或晚于收工，无对应机位画面"
        return "outside_camera", "未上轨-无机位画面", "该录音时段无任何机位开机画面，已自动跳过"
    if reason == "duration_channel_or_budget_unsupported":
        return "unresolved", "未上轨-时长或声道超限", "音频时长过短/超限或声道数不受支持"
    return "unresolved", "未上轨-波形证据不足", f"未达到自动上轨置信度（{reason or 'unverified'}）"


def write_recording_audit_csv(
    output_dir: Path,
    *,
    alignment: dict[str, Any] | None,
    inventory: dict[str, Any] | None,
    fps: float | None = None,
    filename: str = AUDIT_CSV_FILENAME,
) -> dict[str, Any] | None:
    """Write a human-readable ``录音复核.csv`` next to synced NLE deliverables (zero host paths)."""
    inv_rows = [
        row
        for row in ((inventory or {}).get("candidates") or [])
        if isinstance(row, dict) and row.get("media_id")
    ]
    placements = [
        row
        for row in ((alignment or {}).get("placements") or [])
        if isinstance(row, dict) and row.get("media_id")
    ]
    evidence_rows = [
        row
        for row in ((alignment or {}).get("evidence") or [])
        if isinstance(row, dict) and row.get("media_id")
    ]
    if not inv_rows and not placements and not evidence_rows:
        return None

    inv_by_id = {str(row["media_id"]): row for row in inv_rows}
    ev_by_id = {str(row["media_id"]): row for row in evidence_rows}
    placements_by_id: dict[str, list[dict[str, Any]]] = {}
    for p in placements:
        placements_by_id.setdefault(str(p["media_id"]), []).append(p)

    all_ids = sorted(set(inv_by_id) | set(ev_by_id) | set(placements_by_id))
    name_by_id: dict[str, str] = {}
    for mid in all_ids:
        inv_r = inv_by_id.get(mid, {})
        ev_r = ev_by_id.get(mid, {})
        pl_list = placements_by_id.get(mid) or []
        raw_name = (
            str(inv_r.get("name") or "")
            or str(ev_r.get("name") or "")
            or (str(pl_list[0].get("name") or "") if pl_list else "")
            or mid
        )
        name_by_id[mid] = Path(raw_name).name

    from ..recording_rigid_rod import infer_recording_device

    counts = {
        "total_files": 0,
        "placed_files": 0,
        "waveform_verified_files": 0,
        "cross_mic_files": 0,
        "split_chain_files": 0,
        "clock_propagated_files": 0,
        "outside_camera_files": 0,
        "empty_audio_files": 0,
        "unreadable_files": 0,
        "unresolved_files": 0,
    }
    csv_rows: list[dict[str, str]] = []
    for mid in all_ids:
        inv_r = inv_by_id.get(mid, {})
        ev_r = ev_by_id.get(mid, {})
        pl_list = placements_by_id.get(mid) or []
        wf = ev_r.get("waveform") if isinstance(ev_r.get("waveform"), dict) else {}
        fname = name_by_id[mid]
        track = (
            str(pl_list[0].get("track") or "")
            if pl_list
            else str(ev_r.get("device") or wf.get("device") or infer_recording_device(inv_r, Path(fname)) or "")
        )
        day = str(ev_r.get("day") or wf.get("day") or "")
        placed = bool(pl_list)
        cat, zh_status, zh_note = _audit_status_and_note(
            placed=placed, ev=ev_r, inv_row=inv_r, name_by_id=name_by_id
        )
        counts["total_files"] += 1
        if placed:
            counts["placed_files"] += 1
        counts[f"{cat}_files"] = counts.get(f"{cat}_files", 0) + 1

        sr = int(inv_r.get("sample_rate") or 0)
        sc = int(inv_r.get("sample_count") or 0)
        dur_str = f"{sc / sr:.2f}" if (sr > 0 and sc > 0) else ("0.00" if cat == "empty_audio" else "")

        first_at_s = ""
        if pl_list and fps and fps > 0:
            min_at = min(int(p.get("at", 0)) for p in pl_list)
            first_at_s = f"{min_at / fps:.2f}"

        conf_val = wf.get("confidence")
        conf_str = f"{float(conf_val):.1f}" if isinstance(conf_val, (int, float)) and float(conf_val) > 0 else ""
        res_ms = wf.get("rod_residual_ms")
        res_str = f"{float(res_ms):+.1f}" if isinstance(res_ms, (int, float)) else ""

        csv_rows.append(
            {
                "文件名": fname,
                "设备轨": track,
                "复核状态": zh_status,
                "拍摄日": day,
                "上轨段数": str(len(pl_list)),
                "首次入点(秒)": first_at_s,
                "录音时长(秒)": dur_str,
                "波形置信度": conf_str,
                "时钟残差(ms)": res_str,
                "说明": zh_note,
            }
        )

    csv_rows.sort(key=lambda r: (r["设备轨"], r["文件名"]))
    fieldnames = [
        "文件名",
        "设备轨",
        "复核状态",
        "拍摄日",
        "上轨段数",
        "首次入点(秒)",
        "录音时长(秒)",
        "波形置信度",
        "时钟残差(ms)",
        "说明",
    ]
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / filename
    tmp = output_dir / f".{filename}.tmp.{os.getpid()}"
    try:
        with tmp.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(csv_rows)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return {"filename": filename, **counts}


__all__ = [
    "AUDIT_CSV_FILENAME",
    "embed_aligned_recordings_in_deliveries",
    "write_recording_audit_csv",
]
