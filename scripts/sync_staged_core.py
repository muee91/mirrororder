#!/usr/bin/env python3
"""Sync src/script_organizer into the Tauri desktop bundle resource directory.

Keeps the packaged mirrororder-core Python runtime identical to src/script_organizer
on every desktop build so source and installed app bundles can never drift.
"""
from __future__ import annotations

import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIRROR_PAIRS = (
    (
        ROOT / "src" / "script_organizer",
        ROOT / "desktop" / "src-tauri" / "resources" / "mirrororder-core" / "src" / "script_organizer",
    ),
    (
        ROOT / "vendor" / "multicam-audio-sync",
        ROOT / "desktop" / "src-tauri" / "resources" / "mirrororder-core" / "vendor" / "multicam-audio-sync",
    ),
)


def _ignored(rel: Path) -> bool:
    return (
        "__pycache__" in rel.parts
        or rel.suffix in {".pyc", ".pyo"}
        or rel.name in {".DS_Store", "config.json"}
    )


def _sync_pair(src: Path, dst: Path) -> tuple[int, int]:
    if not src.is_dir():
        raise SystemExit(f"Source directory not found: {src}")
    if not dst.is_dir():
        # Fresh checkout before stage:runtime has run; nothing to mirror yet.
        return 0, 0

    copied = 0
    removed = 0
    src_files: set[Path] = set()
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if _ignored(rel):
            continue
        src_files.add(rel)
        target = dst / rel
        if not target.is_file() or not filecmp.cmp(path, target, shallow=False):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            copied += 1

    for path in sorted(dst.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(dst)
        if rel.name == "config.json":
            path.unlink()
            removed += 1
            continue
        if _ignored(rel):
            continue
        if rel not in src_files:
            path.unlink()
            removed += 1

    return copied, removed


def sync() -> tuple[int, int]:
    total_copied = 0
    total_removed = 0
    for src, dst in MIRROR_PAIRS:
        c, r = _sync_pair(src, dst)
        total_copied += c
        total_removed += r
    return total_copied, total_removed


if __name__ == "__main__":
    copied, removed = sync()
    if copied or removed:
        print(f"sync_staged_core: updated {copied} file(s), removed {removed} stale file(s)")
    sys.exit(0)
