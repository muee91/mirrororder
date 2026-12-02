from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from script_organizer.config import ProjectConfig
from script_organizer.media_identity import DeviceMediaStore, media_id_for_path
from script_organizer.models import Clip, Transcript, TranscriptSegment
from script_organizer.review_read_model import build_review_read_model
from script_organizer.semantic_search import SemanticSearcher
from script_organizer.tasks_v2 import TaskManager
from script_organizer.transcript import TranscriptStore
from script_organizer.workspace_db import WorkspaceDatabase


def _make_config(tmp_path: Path) -> ProjectConfig:
    output = tmp_path / "output"
    transcript_dir = tmp_path / "cache" / "transcripts"
    output.mkdir(parents=True, exist_ok=True)
    transcript_dir.mkdir(parents=True, exist_ok=True)
    return ProjectConfig(
        config_path=tmp_path / "project.toml",
        name="demo",
        fcpxml=None,
        script=None,
        output_dir=output,
        transcript_dir=transcript_dir,
        input_kind="media-directory",
        asr_backend="auto",
    )


def test_project_take_transcribe_deduplicates_cameras_and_enables_punctuation_tolerant_dialogue_search(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MIRRORORDER_STATE_DIR", str(tmp_path / "state"))
    config = _make_config(tmp_path)
    media_a = tmp_path / "A001.mp4"
    media_b = tmp_path / "B001.mp4"
    media_c = tmp_path / "B002.mp4"
    for f, content in ((media_a, b"cam-a-1"), (media_b, b"cam-b-1"), (media_c, b"cam-b-2")):
        f.write_bytes(content)

    m_a1 = media_id_for_path(media_a)
    m_b1 = media_id_for_path(media_b)
    m_b2 = media_id_for_path(media_c)

    material_index = {
        "clips": [
            {"clip_id": "C_A1", "media_id": m_a1, "camera": "A", "name": "A001.mp4", "duration": 10.0, "source_start": 0.0, "source_end": 10.0},
            {"clip_id": "C_B1", "media_id": m_b1, "camera": "B", "name": "B001.mp4", "duration": 10.0, "source_start": 0.0, "source_end": 10.0},
            {"clip_id": "C_B2", "media_id": m_b2, "camera": "B", "name": "B002.mp4", "duration": 8.0, "source_start": 0.0, "source_end": 8.0},
        ],
        "groups": [
            {
                "group_id": "G_1",
                "take_index": 1,
                "start": 0.0,
                "end": 10.0,
                "duration": 10.0,
                "cameras": ["A", "B"],
                "members": [
                    {"clip_id": "C_A1", "media_id": m_a1, "camera": "A", "name": "A001.mp4", "duration": 10.0, "source_start": 0.0, "source_end": 10.0},
                    {"clip_id": "C_B1", "media_id": m_b1, "camera": "B", "name": "B001.mp4", "duration": 10.0, "source_start": 0.0, "source_end": 10.0},
                ],
            },
            {
                "group_id": "G_2",
                "take_index": 2,
                "start": 12.0,
                "end": 20.0,
                "duration": 8.0,
                "cameras": ["B"],
                "members": [
                    {"clip_id": "C_B2", "media_id": m_b2, "camera": "B", "name": "B002.mp4", "duration": 8.0, "source_start": 0.0, "source_end": 8.0},
                ],
            },
        ],
    }
    (config.output_dir / "material_index.json").write_text(json.dumps(material_index, ensure_ascii=False), encoding="utf-8")

    # Register local device bindings for all 3 clips via real scan.
    device_store = DeviceMediaStore()
    device_store.scan("ws-dialogue", "proj-1", material_index, [str(tmp_path)])

    # Pre-cache Take 2 transcript to verify resume skips already-transcribed Takes.
    store = TranscriptStore(config.transcript_dir)
    store.write(
        Clip(clip_id="C_B2", name="B002.mp4", camera="B", media_path=str(media_c), timeline_start=0, timeline_end=8, duration=8, exists=True, media_id=m_b2),
        "雪中送炭你不在，锦上添花你别来。",
        [{"start": 1.0, "end": 4.2, "text": "雪中送炭你不在，锦上添花你别来。"}],
        backend="mlx-whisper:small",
    )

    transcribed_clip_ids: list[str] = []

    class FakeASR:
        enabled = True
        cancelled = None

        def public(self) -> dict:
            return {"backend": "fake", "model": "small", "language": "zh"}

        def transcribe(self, clip: Clip, transcript_store: TranscriptStore, prompt: str = "") -> Transcript:
            transcribed_clip_ids.append(clip.clip_id)
            segments = [{"start": 2.0, "end": 5.5, "text": "不要，走！我还没签字呢。"}]
            transcript_store.write(clip, "不要，走！我还没签字呢。", segments, backend="fake:small")
            return Transcript(
                clip_id=clip.clip_id,
                source_clip=clip.name,
                fingerprint=clip.media_id,
                text="不要，走！我还没签字呢。",
                segments=(TranscriptSegment(2.0, 5.5, "不要，走！我还没签字呢。"),),
                backend="fake:small",
            )

    manager = TaskManager(lambda _pid: config, workspace_id="ws-dialogue")
    with patch("script_organizer.tasks_v2.ASRRuntime.from_config", return_value=FakeASR()):
        task = {"task_id": "t1", "project_id": "proj-1", "type": "transcribe", "targets": {"scope": "project_takes"}}
        manager._save(config, {"version": 2, "tasks": [task]})
        result = manager._transcribe(config, task)

    # Only B camera of Take 1 should be transcribed (A deduplicated, Take 2 skipped from cache).
    assert transcribed_clip_ids == ["C_B1"]
    assert result["scope"] == "project_takes"
    assert result["newly_transcribed_takes"] == 1
    assert result["cached_takes"] == 1
    assert result["total_takes"] == 2

    # Punctuation-tolerant Chinese dialogue query ("不要走" -> "不要，走！").
    db = WorkspaceDatabase("ws-dialogue")
    searcher = SemanticSearcher("ws-dialogue", "proj-1", config, database=db)
    hit1 = searcher.search("不要走", sources=["speech"], refresh=False, allow_query_embedding=False)
    assert [row["group_id"] for row in hit1["results"]] == ["G_1"]
    assert hit1["results"][0]["metadata"]["file_name"] == "B001.mp4"
    assert hit1["summary"]["speech_groups"] == 2
    assert hit1["summary"]["total_groups"] == 2
    assert hit1["summary"]["matched_takes"] == 1

    # Multi-keyword dialogue query ("雪中送炭 别来").
    hit2 = searcher.search("雪中送炭 别来", sources=["speech"], refresh=False, allow_query_embedding=False)
    assert [row["group_id"] for row in hit2["results"]] == ["G_2"]


def test_review_read_model_populates_take_transcript_from_asr_cache_without_script(tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    media_b = tmp_path / "B001.mp4"
    media_b.write_bytes(b"cam-b")
    store = TranscriptStore(config.transcript_dir)
    store.write(
        Clip(clip_id="C_B1", name="B001.mp4", camera="B", media_path=str(media_b), timeline_start=0, timeline_end=10, duration=10, exists=True, media_id="M_B1"),
        "这笔账今天必须算清楚。",
        [{"start": 1.0, "end": 4.0, "text": "这笔账今天必须算清楚。"}],
        backend="mlx-whisper:small",
    )
    project = SimpleNamespace(
        project_id="proj-noscript",
        config=config,
        reload_if_changed=lambda: None,
        project_payload=lambda: {},
        index={
            "groups": [{
                "group_id": "G_1",
                "take_index": 1,
                "start": 0.0,
                "end": 10.0,
                "duration": 10.0,
                "cameras": ["B"],
                "members": [{
                    "clip_id": "C_B1",
                    "media_id": "M_B1",
                    "camera": "B",
                    "name": "B001.mp4",
                    "media_path": str(media_b),
                    "duration": 10.0,
                    "source_start": 0.0,
                    "source_end": 10.0,
                }],
            }],
        },
        script={"segments": []},
        matches={"groups": {}, "script_gaps": []},
        review=SimpleNamespace(load=lambda: {"version": 2, "assignments": {}, "groups": {}, "clips": {}, "placements": {}}),
        analysis_revision="",
    )
    model = build_review_read_model(project, workspace_id="ws-noscript")
    assert len(model["take_groups"]) == 1
    assert model["take_groups"][0]["transcript"] == {
        "text": "这笔账今天必须算清楚。",
        "source": "asr_cache",
    }


def test_auto_transcribe_after_sync_setting_schedules_project_takes_background_job(tmp_path: Path, monkeypatch) -> None:
    from script_organizer.device_runtime_settings import load_runtime_settings, save_runtime_settings
    from script_organizer.tasks import TaskManager as RuntimeTaskManager

    monkeypatch.setenv("MIRRORORDER_DATA_DIR", str(tmp_path / "appdata"))
    assert load_runtime_settings()["auto_transcribe_after_sync"] is False
    saved = save_runtime_settings({"auto_transcribe_after_sync": True})
    assert saved["auto_transcribe_after_sync"] is True
    assert load_runtime_settings()["auto_transcribe_after_sync"] is True

    submitted: list[tuple[str, str, dict]] = []
    config = _make_config(tmp_path)
    manager = RuntimeTaskManager(lambda _pid: config, workspace_id="ws-auto")
    monkeypatch.setattr(
        manager,
        "submit",
        lambda project_id, task_type, targets=None, **kwargs: submitted.append((project_id, task_type, dict(targets or {}))) or {"task_id": "t-bg"},
    )
    manager._maybe_schedule_post_sync_background("proj-auto", "sync-1")
    assert submitted == [("proj-auto", "transcribe", {"scope": "project_takes"})]


def test_xiaojing_diagnosis_lists_ready_nles_and_steward_hides_stale_failed_sync(tmp_path: Path) -> None:
    from script_organizer.agent_tools import AgentToolRegistry
    from script_organizer.assistant_context import _diagnosis

    diag = _diagnosis(
        {"ready": True, "clip_count": 3062, "recording_summary": {"placed_count": 236}},
        {
            "artifacts": [
                {"label": "Premiere Pro", "available": True, "unavailable_reason": ""},
                {"label": "Final Cut Pro", "available": True, "unavailable_reason": ""},
                {"label": "DaVinci Resolve", "available": False, "unavailable_reason": "not_generated"},
            ],
        },
    )
    assert "可直接导出给剪辑师" in diag["summary"]
    assert "已生成可直接使用：Premiere Pro、Final Cut Pro" in diag["summary"]
    assert "236 段同期录音" in diag["summary"]
    assert "DaVinci Resolve" in diag["summary"]

    config = _make_config(tmp_path)
    fake_tasks = SimpleNamespace(
        list=lambda _pid: [
            {"task_id": "t2", "type": "multicam_sync", "status": "completed", "stage": "completed", "message": "任务完成"},
            {"task_id": "t1", "type": "align_recordings", "status": "failed", "stage": "failed", "message": "旧版失败"},
        ]
    )
    tools = AgentToolRegistry("ws-diag", "proj-diag", config, task_manager=fake_tasks)
    overview = tools.steward_overview()
    assert overview["tasks"]["failed"] == []


