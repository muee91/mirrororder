from __future__ import annotations

from pathlib import Path

import numpy as np

from script_organizer.face_quality import (
    compute_centered_portrait_crop,
    detect_occluded_faces,
    face_observation_rank,
)
from script_organizer.face_video_engine import (
    align_face_112,
    build_camera_face_tracks,
    cluster_face_tracks,
    extract_video_track_frames,
)


def test_align_face_112_returns_expected_shape_and_dtype() -> None:
    img = np.zeros((240, 320, 3), dtype=np.uint8)
    landmarks = [120, 90, 180, 90, 150, 120, 130, 150, 170, 150]
    aligned = align_face_112(img, landmarks)
    assert aligned is not None
    assert aligned.shape == (112, 112, 3)
    assert aligned.dtype == np.uint8


def test_portrait_crop_never_produces_narrow_strip_on_edge_faces() -> None:
    # Right-edge half-face like 人物候选 18: 81x163 at x=559 in 640x1138
    left, top, right, bottom, clipped = compute_centered_portrait_crop(640, 1138, [559, 48, 81, 163])
    assert clipped is True
    w = right - left
    h = bottom - top
    assert w / max(1, h) >= 0.70

    # Left-edge half-face like 人物候选 67: 74x194 at x=2 in 640x1138
    l2, t2, r2, b2, c2 = compute_centered_portrait_crop(640, 1138, [2, 308, 74, 194])
    assert c2 is True
    assert (r2 - l2) / max(1, b2 - t2) >= 0.70


def test_build_camera_face_tracks_links_across_frames_and_drops_unreadable_flash() -> None:
    frames = [
        {"path": "f1.jpg", "camera": "A", "source_time": 1.0, "clip_id": "c1"},
        {"path": "f2.jpg", "camera": "A", "source_time": 2.0, "clip_id": "c1"},
        {"path": "f3.jpg", "camera": "A", "source_time": 3.0, "clip_id": "c1"},
    ]

    def detect_fn(frame):
        t = frame["source_time"]
        dets = [
            {
                "confidence": 0.94,
                "bbox": [100 + t * 2, 100, 90, 110],
                "landmarks": [120, 130, 160, 130, 140, 155, 125, 180, 155, 180],
                "frontal_score": 0.90 if t != 2.0 else 0.45,
                "edge_clipped": False,
                "frame_width": 640,
                "frame_height": 480,
                "face_index": 0,
                "source_time": t,
                "frame": frame,
            }
        ]
        if t == 2.0:
            # Unreadable edge flash in a single frame
            dets.append(
                {
                    "confidence": 0.82,
                    "bbox": [590, 50, 50, 100],
                    "landmarks": [600, 80, 625, 80, 615, 100, 602, 120, 625, 120],
                    "frontal_score": 0.30,
                    "edge_clipped": True,
                    "frame_width": 640,
                    "frame_height": 480,
                    "face_index": 1,
                    "source_time": t,
                    "frame": frame,
                }
            )
        return dets

    def embed_fn(_frame, det):
        if det["face_index"] == 1:
            return [0.0, 1.0, 0.0], 11.2  # low AdaFace quality norm
        return [1.0, 0.0, 0.0], 21.5

    tracks = build_camera_face_tracks(
        frames,
        detect_fn=detect_fn,
        embed_fn=embed_fn,
        write_crop_fn=lambda f, _b, i: f"crop-{f['path']}-{i}.jpg",
        model_name="AdaFace IR-50",
        best_k=2,
    )
    assert len(tracks) == 1
    assert tracks[0]["metadata"]["frame_count"] == 3
    assert tracks[0]["metadata"]["track_tier"] == "core"
    assert tracks[0]["metadata"]["quality_norm"] == 21.5


def test_cluster_face_tracks_allows_same_camera_non_overlapping_and_blocks_same_frame() -> None:
    actor_a = [1.0, 0.0, 0.0]
    actor_b = [0.0, 1.0, 0.0]
    tracks = [
        # Same (G1, A) non-overlapping timestamps -> MUST merge!
        {
            "embedding": actor_a,
            "group_id": "G1",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "A", "frame_keys": ["G1_f1.jpg"], "quality_norm": 20.0, "frontal_score": 0.9, "bbox": [0, 0, 80, 100]},
        },
        {
            "embedding": [0.98, 0.19, 0.0],
            "group_id": "G1",
            "start": 5.0,
            "end": 7.0,
            "metadata": {"camera": "A", "frame_keys": ["G1_f5.jpg"], "quality_norm": 19.5, "frontal_score": 0.85, "bbox": [0, 0, 80, 100]},
        },
        {
            "embedding": actor_a,
            "group_id": "G2",
            "start": 0.0,
            "end": 3.0,
            "metadata": {"camera": "B", "frame_keys": ["G2_f1.jpg"], "quality_norm": 21.0, "frontal_score": 0.92, "bbox": [0, 0, 80, 100]},
        },
        # Weak edge-clipped observation of actor A -> attaches to actor A, no new cluster
        {
            "embedding": [0.95, 0.31, 0.0],
            "group_id": "G3",
            "start": 1.0,
            "end": 1.0,
            "metadata": {"camera": "A", "frame_keys": ["G3_f1.jpg"], "quality_norm": 13.5, "edge_clipped": True, "frontal_score": 0.45, "bbox": [0, 0, 60, 100]},
        },
        # Unreadable 1-take background junk -> dropped
        {
            "embedding": actor_b,
            "group_id": "G4",
            "start": 1.0,
            "end": 1.0,
            "metadata": {"camera": "A", "frame_keys": ["G4_f1.jpg"], "quality_norm": 11.0, "edge_clipped": True, "frontal_score": 0.25, "bbox": [0, 0, 50, 80]},
        },
    ]
    res = cluster_face_tracks(tracks, core_threshold=0.40, attach_threshold=0.38, min_core_takes=2)
    assert len(res["clusters"]) == 1
    assert set(res["clusters"][0]["track_indices"]) == {0, 1, 2, 3}
    assert res["dropped_indices"] == [4]


def test_cluster_face_tracks_vectorized_speed_and_accuracy() -> None:
    import time

    rng = np.random.default_rng(42)
    base_actors = rng.normal(size=(20, 512)).astype(np.float32)
    base_actors /= np.linalg.norm(base_actors, axis=1, keepdims=True)
    tracks = []
    for actor_idx in range(20):
        for take_idx in range(20):
            noisy = base_actors[actor_idx] + rng.normal(scale=0.05, size=512).astype(np.float32)
            noisy /= np.linalg.norm(noisy)
            tracks.append(
                {
                    "embedding": noisy.tolist(),
                    "group_id": f"G_{take_idx}",
                    "start": float(actor_idx * 5),
                    "end": float(actor_idx * 5 + 2),
                    "metadata": {
                        "camera": "A",
                        "frame_keys": [f"G_{take_idx}_f{actor_idx}.jpg"],
                        "quality_norm": 20.0,
                        "frontal_score": 0.9,
                        "bbox": [0, 0, 80, 100],
                    },
                }
            )
    t0 = time.perf_counter()
    res = cluster_face_tracks(tracks, core_threshold=0.40, attach_threshold=0.38, min_core_takes=2)
    elapsed = time.perf_counter() - t0
    assert len(res["clusters"]) == 20
    assert elapsed < 2.0


def test_dynamic_track_gap_burst_refinement_and_occlusion_guard(tmp_path, monkeypatch) -> None:
    # 1. detect_occluded_faces flags overlapping double-head pairs and demotes them in ranking
    dets = [
        {"bbox": [100, 100, 90, 110], "frontal_score": 0.90, "sharpness": 48.0, "eye_open_score": 0.85},
        {"bbox": [132, 106, 92, 112], "frontal_score": 0.88, "sharpness": 46.0, "eye_open_score": 0.82},
        {"bbox": [340, 100, 90, 110], "frontal_score": 0.82, "sharpness": 44.0, "eye_open_score": 0.80},
    ]
    detect_occluded_faces(dets)
    assert dets[0].get("is_occluded") is True
    assert dets[1].get("is_occluded") is True
    assert not dets[2].get("is_occluded")
    assert face_observation_rank(dets[2], 0.90) > face_observation_rank(dets[0], 0.95)

    # 2. Sparse 4s-apart frames link into one track (dynamic eff_gap_sec) and burst refinement swaps in an open-eyed frame
    frames = [
        {"path": "f1.jpg", "camera": "A", "source_time": 1.0, "clip_id": "c1"},
        {"path": "f2.jpg", "camera": "A", "source_time": 5.0, "clip_id": "c1"},
        {"path": "f3.jpg", "camera": "A", "source_time": 9.0, "clip_id": "c1"},
    ]
    burst_called = {"count": 0}

    def detect_fn(frame):
        t = frame["source_time"]
        if frame.get("is_burst"):
            return [
                {
                    "confidence": 0.95,
                    "bbox": [102, 100, 90, 110],
                    "landmarks": [122, 130, 162, 130, 142, 155, 127, 180, 157, 180],
                    "frontal_score": 0.92,
                    "sharpness": 52.0,
                    "eye_open_score": 0.88,
                    "is_eyes_closed": False,
                    "edge_clipped": False,
                    "frame_width": 640,
                    "frame_height": 480,
                    "face_index": 0,
                    "source_time": t,
                    "frame": frame,
                }
            ]
        return [
            {
                "confidence": 0.92,
                "bbox": [100, 100, 90, 110],
                "landmarks": [120, 135, 160, 135, 140, 162, 125, 182, 155, 182],
                "frontal_score": 0.52,
                "sharpness": 40.0,
                "eye_open_score": 0.08,
                "is_eyes_closed": True,
                "edge_clipped": False,
                "frame_width": 640,
                "frame_height": 480,
                "face_index": 0,
                "source_time": t,
                "frame": frame,
            }
        ]

    def refine_burst_fn(frame, det):
        burst_called["count"] += 1
        return [
            {
                "path": "burst-open.jpg",
                "camera": frame["camera"],
                "source_time": float(det["source_time"]) + 0.25,
                "clip_id": frame["clip_id"],
                "is_burst": True,
            }
        ]

    def embed_fn(frame, det):
        vec = [1.0, 0.0, 0.0, 0.0] if frame.get("is_burst") else [0.98, 0.19, 0.0, 0.0]
        return vec, 22.0 if frame.get("is_burst") else 17.5

    def write_crop_fn(frame, bbox, face_index):
        return f"crop:{frame['path']}"

    tracks = build_camera_face_tracks(
        frames,
        detect_fn=detect_fn,
        embed_fn=embed_fn,
        write_crop_fn=write_crop_fn,
        model_name="adaface_ir50",
        max_gap_sec=2.5,
        refine_burst_fn=refine_burst_fn,
    )
    assert len(tracks) == 1
    assert burst_called["count"] == 1
    meta = tracks[0]["metadata"]
    assert meta["source_frame_path"] == "burst-open.jpg"
    assert meta["face_crop_path"] == "crop:burst-open.jpg"
    assert meta["is_eyes_closed"] is False
    assert meta["frontal_score"] >= 0.90

    # 3. extract_video_track_frames scales up smoothly for longer clips while staying below 0.4 fps at 40s
    media = tmp_path / "long_take.mp4"
    media.write_bytes(b"fake")
    captured_cmds: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        captured_cmds.append(list(cmd))
        out_dir = Path(cmd[-1]).parent
        n_frames = int(cmd[cmd.index("-frames:v") + 1])
        # Simulate sparse-GOP nokey only when out_dir name is "sparse_gop"
        if out_dir.name == "sparse_gop" and "-discard" in cmd:
            emit = 3
        else:
            emit = n_frames
        for idx in range(1, emit + 1):
            (out_dir / f"track-{idx:03d}.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    monkeypatch.setattr("script_organizer.face_video_engine.shutil.which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr("script_organizer.face_video_engine.subprocess.run", fake_run)
    extract_video_track_frames(str(media), 0.0, 40.0, 8, tmp_path / "out")
    assert len(captured_cmds) == 1
    vf = captured_cmds[0][captured_cmds[0].index("-vf") + 1]
    fps_val = float(vf.split("fps=")[1].split(",")[0])
    frames_v = int(captured_cmds[0][captured_cmds[0].index("-frames:v") + 1])
    assert frames_v == 14
    assert fps_val < 0.4

    # 4. Dense profile (count=16) scales up to 40 frames on a 60s clip and falls back when nokey GOP is too sparse
    captured_cmds.clear()
    dense_frames = extract_video_track_frames(str(media), 0.0, 60.0, 16, tmp_path / "sparse_gop")
    assert len(captured_cmds) == 2  # fell back from sparse nokey (3 < 55% of 40) to full decode
    assert "-discard" in captured_cmds[0] and "-discard" not in captured_cmds[1]
    assert len(dense_frames) == 40


def test_confident_early_stop_embedding_and_occluded_track_suppression() -> None:
    # 5 crisp frames in one track -> early-stops embedding after 3 confident frames
    frames = [
        {"path": f"c{i}.jpg", "camera": "A", "source_time": float(i + 1), "clip_id": "c1"}
        for i in range(5)
    ]
    embed_calls = {"count": 0}

    def detect_fn(frame):
        return [
            {
                "confidence": 0.96,
                "bbox": [120, 100, 96, 118],
                "landmarks": [140, 132, 180, 132, 160, 158, 145, 184, 175, 184],
                "frontal_score": 0.92,
                "sharpness": 58.0,
                "eye_open_score": 0.90,
                "is_eyes_closed": False,
                "is_blurry": False,
                "is_occluded": False,
                "edge_clipped": False,
                "frame_width": 720,
                "frame_height": 1280,
                "face_index": 0,
                "source_time": frame["source_time"],
                "frame": frame,
            }
        ]

    def embed_fn(_frame, _det):
        embed_calls["count"] += 1
        return [1.0, 0.0, 0.0, 0.0], 21.5

    tracks = build_camera_face_tracks(
        frames,
        detect_fn=detect_fn,
        embed_fn=embed_fn,
        write_crop_fn=lambda f, _b, _i: f"crop:{f['path']}",
        model_name="adaface_ir50",
        best_k=5,
    )
    assert len(tracks) == 1
    assert embed_calls["count"] == 3
    assert tracks[0]["metadata"]["track_confident"] is True
    assert tracks[0]["metadata"]["confident_frame_count"] == 3

    # Occluded single-take track cannot become a core actor or crisp cameo
    occ_cluster = cluster_face_tracks(
        [
            {
                "embedding": [1.0, 0.0, 0.0, 0.0],
                "group_id": "G1",
                "start": 0.0,
                "end": 1.0,
                "metadata": {"camera": "A", "frame_keys": ["a1.jpg"], "quality_norm": 21.0, "frontal_score": 0.9, "bbox": [100, 100, 90, 110]},
            },
            {
                "embedding": [0.99, 0.05, 0.0, 0.0],
                "group_id": "G2",
                "start": 0.0,
                "end": 1.0,
                "metadata": {"camera": "A", "frame_keys": ["a2.jpg"], "quality_norm": 21.0, "frontal_score": 0.9, "bbox": [100, 100, 90, 110]},
            },
            {
                "embedding": [0.0, 1.0, 0.0, 0.0],
                "group_id": "G3",
                "start": 0.0,
                "end": 1.0,
                "metadata": {
                    "camera": "A",
                    "frame_keys": ["occ.jpg"],
                    "quality_norm": 20.5,
                    "frontal_score": 0.85,
                    "is_occluded": True,
                    "bbox": [100, 100, 90, 110],
                },
            },
        ],
        core_threshold=0.40,
        attach_threshold=0.38,
        min_core_takes=2,
    )
    assert len(occ_cluster["clusters"]) == 1
    assert occ_cluster["dropped_indices"] == [2]


def test_blurry_ots_tracks_never_snowball_and_clothing_bridge_merges_cross_pose() -> None:
    from script_organizer.face_video_engine import extract_upper_body_descriptor

    # 1. Upper-body HSV descriptor extracts a normalized 24-dim vector cleanly
    img = np.zeros((320, 240, 3), dtype=np.uint8)
    img[140:260, 40:180] = (140, 60, 40)  # solid blue-ish jacket below face
    hist = extract_upper_body_descriptor(img, [70, 40, 60, 70])
    assert len(hist) == 24
    assert abs(float(np.linalg.norm(hist)) - 1.0) < 0.02

    # 2. 6 blurry OTS tracks with identical blurry mean-face vector MUST NOT snowball into a cluster!
    blur_vec = [0.0, 0.0, 1.0, 0.0]
    actor_front = [1.0, 0.0, 0.0, 0.0]
    # Cross-pose side profile of same actor: cosine with actor_front = 0.34 (below 0.36 core_threshold, above 0.30 bridge_floor)
    actor_side = [0.34, 0.9404, 0.0, 0.0]
    same_jacket = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    other_actor = [0.0, 0.0, 0.0, 1.0]
    other_jacket = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    tracks = [
        # Core actor A frontal (2 Takes)
        {
            "embedding": actor_front,
            "group_id": "G1",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "A", "frame_keys": ["g1a.jpg"], "quality_norm": 21.0, "frontal_score": 0.92, "bbox": [60, 40, 80, 90], "clothing_hist": same_jacket},
        },
        {
            "embedding": actor_front,
            "group_id": "G2",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "A", "frame_keys": ["g2a.jpg"], "quality_norm": 20.8, "frontal_score": 0.90, "bbox": [60, 40, 80, 90], "clothing_hist": same_jacket},
        },
        # Actor A side profile (2 Takes, same costume -> Stage 1.5 clothing bridge merges with frontal!)
        {
            "embedding": actor_side,
            "group_id": "G3",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "B", "frame_keys": ["g3b.jpg"], "quality_norm": 16.5, "frontal_score": 0.35, "bbox": [60, 40, 80, 90], "clothing_hist": same_jacket},
        },
        {
            "embedding": actor_side,
            "group_id": "G4",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "B", "frame_keys": ["g4b.jpg"], "quality_norm": 16.8, "frontal_score": 0.36, "bbox": [60, 40, 80, 90], "clothing_hist": same_jacket},
        },
        # Distinct actor B (2 Takes)
        {
            "embedding": other_actor,
            "group_id": "G5",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "A", "frame_keys": ["g5a.jpg"], "quality_norm": 21.5, "frontal_score": 0.91, "bbox": [60, 40, 80, 90], "clothing_hist": other_jacket},
        },
        {
            "embedding": other_actor,
            "group_id": "G6",
            "start": 0.0,
            "end": 2.0,
            "metadata": {"camera": "A", "frame_keys": ["g6a.jpg"], "quality_norm": 21.2, "frontal_score": 0.89, "bbox": [60, 40, 80, 90], "clothing_hist": other_jacket},
        },
    ]
    for k in range(6):
        tracks.append(
            {
                "embedding": blur_vec,
                "group_id": f"GB_{k}",
                "start": 0.0,
                "end": 1.0,
                "metadata": {
                    "camera": "A",
                    "frame_keys": [f"blur_{k}.jpg"],
                    "quality_norm": 17.5,
                    "frontal_score": 0.65,
                    "is_blurry": True,
                    "bbox": [60, 40, 80, 90],
                },
            }
        )

    res = cluster_face_tracks(tracks, core_threshold=0.36, attach_threshold=0.34, min_core_takes=2)
    # Exactly 2 clusters: actor A (merged 0,1,2,3) and actor B (4,5). All 6 blurry OTS tracks dropped!
    assert len(res["clusters"]) == 2
    assert set(res["clusters"][0]["track_indices"]) == {0, 1, 2, 3}
    assert set(res["clusters"][1]["track_indices"]) == {4, 5}
    assert set(res["dropped_indices"]) == {6, 7, 8, 9, 10, 11}


def test_high_certainty_identical_actor_merges_over_sparse_noisy_conflict() -> None:
    # Two clusters of the EXACT same actor (cos ~ 0.99) with 1 noisy same-frame conflict out of 10 obs
    # should merge into 1 cluster, while a different co-occurring actor (cos = 0.50) MUST stay separate.
    v_a = [1.0, 0.0, 0.0, 0.0]
    v_b = [0.50, 0.866, 0.0, 0.0]
    tracks = []
    for k in range(10):
        tracks.append(
            {
                "embedding": v_a,
                "group_id": f"G{k}",
                "start": 0.0,
                "end": 2.0,
                "metadata": {"camera": "A", "frame_keys": [f"f{k}.jpg"], "quality_norm": 22.0, "frontal_score": 0.9, "bbox": [10, 10, 80, 90]},
            }
        )
    # Second cluster of same actor A (10 obs), conflicting ONLY on 1 frame f0.jpg
    for k in range(10):
        tracks.append(
            {
                "embedding": [0.995, 0.10, 0.0, 0.0],
                "group_id": f"G{k}" if k == 0 else f"H{k}",
                "start": 0.0,
                "end": 2.0,
                "metadata": {"camera": "A", "frame_keys": ["f0.jpg" if k == 0 else f"h{k}.jpg"], "quality_norm": 21.0, "frontal_score": 0.88, "bbox": [120, 10, 80, 90]},
            }
        )
    # Different actor B (5 obs, cos=0.50 with A) co-occurring on f1.jpg -> MUST NOT merge with A
    for k in range(5):
        tracks.append(
            {
                "embedding": v_b,
                "group_id": f"G{k+1}",
                "start": 0.0,
                "end": 2.0,
                "metadata": {"camera": "A", "frame_keys": [f"f{k+1}.jpg"], "quality_norm": 21.0, "frontal_score": 0.9, "bbox": [240, 10, 80, 90]},
            }
        )
    res = cluster_face_tracks(tracks, core_threshold=0.36, attach_threshold=0.34, min_core_takes=2)
    assert len(res["clusters"]) == 2
    sizes = sorted(len(c["track_indices"]) for c in res["clusters"])
    assert sizes == [5, 20]
