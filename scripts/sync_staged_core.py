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
SRC = ROOT / "src" / "script_organizer"
DST = ROOT / "desktop" / "src-tauri" / "resources" / "mirrororder-core" / "src" / "script_organizer"


def _ignored(rel: Path) -> bool:
    return "__pycache__" in rel.parts or rel.suffix in {".pyc", ".pyo"} or rel.name == ".DS_Store"


def sync() -> tuple[int, int]:
    if not SRC.is_dir():
        raise SystemExit(f"Source directory not found: {SRC}")
    if not DST.is_dir():
        # Fresh checkout before stage:runtime has run; nothing to mirror yet.
        return 0, 0

    copied = 0
    removed = 0
    src_files: set[Path] = set()
    for path in sorted(SRC.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(SRC)
        if _ignored(rel):
            continue
        src_files.add(rel)
        target = DST / rel
        if not target.is_file() or not filecmp.cmp(path, target, shallow=False):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            copied += 1

    for path in sorted(DST.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(DST)
        if _ignored(rel):
            continue
        if rel not in src_files:
            path.unlink()
            removed += 1

    return copied, removed


if __name__ == "__main__":
    copied, removed = sync()
    if copied or removed:
        print(f"sync_staged_core: updated {copied} file(s), removed {removed} stale file(s)")
    sys.exit(0)
