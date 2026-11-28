from __future__ import annotations

import json
import struct
from pathlib import Path

import cv2
import numpy as np

from script_organizer.cast_album import CastAlbumStore
from script_organizer.face_quality import (
    compute_centered_portrait_crop,
    eye_open_score,
    face_frontal_score,
    face_image_metrics,
    face_observation_rank,
)
from script_organizer.identity_api_runtime import _portrait_asset
from script_organizer.identity_library import IdentityLibrary
from script_organizer.identity_role_inference import enrich_identity_rows
from script_organizer.workspace_db import WorkspaceDatabase


def _encode(vec: list[float]) -> bytes:
    return struct.pack("<" + "f" * len(vec), *vec)


def test_face_frontal_score_ranks_frontal_over_three_quarter_and_profile() -> None:
    bbox = [10.0, 10.0, 100.0, 100.0]
    frontal = [40.0, 45.0, 80.0, 45.0, 60.0, 68.0, 45.0, 86.0, 75.0, 86.0]
    three_quarter = [45.0, 45.0, 75.0, 45.0, 68.0, 68.0, 48.0, 86.0, 74.0, 86.0]
    profile = [50.0, 45.0, 62.0, 45.0, 72.0, 68.0, 52.0, 86.0, 66.0, 86.0]

    s_front = face_frontal_score(frontal, bbox)
    s_3q = face_frontal_score(three_quarter, bbox)
    s_prof = face_frontal_score(profile, bbox)

    assert s_front > s_3q > s_prof
    assert s_front > 0.80
    assert s_prof < 0.45

    # Head bowed down (like looking down at prop/floor): eye_in_box_y=0.483, nose_v=0.711
    head_down_box = [46.6, 35.5, 180.9, 183.1]
    head_down_lm = [100.0, 124.0, 174.0, 124.0, 137.0, 165.0, 112.0, 182.0, 162.0, 182.0]
    s_down = face_frontal_score(head_down_lm, head_down_box)
    assert s_front > s_down
    assert s_down < 0.72


def test_face_image_metrics_distinguishes_bw_blur_and_sharp_color() -> None:
    # Sharp color face-like pattern
    color = np.zeros((128, 128, 3), dtype=np.uint8)
    color[:, :] = (115, 145, 185)  # warm skin-like BGR
    cv2.circle(color, (44, 52), 8, (40, 40, 50), -1)
    cv2.circle(color, (84, 52), 8, (40, 40, 50), -1)
    cv2.rectangle(color, (48, 86), (80, 94), (60, 70, 150), -1)
    m_color = face_image_metrics(color)
    assert m_color["is_monochrome"] is False
    assert m_color["is_blurry"] is False

    # Monochrome B&W photo
    gray_val = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
    bw = cv2.cvtColor(gray_val, cv2.COLOR_GRAY2BGR)
    m_bw = face_image_metrics(bw)
    assert m_bw["is_monochrome"] is True
    assert m_bw["is_blurry"] is False

    # Heavily blurred face
    blur = cv2.GaussianBlur(color, (31, 31), 12.0)
    m_blur = face_image_metrics(blur)
    assert m_blur["is_blurry"] is True


def test_portrait_selection_prefers_crisp_frontal_over_high_conf_profile_or_blur(tmp_path: Path) -> None:
    db = WorkspaceDatabase("ws_q", path=tmp_path / "workspace.sqlite3")
    project_id = "proj_q"
    crop_profile = tmp_path / "profile.jpg"
    crop_blur = tmp_path / "blur.jpg"
    crop_front = tmp_path / "front.jpg"
    for p in (crop_profile, crop_blur, crop_front):
        p.write_bytes(b"\xff\xd8\xff\xe0test\xff\xd9")

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, created_at, updated_at) VALUES (?, 'demo', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        conn.execute(
            "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, 'g1', 0, 5, 5, '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_1', ?, 'face', '人物 1', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        # Higher confidence but profile
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o_prof', ?, 'g1', 'id_1', 'face', 'c1', 0, 1, 0.98, ?, '2026-11-28T00:00:00Z')",
            (project_id, json.dumps({"face_crop_path": str(crop_profile), "frontal_score": 0.25, "sharpness": 50.0, "is_blurry": False, "bbox": [50, 50, 80, 80]})),
        )
        # Blurry
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o_blur', ?, 'g1', 'id_1', 'face', 'c1', 1, 2, 0.97, ?, '2026-11-28T00:00:00Z')",
            (project_id, json.dumps({"face_crop_path": str(crop_blur), "frontal_score": 0.90, "sharpness": 4.0, "is_blurry": True, "bbox": [50, 50, 80, 80]})),
        )
        # Crisp frontal
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o_front', ?, 'g1', 'id_1', 'face', 'c1', 2, 3, 0.90, ?, '2026-11-28T00:00:00Z')",
            (project_id, json.dumps({"face_crop_path": str(crop_front), "frontal_score": 0.95, "sharpness": 60.0, "is_blurry": False, "bbox": [50, 50, 80, 80]})),
        )
        conn.commit()

    lib = IdentityLibrary(db, project_id, install_guard=False)
    row = lib.list("face")[0]
    assert row["example"]["face_crop_path"] == str(crop_front)

    import script_organizer.identity_api_runtime as api_runtime

    class _Proj:
        pass

    proj = _Proj()
    proj.project_id = project_id
    proj.workspace_id = "ws_q"
    orig_read = api_runtime._read_library
    api_runtime._read_library = lambda _p: lib
    try:
        p0, _ = _portrait_asset(proj, "id_1", sample_index=0)
        assert p0 == crop_front
    finally:
        api_runtime._read_library = orig_read


def test_role_inference_blocks_prop_photo_and_offscreen_dialogue_guesses(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    cfg_path = proj_dir / "project.toml"
    cfg_path.write_text("[project]\nname='demo'\n", encoding="utf-8")

    # 8 takes where 许长安 speaks
    segments = [{"segment_id": f"seg_{i}", "speaker": "许长安", "text": "台词"} for i in range(1, 9)]
    (output_dir / "script.json").write_text(json.dumps({"segments": segments}), encoding="utf-8")
    matches_groups = {
        f"g{i}": {"candidates": [{"script_segment_id": f"seg_{i}", "confidence": "exact_dialogue", "total_score": 0.92}]}
        for i in range(1, 9)
    }
    (output_dir / "matches.json").write_text(json.dumps({"groups": matches_groups}), encoding="utf-8")

    db = WorkspaceDatabase("ws_role", path=tmp_path / "workspace.sqlite3")
    project_id = "proj_role"
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'demo', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id, str(cfg_path)),
        )
        for i in range(1, 9):
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-11-28T00:00:00Z')",
                (project_id, f"g{i}"),
            )
        # id_lead: unconfirmed dominant face of 许长安 (appears in all 8 takes)
        # id_prop_bw: B&W prop photo appearing in 3 takes
        # id_offscreen: different person reaction shot appearing in 2 takes while 许长安 speaks
        for iid, lbl in (("id_lead", "人物 1"), ("id_prop_bw", "人物 2"), ("id_offscreen", "人物 3")):
            conn.execute(
                "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES (?, ?, 'face', ?, '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
                (iid, project_id, lbl),
            )
        for i in range(1, 9):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_lead', 'face', 'c1', 0, 1, 0.95, ?, ?, '2026-11-28T00:00:00Z')",
                (f"o_lead_{i}", project_id, f"g{i}", _encode([1.0, 0.0, 0.0, 0.0]), json.dumps({"is_monochrome": False, "is_blurry": False})),
            )
        for i in range(1, 4):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_prop_bw', 'face', 'c2', 0, 1, 0.90, ?, ?, '2026-11-28T00:00:00Z')",
                (f"o_bw_{i}", project_id, f"g{i}", _encode([0.0, 1.0, 0.0, 0.0]), json.dumps({"is_monochrome": True, "is_blurry": False})),
            )
        for i in range(1, 3):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_offscreen', 'face', 'c3', 0, 1, 0.92, ?, ?, '2026-11-28T00:00:00Z')",
                (f"o_off_{i}", project_id, f"g{i}", _encode([0.0, 0.0, 1.0, 0.0]), json.dumps({"is_monochrome": False, "is_blurry": False})),
            )
        conn.commit()

    lib = IdentityLibrary(db, project_id, install_guard=False)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}

    assert enriched["id_lead"]["suggested_role_name"] == "许长安"
    assert enriched["id_prop_bw"]["suggested_role_name"] == ""
    assert enriched["id_prop_bw"]["role_candidates"] == []
    assert enriched["id_offscreen"]["suggested_role_name"] == ""

    # Cast Album match still works even if matches.json is removed
    (output_dir / "matches.json").unlink()
    store = CastAlbumStore(db, project_id, output_dir)
    store.add_photo_from_bytes("许长安", b"\xff\xd8\xff\xe0xu\xff\xd9", precomputed_embedding=[1.0, 0.0, 0.0, 0.0])
    enriched_album = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}
    assert enriched_album["id_lead"]["suggested_role_name"] == "许长安"
    assert enriched_album["id_lead"]["suggested_role_source"] == "cast_album"


def test_auto_crop_metrics_demotes_blurry_jpeg_without_persisted_sharpness(tmp_path: Path) -> None:
    db = WorkspaceDatabase("ws_auto", path=tmp_path / "workspace.sqlite3")
    project_id = "proj_auto"

    sharp_img = np.zeros((128, 128, 3), dtype=np.uint8)
    sharp_img[:, :] = (115, 145, 185)
    cv2.circle(sharp_img, (44, 52), 8, (40, 40, 50), -1)
    cv2.circle(sharp_img, (84, 52), 8, (40, 40, 50), -1)
    cv2.rectangle(sharp_img, (48, 86), (80, 94), (60, 70, 150), -1)

    blur_img = cv2.GaussianBlur(sharp_img, (31, 31), 12.0)

    sharp_path = tmp_path / "sharp.jpg"
    blur_path = tmp_path / "blur.jpg"
    cv2.imwrite(str(sharp_path), sharp_img)
    cv2.imwrite(str(blur_path), blur_img)

    frontal_lm = [40.0, 45.0, 80.0, 45.0, 60.0, 68.0, 45.0, 86.0, 75.0, 86.0]
    bbox = [10.0, 10.0, 100.0, 100.0]

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, created_at, updated_at) VALUES (?, 'demo', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        conn.execute(
            "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, 'g1', 0, 5, 5, '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_auto', ?, 'face', '人物 1', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        # Blurry observation has HIGHER confidence and NO persisted sharpness/is_blurry
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o_b', ?, 'g1', 'id_auto', 'face', 'c1', 0, 1, 0.99, ?, '2026-11-28T00:00:00Z')",
            (project_id, json.dumps({"face_crop_path": str(blur_path), "bbox": bbox, "landmarks": frontal_lm})),
        )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o_s', ?, 'g1', 'id_auto', 'face', 'c1', 1, 2, 0.85, ?, '2026-11-28T00:00:00Z')",
            (project_id, json.dumps({"face_crop_path": str(sharp_path), "bbox": bbox, "landmarks": frontal_lm})),
        )
        conn.commit()

    lib = IdentityLibrary(db, project_id, install_guard=False)
    row = lib.list("face")[0]
    assert row["example"]["face_crop_path"] == str(sharp_path)

    import script_organizer.identity_api_runtime as api_runtime

    class _Proj:
        pass

    proj = _Proj()
    proj.project_id = project_id
    proj.workspace_id = "ws_auto"
    orig_read = api_runtime._read_library
    api_runtime._read_library = lambda _p: lib
    try:
        p0, _ = _portrait_asset(proj, "id_auto", sample_index=0)
        assert p0 == sharp_path
    finally:
        api_runtime._read_library = orig_read


def test_confirmed_face_visual_propagation_and_idf_lift_dialogue(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj_idf"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    cfg_path = proj_dir / "project.toml"
    cfg_path.write_text("[project]\nname='demo'\n", encoding="utf-8")

    # 12 takes: 许长安 speaks in all 12; 王婶 speaks in takes g9..g12 alongside 许长安
    segments = []
    matches_groups = {}
    for i in range(1, 13):
        seg_xu = f"seg_xu_{i}"
        segments.append({"segment_id": seg_xu, "speaker": "许长安", "text": "台词"})
        cands = [{"script_segment_id": seg_xu, "confidence": "exact_dialogue", "total_score": 0.90}]
        if i >= 9:
            seg_wang = f"seg_wang_{i}"
            segments.append({"segment_id": seg_wang, "speaker": "王婶", "text": "回话"})
            cands.append({"script_segment_id": seg_wang, "confidence": "exact_dialogue", "total_score": 0.88})
        matches_groups[f"g{i}"] = {"candidates": cands}

    (output_dir / "script.json").write_text(json.dumps({"segments": segments}), encoding="utf-8")
    (output_dir / "matches.json").write_text(json.dumps({"groups": matches_groups}), encoding="utf-8")

    db = WorkspaceDatabase("ws_idf", path=tmp_path / "workspace.sqlite3")
    project_id = "proj_idf"
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'demo', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id, str(cfg_path)),
        )
        for i in range(1, 13):
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-11-28T00:00:00Z')",
                (project_id, f"g{i}"),
            )
        # id_xu_confirmed: confirmed 许长安
        # id_xu_angle2: unconfirmed cluster visually similar to 许长安 (cos=0.60)
        # id_wangshen: appears only in g9..g12 (2-person takes with 许长安)
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_xu_confirmed', ?, 'face', '许长安', '许长安', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id, json.dumps({"human_confirmed": True})),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_xu_angle2', ?, 'face', '人物 2', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_wangshen', ?, 'face', '人物 3', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (project_id,),
        )
        for i in range(1, 13):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_xu_confirmed', 'face', 'c1', 0, 1, 0.95, ?, ?, '2026-11-28T00:00:00Z')",
                (f"o_xc_{i}", project_id, f"g{i}", _encode([1.0, 0.0, 0.0, 0.0]), json.dumps({"is_monochrome": False, "is_blurry": False})),
            )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('o_xa2', ?, 'g1', 'id_xu_angle2', 'face', 'c2', 0, 1, 0.92, ?, ?, '2026-11-28T00:00:00Z')",
            (project_id, _encode([0.60, 0.80, 0.0, 0.0]), json.dumps({"is_monochrome": False, "is_blurry": False})),
        )
        for i in range(9, 13):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_wangshen', 'face', 'c3', 0, 1, 0.93, ?, ?, '2026-11-28T00:00:00Z')",
                (f"o_ws_{i}", project_id, f"g{i}", _encode([0.0, 0.0, 1.0, 0.0]), json.dumps({"is_monochrome": False, "is_blurry": False})),
            )
        conn.commit()

    lib = IdentityLibrary(db, project_id, install_guard=False)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}

    assert enriched["id_xu_angle2"]["suggested_role_name"] == "许长安"
    assert enriched["id_xu_angle2"]["suggested_role_source"] == "visual_match"
    assert enriched["id_wangshen"]["suggested_role_name"] == "王婶"


def test_centered_crop_eye_openness_and_manual_cover(tmp_path: Path) -> None:
    # Right-edge-clipped face must be flagged and keep a readable aspect ratio (never a narrow strip)
    left, top, right, bottom, clipped = compute_centered_portrait_crop(1000, 1000, [910.0, 200.0, 80.0, 100.0])
    assert clipped is True
    assert (right - left) / max(1, bottom - top) >= 0.70

    # Open synthetic eye vs closed horizontal eyelid
    open_img = np.full((120, 120, 3), 185, dtype=np.uint8)
    cv2.ellipse(open_img, (40, 50), (12, 7), 0, 0, 360, (240, 240, 240), -1)
    cv2.circle(open_img, (40, 50), 5, (25, 25, 30), -1)
    cv2.ellipse(open_img, (80, 50), (12, 7), 0, 0, 360, (240, 240, 240), -1)
    cv2.circle(open_img, (80, 50), 5, (25, 25, 30), -1)

    closed_img = np.full((120, 120, 3), 185, dtype=np.uint8)
    cv2.line(closed_img, (28, 50), (52, 50), (60, 60, 65), 2)
    cv2.line(closed_img, (68, 50), (92, 50), (60, 60, 65), 2)

    lm = [40.0, 50.0, 80.0, 50.0, 60.0, 72.0, 45.0, 90.0, 75.0, 90.0]
    s_open = eye_open_score(open_img, lm)
    s_closed = eye_open_score(closed_img, lm)
    assert s_open is not None and s_closed is not None
    assert s_open > s_closed
    assert face_observation_rank({"eye_open_score": s_open}, 0.9) > face_observation_rank({"eye_open_score": s_closed}, 0.99)
    assert face_observation_rank({"edge_clipped": False}, 0.85) > face_observation_rank({"edge_clipped": True}, 0.99)

    # Manual set_cover_crop pins chosen crop to sample_index=0
    db = WorkspaceDatabase("ws_cov", path=tmp_path / "workspace.sqlite3")
    c1 = tmp_path / "c1.jpg"
    c2 = tmp_path / "c2.jpg"
    cv2.imwrite(str(c1), open_img)
    cv2.imwrite(str(c2), closed_img)
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, created_at, updated_at) VALUES ('p_cov', 'demo', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES ('p_cov', 'g1', 0, 5, 5, '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_cov', 'p_cov', 'face', '人物 1', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o1', 'p_cov', 'g1', 'id_cov', 'face', 'c1', 0, 1, 0.95, ?, '2026-11-28T00:00:00Z')",
            (json.dumps({"face_crop_path": str(c1)}),),
        )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o2', 'p_cov', 'g1', 'id_cov', 'face', 'c1', 1, 2, 0.85, ?, '2026-11-28T00:00:00Z')",
            (json.dumps({"face_crop_path": str(c2)}),),
        )
        conn.commit()
    lib = IdentityLibrary(db, "p_cov", install_guard=False)
    lib.set_cover_crop("id_cov", str(c2))
    import script_organizer.identity_api_runtime as api_runtime

    class _Proj:
        project_id = "p_cov"
        workspace_id = "ws_cov"

    orig_read = api_runtime._read_library
    api_runtime._read_library = lambda _p: lib
    try:
        p0, _ = _portrait_asset(_Proj(), "id_cov", sample_index=0)
        assert p0 == c2
    finally:
        api_runtime._read_library = orig_read


def test_index_blur_gate_drops_bokeh_before_sface(tmp_path: Path) -> None:
    import cv2
    import numpy as np
    from script_organizer.identity_index_v2 import FaceEmbeddingProvider

    img = np.full((240, 360, 3), 120, dtype=np.uint8)
    # Left ROI [20, 40, 80, 80]: smooth bokeh blur (sharpness < 14)
    # Right ROI [180, 40, 80, 80]: crisp textured face
    for r in range(44, 116, 4):
        cv2.line(img, (184, r), (256, r), (20, 20, 20), 1)
        cv2.line(img, (184 + (r % 40), 44), (184 + (r % 40), 116), (235, 235, 235), 1)
    frame_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(frame_path), img)

    class _FakeDetector:
        def setScoreThreshold(self, _v: float) -> None:
            pass

        def setInputSize(self, _sz: tuple[int, int]) -> None:
            pass

        def detect(self, _img: Any) -> tuple[int, Any]:
            # [x, y, w, h, re_x, re_y, le_x, le_y, n_x, n_y, rm_x, rm_y, lm_x, lm_y, conf]
            blur_face = [20, 40, 80, 80, 42, 65, 78, 65, 60, 82, 46, 102, 74, 102, 0.95]
            sharp_face = [180, 40, 80, 80, 202, 65, 238, 65, 220, 82, 206, 102, 234, 102, 0.95]
            return 1, np.array([blur_face, sharp_face], dtype=np.float32)

    class _FakeRecognizer:
        def __init__(self) -> None:
            self.calls = 0

        def alignCrop(self, _img: Any, face: Any) -> Any:
            return face

        def feature(self, _aligned: Any) -> Any:
            self.calls += 1
            return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)

    provider = FaceEmbeddingProvider.__new__(FaceEmbeddingProvider)
    provider.cv = cv2
    provider.np = np
    provider.detector = _FakeDetector()
    provider.recognizer = _FakeRecognizer()
    provider.detection_threshold = 0.80
    provider.min_face_sharpness = 14.0
    provider.track_threshold = 0.50

    dets = provider._detections({"path": str(frame_path)})
    assert len(dets) == 1
    assert dets[0]["face_index"] == 1
    assert provider.recognizer.calls == 1


def test_identity_quality_flags_blurry_cluster_with_single_edge_clipped_frame() -> None:
    from script_organizer.face_quality import identity_quality_flags

    flags = identity_quality_flags([
        {"is_blurry": True, "sharpness": 5.2, "edge_clipped": False},
        {"is_blurry": True, "sharpness": 6.1, "edge_clipped": False},
        {"is_blurry": True, "sharpness": 7.4, "edge_clipped": False},
        {"is_blurry": False, "sharpness": 24.0, "edge_clipped": True},
    ])
    assert flags["is_blurry"] is True

    crisp_flags = identity_quality_flags([
        {"is_blurry": True, "sharpness": 5.2, "edge_clipped": False},
        {"is_blurry": False, "sharpness": 24.0, "edge_clipped": False},
    ])
    assert crisp_flags["is_blurry"] is False


def test_cast_album_and_role_inference_ignore_blurry_outlier_observations(tmp_path: Path) -> None:
    from script_organizer.cast_album import CastAlbumStore
    from script_organizer.identity_index_legacy import _encode_embedding
    from script_organizer.identity_role_inference import _face_centroids_and_known_roles

    db = WorkspaceDatabase("ws_blur_cent", path=tmp_path / "ws.sqlite3")
    pid = "p_blur_cent"
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'demo', 'project.toml', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, 'g1', 0, 5, 5, '2026-11-28T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_mix', ?, 'face', '人物 1', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid,),
        )
        # 1 crisp observation pointing along [1, 0, 0]
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('o_crisp', ?, 'g1', 'id_mix', 'face', 'c1', 0, 1, 0.90, ?, ?, '2026-11-28T00:00:00Z')",
            (pid, _encode_embedding([1.0, 0.0, 0.0]), json.dumps({"is_blurry": False, "sharpness": 35.0})),
        )
        # 3 blurry outlier observations pointing along [0, 1, 0]
        for idx in range(3):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, 'g1', 'id_mix', 'face', 'c1', 1, 2, 0.92, ?, ?, '2026-11-28T00:00:00Z')",
                (f"o_blur_{idx}", pid, _encode_embedding([0.0, 1.0, 0.0]), json.dumps({"is_blurry": True, "sharpness": 5.0})),
            )
        conn.commit()

    lib = IdentityLibrary(db, pid, install_guard=False)
    centroids, _, _, _ = _face_centroids_and_known_roles(lib, [])
    assert centroids["id_mix"][0] > 0.99

    store = CastAlbumStore(db, pid, tmp_path / "album")
    store.add_photo_from_bytes("许二河", b"\xff\xd8\xff\xe0test", precomputed_embedding=[1.0, 0.0, 0.0])
    scores = store.role_scores_by_identity(threshold=0.50)
    assert "id_mix" in scores
    assert scores["id_mix"][0]["role_name"] == "许二河"
    assert scores["id_mix"][0]["confidence"] > 0.95


def test_512d_adaface_visual_suggestion_and_cross_take_merge_suggestions(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj_512"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    cfg_path = proj_dir / "project.toml"
    cfg_path.write_text("[project]\nname='demo512'\n", encoding="utf-8")
    (output_dir / "script.json").write_text(json.dumps({"segments": [{"segment_id": "s1", "speaker": "许长安", "text": "台词"}]}), encoding="utf-8")
    (output_dir / "matches.json").write_text(json.dumps({"groups": {}}), encoding="utf-8")

    db = WorkspaceDatabase("ws_512", path=tmp_path / "workspace.sqlite3")
    pid = "proj_512"
    v_base = np.zeros(512, dtype=np.float32)
    v_base[0] = 1.0
    # Cosine similarity = 0.38 (> 0.36 AdaFace threshold, < 0.48 legacy threshold)
    v_sim = np.zeros(512, dtype=np.float32)
    v_sim[0] = 0.38
    v_sim[1] = float(np.sqrt(1.0 - 0.38**2))

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'demo512', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid, str(cfg_path)),
        )
        for gid in ("g1", "g2"):
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-11-28T00:00:00Z')",
                (pid, gid),
            )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_conf', ?, 'face', '许长安', '许长安', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid, json.dumps({"human_confirmed": True})),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_cand', ?, 'face', '人物候选 02', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('o1', ?, 'g1', 'id_conf', 'face', 'c1', 0, 1, 0.95, ?, ?, '2026-11-28T00:00:00Z')",
            (pid, _encode(v_base.tolist()), json.dumps({"camera": "A", "is_monochrome": False, "is_blurry": False})),
        )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('o2', ?, 'g2', 'id_cand', 'face', 'c2', 0, 1, 0.92, ?, ?, '2026-11-28T00:00:00Z')",
            (pid, _encode(v_sim.tolist()), json.dumps({"camera": "B", "is_monochrome": False, "is_blurry": False})),
        )
        conn.commit()

    lib = IdentityLibrary(db, pid, install_guard=False)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}
    assert enriched["id_cand"]["suggested_role_name"] == "许长安"
    assert enriched["id_cand"]["suggested_role_source"] == "visual_match"

    merges = lib.merge_suggestions()
    assert any(
        {m["target_identity_id"], m["source_identity_id"]} == {"id_conf", "id_cand"}
        and m.get("reason") == "visual_similarity"
        for m in merges
    )


def test_reset_project_analysis_keep_sync_preserves_sync_and_album(tmp_path: Path) -> None:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from reset_project_analysis_keep_sync import reset_project_analysis_keep_sync

    proj_dir = tmp_path / "proj_reset"
    (proj_dir / "inputs").mkdir(parents=True)
    (proj_dir / "inputs" / "script.docx").write_bytes(b"doc")
    (proj_dir / "project.toml").write_text("[project]\nname='r'\n", encoding="utf-8")
    out = proj_dir / "output"
    (out / "sync").mkdir(parents=True)
    (out / "sync" / "synchronized.fcpxml").write_text("<fcpxml/>", encoding="utf-8")
    (out / ".multicam-sync").mkdir(parents=True)
    (out / "material_index.json").write_text("{}", encoding="utf-8")
    (out / "matches.json").write_text("{}", encoding="utf-8")
    (out / "face_crops").mkdir(parents=True)
    (out / "face_crops" / "a.jpg").write_bytes(b"jpg")

    db = WorkspaceDatabase("ws_r", path=tmp_path / "workspace.sqlite3")
    pid = "proj_reset"
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'r', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid, str(proj_dir / "project.toml")),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id1', ?, 'face', 'A', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid,),
        )
        conn.commit()
    store = CastAlbumStore(db, pid, out)
    store.add_photo_from_bytes("许长安", b"\xff\xd8\xff\xe0xu\xff\xd9", precomputed_embedding=[1.0, 0.0, 0.0, 0.0])

    res = reset_project_analysis_keep_sync(tmp_path / "workspace.sqlite3", pid, mode="full-post-sync", apply=True)
    assert res["dry_run"] is False
    assert (out / "sync" / "synchronized.fcpxml").is_file()
    assert (out / "material_index.json").is_file()
    assert (proj_dir / "inputs" / "script.docx").is_file()
    assert not (out / "matches.json").exists()
    assert not (out / "face_crops").exists()
    assert store.list_roles()[0]["photos"][0]["embedding_status"] == "pending"


def test_extract_video_track_frames_uses_nokey_and_falls_back(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from script_organizer import face_video_engine

    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fake")
    out_dir = tmp_path / "frames"
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        # First call (-discard nokey) emits only 1 frame (< 2), triggering fallback
        if "-discard" in cmd:
            (out_dir / "track-001.jpg").write_bytes(b"jpg1")
        else:
            for i in range(1, 5):
                (out_dir / f"track-{i:03d}.jpg").write_bytes(b"jpg")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(face_video_engine.shutil, "which", lambda _n: "/usr/bin/ffmpeg")
    monkeypatch.setattr(face_video_engine.subprocess, "run", fake_run)

    frames = face_video_engine.extract_video_track_frames(str(media), 0.0, 40.0, 8, out_dir)
    assert len(calls) == 2
    assert "-discard" in calls[0] and "nokey" in calls[0]
    assert "-discard" not in calls[1]
    vf_arg = calls[0][calls[0].index("-vf") + 1]
    fps_val = float(vf_arg.split("fps=")[1].split(",")[0])
    assert vf_arg.startswith("fps=")
    assert fps_val < 0.4  # spans full 40s clip without clamping at 20s
    assert len(frames) == 4


def test_role_inference_blocks_singleton_degraded_and_library_detach_take(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj_guard2"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    cfg_path = proj_dir / "project.toml"
    cfg_path.write_text("[project]\nname='guard2'\n", encoding="utf-8")

    db = WorkspaceDatabase("ws_guard2", path=tmp_path / "workspace.sqlite3")
    pid = "proj_guard2"
    v_xu = [0.0] * 512
    v_xu[0] = 1.0
    # Marginally similar 512D vector (cos = 0.40) on a 1-Take head-down closed-eye fragment
    v_frag = [0.0] * 512
    v_frag[0] = 0.40
    v_frag[1] = (1.0 - 0.40**2) ** 0.5

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'guard2', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid, str(cfg_path)),
        )
        for gid in ("g1", "g2", "g3"):
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-11-28T00:00:00Z')",
                (pid, gid),
            )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_xu', ?, 'face', '许长安', '许长安', ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid, json.dumps({"human_confirmed": True, "disposition": "active"})),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_frag', ?, 'face', '人物候选 219', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (pid,),
        )
        for gid in ("g1", "g2"):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_xu', 'face', 'c1', 0, 1, 0.92, ?, ?, '2026-11-28T00:00:00Z')",
                (f"ox_{gid}", pid, gid, _encode(v_xu), json.dumps({"is_blurry": False, "is_eyes_closed": False, "quality_norm": 21.0})),
            )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('of_1', ?, 'g3', 'id_frag', 'face', 'c2', 0, 1, 0.72, ?, ?, '2026-11-28T00:00:00Z')",
            (pid, _encode(v_frag), json.dumps({"is_blurry": False, "is_eyes_closed": True, "quality_norm": 18.0, "frontal_score": 0.45})),
        )
        conn.commit()

    lib = IdentityLibrary(db, pid, install_guard=False)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}
    # 1-Take closed-eye fragment must NOT receive an automatic suggested_role_name
    assert enriched["id_frag"]["suggested_role_name"] == ""

    # detach_take splits g2 out of id_xu into a brand-new unconfirmed candidate
    detached = lib.detach_take("id_xu", "g2")
    assert detached["source_identity"]["take_count"] == 1
    assert detached["detached_identity"]["take_count"] == 1
    assert detached["detached_identity"]["confirmed"] is False
    assert detached["detached_identity"]["identity_id"] != "id_xu"
