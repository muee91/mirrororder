#!/usr/bin/env python3
"""Safely detect and optionally clean leaked synthetic test/smoke artifacts in Application Support.

Dry-run by default. Pass --apply to actually remove synthetic test artifacts.
Never touches real drama workspaces or model-secrets.json.
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

_SYNTHETIC_WS_PREFIXES = (
    "ws-audit-synthetic",
    "ws_native_scene_qa",
    "ws_daily_slate",
    "pytest",
    "test_",
    "smoke",
)

_SYNTHETIC_PATH_TOKENS = (
    "/private/var/folders/",
    "/.codex/worktrees/",
    "/tmp/pytest-",
)


def _is_synthetic_path(path_str: str) -> bool:
    s = str(path_str or "")
    return any(tok in s for tok in _SYNTHETIC_PATH_TOKENS)


def _clean_device_tasks(base: Path, apply: bool) -> list[str]:
    tasks_file = base / "tasks" / "device-tasks.json"
    if not tasks_file.is_file():
        return []
    try:
        data = json.loads(tasks_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        return []
    kept = []
    removed = []
    for task in tasks:
        if not isinstance(task, dict):
            kept.append(task)
            continue
        actor = str(task.get("actor", "") or "")
        model = str((task.get("targets") or {}).get("model", "") or "")
        if actor.startswith("packaged-smoke") or "nonexistent-model" in model or "mirrororder-smoke" in model:
            removed.append(f"{tasks_file}: task {task.get('task_id')} (actor={actor!r}, model={model!r})")
        else:
            kept.append(task)
    if removed and apply:
        data["tasks"] = kept
        tasks_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return removed


def _clean_synthetic_workspaces(base: Path, apply: bool) -> list[str]:
    ws_root = base / "workspaces"
    if not ws_root.is_dir():
        return []
    removed = []
    for entry in sorted(ws_root.iterdir()):
        if not entry.is_dir():
            continue
        name = entry.name
        if any(name.startswith(pref) for pref in _SYNTHETIC_WS_PREFIXES):
            removed.append(f"{entry}")
            if apply:
                shutil.rmtree(entry, ignore_errors=True)
    return removed


def _clean_media_bindings(base: Path, apply: bool) -> list[str]:
    bindings_file = base / "media-bindings.json"
    if not bindings_file.is_file():
        return []
    try:
        data = json.loads(bindings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, dict):
        return []
    removed = []
    for ws_id in list(workspaces.keys()):
        ws_entry = workspaces[ws_id]
        if not isinstance(ws_entry, dict):
            continue
        projects = ws_entry.get("projects")
        if not isinstance(projects, dict):
            continue
        all_synthetic = bool(ws_id == "" or any(ws_id.startswith(p) for p in _SYNTHETIC_WS_PREFIXES))
        if not all_synthetic and projects:
            roots = [str(r) for proj in projects.values() if isinstance(proj, dict) for r in (proj.get("roots") or [])]
            if roots and all(_is_synthetic_path(r) for r in roots):
                all_synthetic = True
        if all_synthetic:
            removed.append(f"{bindings_file}: workspace {ws_id!r}")
            if apply:
                del workspaces[ws_id]
    if removed and apply:
        bindings_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean leaked synthetic test artifacts from Application Support.")
    parser.add_argument("--apply", action="store_true", help="Actually delete/prune detected synthetic artifacts.")
    args = parser.parse_args(argv)

    roots = [
        Path.home() / "Library" / "Application Support" / "com.mirrororder.desktop",
        Path.home() / "Library" / "Application Support" / "MirrorOrder",
    ]
    findings: list[str] = []
    for root in roots:
        if not root.exists():
            continue
        findings.extend(_clean_device_tasks(root, args.apply))
        findings.extend(_clean_synthetic_workspaces(root, args.apply))
        findings.extend(_clean_media_bindings(root, args.apply))

    mode = "APPLIED" if args.apply else "DRY-RUN"
    print(f"[{mode}] Found {len(findings)} synthetic test artifact(s):")
    for item in findings[:40]:
        print(" ", item)
    if len(findings) > 40:
        print(f"  ... and {len(findings) - 40} more")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
