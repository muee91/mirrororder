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

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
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
    # Cosine similarity = 0.62 (safely above 0.58 512-D visual threshold, avoiding 0.43-0.52 lookalikes)
    v_sim = np.zeros(512, dtype=np.float32)
    v_sim[0] = 0.62
    v_sim[1] = float(np.sqrt(1.0 - 0.62**2))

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

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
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

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}
    # 1-Take closed-eye fragment must NOT receive an automatic suggested_role_name
    assert enriched["id_frag"]["suggested_role_name"] == ""

    # detach_take splits g2 out of id_xu into a brand-new unconfirmed candidate
    detached = lib.detach_take("id_xu", "g2")
    assert detached["source_identity"]["take_count"] == 1
    assert detached["detached_identity"]["take_count"] == 1
    assert detached["detached_identity"]["confirmed"] is False
    assert detached["detached_identity"]["identity_id"] != "id_xu"


def test_role_inference_prevents_lead_hijacking_and_suggests_multi_partner_lead_and_ensemble_cast(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj_ensemble"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    cfg_path = proj_dir / "project.toml"
    cfg_path.write_text("[project]\nname='ensemble'\n", encoding="utf-8")

    # Realistic multi-character drama structure:
    # - Lead ("林远") appears in 24 takes: 8 solo takes + 16 takes across 4 partners ("孙桂芳", "林父", "配角A", "配角B").
    #   His global share over all co-occurring roles drops below 0.60, yet he clearly dominates #2.
    # - Co-star ("孙桂芳") appears in 4 takes (2 solo + 2 with 林远) while 林远 also appears solo in 6 takes where 孙桂芳 speaks
    #   (so 林远's raw score for 孙桂芳 is > 2.2x 孙桂芳's own raw score, which previously let 林远 hijack 孙桂芳).
    # - Ensemble parent ("林父") appears in 7 two-person takes with 林远 (0 solo takes, recall ~ 0.16 < 0.35, high lift).
    segments: list[dict[str, str]] = []
    matches_groups: dict[str, dict[str, list[dict[str, object]]]] = {}

    def add_take(gid: str, speakers: list[str]) -> None:
        cands = []
        for idx, sp in enumerate(speakers):
            sid = f"seg_{gid}_{idx}"
            segments.append({"segment_id": sid, "speaker": sp, "text": f"{sp}台词"})
            cands.append({"script_segment_id": sid, "confidence": "exact_dialogue", "total_score": 0.92 - idx * 0.02})
        matches_groups[gid] = {"candidates": cands}

    # 8 solo lead takes
    for i in range(1, 9):
        add_take(f"g_lead_{i}", ["林远"])
    # 6 lead-only-visible takes where 孙桂芳 speaks (creates high secondary score for 孙桂芳 on id_lead)
    for i in range(1, 7):
        add_take(f"g_lead_sun_{i}", ["孙桂芳"])
    # 4 takes for 配角A / 配角B with lead (dilutes lead global share below 0.60)
    for i in range(1, 5):
        add_take(f"g_lead_a_{i}", ["配角A"])
    for i in range(1, 5):
        add_take(f"g_lead_b_{i}", ["配角B"])
    # 4 takes where id_sun appears (2 solo + 2 with lead)
    for i in range(1, 3):
        add_take(f"g_sun_solo_{i}", ["孙桂芳"])
    for i in range(1, 3):
        add_take(f"g_sun_duo_{i}", ["孙桂芳", "林远"])
    # 7 two-person takes where id_father appears with id_lead (0 solo takes for id_father)
    for i in range(1, 8):
        add_take(f"g_father_duo_{i}", ["林父", "林远"])
    # Extra unrelated takes so total_relation_takes gives realistic lift/recall for 林父 (recall ~0.22, lift ~3.0)
    for i in range(1, 75):
        sp = "林父" if i <= 25 else "配角C"
        add_take(f"g_other_{i}", [sp])

    (output_dir / "script.json").write_text(json.dumps({"segments": segments}), encoding="utf-8")
    (output_dir / "matches.json").write_text(json.dumps({"groups": matches_groups}), encoding="utf-8")

    db = WorkspaceDatabase("ws_ensemble", path=tmp_path / "workspace.sqlite3")
    pid = "proj_ensemble"
    v_lead = [0.0] * 512
    v_lead[0] = 1.0
    v_sun = [0.0] * 512
    v_sun[1] = 1.0
    v_father = [0.0] * 512
    v_father[2] = 1.0

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'ensemble', ?, '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')",
            (pid, str(cfg_path)),
        )
        for gid in matches_groups:
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-11-30T00:00:00Z')",
                (pid, gid),
            )
        for iid, lbl in (("id_lead", "人物候选 03"), ("id_sun", "人物候选 02"), ("id_father", "人物候选 23")):
            conn.execute(
                "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES (?, ?, 'face', ?, '', '{}', '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')",
                (iid, pid, lbl),
            )
        obs_seq = 0

        def add_obs(iid: str, gid: str, vec: list[float]) -> None:
            nonlocal obs_seq
            obs_seq += 1
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, ?, 'face', 'c1', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
                (f"o_{obs_seq}", pid, gid, iid, _encode(vec), json.dumps({"is_monochrome": False, "is_blurry": False})),
            )

        for i in range(1, 9):
            add_obs("id_lead", f"g_lead_{i}", v_lead)
        for i in range(1, 7):
            add_obs("id_lead", f"g_lead_sun_{i}", v_lead)
        for i in range(1, 5):
            add_obs("id_lead", f"g_lead_a_{i}", v_lead)
            add_obs("id_lead", f"g_lead_b_{i}", v_lead)
        for i in range(1, 3):
            add_obs("id_sun", f"g_sun_solo_{i}", v_sun)
            add_obs("id_sun", f"g_sun_duo_{i}", v_sun)
            add_obs("id_lead", f"g_sun_duo_{i}", v_lead)
        for i in range(1, 8):
            add_obs("id_father", f"g_father_duo_{i}", v_father)
            add_obs("id_lead", f"g_father_duo_{i}", v_lead)
        conn.commit()

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}

    assert enriched["id_lead"]["suggested_role_name"] == "林远"
    assert enriched["id_sun"]["suggested_role_name"] == "孙桂芳"
    assert enriched["id_father"]["suggested_role_name"] == "林父"
    for row in enriched.values():
        for cand in row.get("role_candidates", []):
            assert not any(key.startswith("_") for key in cand)


def test_clean_script_role_name_filters_prop_captions_and_preserves_characters() -> None:
    from script_organizer.cast_album import clean_script_role_name

    for prop in ("招工公告", "倡议书", "厂门招牌", "大屏幕回单", "开奖信息", "手机收款提示音", "手机账单", "欠款清单", "村民们"):
        assert clean_script_role_name(prop) == ""
    for role in ("林远", "孙桂芳", "银行经理", "废品站老板", "金店店员", "村民甲", "堂哥"):
        assert clean_script_role_name(role) == role


def test_stage2_centroid_floor_blocks_swallowing_unrelated_actor() -> None:
    from script_organizer.face_video_engine import cluster_face_tracks

    # Core cluster of actor A around [1, 0, 0, ...] with one noisy angled track leaning toward actor B
    v_a = [0.0] * 16
    v_a[0] = 1.0
    v_noisy = [0.0] * 16
    v_noisy[0] = 0.75
    v_noisy[1] = (1.0 - 0.75**2) ** 0.5  # cos(v_a, v_noisy)=0.75 -> joins core A
    # Actor B has low centroid similarity (~0.23) to core A ([0.98, 0.19, 0]),
    # yet cos(v_b, v_noisy) ~ 0.54 would push 0.60*c_sim + 0.40*m_sim >= 0.35 without the centroid floor.
    v_b = [0.0] * 16
    v_b[0] = 0.10
    v_b[1] = 0.70
    v_b[2] = (1.0 - 0.10**2 - 0.70**2) ** 0.5

    tracks = [
        {"group_id": "g1", "camera": "A", "start": 0.0, "end": 1.0, "embedding": v_a, "quality_norm": 21.0, "frontal_score": 0.85, "track_tier": "core"},
        {"group_id": "g2", "camera": "A", "start": 0.0, "end": 1.0, "embedding": v_a, "quality_norm": 21.0, "frontal_score": 0.85, "track_tier": "core"},
        {"group_id": "g3", "camera": "A", "start": 0.0, "end": 1.0, "embedding": v_noisy, "quality_norm": 18.0, "frontal_score": 0.70, "track_tier": "core"},
        # Crisp cameo of unrelated actor B (min_side=40, frontal=0.75, qnorm=20)
        {"group_id": "g4", "camera": "B", "start": 0.0, "end": 1.0, "embedding": v_b, "quality_norm": 20.0, "frontal_score": 0.75, "bbox": [10, 10, 40, 40], "track_tier": "weak"},
    ]
    res = cluster_face_tracks(tracks, core_threshold=0.36, attach_threshold=0.34, min_core_takes=2)
    # Actor B must stay separate as its own cameo cluster, NOT swallowed into Actor A
    assert len(res["clusters"]) == 2
    member_sets = [set(c["track_indices"]) for c in res["clusters"]]
    assert {0, 1, 2} in member_sets
    assert {3} in member_sets


def test_trash_magnet_low_quality_core_cluster_is_demoted_and_cannot_vacuum_bowed_heads() -> None:
    from script_organizer.face_video_engine import cluster_face_tracks

    v_real = [0.0] * 512
    v_real[0] = 1.0
    v_junk = [0.0] * 512
    v_junk[1] = 1.0

    tracks = [
        # Real actor: 3 crisp core tracks (qnorm ~ 21, frontal ~ 0.85)
        {"group_id": f"gr{i}", "camera": "A", "start": 0.0, "end": 1.0, "embedding": v_real, "quality_norm": 21.0, "frontal_score": 0.85, "track_tier": "core"}
        for i in range(3)
    ] + [
        # Low-norm bowed/hair false-core tracks (qnorm ~ 16.2, frontal ~ 0.35)
        {"group_id": f"gj{i}", "camera": "A", "start": 0.0, "end": 1.0, "embedding": v_junk, "quality_norm": 16.2, "frontal_score": 0.35, "track_tier": "core"}
        for i in range(5)
    ] + [
        # Weak bowed-head tracks that look like v_junk (qnorm ~ 12.5, frontal ~ 0.14)
        {"group_id": f"gw{i}", "camera": "A", "start": 0.0, "end": 1.0, "embedding": v_junk, "quality_norm": 12.5, "frontal_score": 0.14, "track_tier": "weak"}
        for i in range(6)
    ]

    res = cluster_face_tracks(tracks, core_threshold=0.36, attach_threshold=0.34, min_core_takes=2)
    assert len(res["clusters"]) == 1
    assert set(res["clusters"][0]["track_indices"]) == {0, 1, 2}
    assert len(res["dropped_indices"]) == 11


def test_512d_high_certainty_same_actor_fragments_merge_over_track_drift_conflict() -> None:
    from script_organizer.face_video_engine import cluster_face_tracks

    v_a = [0.0] * 512
    v_a[0] = 1.0
    v_a_frag = [0.0] * 512
    v_a_frag[0] = 0.88
    v_a_frag[1] = (1.0 - 0.88**2) ** 0.5  # cos = 0.88 (same actor)
    v_b = [0.0] * 512
    v_b[0] = 0.32
    v_b[2] = (1.0 - 0.32**2) ** 0.5  # cos = 0.32 (different co-occurring actor)

    tracks = [
        # Main cluster of Actor A (4 takes)
        {"group_id": f"G{i}", "camera": "A", "start": 0.0, "end": 5.0, "embedding": v_a, "metadata": {"frame_keys": [f"G{i}_f1.jpg"], "quality_norm": 21.0, "frontal_score": 0.85, "track_tier": "core"}}
        for i in range(4)
    ] + [
        # Over-split fragment of Actor A (2 tracks, BOTH colliding on frame_keys with main cluster -> 100% conflict!)
        {"group_id": f"G{i}", "camera": "A", "start": 0.5, "end": 4.0, "embedding": v_a_frag, "metadata": {"frame_keys": [f"G{i}_f1.jpg"], "quality_norm": 20.5, "frontal_score": 0.80, "track_tier": "core"}}
        for i in range(2)
    ] + [
        # Singleton of Actor A colliding on G0_f1.jpg -> Stage 2 high-certainty override must absorb it too
        {"group_id": "G0", "camera": "A", "start": 0.2, "end": 2.0, "embedding": v_a_frag, "metadata": {"frame_keys": ["G0_f1.jpg"], "quality_norm": 21.0, "frontal_score": 0.85, "track_tier": "weak"}}
    ] + [
        # Different co-occurring Actor B (cos=0.32) -> MUST stay separate
        {"group_id": f"G{i}", "camera": "A", "start": 0.0, "end": 5.0, "embedding": v_b, "metadata": {"frame_keys": [f"G{i}_f1.jpg"], "quality_norm": 21.0, "frontal_score": 0.85, "track_tier": "core"}}
        for i in range(3)
    ]

    res = cluster_face_tracks(tracks, core_threshold=0.36, attach_threshold=0.34, min_core_takes=2)
    assert len(res["clusters"]) == 2
    member_sets = [set(c["track_indices"]) for c in res["clusters"]]
    assert {0, 1, 2, 3, 4, 5, 6} in member_sets
    assert {7, 8, 9} in member_sets


def test_role_inference_enforces_uniqueness_visual_threshold_and_precision(tmp_path: Path) -> None:
    db = WorkspaceDatabase("ws_guards", path=tmp_path / "workspace.sqlite3")
    pid = "proj_guards"
    proj_dir = tmp_path / "proj_guards"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    config_path = proj_dir / "project.toml"
    config_path.write_text('[project]\nname = "guards"\n', encoding="utf-8")

    # Script has 村民甲 (crowd), 工作人员 (3 takes), 林秀梅 (confirmed lead), 酒楼经理 (small bit part)
    segments = [
        {"segment_id": "s_v1", "speaker": "村民甲", "text": "真的吗"},
        {"segment_id": "s_staff", "speaker": "工作人员", "text": "请登记"},
        {"segment_id": "s_lin", "speaker": "林秀梅", "text": "我来了"},
        {"segment_id": "s_mgr", "speaker": "酒楼经理", "text": "欢迎光临"},
        {"segment_id": "s_other", "speaker": "林远", "text": "好的"},
    ]
    (output_dir / "script.json").write_text(json.dumps({"segments": segments}, ensure_ascii=False), encoding="utf-8")

    groups_map: dict[str, Any] = {}
    # 6 crowd takes where 村民甲 speaks and two distinct unconfirmed faces both appear
    for i in range(1, 7):
        groups_map[f"gv{i}"] = {"candidates": [{"script_segment_id": "s_v1", "confidence": "exact_dialogue", "total_score": 0.90}]}
    # 3 staff takes where 工作人员 speaks
    for i in range(1, 4):
        groups_map[f"gs{i}"] = {"candidates": [{"script_segment_id": "s_staff", "confidence": "exact_dialogue", "total_score": 0.92}]}
    # 3 takes for confirmed 林秀梅
    for i in range(1, 4):
        groups_map[f"gl{i}"] = {"candidates": [{"script_segment_id": "s_lin", "confidence": "exact_dialogue", "total_score": 0.92}]}
    # 20 takes for a major actor: 2 takes have 酒楼经理 speaking, 18 takes have 林远 (already confirmed)
    for i in range(1, 21):
        seg = "s_mgr" if i <= 2 else "s_other"
        groups_map[f"gm{i}"] = {"candidates": [{"script_segment_id": seg, "confidence": "exact_dialogue", "total_score": 0.88}]}
    (output_dir / "matches.json").write_text(json.dumps({"groups": groups_map}, ensure_ascii=False), encoding="utf-8")

    def _v512(dim: int, mix_dim: int | None = None, mix_val: float = 0.0) -> list[float]:
        v = [0.0] * 512
        if mix_dim is not None and mix_val > 0:
            v[mix_dim] = mix_val
            v[dim] = (1.0 - mix_val**2) ** 0.5
        else:
            v[dim] = 1.0
        return v

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'guards', ?, '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')",
            (pid, str(config_path)),
        )
        for gid in groups_map:
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-11-30T00:00:00Z')",
                (pid, gid),
            )
        # Confirmed leads: 林秀梅 & 林远
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_lin', ?, 'face', '林秀梅', '林秀梅', '{\"human_confirmed\": true}', '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_yuan', ?, 'face', '林远', '林远', '{\"human_confirmed\": true}', '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')",
            (pid,),
        )
        # Two distinct villagers, one staff actress (0.39 visual noise to 林秀梅), one major actor, one orphan 0-obs auto-cluster
        for iid, lbl, meta in (
            ("id_va", "人物候选 01", '{"auto_cluster": true}'),
            ("id_vb", "人物候选 02", '{"auto_cluster": true}'),
            ("id_staff", "人物候选 03", '{"auto_cluster": true}'),
            ("id_major", "人物候选 04", '{"auto_cluster": true}'),
            ("id_orphan", "人物候选 05", '{"auto_cluster": true}'),
        ):
            conn.execute(
                "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES (?, ?, 'face', ?, '', ?, '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z')",
                (iid, pid, lbl, meta),
            )
        meta_ok = json.dumps({"frontal_score": 0.90, "quality_norm": 21.0, "is_blurry": False, "is_monochrome": False})
        for i in range(1, 4):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_lin', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
                (f"ol_{i}", pid, f"gl{i}", _encode(_v512(0)), meta_ok),
            )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('oy_1', ?, 'gm3', 'id_yuan', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
            (pid, _encode(_v512(1)), meta_ok),
        )
        # id_va appears in 6 crowd takes (solo in gv1..gv3, paired in gv4..gv6), id_vb appears in gv4..gv6
        for i in range(1, 7):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_va', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
                (f"ova_{i}", pid, f"gv{i}", _encode(_v512(2)), meta_ok),
            )
        for i in range(4, 7):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_vb', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
                (f"ovb_{i}", pid, f"gv{i}", _encode(_v512(3)), meta_ok),
            )
        # id_staff has 0.39 cosine noise with 林秀梅, but appears solo in all 3 工作人员 takes
        for i in range(1, 4):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_staff', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
                (f"os_{i}", pid, f"gs{i}", _encode(_v512(4, mix_dim=0, mix_val=0.39)), meta_ok),
            )
        # id_major appears in 20 matched takes, only 2 of which mention 酒楼经理 (precision = 0.10 < 0.16)
        for i in range(1, 21):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, 'id_major', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-11-30T00:00:00Z')",
                (f"om_{i}", pid, f"gm{i}", _encode(_v512(5)), meta_ok),
            )
        conn.commit()

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
    listed = lib.list("face")
    # 0-observation unconfirmed auto-cluster must be hidden from list()
    assert all(row["identity_id"] != "id_orphan" for row in listed)

    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, listed)}
    # 1. Duplicate 村民甲 blocked: at most one distinct villager gets 村民甲
    villager_suggs = [iid for iid in ("id_va", "id_vb") if enriched[iid]["suggested_role_name"] == "村民甲"]
    assert len(villager_suggs) <= 1
    assert enriched["id_vb"]["suggested_role_name"] == ""
    # 2. Weak 0.39 visual noise to 林秀梅 must NOT trigger and must NOT override 工作人员
    assert enriched["id_staff"]["suggested_role_name"] == "工作人员"
    # 3. Low-precision bit-part 酒楼经理 (2/20 takes) must NOT hijack id_major
    assert enriched["id_major"]["suggested_role_name"] == ""


def test_512d_bimodal_frontal_distinct_actors_never_merge() -> None:
    from script_organizer.face_video_engine import cluster_face_tracks

    # Two crisp frontal women (e.g. 苏母 vs 眼镜女): internal cohesion ~0.95, centroid cos ~0.37,
    # median cross ~0.26, with one edge pair reaching 0.41 and identical winter coat clothing_hist.
    same_coat = [0.25] * 16
    base_a = np.zeros(512, dtype=np.float32)
    base_a[0] = 1.0
    base_b = np.zeros(512, dtype=np.float32)
    base_b[0] = 0.28
    base_b[1] = float(np.sqrt(1.0 - 0.28**2))

    def _jitter(base: np.ndarray, dim: int, amt: float) -> list[float]:
        v = base.copy()
        v[dim] += amt
        v /= float(np.linalg.norm(v))
        return v.tolist()

    tracks = []
    # 5 crisp frontal tracks for Actor A (including 1 edge track leaning toward B with cos ~0.41)
    for i in range(5):
        emb = _jitter(base_a, 1, 0.14 if i == 0 else 0.02)
        tracks.append(
            {
                "group_id": f"GA_{i}",
                "camera": "A",
                "start": 0.0,
                "end": 2.0,
                "embedding": emb,
                "metadata": {
                    "frame_keys": [f"ga_{i}.jpg"],
                    "quality_norm": 21.5,
                    "frontal_score": 0.90,
                    "track_tier": "core",
                    "clothing_hist": same_coat,
                },
            }
        )
    # 5 crisp frontal tracks for Actor B
    for i in range(5):
        emb = _jitter(base_b, 2, 0.02 * (i + 1))
        tracks.append(
            {
                "group_id": f"GB_{i}",
                "camera": "A",
                "start": 0.0,
                "end": 2.0,
                "embedding": emb,
                "metadata": {
                    "frame_keys": [f"gb_{i}.jpg"],
                    "quality_norm": 22.0,
                    "frontal_score": 0.88,
                    "track_tier": "core",
                    "clothing_hist": same_coat,
                },
            }
        )

    res = cluster_face_tracks(tracks, core_threshold=0.36, attach_threshold=0.34, min_core_takes=2)
    assert len(res["clusters"]) == 2
    member_sets = [set(c["track_indices"]) for c in res["clusters"]]
    assert {0, 1, 2, 3, 4} in member_sets
    assert {5, 6, 7, 8, 9} in member_sets


def test_scene_cast_elimination_and_coactor_graph_infer_roles_from_confirmed_costars(tmp_path: Path) -> None:
    db = WorkspaceDatabase("ws_coactor", path=tmp_path / "workspace.sqlite3")
    pid = "proj_coactor"
    proj_dir = tmp_path / "proj_coactor"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    config_path = proj_dir / "project.toml"
    config_path.write_text('[project]\nname = "coactor"\n', encoding="utf-8")

    # Scene 1-1: 林远 (confirmed), 孙桂芳 (confirmed), 林建业 (unconfirmed)
    # Scene 1-2: 周丽 (confirmed), 林舟 (confirmed), 周丽母亲 (unconfirmed)
    segments = [
        {"segment_id": "s1_a", "scene_id": "1-1", "speaker": "林远", "text": "走吧"},
        {"segment_id": "s1_b", "scene_id": "1-1", "speaker": "孙桂芳", "text": "快点"},
        {"segment_id": "s1_c", "scene_id": "1-1", "speaker": "林建业", "text": "等等我"},
        {"segment_id": "s2_a", "scene_id": "1-2", "speaker": "周丽", "text": "妈"},
        {"segment_id": "s2_b", "scene_id": "1-2", "speaker": "林舟", "text": "阿姨好"},
        {"segment_id": "s2_c", "scene_id": "1-2", "speaker": "周丽母亲", "text": "进来坐"},
    ]
    (output_dir / "script.json").write_text(json.dumps({"segments": segments}, ensure_ascii=False), encoding="utf-8")
    # Takes g1..g3 match ONLY 林远's line in scene 1-1 (林建业's own line was NOT matched!)
    # Takes g4..g6 have ZERO script matches at all!
    groups_map = {
        f"g{i}": {"candidates": [{"script_segment_id": "s1_a", "confidence": "exact_dialogue", "total_score": 0.90}]}
        for i in range(1, 4)
    }
    (output_dir / "matches.json").write_text(json.dumps({"groups": groups_map}, ensure_ascii=False), encoding="utf-8")

    def _v512(dim: int) -> list[float]:
        v = [0.0] * 512
        v[dim] = 1.0
        return v

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'coactor', ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (pid, str(config_path)),
        )
        for i in range(1, 7):
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-12-01T00:00:00Z')",
                (pid, f"g{i}"),
            )
        for iid, role, conf_flag in (
            ("id_yuan", "林远", True),
            ("id_sun", "孙桂芳", True),
            ("id_zhou", "周丽", True),
            ("id_zhou2", "林舟", True),
            ("id_unconf_a", "", False),
            ("id_unconf_b", "", False),
        ):
            meta = '{"human_confirmed": true}' if conf_flag else '{"auto_cluster": true}'
            conn.execute(
                "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES (?, ?, 'face', ?, ?, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (iid, pid, role or iid, role, meta),
            )
        meta_ok = json.dumps({"frontal_score": 0.90, "quality_norm": 21.0, "is_blurry": False, "is_monochrome": False})
        # g1..g3: id_yuan + id_sun + id_unconf_a (Scene 1-1 -> solo elimination => 林建业!)
        for i in range(1, 4):
            for idx_d, iid in ((0, "id_yuan"), (1, "id_sun"), (4, "id_unconf_a")):
                conn.execute(
                    "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, ?, 'face', 'c', 0, 1, 0.95, ?, ?, '2026-12-01T00:00:00Z')",
                    (f"o_{iid}_{i}", pid, f"g{i}", iid, _encode(_v512(idx_d)), meta_ok),
                )
        # g4..g6 (NO matches.json entries): id_zhou + id_zhou2 + id_unconf_b (co-actor graph => 周丽母亲!)
        for i in range(4, 7):
            for idx_d, iid in ((2, "id_zhou"), (3, "id_zhou2"), (5, "id_unconf_b")):
                conn.execute(
                    "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, ?, ?, 'face', 'c', 0, 1, 0.95, ?, ?, '2026-12-01T00:00:00Z')",
                    (f"o_{iid}_{i}", pid, f"g{i}", iid, _encode(_v512(idx_d)), meta_ok),
                )
        conn.commit()

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}

    # Face A inferred as 林建业 purely via scene-cast elimination even though 林建业's line was never matched
    assert enriched["id_unconf_a"]["suggested_role_name"] == "林建业"
    assert enriched["id_unconf_a"]["suggested_role_source"] == "scene_cast_elimination"
    assert {a["role_name"] for a in enriched["id_unconf_a"]["co_actors"]} == {"林远", "孙桂芳"}

    # Face B (0 matched takes!) surfaces 周丽母亲 in role_candidates via coactor_graph + co_actors list
    assert enriched["id_unconf_b"]["suggested_role_name"] == ""
    assert {a["role_name"] for a in enriched["id_unconf_b"]["co_actors"]} == {"周丽", "林舟"}
    assert any(
        c["role_name"] == "周丽母亲" and c["source"] == "coactor_graph"
        for c in enriched["id_unconf_b"]["role_candidates"]
    )


def test_static_prop_painting_flagged_and_unconfirm_returns_identity_to_pending(tmp_path: Path) -> None:
    from script_organizer.face_quality import identity_quality_flags

    # Wall painting / printed poster: hyper-large ArcFace norm (~28-30) + high ink chroma
    painting_flags = identity_quality_flags(
        [{"quality_norm": 29.7, "chroma_mean": 13.3, "frontal_score": 0.70} for _ in range(4)]
    )
    assert painting_flags["is_static_prop"] is True

    # Real human actor: normal camera ArcFace norm (~21-24)
    human_flags = identity_quality_flags(
        [{"quality_norm": 22.4, "chroma_mean": 5.2, "frontal_score": 0.85} for _ in range(4)]
    )
    assert human_flags["is_static_prop"] is False

    # Unconfirming a mis-clicked identity must return it to confirmed=False, disposition="active", role_name=""
    db = WorkspaceDatabase("ws_unconf", path=tmp_path / "workspace.sqlite3")
    pid = "proj_unconf"
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, created_at, updated_at) VALUES (?, 'u', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, 'g1', 0, 5, 5, '2026-12-01T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES ('id_oops', ?, 'face', '人物候选 33', '', '{\"auto_cluster\": true}', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (pid,),
        )
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at) VALUES ('o1', ?, 'g1', 'id_oops', 'face', 'c1', 0, 1, 0.9, '{}', '2026-12-01T00:00:00Z')",
            (pid,),
        )
        conn.commit()

    # Test WITH install_guard=True (production SQLite trigger active!)
    lib = IdentityLibrary(db, pid, install_guard=True)
    confirmed_row = lib.update("id_oops", label="", role_name="牌友", disposition="active")
    assert confirmed_row["confirmed"] is True
    assert confirmed_row["role_name"] == "牌友"

    reverted_batch = lib.set_disposition_batch(["id_oops"], disposition="active", confirmed=False)
    assert len(reverted_batch) == 1
    assert reverted_batch[0]["confirmed"] is False
    assert reverted_batch[0]["disposition"] == "active"
    assert reverted_batch[0]["role_name"] == ""

    # Single update(confirmed=False) also returns to pending
    lib.update("id_oops", label="", role_name="群演", disposition="extra")
    reverted_single = lib.update("id_oops", label="人物候选 33", role_name="", confirmed=False)
    assert reverted_single["confirmed"] is False
    assert reverted_single["disposition"] == "active"
    assert reverted_single["role_name"] == ""


def test_multi_scene_take_cameo_elimination_and_lookalike_album_rejection(tmp_path: Path) -> None:
    db = WorkspaceDatabase("ws_cameo", path=tmp_path / "workspace.sqlite3")
    pid = "proj_cameo"
    proj_dir = tmp_path / "proj_cameo"
    output_dir = proj_dir / "output"
    output_dir.mkdir(parents=True)
    config_path = proj_dir / "project.toml"
    config_path.write_text('[project]\nname = "cameo"\n', encoding="utf-8")

    # Scene 31-1: 林远, 林秀梅 (both confirmed)
    # Scene 18-1: 林远, 林舟, 银行经理 (1-scene cameo!)
    # Scene 19-1: 林远, 林舟, 金店店员 (1-scene cameo!)
    segments = [
        {"segment_id": "s31_a", "scene_id": "31-1", "speaker": "林远", "text": "谢谢小姑"},
        {"segment_id": "s31_b", "scene_id": "31-1", "speaker": "林秀梅", "text": "不用谢"},
        {"segment_id": "s18_a", "scene_id": "18-1", "speaker": "林远", "text": "办转账"},
        {"segment_id": "s18_b", "scene_id": "18-1", "speaker": "林舟", "text": "是真的"},
        {"segment_id": "s18_c", "scene_id": "18-1", "speaker": "银行经理", "text": "八千万到账"},
        {"segment_id": "s19_a", "scene_id": "19-1", "speaker": "林远", "text": "选金镯"},
        {"segment_id": "s19_b", "scene_id": "19-1", "speaker": "林舟", "text": "好看"},
        {"segment_id": "s19_c", "scene_id": "19-1", "speaker": "金店店员", "text": "这款足金"},
    ]
    (output_dir / "script.json").write_text(json.dumps({"segments": segments}, ensure_ascii=False), encoding="utf-8")
    # Multi-scene take g_bank has Scene 31-1 at rank 1 (0.86) and Scene 18-1 at rank 3 (0.68)!
    groups_map = {
        "g_bank": {
            "candidates": [
                {"script_segment_id": "s31_a", "confidence": "exact_dialogue", "total_score": 0.86},
                {"script_segment_id": "s31_b", "confidence": "possible_dialogue", "total_score": 0.74},
                {"script_segment_id": "s18_b", "confidence": "possible_dialogue", "total_score": 0.68},
            ]
        },
        "g_gold": {
            "candidates": [
                {"script_segment_id": "s19_a", "confidence": "exact_dialogue", "total_score": 0.88},
            ]
        },
    }
    (output_dir / "matches.json").write_text(json.dumps({"groups": groups_map}, ensure_ascii=False), encoding="utf-8")

    def _v512(dim: int, mix_dim: int | None = None, mix_val: float = 0.0) -> list[float]:
        v = [0.0] * 512
        if mix_dim is not None and mix_val > 0:
            v[mix_dim] = mix_val
            v[dim] = (1.0 - mix_val**2) ** 0.5
        else:
            v[dim] = 1.0
        return v

    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, config_path, created_at, updated_at) VALUES (?, 'cameo', ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (pid, str(config_path)),
        )
        for gid in ("g_bank", "g_gold", "g_lin"):
            conn.execute(
                "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, 0, 5, 5, '2026-12-01T00:00:00Z')",
                (pid, gid),
            )
        for iid, role, conf_flag in (
            ("id_yuan", "林远", True),
            ("id_zhou", "林舟", True),
            ("id_lin", "林秀梅", True),
            ("id_bank", "", False),
            ("id_gold", "", False),
        ):
            meta = '{"human_confirmed": true}' if conf_flag else '{"auto_cluster": true}'
            conn.execute(
                "INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at) VALUES (?, ?, 'face', ?, ?, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (iid, pid, role or iid, role, meta),
            )
        meta_ok = json.dumps({"frontal_score": 0.90, "quality_norm": 21.0, "is_blurry": False, "is_monochrome": False})
        # Confirmed 林秀梅 cluster around dim 2
        conn.execute(
            "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES ('o_lin', ?, 'g_lin', 'id_lin', 'face', 'c', 0, 1, 0.95, ?, ?, '2026-12-01T00:00:00Z')",
            (pid, _encode(_v512(2)), meta_ok),
        )
        # g_bank has 林远 + 林舟 + id_bank (银行经理)
        for idx_d, iid in ((0, "id_yuan"), (1, "id_zhou"), (3, "id_bank")):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, 'g_bank', ?, 'face', 'c', 0, 1, 0.95, ?, ?, '2026-12-01T00:00:00Z')",
                (f"ob_{iid}", pid, iid, _encode(_v512(idx_d)), meta_ok),
            )
        # g_gold has 林远 + 林舟 + id_gold (金店店员, with 0.43 centroid similarity to 林秀梅!)
        for idx_d, iid, emb in (
            (0, "id_yuan", _v512(0)),
            (1, "id_zhou", _v512(1)),
            (4, "id_gold", _v512(4, mix_dim=2, mix_val=0.43)),
        ):
            conn.execute(
                "INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at) VALUES (?, ?, 'g_gold', ?, 'face', 'c', 0, 1, 0.95, ?, ?, '2026-12-01T00:00:00Z')",
                (f"og_{iid}", pid, iid, _encode(emb), meta_ok),
            )
        conn.commit()

    # Add a Cast Album photo for 林秀梅 that happens to score 0.52 against id_gold
    store = CastAlbumStore(db, pid, output_dir)
    store.add_photo_from_bytes("林秀梅", b"\xff\xd8\xff\xe0xu\xff\xd9", precomputed_embedding=_v512(2, mix_dim=4, mix_val=0.10))

    lib = IdentityLibrary(db, pid, install_guard=True)
    enriched = {row["identity_id"]: row for row in enrich_identity_rows(lib, lib.list("face"))}

    # 1. Rank-3 scene 18-1 cameo elimination identifies 银行经理!
    assert enriched["id_bank"]["suggested_role_name"] == "银行经理"
    assert enriched["id_bank"]["suggested_role_source"] == "scene_cast_elimination"
    # 2. id_gold (cent_cos=0.43 to 林秀梅) must NOT be mis-tagged as 林秀梅; instead suggests 金店店员!
    assert enriched["id_gold"]["suggested_role_name"] == "金店店员"
