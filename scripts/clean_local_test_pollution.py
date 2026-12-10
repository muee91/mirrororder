#!/usr/bin/env python3
"""Safely detect and optionally clean leaked synthetic test/QA artifacts.

Dry-run by default. Pass --apply to actually remove detected test/QA artifacts.
Never touches real drama workspaces, model-secrets.json, or active production bundles.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

_SYNTHETIC_WS_PREFIXES = (
    "ws-audit-synthetic",
    "ws_native_scene_qa",
    "ws_daily_slate",
    "ws_main_acceptance_disposable",
    "ws_production_smoke_",
    "ws_real_beef_audit_",
    "live_finder-qa-",
    "script_organizer.workspace_db.",
    "pytest",
    "test_",
    "smoke",
)

_SYNTHETIC_PATH_TOKENS = (
    "/private/var/folders/",
    "/.codex/worktrees/",
    "/tmp/pytest-",
)

_PROD_BUNDLE_ID = "com.mirrororder.desktop"
_PROD_PLIST_NAME = f"{_PROD_BUNDLE_ID}.plist"
_QA_MARKER_TOKENS = ("qa", "audit", "smoke", "test", "layoutinspection", "monitorshell", "phase1check")


def _is_synthetic_path(path_str: str) -> bool:
    s = str(path_str or "")
    return any(tok in s for tok in _SYNTHETIC_PATH_TOKENS)


def _remove_path(target: Path, apply: bool, findings: list[str], skipped: list[str]) -> None:
    findings.append(str(target))
    if not apply:
        return
    try:
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
    except PermissionError as exc:
        skipped.append(f"{target} (skipped: {exc.strerror or 'PermissionError'})")
    except OSError as exc:
        skipped.append(f"{target} (skipped: {exc})")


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
        if any(entry.name.startswith(pref) for pref in _SYNTHETIC_WS_PREFIXES):
            removed.append(str(entry))
            if apply:
                shutil.rmtree(entry, ignore_errors=True)
    return removed


def _clean_synthetic_live_packages(base: Path, apply: bool) -> list[str]:
    lp_root = base / "live-packages"
    if not lp_root.is_dir():
        return []
    removed = []
    for entry in sorted(lp_root.iterdir()):
        if not entry.is_dir():
            continue
        if any(entry.name.startswith(pref) for pref in _SYNTHETIC_WS_PREFIXES):
            removed.append(str(entry))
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


def _clean_macos_qa_profiles(home: Path, apply: bool, skipped: list[str]) -> list[str]:
    findings: list[str] = []
    webkit_dir = home / "Library" / "WebKit"
    if webkit_dir.is_dir():
        for entry in sorted(webkit_dir.iterdir()):
            name = entry.name
            if name == _PROD_BUNDLE_ID:
                continue
            if name.startswith("com.mirrororder.") or name == "mirrororder-desktop":
                _remove_path(entry, apply, findings, skipped)

    prefs_dir = home / "Library" / "Preferences"
    if prefs_dir.is_dir():
        for entry in sorted(prefs_dir.iterdir()):
            name = entry.name
            if name == _PROD_PLIST_NAME:
                continue
            if name.startswith("com.mirrororder.") and name.endswith(".plist"):
                _remove_path(entry, apply, findings, skipped)

    caches_dir = home / "Library" / "Caches"
    if caches_dir.is_dir():
        for entry in sorted(caches_dir.iterdir()):
            name = entry.name
            if not entry.is_dir() or name == _PROD_BUNDLE_ID:
                continue
            low = name.lower()
            if name.startswith("com.mirrororder.local.") or (
                name.startswith("com.mirrororder.") and any(tok in low for tok in _QA_MARKER_TOKENS)
            ):
                _remove_path(entry, apply, findings, skipped)

    return findings


def _clean_home_and_app_leftovers(home: Path, applications_dir: Path, apply: bool, skipped: list[str]) -> list[str]:
    findings: list[str] = []
    if home.is_dir():
        for entry in sorted(home.iterdir()):
            name = entry.name
            if name.startswith(".mirrororder-attachment-") or name.startswith(".mirrororder-screenshot."):
                _remove_path(entry, apply, findings, skipped)
    if applications_dir.is_dir():
        for entry in sorted(applications_dir.iterdir()):
            if entry.name.startswith(".mirrororder-update."):
                _remove_path(entry, apply, findings, skipped)
    return findings


def _clean_temp_leftovers(tmp_root: Path, tmpdir: Path | None, apply: bool, skipped: list[str]) -> list[str]:
    findings: list[str] = []
    if tmp_root.is_dir():
        for entry in sorted(tmp_root.iterdir()):
            if entry.name.startswith("mirrororder-"):
                _remove_path(entry, apply, findings, skipped)
    if tmpdir is not None and tmpdir.is_dir() and tmpdir.resolve() != tmp_root.resolve():
        for entry in sorted(tmpdir.iterdir()):
            name = entry.name
            if name.startswith("mirrororder-timeline-golden-") or name.startswith("mirrororder.previous."):
                _remove_path(entry, apply, findings, skipped)
    return findings


def _detect_stale_git_worktrees(repo_root: Path) -> list[str]:
    if not (repo_root / ".git").exists() or shutil.which("git") is None:
        return []
    result = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    stale: list[str] = []
    current_path: str | None = None
    is_detached = False
    resolved_repo = str(repo_root.resolve())
    for raw_line in result.stdout.splitlines() + [""]:
        line = raw_line.strip()
        if not line:
            if current_path and str(Path(current_path).resolve()) != resolved_repo:
                if "/.codex/worktrees/" in current_path or is_detached:
                    stale.append(current_path)
            current_path = None
            is_detached = False
            continue
        if line.startswith("worktree "):
            current_path = line[len("worktree "):].strip()
        elif line == "detached":
            is_detached = True
    return stale


def run_cleanup(
    *,
    apply: bool = False,
    home: Path | None = None,
    tmp_root: Path | None = None,
    tmpdir: Path | None = None,
    applications_dir: Path | None = None,
    repo_root: Path | None = None,
) -> tuple[list[str], list[str], list[str]]:
    resolved_home = home or Path.home()
    resolved_tmp_root = tmp_root or Path("/tmp")
    env_tmpdir = os.environ.get("TMPDIR", "").strip()
    resolved_tmpdir = tmpdir if tmpdir is not None else (Path(env_tmpdir) if env_tmpdir else None)
    resolved_apps = applications_dir or Path("/Applications")
    resolved_repo = repo_root or Path(__file__).resolve().parents[1]

    app_support_roots = [
        resolved_home / "Library" / "Application Support" / _PROD_BUNDLE_ID,
        resolved_home / "Library" / "Application Support" / "MirrorOrder",
    ]
    findings: list[str] = []
    skipped: list[str] = []
    for root in app_support_roots:
        if not root.exists():
            continue
        findings.extend(_clean_device_tasks(root, apply))
        findings.extend(_clean_synthetic_workspaces(root, apply))
        findings.extend(_clean_synthetic_live_packages(root, apply))
        findings.extend(_clean_media_bindings(root, apply))

    findings.extend(_clean_macos_qa_profiles(resolved_home, apply, skipped))
    findings.extend(_clean_home_and_app_leftovers(resolved_home, resolved_apps, apply, skipped))
    findings.extend(_clean_temp_leftovers(resolved_tmp_root, resolved_tmpdir, apply, skipped))
    stale_worktrees = _detect_stale_git_worktrees(resolved_repo)
    return findings, skipped, stale_worktrees


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean leaked synthetic test/QA artifacts from local environment.")
    parser.add_argument("--apply", action="store_true", help="Actually delete/prune detected synthetic artifacts.")
    args = parser.parse_args(argv)

    findings, skipped, stale_worktrees = run_cleanup(apply=args.apply)
    mode = "APPLIED" if args.apply else "DRY-RUN"
    print(f"[{mode}] Found {len(findings)} synthetic test artifact(s):")
    for item in findings[:40]:
        print(" ", item)
    if len(findings) > 40:
        print(f"  ... and {len(findings) - 40} more")
    if skipped:
        print(f"Skipped {len(skipped)} protected item(s):")
        for item in skipped[:10]:
            print(" ", item)
    if stale_worktrees:
        print(f"[REMINDER] Found {len(stale_worktrees)} stale Codex/detached git worktree(s) (never auto-deleted):")
        for wt in stale_worktrees:
            print(f"  git worktree remove --force {wt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
