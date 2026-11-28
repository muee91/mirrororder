from __future__ import annotations

from pathlib import Path
from typing import Any

from . import coverage_runtime
from .assembly_timeline import ASSEMBLY_CONTRACT, build_assembly_timeline
from .coverage_graph import coverage_revision
from .coverage_runtime import _filters
from .sync_timeline_runtime import (
    apply_sync_manual_offset,
    build_sync_delivery_artifacts,
    build_sync_timeline,
    confirm_sync_recording_placement,
    rebase_sync_manual_offsets,
    sync_timeline_cache_key,
    undo_sync_manual_offset,
)


_INSTALLED = False
_BOUND_BUILD_SYNC_TIMELINE = build_sync_timeline


def install_assembly_runtime() -> None:
    """Install read-only assembly preview for App Production and read-scoped agents."""

    global _INSTALLED
    if _INSTALLED:
        return

    from uuid import uuid4
    from . import tasks as task_runtime, web_server
    from .nle_delivery.sync_delivery_rebuild import (
        TASK_TYPE as REBUILD_TASK_TYPE,
        normalize_rebuild_targets,
        rebuild_standard_sync_deliveries,
    )
    from .resource_scheduler import ResourceCancelled

    original_task_run = task_runtime.TaskManager._run
    task_runtime.TASK_TYPES.add(REBUILD_TASK_TYPE)

    def run_with_sync_delivery_rebuild(manager: Any, project_id: str, task_id: str) -> None:
        config = manager.project_loader(project_id)
        try:
            task = manager._task(manager._load(config), task_id)
        except Exception:
            return original_task_run(manager, project_id, task_id)
        if str(task.get("type", "")) != REBUILD_TASK_TYPE:
            return original_task_run(manager, project_id, task_id)

        try:
            manager._update(config, task_id, status="running", stage="starting", message="准备按当前修正版重生成标准交付")
            if manager._cancel_requested(config, task_id):
                manager._update(config, task_id, status="cancelled", stage="cancelled", message="标准交付重生成已取消")
                return
            targets = task.get("targets", {}) if isinstance(task.get("targets"), dict) else {}
            selected = normalize_rebuild_targets(targets.get("targets"))
            project_obj = manager.project_factory(config) if callable(getattr(manager, "project_factory", None)) else type("P", (), {"config": config, "project_id": project_id, "workspace_id": str(getattr(manager, "workspace_id", "") or "")})()
            all_tasks = manager.list(project_id)
            with manager._resource(config, task, "cpu", "sync_delivery_rebuild", "重建同步交付"):
                receipt = rebuild_standard_sync_deliveries(
                    project_obj,
                    all_tasks,
                    targets=selected,
                    progress=lambda msg: manager._update(config, task_id, stage="rebuilding", message=msg),
                    cancel_requested=lambda: manager._cancel_requested(config, task_id),
                )
            if manager._cancel_requested(config, task_id):
                manager._update(config, task_id, status="cancelled", stage="cancelled", result=receipt, message="标准交付重生成已取消")
                return
            manager._update(config, task_id, status="completed", stage="completed", result=receipt, message=f"已按偏移 r{receipt['offset_revision']} 重生成标准工程")
        except ResourceCancelled:
            manager._update(config, task_id, status="cancelled", stage="cancelled", message="标准交付重生成已取消")
        except Exception as error:
            manager._update(config, task_id, status="failed", stage="failed", error=str(error), message="标准交付重生成失败")
        finally:
            manager._threads.pop(task_id, None)

    task_runtime.TaskManager._run = run_with_sync_delivery_rebuild

    original_state = web_server.ProjectService.state
    original_capabilities = web_server.WorkspaceService.capabilities
    original_make_handler = web_server.make_handler

    def state_with_assembly(project: Any) -> dict[str, Any]:
        payload = original_state(project)
        try:
            revision = payload.get("coverage_revision")
            if not (isinstance(revision, str) and revision and coverage_revision is coverage_runtime.coverage_revision):
                revision = coverage_revision(project)
            payload["assembly_source_revision"] = revision
        except Exception:
            payload.setdefault("assembly_source_revision", "")
        return payload

    def capabilities_with_assembly(service: Any, agent: dict[str, Any]) -> dict[str, Any]:
        payload = original_capabilities(service, agent)
        payload["assembly_timeline"] = {
            "contract": ASSEMBLY_CONTRACT,
            "read": True,
            "write": False,
            "preview_only": True,
            "fcpxml_write": False,
        }
        return payload

    def make_handler_with_assembly(service: Any, web_root: Path):
        BaseHandler = original_make_handler(service, web_root)
        sync_cache = web_server._JsonResponseCache()

        class Handler(BaseHandler):
            def _app_post(self, parsed):
                parts = web_server._parts(parsed.path)
                if len(parts) == 5 and parts[:3] == ["api", "v1", "projects"] and parts[4] == "resolve-delivery":
                    self._local_only()
                    web_server._body(self)
                    from .desktop_runtime import _current_service
                    from .nle_delivery.resolve_delivery import submit_resolve_delivery

                    current = _current_service(service)
                    project = current.project(parts[3])
                    try:
                        task = submit_resolve_delivery(current.workspace, project.project_id, current.tasks.list(project.project_id))
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(task, web_server.HTTPStatus.ACCEPTED)
                    return
                if len(parts) == 5 and parts[:3] == ["api", "v1", "projects"] and parts[4] == "sync-offsets":
                    self._local_only()
                    body = web_server._body(self)
                    project = service.project(parts[3])
                    try:
                        updated = apply_sync_manual_offset(project, service.tasks.list(parts[3]), body)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(updated)
                    return
                if len(parts) == 6 and parts[:3] == ["api", "v1", "projects"] and parts[4:] == ["sync-offsets", "undo"]:
                    self._local_only()
                    body = web_server._body(self)
                    project = service.project(parts[3])
                    try:
                        updated = undo_sync_manual_offset(project, service.tasks.list(parts[3]), body)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(updated)
                    return
                if len(parts) == 6 and parts[:3] == ["api", "v1", "projects"] and parts[4:] == ["sync-offsets", "rebase"]:
                    self._local_only()
                    body = web_server._body(self)
                    project = service.project(parts[3])
                    try:
                        updated = rebase_sync_manual_offsets(project, service.tasks.list(parts[3]), body)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(updated)
                    return
                if len(parts) == 6 and parts[:3] == ["api", "v1", "projects"] and parts[4:] == ["sync-recordings", "confirm"]:
                    self._local_only()
                    body = web_server._body(self)
                    project = service.project(parts[3])
                    try:
                        updated = confirm_sync_recording_placement(project, service.tasks.list(parts[3]), body)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(updated)
                    return
                if len(parts) == 6 and parts[:3] == ["api", "v1", "projects"] and parts[4:] == ["sync-recordings", "suggest-near"]:
                    self._local_only()
                    body = web_server._body(self)
                    project = service.project(parts[3])
                    from .recording_force_match import suggest_recording_near_playhead

                    try:
                        suggestion = suggest_recording_near_playhead(project, service.tasks.list(parts[3]), body)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(suggestion)
                    return
                if len(parts) == 5 and parts[:3] == ["api", "v1", "projects"] and parts[4] == "sync-delivery-enriched":
                    self._local_only()
                    body = web_server._body(self)
                    project = service.project(parts[3])
                    from .nle_delivery.delivery_markers import build_enriched_sync_fcpxml_bundle

                    try:
                        manifest = build_enriched_sync_fcpxml_bundle(project, service.tasks.list(parts[3]), body)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, str(error)) from error
                    self._send_json(manifest)
                    return
                if len(parts) == 5 and parts[:3] == ["api", "v1", "projects"] and parts[4] == "sync-delivery-rebuild":
                    self._local_only()
                    body = web_server._body(self)
                    current = getattr(service, "current", None) or service
                    project = current.project(parts[3])
                    try:
                        selected = normalize_rebuild_targets(body.get("targets") if isinstance(body, dict) else None)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    task = current.tasks.submit(
                        project.project_id,
                        REBUILD_TASK_TYPE,
                        {"targets": list(selected)},
                        f"sync_delivery_rebuild:{project.project_id}:{','.join(selected)}:{uuid4().hex}",
                        "desktop",
                    )
                    self._send_json(
                        {
                            "contract": "sync_delivery_rebuild.v1",
                            "project_id": project.project_id,
                            "task": task,
                        },
                        web_server.HTTPStatus.ACCEPTED,
                    )
                    return
                return super()._app_post(parsed)

            def _app_get(self, parsed):
                parts = web_server._parts(parsed.path)
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "sync-timeline"
                ):
                    self._local_only()
                    project_id = parts[3]
                    project = service.project(project_id)
                    tasks = service.tasks.list(project_id)
                    self._send_json_bytes(sync_cache.render(
                        lambda: sync_timeline_cache_key(project_id, project, tasks)
                        if build_sync_timeline is _BOUND_BUILD_SYNC_TIMELINE else None,
                        lambda: build_sync_timeline(project, tasks),
                    ))
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "sync-delivery-artifacts"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    self._send_json(build_sync_delivery_artifacts(project, service.tasks.list(parts[3])))
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "assembly-timeline"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    try:
                        scene_id, episode = _filters(parsed)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(build_assembly_timeline(project, scene_id=scene_id, episode=episode))
                    return
                return super()._app_get(parsed)

            def _agent_get(self, parsed):
                parts = web_server._parts(parsed.path)
                if (
                    len(parts) == 6
                    and parts[:4] == ["api", "agent", "v1", "projects"]
                    and parts[5] == "sync-timeline"
                ):
                    project_id = parts[4]
                    agent = self._agent("read", project_id)
                    project = service.project(project_id)
                    service.tokens.audit(agent, "read:sync-timeline", project_id)
                    self._send_json(build_sync_timeline(project, service.tasks.list(project_id)))
                    return
                if (
                    len(parts) == 6
                    and parts[:4] == ["api", "agent", "v1", "projects"]
                    and parts[5] == "assembly-timeline"
                ):
                    project_id = parts[4]
                    agent = self._agent("read", project_id)
                    project = service.project(project_id)
                    try:
                        scene_id, episode = _filters(parsed)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    service.tokens.audit(agent, "read:assembly-timeline", project_id)
                    self._send_json(build_assembly_timeline(project, scene_id=scene_id, episode=episode))
                    return
                return super()._agent_get(parsed)

        return Handler

    web_server.ProjectService.state = state_with_assembly
    web_server.WorkspaceService.capabilities = capabilities_with_assembly
    web_server.make_handler = make_handler_with_assembly
    _INSTALLED = True
