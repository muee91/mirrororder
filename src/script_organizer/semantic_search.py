from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Sequence

from .config import ProjectConfig
from .semantic_encoder import SemanticEncoder
from .semantic_index import ProjectSemanticIndexer
from .semantic_store import SemanticStore
from .workspace_db import WorkspaceDatabase


SEMANTIC_SEARCH_CONTRACT = "semantic_search.v1"
SOURCE_LABELS = {
    "visual": "画面",
    "speech": "对白",
    "slate": "场记",
}


def _dot(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or len(left) != len(right):
        return -1.0
    value = sum(a * b for a, b in zip(left, right))
    return value if math.isfinite(value) else -1.0


def _snippet(text: str, query: str, limit: int = 320) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    needle = str(query or "").strip().casefold()
    position = value.casefold().find(needle) if needle else -1
    if position < 0:
        return value[: limit - 1] + "…"
    start = max(0, position - limit // 3)
    end = min(len(value), start + limit)
    prefix = "…" if start else ""
    suffix = "…" if end < len(value) else ""
    return prefix + value[start:end] + suffix


class SemanticSearcher:
    """Hybrid retrieval over visual, speech and human slate evidence."""

    def __init__(
        self,
        workspace_id: str,
        project_id: str,
        config: ProjectConfig,
        *,
        database: WorkspaceDatabase | None = None,
        encoder: SemanticEncoder | None = None,
        read_only: bool = False,
    ):
        self.workspace_id = str(workspace_id or "")
        self.project_id = str(project_id or "")
        self.config = config
        self.database = database or WorkspaceDatabase(self.workspace_id, read_only=read_only)
        self.store = SemanticStore(self.database, read_only=read_only)
        self.encoder = encoder or SemanticEncoder()

    def _refresh(self) -> dict[str, Any]:
        indexer = ProjectSemanticIndexer(
            self.workspace_id,
            self.project_id,
            self.config,
            database=self.database,
            encoder=self.encoder,
        )
        return indexer.refresh()

    def search(
        self,
        query: str,
        *,
        limit: int = 16,
        sources: Sequence[str] | None = None,
        group_ids: Sequence[str] | None = None,
        refresh: bool = True,
        allow_query_embedding: bool = True,
        selection: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hybrid retrieval over cached production evidence.

        ``allow_query_embedding=False`` is mandatory on GET read paths: a page
        request must never run provider/network inference. Blocked searches
        keep the deterministic keyword/FTS recall and simply lose the vector
        contribution. Explicit AI flows (assistant / agent tools) keep the
        default so query embeddings stay evidence for a user-invoked action.
        """
        text = str(query or "").strip()[:1000]
        if not text:
            raise ValueError("语义搜索内容不能为空")
        limit = max(1, min(60, int(limit)))
        selected_sources = sorted({str(value) for value in (sources or []) if str(value)})
        refresh_report: dict[str, Any] = {}
        if refresh:
            refresh_report = self._refresh()

        # Deictic questions such as “查这条” do not contain searchable media words.
        # A selected frame in a camera gap has no source documents at all.
        selection_rows = []
        if selection and any(selection.get(key) for key in ("group_id", "clip_id", "media_id")):
            # Older documents can identify the occurrence without a physical media_id.
            keys = ("group_id", "clip_id") if selection.get("clip_id") else ("group_id", "media_id")
            selectors = {key: selection[key] for key in keys if selection.get(key)}
            selection_rows = self.store.documents(self.project_id, selection=selectors, sources=selected_sources, group_ids=group_ids, limit=limit * 6)
            if selection.get("clip_id") or selection.get("media_id"):
                # Take-wide descriptions are indexed under their first member for navigation.
                selection_rows = [row for row in selection_rows if not (
                    row["source"] == "visual" and row.get("group_id") and row["metadata"].get("member_count") != 1
                )]
        keyword_rows = [] if selection else self.store.keyword_search(
            self.project_id, text, limit=max(80, limit * 6), sources=selected_sources, group_ids=group_ids,
        )
        keyword_rank = {row["document_id"]: rank for rank, row in enumerate(keyword_rows, start=1)}

        query_vector: list[float] | None = None
        vector_rows: list[tuple[dict[str, Any], float]] = []
        if not selection and allow_query_embedding and self.encoder.enabled:
            documents = self.store.documents(
                self.project_id,
                sources=selected_sources,
                group_ids=group_ids,
                embedding_model=self.encoder.identity,
            )
            if documents:
                query_vector = self.encoder.encode_one(text)
            if query_vector:
                for document in documents:
                    vector = document.get("embedding", [])
                    score = _dot(query_vector, vector if isinstance(vector, list) else [])
                    if score > -0.5:
                        vector_rows.append((document, score))
                vector_rows.sort(key=lambda item: (-item[1], item[0]["document_id"]))
                vector_rows = vector_rows[: max(80, limit * 6)]
        vector_rank = {row["document_id"]: rank for rank, (row, _score) in enumerate(vector_rows, start=1)}
        vector_score = {row["document_id"]: score for row, score in vector_rows}

        all_rows: dict[str, dict[str, Any]] = {row["document_id"]: row for row in keyword_rows}
        all_rows.update({row["document_id"]: row for row in selection_rows})
        all_rows.update({row["document_id"]: row for row, _score in vector_rows})
        fused: list[tuple[float, dict[str, Any]]] = []
        for document_id, row in all_rows.items():
            score = 0.0
            if document_id in vector_rank:
                score += 1.0 / (60.0 + vector_rank[document_id])
            if document_id in keyword_rank:
                score += 0.85 / (60.0 + keyword_rank[document_id])
            # Exact natural-language phrase is useful evidence but is not called
            # model confidence. It only provides a small deterministic ranking boost.
            exact = text.casefold() in str(row.get("text", "")).casefold()
            if exact:
                score += 0.008
            fused.append((score, row))
        fused.sort(key=lambda item: (-item[0], item[1].get("source", ""), item[1].get("group_id", "")))

        results = []
        for score, row in fused[:limit]:
            document_id = str(row.get("document_id", "") or "")
            source = str(row.get("source", "") or "")
            source_label = SOURCE_LABELS.get(source, source)
            if selection and row.get("group_id") and source in {"visual", "slate"}:
                source_label = f"Take {source_label}"
            results.append(
                {
                    "document_id": document_id,
                    "group_id": str(row.get("group_id", "") or ""),
                    "clip_id": str(row.get("clip_id", "") or ""),
                    "media_id": str(row.get("media_id", "") or ""),
                    "source": source,
                    "source_label": source_label,
                    "score": round(score, 8),
                    "vector_similarity": (
                        round(float(vector_score[document_id]), 6)
                        if document_id in vector_score else None
                    ),
                    "keyword_rank": keyword_rank.get(document_id),
                    "vector_rank": vector_rank.get(document_id),
                    "start": float(row.get("start", 0) or 0),
                    "end": float(row.get("end", 0) or 0),
                    "snippet": _snippet(str(row.get("text", "") or ""), text),
                    "metadata": row.get("metadata", {}) if isinstance(row.get("metadata"), dict) else {},
                }
            )

        mode = "selection" if selection else "hybrid" if vector_rows and keyword_rows else "vector" if vector_rows else "keyword"
        summary = self.store.summary(self.project_id)
        total_groups = 0
        groups_by_id: dict[str, dict[str, Any]] = {}
        project_fps = 25.0
        output_dir = getattr(self.config, "output_dir", None)
        if output_dir:
            try:
                from .semantic_index import _format_master_tc
                from .timebase import fcpxml_project_timebase, timebase_fps

                sync_file = Path(output_dir) / "sync" / "synchronized.fcpxml"
                if sync_file.is_file():
                    tb = fcpxml_project_timebase(sync_file)
                    if tb.get("status") == "confirmed":
                        project_fps = timebase_fps(tb, 25.0)
                material_index_path = Path(output_dir) / "material_index.json"
                if material_index_path.is_file():
                    raw_index = json.loads(material_index_path.read_text(encoding="utf-8"))
                    if isinstance(raw_index, dict) and isinstance(raw_index.get("groups"), list):
                        total_groups = len(raw_index["groups"])
                        for grp in raw_index["groups"]:
                            if isinstance(grp, dict) and grp.get("group_id"):
                                groups_by_id[str(grp["group_id"])] = grp
                # Backfill master_tc for any previously indexed results lacking timeline coordinates.
                for item in results:
                    meta = item.get("metadata")
                    if not isinstance(meta, dict) or meta.get("master_tc"):
                        continue
                    gid = str(item.get("group_id") or "")
                    grp = groups_by_id.get(gid)
                    if grp is None:
                        continue
                    cid = str(item.get("clip_id") or "")
                    member = next(
                        (m for m in grp.get("members", []) if isinstance(m, dict) and str(m.get("clip_id") or "") == cid),
                        None,
                    ) if cid else None
                    base_start = float((member or grp).get("timeline_start", grp.get("start", 0)) or 0)
                    rel_offset = float(item.get("start", 0) or 0)
                    if meta.get("time_basis") == "source" and member is not None:
                        rel_offset = max(0.0, rel_offset - float(member.get("source_start", 0) or 0))
                    m_time = max(0.0, base_start + rel_offset)
                    meta["master_time"] = round(m_time, 3)
                    meta["master_tc"] = _format_master_tc(m_time, project_fps)
                    meta["fps"] = project_fps
            except (OSError, ValueError, TypeError):
                total_groups = 0
        matched_takes = len({str(row.get("group_id") or "") for row in results if str(row.get("group_id") or "")})
        return {
            "contract": SEMANTIC_SEARCH_CONTRACT,
            "query": text,
            "mode": mode,
            "results": results,
            "summary": {
                "returned": len(results),
                "matched_takes": matched_takes,
                "documents": int(summary.get("documents", 0) or 0),
                "vectors": int(summary.get("vectors", 0) or 0),
                "sources": summary.get("sources", {}),
                "speech_groups": int(summary.get("speech_groups", 0) or 0),
                "total_groups": total_groups,
                "fts": bool(summary.get("fts", False)),
                "vector_available": bool(vector_rows),
            },
            "encoder": self.encoder.public(),
            "refresh": refresh_report,
            "semantics": {
                "read_only": True,
                "result_is_editorial_decision": False,
                "result_is_review_state": False,
                "device_paths_exposed": False,
                "keyword_fallback": True,
                "shared_encoder_for_documents_and_query": True,
                "read_path_blocks_query_embedding": not allow_query_embedding,
            },
        }


def safe_search_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove technical model details for Team Web / external consumers."""
    return {
        "contract": str(payload.get("contract", SEMANTIC_SEARCH_CONTRACT) or SEMANTIC_SEARCH_CONTRACT),
        "query": str(payload.get("query", "") or ""),
        "mode": str(payload.get("mode", "keyword") or "keyword"),
        "results": payload.get("results", []) if isinstance(payload.get("results"), list) else [],
        "summary": payload.get("summary", {}) if isinstance(payload.get("summary"), dict) else {},
        "semantics": payload.get("semantics", {}) if isinstance(payload.get("semantics"), dict) else {},
    }
