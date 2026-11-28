#!/usr/bin/env python3
"""Safely reset post-sync analysis/identity caches while preserving sync & human inputs.

Dry-run by default; pass --apply to actually mutate SQLite/disk caches.
NEVER touches:
- project.toml, inputs/
- output/sync/, output/.multicam-sync/, output/material_index.json
- raw source media outside the project
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any


def reset_project_analysis_keep_sync(
    workspace_db: Path,
    project_id: str,
    *,
    mode: str = "identity-only",
    clear_transcripts: bool = False,
    clear_review: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    if mode not in {"identity-only", "full-post-sync"}:
        raise ValueError(f"Unsupported mode: {mode}")
    db_path = Path(workspace_db).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"Workspace DB not found: {db_path}")

    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        proj = con.execute(
            "SELECT project_id, name, config_path FROM projects WHERE project_id=?",
            (project_id,),
        ).fetchone()
        if proj is None:
            raise KeyError(f"Project {project_id!r} not found in {db_path}")

        cfg_path = Path(str(proj["config_path"] or "")).expanduser()
        project_dir = cfg_path.parent if cfg_path.name == "project.toml" else None

        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        obs_cnt = con.execute(
            "SELECT COUNT(*) FROM identity_observations WHERE project_id=?",
            (project_id,),
        ).fetchone()[0]
        ident_cnt = con.execute(
            "SELECT COUNT(*) FROM identities WHERE project_id=?",
            (project_id,),
        ).fetchone()[0]
        id_meta_cnt = con.execute(
            "SELECT COUNT(*) FROM meta WHERE key LIKE ?",
            (f"identity:{project_id}:%",),
        ).fetchone()[0]
        album_cnt = (
            con.execute(
                "SELECT COUNT(*) FROM cast_album_photos WHERE project_id=? AND embedding IS NOT NULL",
                (project_id,),
            ).fetchone()[0]
            if "cast_album_photos" in tables
            else 0
        )

        frames_cnt = 0
        sem_cnt = 0
        chunks_cnt = 0
        sem_meta_cnt = 0
        if mode == "full-post-sync":
            if "frames" in tables:
                frames_cnt = con.execute("SELECT COUNT(*) FROM frames WHERE project_id=?", (project_id,)).fetchone()[0]
            if "take_semantics" in tables:
                sem_cnt = con.execute("SELECT COUNT(*) FROM take_semantics WHERE project_id=?", (project_id,)).fetchone()[0]
            if "semantic_chunks" in tables:
                chunks_cnt = con.execute("SELECT COUNT(*) FROM semantic_chunks WHERE project_id=?", (project_id,)).fetchone()[0]
            sem_meta_cnt = con.execute(
                "SELECT COUNT(*) FROM meta WHERE key LIKE ? OR key LIKE ?",
                (f"perception:{project_id}:%", f"semantic:{project_id}:%"),
            ).fetchone()[0]

        dirs_to_remove: list[Path] = []
        files_to_remove: list[Path] = []

        ws_id_frames = db_path.parent / "identity-frames"
        if ws_id_frames.is_dir():
            # Project-scoped identity-frames if present
            proj_frames = ws_id_frames / project_id
            if proj_frames.is_dir():
                dirs_to_remove.append(proj_frames)

        if project_dir and project_dir.is_dir():
            out_dir = project_dir / "output"
            if out_dir.is_dir():
                face_crops = out_dir / "face_crops"
                if face_crops.is_dir():
                    dirs_to_remove.append(face_crops)
                if mode == "full-post-sync":
                    for fname in ("matches.json", "automation.json", "audit.json"):
                        f = out_dir / fname
                        if f.is_file():
                            files_to_remove.append(f)
                    for pat in ("perception*", "semantic*"):
                        for p in out_dir.glob(pat):
                            if p.is_dir():
                                dirs_to_remove.append(p)
                            elif p.is_file():
                                files_to_remove.append(p)
                    if clear_review:
                        rev = out_dir / "review.json"
                        if rev.is_file():
                            files_to_remove.append(rev)
            if mode == "full-post-sync" and clear_transcripts:
                tr_dir = project_dir / "cache" / "transcripts"
                if tr_dir.is_dir():
                    dirs_to_remove.append(tr_dir)

        if apply:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM identity_observations WHERE project_id=?", (project_id,))
            con.execute("DELETE FROM identities WHERE project_id=?", (project_id,))
            con.execute("DELETE FROM meta WHERE key LIKE ?", (f"identity:{project_id}:%",))
            if "cast_album_photos" in tables:
                con.execute(
                    "UPDATE cast_album_photos SET embedding=NULL, embedding_status='pending' WHERE project_id=?",
                    (project_id,),
                )
            if mode == "full-post-sync":
                if "frames" in tables:
                    con.execute("DELETE FROM frames WHERE project_id=?", (project_id,))
                if "take_semantics" in tables:
                    con.execute("DELETE FROM take_semantics WHERE project_id=?", (project_id,))
                if "semantic_chunks" in tables:
                    con.execute("DELETE FROM semantic_chunks WHERE project_id=?", (project_id,))
                con.execute(
                    "DELETE FROM meta WHERE key LIKE ? OR key LIKE ?",
                    (f"perception:{project_id}:%", f"semantic:{project_id}:%"),
                )
            con.commit()

            for d in dirs_to_remove:
                if d.is_dir() and not d.is_symlink():
                    shutil.rmtree(d)
            for f in files_to_remove:
                if f.is_file() and not f.is_symlink():
                    f.unlink()

        return {
            "dry_run": not apply,
            "mode": mode,
            "project_id": project_id,
            "project_name": str(proj["name"] or ""),
            "sqlite_cleared": {
                "identity_observations": int(obs_cnt),
                "identities": int(ident_cnt),
                "identity_meta": int(id_meta_cnt),
                "cast_album_photos_reset_pending": int(album_cnt),
                "frames": int(frames_cnt),
                "take_semantics": int(sem_cnt),
                "semantic_chunks": int(chunks_cnt),
                "semantic_meta": int(sem_meta_cnt),
            },
            "dirs_removed": [str(p) for p in dirs_to_remove],
            "files_removed": [str(p) for p in files_to_remove],
            "preserved": [
                "project.toml",
                "inputs/",
                "output/sync/",
                "output/.multicam-sync/",
                "output/material_index.json",
                "cast_album_roles & cast_album_photos image_bytes",
            ],
        }
    finally:
        con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Reset post-sync analysis/identity caches while preserving sync.")
    parser.add_argument("--workspace-db", required=True, type=Path)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--mode", choices=["identity-only", "full-post-sync"], default="identity-only")
    parser.add_argument("--clear-transcripts", action="store_true")
    parser.add_argument("--clear-review", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    summary = reset_project_analysis_keep_sync(
        args.workspace_db,
        args.project_id,
        mode=args.mode,
        clear_transcripts=args.clear_transcripts,
        clear_review=args.clear_review,
        apply=args.apply,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
