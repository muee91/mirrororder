from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from script_organizer import model_connections
from script_organizer.device_runtime_settings import save_runtime_settings
from script_organizer.tasks import TaskManager


def _setup_manager(tmp_path: Path) -> tuple[TaskManager, SimpleNamespace, dict]:
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    cfg = SimpleNamespace(output_dir=out, name="demo", input_kind="media-directory", config_path=tmp_path / "p.toml")
    manager = TaskManager(lambda _pid: cfg, workspace_id="ws1")
    manager._resource = lambda *_args, **_kwargs: nullcontext()
    task = {"task_id": "t1", "project_id": "p1", "type": "auto_resolve", "targets": {}}
    return manager, cfg, task


def test_vision_routing_prefers_configured_external_deepseek(monkeypatch, tmp_path: Path) -> None:
    model_connections.save_model_connections(
        {
            "vision": {
                "enabled": True,
                "provider": "openai-compatible",
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-v4.1-flash",
                "api_key": "sk-test-123",
            }
        }
    )
    save_runtime_settings({"local_vision_enabled": True, "local_vision_model": "qwen3-vl-4b"})

    manager, cfg, task = _setup_manager(tmp_path)
    captured: list[tuple[str, str, str]] = []

    def fake_resolve(_config, *, vision_provider=None, **_kwargs):
        captured.append(("resolve", vision_provider.config.provider, vision_provider.config.model))
        return {"summary": {}, "groups": {"g1": {"evidence": {"scene_cross_check": {"verdict": "agree"}}}}}

    monkeypatch.setattr("script_organizer.tasks_v2.resolve_project", fake_resolve)
    manager._check_script_scenes(cfg, task, {"g1"})

    def fake_perception(_cfg, _task, *, semantic_provider=None, **_kwargs):
        captured.append(("semantic", semantic_provider.config.provider, semantic_provider.config.model))
        return {"status": "completed", "total": 1, "processed": 1}

    monkeypatch.setattr(manager, "_perception_best_effort", fake_perception)
    manager._index_local_visual_evidence(cfg, task)

    assert captured == [
        ("resolve", "openai-compatible", "deepseek-v4.1-flash"),
        ("semantic", "openai-compatible", "deepseek-v4.1-flash"),
    ]


def test_vision_routing_falls_back_to_local_when_external_disabled(monkeypatch, tmp_path: Path) -> None:
    model_connections.save_model_connections({"vision": {"enabled": False, "provider": "local", "base_url": "", "model": ""}})
    save_runtime_settings({"local_vision_enabled": True, "local_vision_model": "qwen3-vl-4b"})

    manager, cfg, task = _setup_manager(tmp_path)
    captured: list[tuple[str, str, str]] = []

    def fake_resolve(_config, *, vision_provider=None, **_kwargs):
        captured.append(("resolve", vision_provider.config.provider, vision_provider.config.model))
        return {"summary": {}, "groups": {"g1": {"evidence": {"scene_cross_check": {"verdict": "agree"}}}}}

    monkeypatch.setattr("script_organizer.tasks_v2.resolve_project", fake_resolve)
    manager._check_script_scenes(cfg, task, {"g1"})

    def fake_perception(_cfg, _task, *, semantic_provider=None, **_kwargs):
        captured.append(("semantic", semantic_provider.config.provider, semantic_provider.config.model))
        return {"status": "completed", "total": 1, "processed": 1}

    monkeypatch.setattr(manager, "_perception_best_effort", fake_perception)
    manager._index_local_visual_evidence(cfg, task)

    assert captured == [
        ("resolve", "local", "qwen3-vl-4b"),
        ("semantic", "local", "qwen3-vl-4b"),
    ]
