from __future__ import annotations

import hashlib
import json
import mimetypes
import shutil
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .face_quality import is_blurry_observation_meta
from .identity_index import _cosine, _decode_embedding, _encode_embedding, _normalize
from .workspace_db import WorkspaceDatabase

_MAX_PHOTO_BYTES = 5 * 1024 * 1024
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _parse_obs_meta(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _select_crisp_vectors(
    items: list[tuple[list[float], dict[str, Any]]],
    *,
    cache_limit: int = 16,
) -> list[list[float]]:
    all_vecs: list[list[float]] = []
    crisp: list[list[float]] = []
    for idx, (vec, meta) in enumerate(items):
        all_vecs.append(vec)
        if not is_blurry_observation_meta(meta, use_crop_cache=(idx < cache_limit)):
            crisp.append(vec)
    return crisp or all_vecs


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _detect_image_ext(raw_bytes: bytes, content_type: str = "") -> str:
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return ".webp"
    if content_type == "image/jpeg":
        return ".jpg"
    if content_type == "image/png":
        return ".png"
    if content_type == "image/webp":
        return ".webp"
    raise ValueError("仅支持 JPG / PNG / WebP 图片")


def active_face_embedding_model() -> str:
    """Stable identifier for the active face recognizer embedding space."""
    try:
        from .identity_runtime import FACE_RECOGNIZER

        return f"{FACE_RECOGNIZER.filename}:{FACE_RECOGNIZER.sha256[:12]}:tta"
    except Exception:
        return "w600k_r50.onnx:tta"


def _extract_face_embedding(photo_path: Path) -> tuple[list[float], str]:
    """Best-effort WebFace600K/ArcFace Flip-TTA embedding extraction; never raises if runtime is missing."""
    try:
        from .identity_index import FaceEmbeddingProvider

        provider = FaceEmbeddingProvider()
        detections = provider._detections({"path": str(photo_path), "source_time": 0.0, "camera": "album"})
        if not detections:
            return [], "no_face_detected"
        best = max(
            detections,
            key=lambda item: (
                float(item.get("confidence", 0) or 0),
                float(item.get("bbox", [0, 0, 0, 0])[2]) * float(item.get("bbox", [0, 0, 0, 0])[3]),
            ),
        )
        vector = _normalize(best.get("embedding") or [])
        return (vector, "ready") if vector else ([], "no_face_detected")
    except Exception:
        return [], "runtime_unavailable"


def project_output_dir(project: Any) -> Path:
    """Resolve the project's persistent output directory (never the host CWD)."""
    config = getattr(project, "config", None)
    cfg_dir = getattr(config, "output_dir", None) if config is not None else None
    if cfg_dir:
        return Path(str(cfg_dir))
    raw_dir = getattr(project, "output_dir", None)
    if raw_dir:
        return Path(str(raw_dir))
    return Path(".")


class CastAlbumStore:
    """Project-local cast reference album (role portraits + SFace embeddings)."""

    def __init__(self, database: WorkspaceDatabase, project_id: str, output_dir: Path):
        self.database = database
        self.project_id = str(project_id or "").strip()
        if not self.project_id:
            raise ValueError("project_id 不能为空")
        self.output_dir = Path(output_dir)
        self.album_dir = self.output_dir / "cast_album"
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.database.connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS cast_album_roles (
                    role_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    role_name TEXT NOT NULL,
                    actor_name TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS cast_album_photos (
                    photo_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    role_id TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'upload',
                    embedding BLOB,
                    embedding_status TEXT NOT NULL DEFAULT 'pending',
                    image_bytes BLOB,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (role_id) REFERENCES cast_album_roles(role_id) ON DELETE CASCADE
                )
                """
            )
            try:
                connection.execute("ALTER TABLE cast_album_photos ADD COLUMN image_bytes BLOB")
            except sqlite3.OperationalError:
                pass
            try:
                connection.execute("ALTER TABLE cast_album_photos ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS cast_album_photos_by_role
                ON cast_album_photos(project_id, role_id)
                """
            )
            connection.commit()

    def _role_row_to_dict(self, row: Any, photos: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "role_id": str(row["role_id"] or ""),
            "role_name": str(row["role_name"] or ""),
            "actor_name": str(row["actor_name"] or ""),
            "notes": str(row["notes"] or ""),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
            "photos": photos,
        }

    def list_roles(self) -> list[dict[str, Any]]:
        with self.database.connection() as connection:
            role_rows = connection.execute(
                """
                SELECT role_id, role_name, actor_name, notes, created_at, updated_at
                FROM cast_album_roles
                WHERE project_id=?
                ORDER BY created_at ASC, role_name ASC
                """,
                (self.project_id,),
            ).fetchall()
            photo_rows = connection.execute(
                """
                SELECT photo_id, role_id, source_kind, embedding_status, created_at
                FROM cast_album_photos
                WHERE project_id=?
                ORDER BY created_at DESC, photo_id DESC
                """,
                (self.project_id,),
            ).fetchall()

        photos_by_role: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for photo in photo_rows:
            photos_by_role[str(photo["role_id"] or "")].append(
                {
                    "photo_id": str(photo["photo_id"] or ""),
                    "source_kind": str(photo["source_kind"] or "upload"),
                    "embedding_status": str(photo["embedding_status"] or "pending"),
                    "created_at": str(photo["created_at"] or ""),
                }
            )
        return [self._role_row_to_dict(row, photos_by_role.get(str(row["role_id"] or ""), [])) for row in role_rows]

    def upsert_role(self, role_name: str, actor_name: str = "", notes: str = "") -> dict[str, Any]:
        clean_role = str(role_name or "").strip()[:120]
        if not clean_role:
            raise ValueError("角色名不能为空")
        clean_actor = str(actor_name or "").strip()[:120]
        clean_notes = str(notes or "").strip()[:400]
        now = _now()

        with self.database.connection() as connection:
            existing = connection.execute(
                """
                SELECT role_id, actor_name, notes
                FROM cast_album_roles
                WHERE project_id=? AND LOWER(role_name)=LOWER(?)
                LIMIT 1
                """,
                (self.project_id, clean_role),
            ).fetchone()
            if existing is not None:
                role_id = str(existing["role_id"])
                next_actor = clean_actor if clean_actor else str(existing["actor_name"] or "")
                next_notes = clean_notes if clean_notes else str(existing["notes"] or "")
                connection.execute(
                    """
                    UPDATE cast_album_roles
                    SET role_name=?, actor_name=?, notes=?, updated_at=?
                    WHERE project_id=? AND role_id=?
                    """,
                    (clean_role, next_actor, next_notes, now, self.project_id, role_id),
                )
            else:
                role_id = f"role_{uuid.uuid4().hex[:12]}"
                connection.execute(
                    """
                    INSERT INTO cast_album_roles(role_id, project_id, role_name, actor_name, notes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (role_id, self.project_id, clean_role, clean_actor, clean_notes, now, now),
                )
            connection.commit()

        for role in self.list_roles():
            if role["role_id"] == role_id:
                return role
        raise RuntimeError("保存角色失败")

    def delete_role(self, role_id: str) -> dict[str, Any]:
        clean_id = str(role_id or "").strip()
        if not clean_id:
            raise ValueError("role_id 不能为空")
        with self.database.connection() as connection:
            photos = connection.execute(
                "SELECT file_name FROM cast_album_photos WHERE project_id=? AND role_id=?",
                (self.project_id, clean_id),
            ).fetchall()
            connection.execute(
                "DELETE FROM cast_album_photos WHERE project_id=? AND role_id=?",
                (self.project_id, clean_id),
            )
            deleted = connection.execute(
                "DELETE FROM cast_album_roles WHERE project_id=? AND role_id=?",
                (self.project_id, clean_id),
            ).rowcount
            connection.commit()
        if not deleted:
            raise KeyError(clean_id)
        for photo in photos:
            self._unlink_safe(str(photo["file_name"] or ""))
        return {"deleted": True, "role_id": clean_id}

    def _unlink_safe(self, file_name: str) -> None:
        if not file_name:
            return
        try:
            root = self.album_dir.resolve()
            target = (self.album_dir / Path(file_name).name).resolve()
            if root in target.parents and target.is_file() and not target.is_symlink():
                target.unlink()
        except OSError:
            return

    def add_photo_from_bytes(
        self,
        role_name: str,
        raw_bytes: bytes,
        *,
        content_type: str = "image/jpeg",
        actor_name: str = "",
        source_kind: str = "upload",
        precomputed_embedding: list[float] | None = None,
    ) -> dict[str, Any]:
        if not raw_bytes:
            raise ValueError("图片内容不能为空")
        if len(raw_bytes) > _MAX_PHOTO_BYTES:
            raise ValueError("单张参考照不能超过 5MB")
        ext = _detect_image_ext(raw_bytes, content_type)
        role = self.upsert_role(role_name, actor_name=actor_name)
        role_id = role["role_id"]

        photo_id = f"photo_{hashlib.sha1(raw_bytes).hexdigest()[:10]}_{uuid.uuid4().hex[:6]}"
        file_name = f"{photo_id}{ext}"
        self.album_dir.mkdir(parents=True, exist_ok=True)
        target = self.album_dir / file_name
        target.write_bytes(raw_bytes)

        if precomputed_embedding:
            vector = _normalize(precomputed_embedding)
            status = "ready" if vector else "no_face_detected"
        else:
            vector, status = _extract_face_embedding(target)

        blob = _encode_embedding(vector) if vector else None
        model_tag = active_face_embedding_model() if vector else ""
        now = _now()
        with self.database.connection() as connection:
            connection.execute(
                """
                INSERT INTO cast_album_photos(photo_id, project_id, role_id, file_name, source_kind, embedding, embedding_status, embedding_model, image_bytes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (photo_id, self.project_id, role_id, file_name, source_kind, blob, status, model_tag, sqlite3.Binary(raw_bytes), now),
            )
            connection.execute(
                "UPDATE cast_album_roles SET updated_at=? WHERE project_id=? AND role_id=?",
                (now, self.project_id, role_id),
            )
            connection.commit()

        for updated in self.list_roles():
            if updated["role_id"] == role_id:
                return updated
        return role

    def add_photo_from_identity(
        self,
        role_name: str,
        identity_id: str,
        portrait_path: Path,
        *,
        actor_name: str = "",
    ) -> dict[str, Any]:
        raw_bytes = portrait_path.read_bytes()
        centroid: list[float] = []
        with self.database.connection() as connection:
            rows = connection.execute(
                """
                SELECT embedding, metadata_json FROM identity_observations
                WHERE project_id=? AND identity_id=? AND kind='face' AND embedding IS NOT NULL
                ORDER BY confidence DESC, observation_id
                """,
                (self.project_id, str(identity_id or "")),
            ).fetchall()
        items: list[tuple[list[float], dict[str, Any]]] = []
        for row in rows:
            vec = _decode_embedding(row["embedding"])
            if vec:
                raw_meta = row["metadata_json"] if "metadata_json" in row.keys() else "{}"
                items.append((vec, _parse_obs_meta(raw_meta)))
        vectors = _select_crisp_vectors(items, cache_limit=16)
        if vectors:
            width = len(vectors[0])
            same_width = [vec for vec in vectors if len(vec) == width]
            if same_width:
                centroid = _normalize([sum(v[i] for v in same_width) / len(same_width) for i in range(width)])
        return self.add_photo_from_bytes(
            role_name,
            raw_bytes,
            content_type=mimetypes.guess_type(portrait_path.name)[0] or "image/jpeg",
            actor_name=actor_name,
            source_kind="identity_crop",
            precomputed_embedding=centroid or None,
        )

    def delete_photo(self, photo_id: str) -> dict[str, Any]:
        clean_id = str(photo_id or "").strip()
        if not clean_id:
            raise ValueError("photo_id 不能为空")
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT file_name FROM cast_album_photos WHERE project_id=? AND photo_id=?",
                (self.project_id, clean_id),
            ).fetchone()
            if row is None:
                raise KeyError(clean_id)
            connection.execute(
                "DELETE FROM cast_album_photos WHERE project_id=? AND photo_id=?",
                (self.project_id, clean_id),
            )
            connection.commit()
        self._unlink_safe(str(row["file_name"] or ""))
        return {"deleted": True, "photo_id": clean_id}

    def photo_asset(self, photo_id: str) -> tuple[Path, str]:
        clean_id = str(photo_id or "").strip()
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT file_name, image_bytes FROM cast_album_photos WHERE project_id=? AND photo_id=? LIMIT 1",
                (self.project_id, clean_id),
            ).fetchone()
        if row is None:
            raise LookupError("参考照不存在")
        file_name = Path(str(row["file_name"] or "")).name
        if not file_name:
            raise LookupError("参考照文件名无效")
        root = self.album_dir.resolve()
        path = (self.album_dir / file_name).resolve()
        if root in path.parents and not path.is_symlink() and not path.is_file():
            raw_blob = row["image_bytes"] if "image_bytes" in row.keys() else None
            if raw_blob:
                self.album_dir.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bytes(raw_blob))
            else:
                legacy = (Path.cwd() / "cast_album" / file_name).resolve()
                if legacy.is_file() and not legacy.is_symlink():
                    self.album_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(legacy, path)
        if root not in path.parents or path.is_symlink() or not path.is_file():
            raise LookupError("参考照文件不存在")
        content_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        if content_type not in _IMAGE_TYPES:
            raise LookupError("参考照格式不受支持")
        return path, content_type

    def role_scores_by_identity(self, threshold: float | None = None) -> dict[str, list[dict[str, Any]]]:
        """Compute cosine similarity between each face identity and album role photos (NumPy-accelerated)."""
        with self.database.connection() as connection:
            album_rows = connection.execute(
                """
                SELECT p.photo_id, p.embedding, r.role_id, r.role_name, r.actor_name
                FROM cast_album_photos AS p
                JOIN cast_album_roles AS r
                  ON r.project_id=p.project_id AND r.role_id=p.role_id
                WHERE p.project_id=? AND p.embedding IS NOT NULL
                """,
                (self.project_id,),
            ).fetchall()
            if not album_rows:
                return {}
            obs_rows = connection.execute(
                """
                SELECT o.identity_id, o.embedding, o.metadata_json
                FROM identity_observations AS o
                WHERE o.project_id=? AND o.kind='face' AND o.identity_id IS NOT NULL AND o.embedding IS NOT NULL
                ORDER BY o.confidence DESC, o.observation_id
                """,
                (self.project_id,),
            ).fetchall()

        try:
            import numpy as np  # type: ignore[import-not-found]
        except ImportError:
            np = None  # type: ignore[assignment]

        if np is not None:
            refs_by_width: dict[int, list[tuple[str, str, str, str, Any]]] = defaultdict(list)
            for row in album_rows:
                raw = bytes(row["embedding"])
                if not raw or (len(raw) & 3):
                    continue
                arr = np.frombuffer(raw, dtype="<f4")
                norm = float(np.linalg.norm(arr))
                if norm <= 1e-12:
                    continue
                unit = (arr / norm).astype(np.float32, copy=False)
                refs_by_width[int(unit.shape[0])].append(
                    (
                        str(row["role_id"]),
                        str(row["role_name"]),
                        str(row["actor_name"] or ""),
                        str(row["photo_id"]),
                        unit,
                    )
                )
            if not refs_by_width:
                return {}

            ref_mats = {
                w: np.stack([item[4] for item in items], axis=0)
                for w, items in refs_by_width.items()
            }

            all_by_id: dict[str, list[Any]] = defaultdict(list)
            crisp_by_id: dict[str, list[Any]] = defaultdict(list)
            for row in obs_rows:
                iid = str(row["identity_id"])
                if len(crisp_by_id[iid]) >= 48 and len(all_by_id[iid]) >= 48:
                    continue
                raw = bytes(row["embedding"])
                if not raw or (len(raw) & 3):
                    continue
                arr = np.frombuffer(raw, dtype="<f4")
                norm = float(np.linalg.norm(arr))
                if norm <= 1e-12:
                    continue
                unit = (arr / norm).astype(np.float32, copy=False)
                raw_meta = str(row["metadata_json"] or "") if "metadata_json" in row.keys() else ""
                is_blur = '"is_blurry":true' in raw_meta or '"is_blurry": true' in raw_meta
                if len(all_by_id[iid]) < 48:
                    all_by_id[iid].append(unit)
                if not is_blur and len(crisp_by_id[iid]) < 48:
                    crisp_by_id[iid].append(unit)

            scores_by_identity: dict[str, list[dict[str, Any]]] = {}
            for identity_id, all_vecs in all_by_id.items():
                vecs = crisp_by_id.get(identity_id) or all_vecs
                width = int(vecs[0].shape[0])
                ref_items = refs_by_width.get(width)
                if not ref_items:
                    continue
                same = [v for v in vecs if int(v.shape[0]) == width]
                if not same:
                    continue
                mat = np.stack(same, axis=0)
                cent = np.mean(mat, axis=0)
                cnorm = float(np.linalg.norm(cent))
                if cnorm <= 1e-12:
                    continue
                cent = (cent / cnorm).astype(np.float32, copy=False)
                ref_mat = ref_mats[width]  # (n_refs, D)
                c_sims = ref_mat @ cent  # (n_refs,)
                obs_sims = mat @ ref_mat.T  # (n_obs, n_refs)
                if obs_sims.shape[0] == 1:
                    top_obs = obs_sims[0]
                else:
                    top2 = np.partition(obs_sims, -2, axis=0)[-2:, :]
                    top_obs = np.mean(top2, axis=0)
                combined = 0.55 * c_sims + 0.45 * top_obs
                eff_threshold = float(threshold) if threshold is not None else (0.34 if width >= 256 else 0.35)
                best_by_role: dict[str, dict[str, Any]] = {}
                for idx, sim_val in enumerate(combined):
                    sim = float(sim_val)
                    if sim < eff_threshold:
                        continue
                    role_id, role_name, actor_name, photo_id, _ = ref_items[idx]
                    prev = best_by_role.get(role_id)
                    if prev is None or sim > prev["confidence"]:
                        best_by_role[role_id] = {
                            "role_id": role_id,
                            "role_name": role_name,
                            "actor_name": actor_name,
                            "photo_id": photo_id,
                            "confidence": round(sim, 4),
                        }
                if best_by_role:
                    scores_by_identity[identity_id] = sorted(
                        best_by_role.values(),
                        key=lambda item: -item["confidence"],
                    )
            return scores_by_identity

        album_refs: list[tuple[str, str, str, str, list[float]]] = []
        for row in album_rows:
            vec = _normalize(_decode_embedding(row["embedding"]))
            if vec:
                album_refs.append((
                    str(row["role_id"]),
                    str(row["role_name"]),
                    str(row["actor_name"] or ""),
                    str(row["photo_id"]),
                    vec,
                ))
        if not album_refs:
            return {}

        items_by_identity: dict[str, list[tuple[list[float], dict[str, Any]]]] = defaultdict(list)
        for row in obs_rows:
            vec = _decode_embedding(row["embedding"])
            if vec:
                raw_meta = row["metadata_json"] if "metadata_json" in row.keys() else "{}"
                items_by_identity[str(row["identity_id"])].append((vec, _parse_obs_meta(raw_meta)))

        scores_by_identity = {}
        for identity_id, items in items_by_identity.items():
            vecs = _select_crisp_vectors(items, cache_limit=0)[:48]
            width = len(vecs[0])
            same_width = [v for v in vecs if len(v) == width]
            if not same_width:
                continue
            centroid = _normalize([sum(v[i] for v in same_width) / len(same_width) for i in range(width)])
            if not centroid:
                continue
            best_by_role = {}
            eff_threshold = float(threshold) if threshold is not None else (0.34 if width >= 256 else 0.35)
            for role_id, role_name, actor_name, photo_id, ref_vec in album_refs:
                if len(ref_vec) != width:
                    continue
                c_sim = _cosine(centroid, ref_vec)
                obs_sims = sorted((_cosine(v, ref_vec) for v in same_width), reverse=True)
                top_obs = sum(obs_sims[:2]) / len(obs_sims[:2]) if obs_sims else c_sim
                sim = 0.55 * c_sim + 0.45 * top_obs
                if sim < eff_threshold:
                    continue
                prev = best_by_role.get(role_id)
                if prev is None or sim > prev["confidence"]:
                    best_by_role[role_id] = {
                        "role_id": role_id,
                        "role_name": role_name,
                        "actor_name": actor_name,
                        "photo_id": photo_id,
                        "confidence": round(sim, 4),
                    }
            if best_by_role:
                scores_by_identity[identity_id] = sorted(
                    best_by_role.values(),
                    key=lambda item: -item["confidence"],
                )
        return scores_by_identity

    def reembed_stale_photos(self, target_dim: int = 512, *, target_model: str = "") -> int:
        """Re-extract embeddings for Cast Album photos whose stored vector dim or model is stale."""
        eff_model = str(target_model or "").strip()
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT photo_id, file_name, embedding, embedding_model, image_bytes FROM cast_album_photos WHERE project_id=?",
                (self.project_id,),
            ).fetchall()
        updated = 0
        for row in rows:
            vec = _decode_embedding(row["embedding"])
            stored_model = str(row["embedding_model"] or "").strip() if "embedding_model" in row.keys() else ""
            dim_ok = len(vec) == target_dim
            model_ok = (not eff_model) or (stored_model == eff_model)
            if dim_ok and model_ok:
                continue
            file_name = Path(str(row["file_name"] or "")).name
            if not file_name:
                continue
            path = self.album_dir / file_name
            if not path.is_file():
                raw_blob = row["image_bytes"] if "image_bytes" in row.keys() else None
                if raw_blob:
                    self.album_dir.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(bytes(raw_blob))
            if path.is_file() and not path.is_symlink():
                new_vec, status = _extract_face_embedding(path)
                if new_vec and len(new_vec) == target_dim:
                    with self.database.connection() as connection:
                        connection.execute(
                            "UPDATE cast_album_photos SET embedding=?, embedding_status=?, embedding_model=? WHERE project_id=? AND photo_id=?",
                            (_encode_embedding(new_vec), status, eff_model or active_face_embedding_model(), self.project_id, str(row["photo_id"])),
                        )
                        connection.commit()
                    updated += 1
        return updated

    def match_face_identities(self, threshold: float | None = None) -> dict[str, Any]:
        # Opportunistically extract/upgrade embeddings for pending, legacy 128d, or old-model photos.
        model_tag = active_face_embedding_model()
        self.reembed_stale_photos(target_dim=512, target_model=model_tag)
        with self.database.connection() as connection:
            pending = connection.execute(
                "SELECT photo_id, file_name FROM cast_album_photos WHERE project_id=? AND embedding IS NULL",
                (self.project_id,),
            ).fetchall()
        for row in pending:
            file_name = Path(str(row["file_name"] or "")).name
            if not file_name:
                continue
            path = self.album_dir / file_name
            if path.is_file() and not path.is_symlink():
                vec, status = _extract_face_embedding(path)
                blob = _encode_embedding(vec) if vec else None
                with self.database.connection() as connection:
                    connection.execute(
                        "UPDATE cast_album_photos SET embedding=?, embedding_status=?, embedding_model=? WHERE project_id=? AND photo_id=?",
                        (blob, status, model_tag if vec else "", self.project_id, str(row["photo_id"])),
                    )
                    connection.commit()

        scores = self.role_scores_by_identity(threshold=threshold)
        with self.database.connection() as connection:
            face_rows = connection.execute(
                "SELECT identity_id, role_name, metadata_json FROM identities WHERE project_id=? AND kind='face'",
                (self.project_id,),
            ).fetchall()
            ready_roles = connection.execute(
                "SELECT COUNT(DISTINCT role_id) FROM cast_album_photos WHERE project_id=? AND embedding IS NOT NULL",
                (self.project_id,),
            ).fetchone()

        suggestions: list[dict[str, Any]] = []
        for row in face_rows:
            identity_id = str(row["identity_id"] or "")
            matches = scores.get(identity_id) or []
            if not matches:
                continue
            best = matches[0]
            confirmed = False
            try:
                import json

                meta = json.loads(str(row["metadata_json"] or "{}"))
                confirmed = bool(isinstance(meta, dict) and meta.get("human_confirmed"))
            except ValueError:
                confirmed = False
            suggestions.append(
                {
                    "identity_id": identity_id,
                    "role_name": best["role_name"],
                    "actor_name": best["actor_name"],
                    "confidence": best["confidence"],
                    "photo_id": best["photo_id"],
                    "confirmed": confirmed,
                }
            )
        suggestions.sort(key=lambda item: -item["confidence"])
        return {
            "contract": "cast_album_match.v1",
            "project_id": self.project_id,
            "album_roles_with_embeddings": int(ready_roles[0] or 0) if ready_roles else 0,
            "total_face_identities": len(face_rows),
            "suggestions": suggestions,
        }


__all__ = ["CastAlbumStore", "clean_script_role_name", "parse_script_speaker", "project_output_dir"]


_GENERIC_SPEAKERS = {"旁白", "旁白/解说", "画外音", "os", "OS", "动作", "人物", "场头"}
_NON_ROLE_SPEAKERS = {
    "旁白", "旁白/解说", "解说", "画外音", "os", "vo", "字幕", "花字", "动作", "人物",
    "场头", "时间", "地点", "场景", "集尾钩子", "片头", "片尾", "音效", "音乐", "bgm",
    "众人", "大家", "群众", "村民们",
}
_NON_ROLE_PREFIXES = ("【", "[", "（", "(", "△", "#", "-", "*", "—", "第", "场景", "时间", "地点", "人物", "集尾", "片头", "片尾")
_NON_ROLE_PUNCT = set("，。！？；…、【】[]()（）:：\"'“”《》/")
_TECH_SHOT_KEYWORDS = (
    "字幕", "特写", "近景", "中景", "全景", "远景", "空镜", "转场", "闪回",
    "黑屏", "白屏", "花字", "镜头", "画面", "音效", "配乐", "片头", "片尾",
    "集尾", "钩子", "标题", "场次", "切镜", "淡入", "淡出", "旁白", "解说",
)
_PROP_NON_ROLE_KEYWORDS = (
    "公告", "通知", "倡议书", "协议书", "保证书", "起诉书", "合同", "遗嘱",
    "招牌", "牌匾", "横幅", "标语", "海报", "传单", "名片",
    "大屏幕", "屏幕", "手机", "微信", "短信", "信息", "来电",
    "回单", "账单", "清单", "明细", "发票", "收据", "小票", "存折", "银行卡",
    "提示音", "播报", "系统音", "铃声", "闹钟",
)
_OFFSCREEN_SUFFIXES = (
    "内心独白", "画外音", "电话音", "电话里", "内心", "独白", "混响", "电话", "语音", "广播", "OS", "os", "VO", "vo",
)
_MANNER_SUFFIXES = (
    "压低声音", "小声", "低声", "冷声", "尖声", "轻声", "大声", "怒声", "沉声", "颤声", "厉声",
    "急声", "柔声", "哑声", "笑声", "哭声", "喊声", "冷笑", "轻笑", "大笑", "苦笑", "讥笑",
    "嘲笑", "怒吼", "大喊", "嘶吼", "哽咽", "惊呼", "尖叫", "冷哼", "喃喃", "自语", "怒道",
    "笑道", "哭道", "喊道", "问道", "答道", "嘀咕", "咆哮", "着急", "慌张", "激动", "委屈",
    "愤怒", "害怕", "惊讶", "叹气", "犹豫", "试探", "催促", "打断", "插话", "接话", "附和",
    "反驳", "质问", "威胁", "安慰", "解释", "回忆", "咬牙", "摇头", "点头", "起身", "转身",
    "回头", "微笑",
)


def parse_script_speaker(value: object) -> tuple[str, bool]:
    """Extract (clean_role_name, is_offscreen) from a script speaker label."""
    import re

    text = " ".join(str(value or "").strip().split())
    text = text.rstrip(":：").strip()
    if not text:
        return "", False
    if any(kw in text for kw in _TECH_SHOT_KEYWORDS):
        return "", False
    if any(kw in text for kw in _PROP_NON_ROLE_KEYWORDS):
        return "", False

    is_offscreen = False
    paren_match = re.search(r"[（(]([^）)]{1,10})[）)]$", text)
    if paren_match:
        inner = paren_match.group(1).casefold()
        if any(cue in inner for cue in ("画外音", "旁白", "内心", "独白", "混响", "电话", "os", "vo")):
            is_offscreen = True
        text = text[:paren_match.start()].strip()

    for _ in range(2):
        changed = False
        for suf in _OFFSCREEN_SUFFIXES:
            if text.endswith(suf) and len(text) - len(suf) >= 2:
                text = text[: -len(suf)].strip()
                is_offscreen = True
                changed = True
                break
        if not changed:
            for suf in _MANNER_SUFFIXES:
                if text.endswith(suf) and len(text) - len(suf) >= 2:
                    text = text[: -len(suf)].strip()
                    changed = True
                    break
        if not changed:
            m = re.search(r"[小低冷尖轻大怒沉颤厉急柔哑笑哭喊闷嘶]声$", text)
            if m and len(text) - 2 >= 2:
                text = text[:-2].strip()
                changed = True
        if not changed:
            break

    if not text or len(text) > 10:
        return "", False
    if text.startswith(_NON_ROLE_PREFIXES):
        return "", False
    if any(ch in _NON_ROLE_PUNCT for ch in text):
        return "", False
    if text.casefold() in _NON_ROLE_SPEAKERS:
        return "", False
    return text, is_offscreen


def clean_script_role_name(value: object) -> str:
    """Return a clean short character name, or '' for script cues/hooks/sentences."""
    return parse_script_speaker(value)[0]


def extract_project_script_characters(project: Any) -> list[str]:
    """Best-effort extract unique script character names ordered by frequency."""
    import json
    import re

    segments: list[dict[str, Any]] = []
    raw_segments = getattr(project, "script_segments", None)
    if isinstance(raw_segments, list):
        segments = [item for item in raw_segments if isinstance(item, dict)]
    if not segments:
        script_obj = getattr(project, "script", None)
        if isinstance(script_obj, dict) and isinstance(script_obj.get("segments"), list):
            segments = [item for item in script_obj["segments"] if isinstance(item, dict)]
    if not segments:
        output_dir = project_output_dir(project)
        for candidate in (output_dir / "script.json", output_dir / "segments.json", output_dir / "script_segments.json"):
            if candidate.is_file():
                try:
                    loaded = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(loaded, list):
                        segments = [item for item in loaded if isinstance(item, dict)]
                        break
                    if isinstance(loaded, dict) and isinstance(loaded.get("segments"), list):
                        segments = [item for item in loaded["segments"] if isinstance(item, dict)]
                        break
                except (OSError, ValueError):
                    continue

    counts: dict[str, int] = defaultdict(int)
    for seg in segments:
        speaker = clean_script_role_name(seg.get("speaker"))
        if speaker:
            counts[speaker] += 1
        if str(seg.get("type", "") or "") == "characters":
            raw = re.sub(r"^人物[:：]?\s*", "", str(seg.get("text", "") or seg.get("raw_text", "") or ""))
            for part in re.split(r"[,，、/\s]+", raw):
                name = clean_script_role_name(part)
                if name:
                    counts[name] += 1

    # Prefix folding: fold rare "BaseName + short cue" (e.g. "许长安咬牙") into established "BaseName"
    enum_chars = set("甲乙丙丁戊己庚辛123456789一二三四五六七八九")
    bases = [b for b, c in counts.items() if len(b) >= 2 and c >= 3]
    bases.sort(key=len, reverse=True)
    for name in list(counts.keys()):
        if len(name) < 3:
            continue
        for base in bases:
            if name == base or not name.startswith(base):
                continue
            suffix = name[len(base):]
            if 1 <= len(suffix) <= 4 and suffix not in enum_chars and counts[name] <= max(3, int(0.25 * counts[base])):
                counts[base] += counts.pop(name)
                break

    return [name for name, _count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def recrop_face_portraits(
    database: WorkspaceDatabase,
    project: Any,
    *,
    max_samples_per_identity: int = 4,
) -> dict[str, int]:
    """Re-crop existing face observations into head-and-shoulders thumbnails."""
    import json
    import subprocess
    import tempfile

    from .face_quality import (
        compute_centered_portrait_crop,
        face_frontal_score,
        face_image_metrics,
        face_observation_rank,
    )

    project_id = str(getattr(project, "project_id", "") or "")
    output_dir = project_output_dir(project)
    crop_dir = output_dir / "face_crops"
    clips = getattr(project, "clips", {})
    if not isinstance(clips, dict):
        clips = {}

    try:
        import cv2  # type: ignore[import-not-found]
    except Exception:
        return {
            "updated_identities": 0,
            "updated_crops": 0,
            "skipped": 0,
            "monochrome_identities": 0,
            "blurry_identities": 0,
        }

    with database.connection() as connection:
        rows = connection.execute(
            """
            SELECT observation_id, identity_id, clip_id, start, confidence, metadata_json
            FROM identity_observations
            WHERE project_id=? AND kind='face' AND identity_id IS NOT NULL
            ORDER BY identity_id, confidence DESC, observation_id
            """,
            (project_id,),
        ).fetchall()

    by_identity: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        by_identity[str(row["identity_id"] or "")].append(row)

    updated_identities = 0
    updated_crops = 0
    skipped = 0
    monochrome_identities = 0
    blurry_identities = 0

    for _identity_id, obs_list in by_identity.items():
        parsed_entries: list[tuple[Any, dict[str, Any], bool]] = []
        for row in obs_list:
            try:
                meta = json.loads(str(row["metadata_json"] or "{}"))
            except ValueError:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            meta_dirty = False
            if isinstance(meta.get("landmarks"), list) and len(meta["landmarks"]) >= 10:
                new_fs = face_frontal_score(meta.get("landmarks"), meta.get("bbox"))
                if meta.get("frontal_score") != new_fs:
                    meta["frontal_score"] = new_fs
                    meta_dirty = True
            if (
                "is_monochrome" not in meta
                or "is_blurry" not in meta
                or "sharpness" not in meta
                or "eye_open_score" not in meta
                or "edge_clipped" not in meta
            ):
                src_p = Path(str(meta.get("source_frame_path", meta.get("frame_path", "")) or ""))
                bbox_val = meta.get("bbox")
                metrics: dict[str, Any] = {}
                if src_p.is_file() and not src_p.is_symlink() and isinstance(bbox_val, list) and len(bbox_val) >= 4:
                    src_img = cv2.imread(str(src_p))
                    if src_img is not None and getattr(src_img, "size", 0) > 0:
                        sh, sw = src_img.shape[:2]
                        _, _, _, _, clipped = compute_centered_portrait_crop(sw, sh, bbox_val)
                        metrics = face_image_metrics(src_img, bbox_val, landmarks=meta.get("landmarks"))
                        metrics["edge_clipped"] = clipped
                        metrics["frame_width"] = sw
                        metrics["frame_height"] = sh
                if not metrics:
                    crop_p = Path(str(meta.get("face_crop_path", "") or ""))
                    if crop_p.is_file() and not crop_p.is_symlink():
                        crop_img = cv2.imread(str(crop_p))
                        metrics = face_image_metrics(crop_img, wide_crop=crop_p.name.startswith("hs-"))
                if metrics:
                    meta.update(metrics)
                    meta_dirty = True
            parsed_entries.append((row, meta, meta_dirty))

        # Write back any newly measured quality metrics even if we don't recrop all observations
        dirty_updates = [
            (json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True), project_id, str(row["observation_id"]))
            for row, meta, dirty in parsed_entries
            if dirty
        ]
        if dirty_updates:
            with database.connection() as connection:
                connection.executemany(
                    "UPDATE identity_observations SET metadata_json=? WHERE project_id=? AND observation_id=?",
                    dirty_updates,
                )
                connection.commit()

        mono_count = sum(1 for _r, m, _d in parsed_entries if m.get("is_monochrome") is True)
        blur_measured = [m for _r, m, _d in parsed_entries if isinstance(m.get("is_blurry"), bool)]
        if mono_count >= 1 and mono_count / max(1, len(parsed_entries)) >= 0.6:
            monochrome_identities += 1
        if blur_measured and all(m.get("is_blurry") is True for m in blur_measured):
            blurry_identities += 1

        ordered = sorted(
            parsed_entries,
            key=lambda entry: face_observation_rank(entry[1], float(entry[0]["confidence"] or 0)),
            reverse=True,
        )
        id_updated = 0
        for row, meta, _dirty in ordered:
            if id_updated >= max_samples_per_identity:
                break
            bbox = meta.get("bbox")
            if not isinstance(bbox, list) or len(bbox) < 4:
                skipped += 1
                continue

            source_frame = Path(str(meta.get("source_frame_path", meta.get("frame_path", "")) or ""))
            temp_frame: Path | None = None
            image = None
            if source_frame.is_file() and not source_frame.is_symlink():
                image = cv2.imread(str(source_frame))
            if image is None:
                clip_id = str(row["clip_id"] or "")
                clip = clips.get(clip_id) if isinstance(clips, dict) else None
                resolver = getattr(project, "resolve_media_path", None)
                resolved_path = resolver(clip) if callable(resolver) and isinstance(clip, dict) else ""
                media_path = Path(str(resolved_path or (clip.get("media_path", "") if isinstance(clip, dict) else "") or ""))
                if media_path.is_file():
                    source_time = float(meta.get("source_time", row["start"]) or 0)
                    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                        temp_frame = Path(tmp.name)
                    try:
                        subprocess.run(
                            ["ffmpeg", "-y", "-ss", f"{max(0.0, source_time):.3f}", "-i", str(media_path), "-frames:v", "1", "-q:v", "2", str(temp_frame)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                            check=False,
                        )
                        if temp_frame.is_file() and temp_frame.stat().st_size > 0:
                            image = cv2.imread(str(temp_frame))
                    except Exception:
                        image = None
                    finally:
                        if temp_frame is not None and temp_frame.is_file():
                            temp_frame.unlink(missing_ok=True)
            if image is None or getattr(image, "size", 0) == 0:
                skipped += 1
                continue

            h, w = image.shape[:2]
            left, top, right, bottom, edge_clipped = compute_centered_portrait_crop(w, h, bbox)
            if right - left < 24 or bottom - top < 24:
                skipped += 1
                continue
            crop = image[top:bottom, left:right]
            if crop is None or getattr(crop, "size", 0) == 0:
                skipped += 1
                continue
            crop_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(f"{row['observation_id']}|{left}:{top}:{right}:{bottom}".encode("utf-8")).hexdigest()[:16]
            target = crop_dir / f"c2-{digest}.jpg"
            if cv2.imwrite(str(target), crop):
                meta["face_crop_path"] = str(target)
                meta["edge_clipped"] = edge_clipped
                meta["frame_width"] = w
                meta["frame_height"] = h
                refreshed_metrics = face_image_metrics(image, bbox, landmarks=meta.get("landmarks"))
                if refreshed_metrics:
                    meta.update(refreshed_metrics)
                with database.connection() as connection:
                    connection.execute(
                        "UPDATE identity_observations SET metadata_json=? WHERE project_id=? AND observation_id=?",
                        (json.dumps(meta, ensure_ascii=False, separators=(",", ":"), sort_keys=True), project_id, str(row["observation_id"])),
                    )
                    connection.commit()
                id_updated += 1
                updated_crops += 1
        if id_updated > 0:
            updated_identities += 1

    return {
        "updated_identities": updated_identities,
        "updated_crops": updated_crops,
        "skipped": skipped,
        "monochrome_identities": monochrome_identities,
        "blurry_identities": blurry_identities,
    }
