from __future__ import annotations

import inspect
import json
import mimetypes
import urllib.parse
from pathlib import Path
from typing import Any

from .face_quality import cached_crop_metrics, cached_frame_eye_metrics, face_observation_rank
from .identity_library import IdentityLibrary
from .identity_role_inference import install_identity_role_inference
from .workspace_db import WorkspaceDatabase

_INSTALLED = False
_IDENTITY_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _library(project: Any, *, read_only: bool = False) -> IdentityLibrary:
    workspace_id = str(getattr(project, "workspace_id", "") or "").strip()
    if not workspace_id:
        raise ValueError("identity library 需要稳定 workspace_id")
    return IdentityLibrary(
        WorkspaceDatabase(workspace_id, read_only=read_only),
        str(project.project_id),
        install_guard=not read_only,
    )


def _read_library(project: Any) -> IdentityLibrary:
    """Open the read model without breaking narrow test/integration adapters.

    The production factory accepts ``read_only``.  A few embedding callers
    provide a legacy one-argument factory, so detect that shape explicitly
    instead of turning a compatibility TypeError into a silent writable read.
    """
    factory = _library
    try:
        parameters = inspect.signature(factory).parameters.values()
        supports_flag = any(
            parameter.name == "read_only"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )
    except (TypeError, ValueError):
        supports_flag = True
    return factory(project, read_only=True) if supports_flag else factory(project)


def _decorate_rows(project: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach portable visual metadata while keeping filesystem paths server-side."""
    clips = getattr(project, "clips", {})
    if not isinstance(clips, dict):
        clips = {}
    for row in rows:
        example = row.get("example") if isinstance(row.get("example"), dict) else None
        if example is not None:
            portable_example = dict(example)
            face_crop_path = str(portable_example.pop("face_crop_path", "") or "").strip()
            raw_crop_paths = portable_example.pop("face_crop_paths", [])
            portable_example.pop("source_frame_path", None)
            sample_count = len([p for p in raw_crop_paths if str(p or "").strip()]) if isinstance(raw_crop_paths, list) else 0
            if sample_count == 0 and face_crop_path:
                sample_count = 1
            portable_example["portrait_sample_count"] = sample_count if str(row.get("kind", "") or "") == "face" else 0
            portable_example["portrait_available"] = (
                str(row.get("kind", "") or "") == "face" and sample_count > 0
            )
            row["example"] = portable_example

        occurrences = row.get("occurrences", [])
        if not isinstance(occurrences, list):
            continue
        for occurrence in occurrences:
            if not isinstance(occurrence, dict):
                continue
            clip_id = str(occurrence.get("clip_id", "") or "")
            clip = clips.get(clip_id)
            if not isinstance(clip, dict):
                continue
            occurrence["media_id"] = str(clip.get("media_id", "") or "")
            occurrence["name"] = str(clip.get("name", "") or clip.get("display_name", "") or clip_id)
            occurrence["shot_type"] = str(clip.get("shot_type", "") or "unknown")
            try:
                duration = float(clip.get("duration", 0) or 0)
            except (TypeError, ValueError):
                duration = 0.0
            if duration > 0:
                occurrence["duration"] = duration
    return rows


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _portrait_asset(
    project: Any,
    identity_id: str,
    sample_index: int = 0,
    *,
    ignore_cover: bool = False,
) -> tuple[Path, str]:
    """Resolve one stored face crop with a single DB lookup and no client-supplied path."""
    library = _read_library(project)
    with library.database.connection() as connection:
        cursor = connection.execute(
            """
            SELECT i.kind, i.metadata_json AS identity_meta_json,
                   o.confidence, o.start, o.end, o.observation_id, o.metadata_json
            FROM identities AS i
            LEFT JOIN identity_observations AS o
              ON o.project_id=i.project_id AND o.identity_id=i.identity_id
            WHERE i.project_id=? AND i.identity_id=?
            ORDER BY o.confidence DESC, (o.end-o.start) DESC, o.observation_id
            """,
            (library.project_id, str(identity_id or "")),
        )
        if hasattr(cursor, "fetchall"):
            rows = cursor.fetchall()
        else:
            one = cursor.fetchone()
            rows = [one] if one is not None else []
    if not rows:
        raise LookupError("identity 不存在")
    if str(_row_get(rows[0], "kind", "") or "") != "face":
        raise LookupError("这个身份没有人脸图")

    try:
        identity_meta = json.loads(str(_row_get(rows[0], "identity_meta_json", "{}") or "{}"))
    except (TypeError, ValueError):
        identity_meta = {}
    if not isinstance(identity_meta, dict):
        identity_meta = {}

    parsed_rows: list[tuple[Any, dict[str, Any]]] = []
    for row in rows:
        try:
            metadata = json.loads(str(_row_get(row, "metadata_json", "{}") or "{}"))
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        parsed_rows.append((row, metadata))

    parsed_rows.sort(
        key=lambda pair: face_observation_rank(
            pair[1],
            float(_row_get(pair[0], "confidence", 0) or 0),
            float(_row_get(pair[0], "end", 0) or 0) - float(_row_get(pair[0], "start", 0) or 0),
            prefer_crop=True,
        ),
        reverse=True,
    )

    # Auto-measure sharpness/color/eye-openness on top candidate crops when not yet persisted
    enriched_head: list[tuple[Any, dict[str, Any]]] = []
    for row, metadata in parsed_rows[:12]:
        raw_path = str(metadata.get("face_crop_path", "") or "").strip()
        if raw_path and "sharpness" not in metadata:
            metrics = cached_crop_metrics(raw_path)
            if metrics:
                metadata = {**metadata, **metrics}
        if "eye_open_score" not in metadata or "edge_clipped" not in metadata:
            src_frame = str(metadata.get("source_frame_path", metadata.get("frame_path", "")) or "").strip()
            if src_frame:
                frame_metrics = cached_frame_eye_metrics(src_frame, metadata.get("bbox"), metadata.get("landmarks"))
                if frame_metrics:
                    metadata = {**metadata, **frame_metrics}
        enriched_head.append((row, metadata))
    enriched_head.sort(
        key=lambda pair: face_observation_rank(
            pair[1],
            float(_row_get(pair[0], "confidence", 0) or 0),
            float(_row_get(pair[0], "end", 0) or 0) - float(_row_get(pair[0], "start", 0) or 0),
            prefer_crop=True,
        ),
        reverse=True,
    )
    parsed_rows = enriched_head + parsed_rows[12:]

    valid_crops: list[tuple[Path, str]] = []
    seen_paths: set[str] = set()
    saw_missing_or_symlink = False
    for _row, metadata in parsed_rows:
        raw_path = str(metadata.get("face_crop_path", "") or "").strip()
        if not raw_path or raw_path in seen_paths:
            continue
        seen_paths.add(raw_path)
        path = Path(raw_path).expanduser()
        try:
            if path.is_symlink() or not path.is_file():
                saw_missing_or_symlink = True
                continue
        except OSError:
            saw_missing_or_symlink = True
            continue
        content_type = mimetypes.guess_type(path.name)[0] or ""
        if content_type in _IDENTITY_IMAGE_TYPES:
            valid_crops.append((path, content_type))

    if not ignore_cover:
        cover_raw = str(identity_meta.get("cover_crop_path", "") or "").strip()
        if cover_raw:
            cover_path = Path(cover_raw).expanduser()
            try:
                if not cover_path.is_symlink() and cover_path.is_file():
                    cover_ct = mimetypes.guess_type(cover_path.name)[0] or ""
                    if cover_ct in _IDENTITY_IMAGE_TYPES:
                        valid_crops = [(p, ct) for p, ct in valid_crops if str(p) != str(cover_path)]
                        valid_crops.insert(0, (cover_path, cover_ct))
            except OSError:
                pass

    if not valid_crops:
        if saw_missing_or_symlink:
            raise LookupError("人脸裁切图不存在")
        raise LookupError("这个身份还没有人脸裁切图")
    idx = max(0, min(sample_index, len(valid_crops) - 1))
    return valid_crops[idx]


def install_identity_api_runtime() -> None:
    """Expose device-local identity labels and visual evidence to the native Desktop App.

    The adapter never exposes embeddings and never promotes inferred role
    candidates to human-confirmed labels without an explicit POST from the App.
    Portrait requests are identity-addressed: the client cannot provide a local
    filesystem path, and the surface only serves the stored face crop, never the
    complete source camera frame.
    """

    global _INSTALLED
    if _INSTALLED:
        return

    install_identity_role_inference()

    from . import web_server

    original_capabilities = web_server.WorkspaceService.capabilities
    original_make_handler = web_server.make_handler

    def capabilities_with_identity(service: Any, agent: dict[str, Any]) -> dict[str, Any]:
        payload = original_capabilities(service, agent)
        payload["identity_library"] = {
            "read": True,
            "app_write": True,
            "agent_write": False,
            "device_local": True,
            "embeddings_exposed": False,
            "portrait_read": True,
            "portrait_uses_face_crop": True,
            "role_candidates_require_confirmation": True,
        }
        return payload

    def make_handler_with_identity(service: Any, web_root: Path):
        BaseHandler = original_make_handler(service, web_root)

        class Handler(BaseHandler):
            def _stream_image(self, path: Path, content_type: str, cache_max_age: int = 60) -> None:
                try:
                    size = path.stat().st_size
                except OSError as error:
                    raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "图片不可读") from error
                self.send_response(web_server.HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", f"private, max-age={cache_max_age}")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    with path.open("rb") as handle:
                        while True:
                            chunk = handle.read(256 * 1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _identity_portrait(self, project: Any, identity_id: str, sample_index: int = 0) -> None:
                try:
                    path, content_type = _portrait_asset(project, identity_id, sample_index=sample_index)
                except LookupError as error:
                    raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, str(error)) from error
                self._stream_image(path, content_type, cache_max_age=60)

            def _cast_album(self, project: Any):
                from .cast_album import CastAlbumStore, project_output_dir

                workspace_id = str(getattr(project, "workspace_id", "") or "")
                return CastAlbumStore(WorkspaceDatabase(workspace_id), project.project_id, project_output_dir(project))

            def _app_get(self, parsed):
                parts = web_server._parts(parsed.path)
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "merge-suggestions"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    suggestions = _read_library(project).merge_suggestions()
                    self._send_json(
                        {
                            "contract": "identity_merge_suggestions.v1",
                            "project_id": str(project.project_id),
                            "suggestions": suggestions,
                        }
                    )
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[6] == "portrait"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    query = urllib.parse.parse_qs(parsed.query)
                    try:
                        sample_index = int((query.get("sample") or ["0"])[0] or "0")
                    except ValueError:
                        sample_index = 0
                    self._identity_portrait(project, parts[5], sample_index=sample_index)
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                ):
                    from .cast_album import extract_project_script_characters

                    self._local_only()
                    project = service.project(parts[3])
                    roles = self._cast_album(project).list_roles()
                    self._send_json(
                        {
                            "contract": "cast_album.v1",
                            "project_id": str(project.project_id),
                            "roles": roles,
                            "script_characters": extract_project_script_characters(project),
                        }
                    )
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                    and parts[5] == "photos"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    try:
                        path, content_type = self._cast_album(project).photo_asset(urllib.parse.unquote(parts[6]))
                    except LookupError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, str(error)) from error
                    self._stream_image(path, content_type, cache_max_age=300)
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    query = urllib.parse.parse_qs(parsed.query)
                    kind = str((query.get("kind") or [""])[0] or "").strip()
                    try:
                        rows = _decorate_rows(project, _read_library(project).list(kind))
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(
                        {
                            "contract": "identity_library.v1",
                            "project_id": str(project.project_id),
                            "kind": kind,
                            "identities": rows,
                            "semantics": {
                                "device_local": True,
                                "embeddings_exposed": False,
                                "suggestions_are_authority": False,
                                "human_confirmation_required": True,
                                "face_portrait_uses_face_crop": True,
                                "full_frame_portrait_fallback": False,
                            },
                        }
                    )
                    return
                return super()._app_get(parsed)

            def _app_post(self, parsed):
                parts = web_server._parts(parsed.path)
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "merge"
                ):
                    # 人工裁决：把拆碎的候选身份合并回一个（merge 会迁移全部
                    # 观察记录并删除来源身份）。
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    target = str(body.get("target_identity_id", "") or "").strip()
                    sources = body.get("source_identity_ids", [])
                    if not isinstance(sources, list):
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, "source_identity_ids 必须是数组")
                    library = _library(project)
                    try:
                        row = library.merge(
                            target,
                            [str(value or "") for value in sources],
                        )
                        label = str(body.get("label", "") or "").strip()
                        role_name = str(body.get("role_name", "") or "").strip()
                        if label or role_name:
                            row = library.update(target, label=label or str(row.get("label", "") or ""), role_name=role_name or str(row.get("role_name", "") or ""))
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "identity 不存在") from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    row = _decorate_rows(project, [row])[0]
                    self._send_json(
                        {
                            "contract": "identity_library.v1",
                            "project_id": str(project.project_id),
                            "identity": row,
                            "merged_from": [str(value or "") for value in sources],
                        }
                    )
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    identity_id = str(body.get("identity_id", "") or "").strip()
                    if not identity_id:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, "identity_id 不能为空")
                    try:
                        disposition = body.get("disposition")
                        raw_confirmed = body.get("confirmed")
                        row = _library(project).update(
                            identity_id,
                            label=str(body.get("label", "") or ""),
                            role_name=str(body.get("role_name", "") or ""),
                            disposition=str(disposition) if disposition is not None else None,
                            merge_same_role=bool(body.get("merge_same_role", False)),
                            confirmed=bool(raw_confirmed) if raw_confirmed is not None else None,
                        )
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "identity 不存在") from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    row = _decorate_rows(project, [row])[0]
                    self._send_json(
                        {
                            "contract": "identity_library.v1",
                            "project_id": str(project.project_id),
                            "identity": row,
                        }
                    )
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                    and parts[5] == "roles"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    try:
                        role = self._cast_album(project).upsert_role(
                            str(body.get("role_name", "") or ""),
                            actor_name=str(body.get("actor_name", "") or ""),
                            notes=str(body.get("notes", "") or ""),
                        )
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json({"contract": "cast_album.v1", "project_id": str(project.project_id), "role": role})
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                    and parts[5] == "roles"
                    and parts[6] == "delete"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    try:
                        result = self._cast_album(project).delete_role(str(body.get("role_id", "") or ""))
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "角色不存在") from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(result)
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                    and parts[5] == "photos"
                ):
                    import base64

                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    role_name = str(body.get("role_name", "") or "")
                    actor_name = str(body.get("actor_name", "") or "")
                    source_identity_id = str(body.get("source_identity_id", "") or "").strip()
                    album = self._cast_album(project)
                    try:
                        if source_identity_id:
                            portrait_path, _ct = _portrait_asset(project, source_identity_id)
                            role = album.add_photo_from_identity(
                                role_name,
                                source_identity_id,
                                portrait_path,
                                actor_name=actor_name,
                            )
                        else:
                            raw_b64 = str(body.get("image_base64", "") or "").strip()
                            content_type = "image/jpeg"
                            if raw_b64.startswith("data:") and "," in raw_b64:
                                header, raw_b64 = raw_b64.split(",", 1)
                                if ";" in header:
                                    content_type = header[5:].split(";", 1)[0] or "image/jpeg"
                            if not raw_b64:
                                raise ValueError("请提供参考照图片或人脸身份")
                            raw_bytes = base64.b64decode(raw_b64, validate=True)
                            role = album.add_photo_from_bytes(
                                role_name,
                                raw_bytes,
                                content_type=content_type,
                                actor_name=actor_name,
                            )
                    except LookupError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, str(error)) from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json({"contract": "cast_album.v1", "project_id": str(project.project_id), "role": role})
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                    and parts[5] == "photos"
                    and parts[6] == "delete"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    try:
                        result = self._cast_album(project).delete_photo(str(body.get("photo_id", "") or ""))
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "参考照不存在") from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(result)
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "batch-disposition"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    raw_ids = body.get("identity_ids", [])
                    if not isinstance(raw_ids, list):
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, "identity_ids 必须是数组")
                    try:
                        raw_confirmed = body.get("confirmed")
                        rows = _library(project).set_disposition_batch(
                            [str(v or "") for v in raw_ids],
                            disposition=str(body.get("disposition", "") or ""),
                            role_name=str(body.get("role_name", "") or ""),
                            confirmed=bool(raw_confirmed) if raw_confirmed is not None else None,
                        )
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    rows = _decorate_rows(project, rows)
                    self._send_json({"contract": "identity_library.v1", "project_id": str(project.project_id), "identities": rows})
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "set-cover"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    iid = str(body.get("identity_id", "") or "").strip()
                    try:
                        s_idx = int(body.get("sample_index", 0) or 0)
                    except (TypeError, ValueError):
                        s_idx = 0
                    try:
                        path, _ct = _portrait_asset(project, iid, sample_index=s_idx, ignore_cover=False)
                        updated = _decorate_rows(project, [_library(project).set_cover_crop(iid, str(path))])[0]
                    except LookupError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, str(error)) from error
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "identity 不存在") from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json({"identity": updated})
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "recrop-portraits"
                ):
                    from .cast_album import recrop_face_portraits

                    self._local_only()
                    project = service.project(parts[3])
                    workspace_id = str(getattr(project, "workspace_id", "") or "")
                    result = recrop_face_portraits(WorkspaceDatabase(workspace_id), project)
                    self._send_json({"contract": "identity_recrop.v1", "project_id": str(project.project_id), **result})
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "detach-take"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    body = web_server._body(self)
                    iid = str(body.get("identity_id", "") or "").strip()
                    gid = str(body.get("group_id", "") or "").strip()
                    try:
                        detached = _library(project).detach_take(iid, gid)
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "人物或 Take 观察记录不存在") from error
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    decorated = _decorate_rows(project, [detached["source_identity"], detached["detached_identity"]])
                    self._send_json(
                        {
                            "contract": "identity_library.v1",
                            "project_id": str(project.project_id),
                            "source_identity": decorated[0],
                            "detached_identity": decorated[1],
                        }
                    )
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "identities"
                    and parts[5] == "recluster-faces"
                ):
                    from .identity_index import IdentityIndexer

                    self._local_only()
                    project = service.project(parts[3])
                    workspace_id = str(getattr(project, "workspace_id", "") or "").strip()
                    config = getattr(project, "config", None)
                    if not workspace_id or config is None:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, "当前项目缺少配置文件，无法重新归类")
                    indexer = IdentityIndexer(workspace_id, str(project.project_id), config)
                    snapshots = indexer._snapshot_human_confirmed_faces()
                    changed = indexer._rebuild_face_clusters_global(human_snapshots=snapshots)
                    self._send_json(
                        {
                            "contract": "identity_recluster.v1",
                            "project_id": str(project.project_id),
                            "changed": int(changed),
                            "confirmed_anchors": len(snapshots),
                        }
                    )
                    return
                if (
                    len(parts) == 6
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "cast-album"
                    and parts[5] == "match"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    self._send_json(self._cast_album(project).match_face_identities())
                    return
                return super()._app_post(parsed)

        return Handler

    web_server.WorkspaceService.capabilities = capabilities_with_identity
    web_server.make_handler = make_handler_with_identity
    _INSTALLED = True


__all__ = ["install_identity_api_runtime"]
