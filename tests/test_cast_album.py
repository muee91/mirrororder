from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from script_organizer.cast_album import (
    CastAlbumStore,
    clean_script_role_name,
    extract_project_script_characters,
    parse_script_speaker,
    project_output_dir,
)
from script_organizer.identity_api_runtime import _portrait_asset
from script_organizer.identity_library import IdentityLibrary
from script_organizer.workspace_db import WorkspaceDatabase


def _jpeg_bytes(tag: bytes = b"test") -> bytes:
    return b"\xff\xd8\xff\xe0" + tag + b"\xff\xd9"


def _encode(vec: list[float]) -> bytes:
    return struct.pack("<" + "f" * len(vec), *vec)


def _setup_project(tmp_path: Path) -> tuple[WorkspaceDatabase, str, Path]:
    db_path = tmp_path / "workspace.sqlite3"
    db = WorkspaceDatabase("ws_test", path=db_path)
    project_id = "proj_album"
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO projects(project_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (project_id, "测试剧", "2026-11-28T00:00:00Z", "2026-11-28T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO takes(project_id, group_id, start, end, duration, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, "g1", 0.0, 5.0, 5.0, "2026-11-28T00:00:00Z"),
        )
        conn.commit()
    return db, project_id, output_dir


def test_cast_album_crud_and_matching(tmp_path: Path) -> None:
    db, project_id, output_dir = _setup_project(tmp_path)
    store = CastAlbumStore(db, project_id, output_dir)

    role = store.add_photo_from_bytes(
        "许长安",
        _jpeg_bytes(b"xu"),
        actor_name="张三",
        precomputed_embedding=[1.0, 0.0, 0.0, 0.0],
    )
    assert role["role_name"] == "许长安"
    assert role["actor_name"] == "张三"
    assert len(role["photos"]) == 1
    photo_id = role["photos"][0]["photo_id"]
    assert role["photos"][0]["embedding_status"] == "ready"

    asset_path, content_type = store.photo_asset(photo_id)
    assert asset_path.is_file()
    assert content_type == "image/jpeg"

    with pytest.raises(ValueError):
        store.add_photo_from_bytes("许长安", b"not-an-image", content_type="text/plain")

    # Insert an unconfirmed face identity with matching embedding
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
            VALUES (?, ?, 'face', '人物 1', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')
            """,
            ("id_face_1", project_id),
        )
        conn.execute(
            """
            INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at)
            VALUES (?, ?, ?, ?, 'face', 'c1', 0.0, 2.0, 0.9, ?, '{}', '2026-11-28T00:00:00Z')
            """,
            ("obs_1", project_id, "g1", "id_face_1", _encode([0.98, 0.1, 0.0, 0.0])),
        )
        conn.commit()

    matched = store.match_face_identities(threshold=0.38)
    assert matched["album_roles_with_embeddings"] == 1
    assert len(matched["suggestions"]) == 1
    assert matched["suggestions"][0]["identity_id"] == "id_face_1"
    assert matched["suggestions"][0]["role_name"] == "许长安"
    assert matched["suggestions"][0]["confirmed"] is False

    store.delete_photo(photo_id)
    assert store.list_roles()[0]["photos"] == []
    store.delete_role(role["role_id"])
    assert store.list_roles() == []


def test_multi_sample_portrait_fallback_and_add_from_identity(tmp_path: Path) -> None:
    db, project_id, output_dir = _setup_project(tmp_path)
    crop1 = tmp_path / "crop1.jpg"
    crop2 = tmp_path / "crop2.jpg"
    crop1.write_bytes(_jpeg_bytes(b"crop1"))
    crop2.write_bytes(_jpeg_bytes(b"crop2"))

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
            VALUES (?, ?, 'face', '人物 2', '', '{}', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')
            """,
            ("id_face_2", project_id),
        )
        # Highest-confidence observation has NO crop path
        conn.execute(
            """
            INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at)
            VALUES (?, ?, ?, ?, 'face', 'c1', 0.0, 1.0, 0.99, ?, ?, '2026-11-28T00:00:00Z')
            """,
            ("obs_no_crop", project_id, "g1", "id_face_2", _encode([0.0, 1.0, 0.0, 0.0]), json.dumps({})),
        )
        conn.execute(
            """
            INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at)
            VALUES (?, ?, ?, ?, 'face', 'c1', 1.0, 2.0, 0.90, ?, ?, '2026-11-28T00:00:00Z')
            """,
            ("obs_crop1", project_id, "g1", "id_face_2", _encode([0.0, 1.0, 0.0, 0.0]), json.dumps({"face_crop_path": str(crop1)})),
        )
        conn.execute(
            """
            INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, embedding, metadata_json, created_at)
            VALUES (?, ?, ?, ?, 'face', 'c1', 2.0, 3.0, 0.85, ?, ?, '2026-11-28T00:00:00Z')
            """,
            ("obs_crop2", project_id, "g1", "id_face_2", _encode([0.0, 1.0, 0.0, 0.0]), json.dumps({"face_crop_path": str(crop2)})),
        )
        conn.commit()

    class _FakeProject:
        def __init__(self) -> None:
            self.project_id = project_id
            self.workspace_id = "ws_test"
            self._db = db

    # Monkeypatch _read_library indirectly via IdentityLibrary directly + _portrait_asset
    import script_organizer.identity_api_runtime as api_runtime

    orig_read = api_runtime._read_library
    api_runtime._read_library = lambda _proj: IdentityLibrary(db, project_id, install_guard=False)
    try:
        p0, _ = _portrait_asset(_FakeProject(), "id_face_2", sample_index=0)
        p1, _ = _portrait_asset(_FakeProject(), "id_face_2", sample_index=1)
        assert p0 == crop1
        assert p1 == crop2
    finally:
        api_runtime._read_library = orig_read

    store = CastAlbumStore(db, project_id, output_dir)
    role = store.add_photo_from_identity("王婶", "id_face_2", crop1, actor_name="李四")
    assert role["photos"][0]["source_kind"] == "identity_crop"
    assert role["photos"][0]["embedding_status"] == "ready"


def test_disposition_batch_and_auto_merge_same_role(tmp_path: Path) -> None:
    db, project_id, _output_dir = _setup_project(tmp_path)
    lib = IdentityLibrary(db, project_id, install_guard=False)

    with db.connection() as conn:
        for iid, lbl, role, conf in (
            ("id_main", "许二河", "许二河", True),
            ("id_dup", "人物 09", "", False),
            ("id_extra", "路人 A", "", False),
            ("id_junk", "下巴", "", False),
        ):
            meta = json.dumps({"human_confirmed": conf})
            conn.execute(
                """
                INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
                VALUES (?, ?, 'face', ?, ?, ?, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')
                """,
                (iid, project_id, lbl, role, meta),
            )
            conn.execute(
                """
                INSERT INTO identity_observations(observation_id, project_id, group_id, identity_id, kind, clip_id, start, end, confidence, metadata_json, created_at)
                VALUES (?, ?, 'g1', ?, 'face', 'c1', 0.0, 1.0, 0.9, '{}', '2026-11-28T00:00:00Z')
                """,
                (f"obs_{iid}", project_id, iid),
            )
        conn.commit()

    # Auto-merge id_dup into existing confirmed 许二河
    merged = lib.update("id_dup", label="人物 09", role_name="许二河", disposition="active", merge_same_role=True)
    assert merged["identity_id"] == "id_main"
    assert merged["observation_count"] == 2

    # Batch mark extra and ignored
    lib.set_disposition_batch(["id_extra"], disposition="extra", role_name="群演")
    lib.set_disposition_batch(["id_junk"], disposition="ignored")

    grouped = lib.identities_by_group()["g1"]["face"]
    ids_in_script = {item["identity_id"] for item in grouped}
    assert "id_main" in ids_in_script
    assert "id_extra" in ids_in_script
    assert "id_junk" not in ids_in_script
    extra_item = next(item for item in grouped if item["identity_id"] == "id_extra")
    assert extra_item["disposition"] == "extra"


def test_project_output_dir_and_sqlite_photo_recovery(tmp_path: Path) -> None:
    import types

    db, project_id, output_dir = _setup_project(tmp_path)
    proj = types.SimpleNamespace(
        config=types.SimpleNamespace(output_dir=output_dir),
        script={"segments": [{"speaker": "许长安"}, {"speaker": "王婶"}, {"speaker": "许长安"}]},
    )
    assert project_output_dir(proj) == output_dir
    assert extract_project_script_characters(proj) == ["许长安", "王婶"]

    store = CastAlbumStore(db, project_id, output_dir)
    role = store.add_photo_from_bytes("许长安", _jpeg_bytes(b"persist"), precomputed_embedding=[1.0, 0.0, 0.0])
    photo_id = role["photos"][0]["photo_id"]
    disk_path, _ = store.photo_asset(photo_id)
    assert disk_path.is_file()

    # Simulate app rebuild / cache wipe deleting the disk file
    disk_path.unlink()
    assert not disk_path.exists()

    # photo_asset must transparently restore from SQLite image_bytes
    restored_path, _ = store.photo_asset(photo_id)
    assert restored_path.is_file()


def test_clean_script_role_name_rejects_hooks_and_cues() -> None:
    assert clean_script_role_name("【集尾钩子】就在这时，有村民慌张跑来") == ""
    assert clean_script_role_name("旁白") == ""
    assert clean_script_role_name("画外音") == ""
    assert clean_script_role_name("OS") == ""
    assert clean_script_role_name("第1集") == ""
    assert clean_script_role_name("众人大喊！") == ""
    assert clean_script_role_name("许长安（画外音）") == "许长安"
    assert clean_script_role_name("刘主任：") == "刘主任"
    assert clean_script_role_name("银行经理") == "银行经理"
    assert parse_script_speaker("字幕特写") == ("", False)
    assert parse_script_speaker("马桂芳画外音") == ("马桂芳", True)
    assert parse_script_speaker("王婶画外音") == ("王婶", True)
    assert parse_script_speaker("许二河画外音") == ("许二河", True)
    assert parse_script_speaker("许二河小声") == ("许二河", False)
    assert parse_script_speaker("村民甲低声") == ("村民甲", False)
    assert parse_script_speaker("许长安低声") == ("许长安", False)
    assert parse_script_speaker("许长安冷声") == ("许长安", False)
    assert parse_script_speaker("马桂芳尖声") == ("马桂芳", False)

    import types

    proj = types.SimpleNamespace(
        script={
            "segments": [
                {"speaker": "许长安"},
                {"speaker": "许长安"},
                {"speaker": "许长安"},
                {"speaker": "许长安咬牙"},
                {"speaker": "村民甲"},
                {"speaker": "村民乙"},
                {"speaker": "村民丙"},
            ]
        }
    )
    chars = extract_project_script_characters(proj)
    assert "许长安" in chars
    assert "许长安咬牙" not in chars
    assert {"村民甲", "村民乙", "村民丙"}.issubset(set(chars))
