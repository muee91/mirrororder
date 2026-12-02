from __future__ import annotations

import json
import math
import re
import sqlite3
import struct
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from .workspace_db import WorkspaceDatabase


SEMANTIC_STORE_CONTRACT = "semantic_index.v1"
_DIALOGUE_NOISE_RE = re.compile(r"[\s，。！？、；：,.!?;:'\"“”‘’（）()\[\]【】《》—…·\-]+")


def _compact_text(value: str) -> str:
    return _DIALOGUE_NOISE_RE.sub("", str(value or "").casefold())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _pack(vector: Sequence[float] | None) -> tuple[bytes | None, int]:
    if not vector:
        return None, 0
    values = [float(value) for value in vector]
    if not values or len(values) > 16384 or any(not math.isfinite(value) for value in values):
        return None, 0
    return struct.pack(f"<{len(values)}f", *values), len(values)


def _unpack(value: object, dimensions: object) -> list[float]:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        return []
    try:
        count = int(dimensions or 0)
    except (TypeError, ValueError):
        return []
    raw = bytes(value)
    if count <= 0 or len(raw) != count * 4:
        return []
    try:
        return list(struct.unpack(f"<{count}f", raw))
    except struct.error:
        return []


class SemanticStore:
    """Rebuildable semantic documents inside the device-local workspace DB.

    Shared project JSON remains authoritative. This store contains only derived
    search text, optional embeddings and safe media identities. It deliberately
    never stores device-local media paths.
    """

    def __init__(self, database: WorkspaceDatabase, *, read_only: bool = False):
        self.database = database
        self.read_only = bool(read_only)
        self.available = True
        self._fts_token = False
        self._fts_trigram = False
        if self.read_only:
            self._discover_schema()
        else:
            self._initialize()

    def _discover_schema(self) -> None:
        try:
            with self.database.connection() as connection:
                tables = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'virtual table')"
                    ).fetchall()
                }
        except (OSError, sqlite3.Error):
            self.available = False
            return
        self.available = "semantic_documents" in tables
        self._fts_token = "semantic_documents_fts" in tables
        self._fts_trigram = "semantic_documents_trigram" in tables

    def _initialize(self) -> None:
        with self.database.connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS semantic_documents (
                    project_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    group_id TEXT NOT NULL DEFAULT '',
                    clip_id TEXT NOT NULL DEFAULT '',
                    media_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL,
                    start REAL NOT NULL DEFAULT 0,
                    end REAL NOT NULL DEFAULT 0,
                    text TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    content_fingerprint TEXT NOT NULL DEFAULT '',
                    embedding BLOB,
                    embedding_dim INTEGER NOT NULL DEFAULT 0,
                    embedding_model TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(project_id, document_id)
                );
                CREATE INDEX IF NOT EXISTS semantic_documents_by_project
                    ON semantic_documents(project_id, source, group_id);
                CREATE INDEX IF NOT EXISTS semantic_documents_by_embedding
                    ON semantic_documents(project_id, embedding_model);
                """
            )
            try:
                connection.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS semantic_documents_fts
                    USING fts5(document_id UNINDEXED, project_id UNINDEXED, source UNINDEXED, text, tokenize='unicode61')
                    """
                )
                self._fts_token = True
            except sqlite3.OperationalError:
                self._fts_token = False
            try:
                connection.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS semantic_documents_trigram
                    USING fts5(document_id UNINDEXED, project_id UNINDEXED, source UNINDEXED, text, tokenize='trigram')
                    """
                )
                self._fts_trigram = True
            except sqlite3.OperationalError:
                self._fts_trigram = False
            connection.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('semantic_store_contract', ?)",
                (SEMANTIC_STORE_CONTRACT,),
            )
            connection.commit()

    @staticmethod
    def _safe_document(raw: dict[str, Any]) -> dict[str, Any]:
        text = str(raw.get("text", "") or "").strip()[:20000]
        return {
            "document_id": str(raw.get("document_id", "") or "")[:200],
            "group_id": str(raw.get("group_id", "") or "")[:160],
            "clip_id": str(raw.get("clip_id", "") or "")[:160],
            "media_id": str(raw.get("media_id", "") or "")[:160],
            "source": str(raw.get("source", "") or "")[:40],
            "start": max(0.0, float(raw.get("start", 0) or 0)),
            "end": max(0.0, float(raw.get("end", 0) or 0)),
            "text": text,
            "metadata": raw.get("metadata", {}) if isinstance(raw.get("metadata"), dict) else {},
            "content_fingerprint": str(raw.get("content_fingerprint", "") or "")[:160],
            "embedding": raw.get("embedding") if isinstance(raw.get("embedding"), list) else None,
            "embedding_model": str(raw.get("embedding_model", "") or "")[:400],
        }

    def _delete_ids(self, connection: sqlite3.Connection, project_id: str, document_ids: Sequence[str]) -> None:
        ids = [str(value) for value in document_ids if str(value)]
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        parameters = [project_id, *ids]
        connection.execute(
            f"DELETE FROM semantic_documents WHERE project_id=? AND document_id IN ({placeholders})",
            parameters,
        )
        if self._fts_token:
            connection.execute(
                f"DELETE FROM semantic_documents_fts WHERE project_id=? AND document_id IN ({placeholders})",
                parameters,
            )
        if self._fts_trigram:
            connection.execute(
                f"DELETE FROM semantic_documents_trigram WHERE project_id=? AND document_id IN ({placeholders})",
                parameters,
            )

    def replace_documents(
        self,
        project_id: str,
        source: str,
        documents: Iterable[dict[str, Any]],
        *,
        group_ids: Sequence[str] | None = None,
    ) -> dict[str, int]:
        if self.read_only:
            raise RuntimeError("只读语义索引不能写入")
        project_id = str(project_id or "")
        source = str(source or "")
        if not project_id or not source:
            raise ValueError("semantic documents require project_id and source")
        safe = [self._safe_document(row) for row in documents if isinstance(row, dict)]
        safe = [row for row in safe if row["document_id"] and row["text"] and row["source"] == source]
        incoming = {row["document_id"] for row in safe}
        requested_groups = {str(value) for value in (group_ids or []) if str(value)}
        now = _now()
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if requested_groups:
                placeholders = ",".join("?" for _ in requested_groups)
                rows = connection.execute(
                    f"SELECT document_id FROM semantic_documents WHERE project_id=? AND source=? AND group_id IN ({placeholders})",
                    [project_id, source, *sorted(requested_groups)],
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT document_id FROM semantic_documents WHERE project_id=? AND source=?",
                    (project_id, source),
                ).fetchall()
            existing = {str(row[0]) for row in rows}
            stale = sorted(existing - incoming)
            self._delete_ids(connection, project_id, stale)

            changed = 0
            unchanged = 0
            for row in safe:
                current = connection.execute(
                    "SELECT content_fingerprint, embedding_model, embedding_dim FROM semantic_documents WHERE project_id=? AND document_id=?",
                    (project_id, row["document_id"]),
                ).fetchone()
                embedding_blob, embedding_dim = _pack(row["embedding"])
                if (
                    current is not None
                    and str(current["content_fingerprint"] or "") == row["content_fingerprint"]
                    and str(current["embedding_model"] or "") == row["embedding_model"]
                    and (not row["embedding_model"] or int(current["embedding_dim"] or 0) == embedding_dim)
                ):
                    unchanged += 1
                    continue
                self._delete_ids(connection, project_id, [row["document_id"]])
                connection.execute(
                    """
                    INSERT INTO semantic_documents(
                        project_id, document_id, group_id, clip_id, media_id,
                        source, start, end, text, metadata_json,
                        content_fingerprint, embedding, embedding_dim,
                        embedding_model, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        row["document_id"],
                        row["group_id"],
                        row["clip_id"],
                        row["media_id"],
                        source,
                        row["start"],
                        row["end"],
                        row["text"],
                        _json(row["metadata"]),
                        row["content_fingerprint"],
                        embedding_blob,
                        embedding_dim,
                        row["embedding_model"],
                        now,
                    ),
                )
                if self._fts_token:
                    connection.execute(
                        "INSERT INTO semantic_documents_fts(document_id, project_id, source, text) VALUES(?, ?, ?, ?)",
                        (row["document_id"], project_id, source, row["text"]),
                    )
                if self._fts_trigram:
                    connection.execute(
                        "INSERT INTO semantic_documents_trigram(document_id, project_id, source, text) VALUES(?, ?, ?, ?)",
                        (row["document_id"], project_id, source, row["text"]),
                    )
                changed += 1
            connection.commit()
        return {"documents": len(safe), "changed": changed, "unchanged": unchanged, "removed": len(stale)}

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            metadata = json.loads(str(row["metadata_json"] or "{}"))
        except ValueError:
            metadata = {}
        result = {
            "document_id": str(row["document_id"]),
            "group_id": str(row["group_id"] or ""),
            "clip_id": str(row["clip_id"] or ""),
            "media_id": str(row["media_id"] or ""),
            "source": str(row["source"]),
            "start": float(row["start"] or 0),
            "end": float(row["end"] or 0),
            "text": str(row["text"] or ""),
            "metadata": metadata if isinstance(metadata, dict) else {},
            "content_fingerprint": str(row["content_fingerprint"] or ""),
            "embedding_model": str(row["embedding_model"] or ""),
            "embedding": _unpack(row["embedding"], row["embedding_dim"]),
            "updated_at": str(row["updated_at"] or ""),
        }
        return result

    def documents(
        self,
        project_id: str,
        *,
        sources: Sequence[str] | None = None,
        group_ids: Sequence[str] | None = None,
        embedding_model: str | None = None,
        selection: dict[str, str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if not self.available:
            return []
        clauses, parameters = self._search_scope(project_id, sources, group_ids)
        if embedding_model is not None:
            clauses.append("embedding_model=?")
            parameters.append(embedding_model)
        for field in ("group_id", "clip_id", "media_id"):
            if selection and selection.get(field):
                clauses.append(f"{field}=?")
                parameters.append(selection[field])
        query = "SELECT * FROM semantic_documents WHERE " + " AND ".join(clauses) + " ORDER BY source, group_id, document_id"
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        with self.database.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._row(row) for row in rows]

    @staticmethod
    def _search_scope(
        project_id: str, sources: Sequence[str] | None, group_ids: Sequence[str] | None, *, qualifier: str = "",
    ) -> tuple[list[str], list[Any]]:
        clauses = [f"{qualifier}project_id=?"]
        parameters: list[Any] = [project_id]
        if sources:
            clauses.append(f"{qualifier}source IN (SELECT value FROM json_each(?))")
            parameters.append(_json(list(sources)))
        if group_ids is not None:
            clauses.append(f"{qualifier}group_id IN (SELECT value FROM json_each(?))")
            parameters.append(_json(list(group_ids)))
        return clauses, parameters

    @staticmethod
    def _fts_query(text: str) -> str:
        # Quote user text so FTS operators in natural-language questions are not
        # interpreted as query syntax. Trigram FTS still performs substring-like
        # recall for CJK text inside a quoted phrase.
        value = str(text or "").strip().replace('"', ' ')
        return f'"{value}"' if value else ""

    def keyword_search(
        self, project_id: str, query: str, *, limit: int = 80,
        sources: Sequence[str] | None = None,
        group_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        needle = str(query or "").strip()
        if not needle or not self.available:
            return []
        limit = max(1, min(300, int(limit)))
        document_ids: list[str] = []
        seen: set[str] = set()
        fts_query = self._fts_query(needle)
        clauses, parameters = self._search_scope(project_id, sources, group_ids, qualifier="doc.")
        scope = " AND ".join(clauses)
        with self.database.connection() as connection:
            for table, enabled in (
                ("semantic_documents_trigram", self._fts_trigram),
                ("semantic_documents_fts", self._fts_token),
            ):
                if not enabled or not fts_query:
                    continue
                try:
                    rows = connection.execute(
                        f"SELECT {table}.document_id FROM {table} "
                        f"JOIN semantic_documents doc ON doc.project_id={table}.project_id AND doc.document_id={table}.document_id "
                        f"WHERE {table}.project_id=? AND {table} MATCH ? AND {scope} ORDER BY bm25({table}) LIMIT ?",
                        [project_id, fts_query, *parameters, limit],
                    ).fetchall()
                except sqlite3.OperationalError:
                    continue
                for row in rows:
                    document_id = str(row[0])
                    if document_id not in seen:
                        seen.add(document_id)
                        document_ids.append(document_id)
                        if len(document_ids) >= limit:
                            break
                if len(document_ids) >= limit:
                    break

            if len(document_ids) < limit:
                like = f"%{needle}%"
                rows = connection.execute(
                    f"SELECT document_id FROM semantic_documents doc WHERE {scope} AND text LIKE ? ORDER BY updated_at DESC LIMIT ?",
                    [*parameters, like, limit],
                ).fetchall()
                for row in rows:
                    document_id = str(row[0])
                    if document_id not in seen:
                        seen.add(document_id)
                        document_ids.append(document_id)
                        if len(document_ids) >= limit:
                            break
            # Punctuation-tolerant & multi-keyword recall for spoken Chinese dialogue
            # (e.g. "不要走" matches "不要，走！", "雪中送炭 别来" matches both terms).
            if len(document_ids) < limit:
                raw_terms = [part for part in needle.split() if part.strip()]
                compact_terms = [term for term in (_compact_text(part) for part in raw_terms) if term]
                if compact_terms:
                    candidates = connection.execute(
                        f"SELECT document_id, text FROM semantic_documents doc WHERE {scope} ORDER BY updated_at DESC LIMIT 8000",
                        parameters,
                    ).fetchall()
                    for row in candidates:
                        document_id = str(row[0])
                        if document_id in seen:
                            continue
                        compacted = _compact_text(str(row[1] or ""))
                        if compacted and all(term in compacted for term in compact_terms):
                            seen.add(document_id)
                            document_ids.append(document_id)
                            if len(document_ids) >= limit:
                                break
            if not document_ids:
                return []
            placeholders = ",".join("?" for _ in document_ids)
            rows = connection.execute(
                f"SELECT * FROM semantic_documents WHERE project_id=? AND document_id IN ({placeholders})",
                [project_id, *document_ids],
            ).fetchall()
        by_id = {str(row["document_id"]): self._row(row) for row in rows}
        return [by_id[document_id] for document_id in document_ids if document_id in by_id]

    def summary(self, project_id: str) -> dict[str, Any]:
        if not self.available:
            return {
                "contract": SEMANTIC_STORE_CONTRACT,
                "documents": 0,
                "vectors": 0,
                "sources": {},
                "fts": False,
                "trigram": False,
                "device_local": True,
                "rebuildable": True,
            }
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT source, COUNT(*) AS count, SUM(CASE WHEN embedding_dim > 0 THEN 1 ELSE 0 END) AS vectors FROM semantic_documents WHERE project_id=? GROUP BY source",
                (project_id,),
            ).fetchall()
            speech_group_row = connection.execute(
                "SELECT COUNT(DISTINCT group_id) AS cnt FROM semantic_documents WHERE project_id=? AND source='speech' AND group_id <> ''",
                (project_id,),
            ).fetchone()
        sources = {str(row["source"]): int(row["count"] or 0) for row in rows}
        vectors = sum(int(row["vectors"] or 0) for row in rows)
        speech_groups = int(speech_group_row["cnt"] or 0) if speech_group_row is not None else 0
        return {
            "contract": SEMANTIC_STORE_CONTRACT,
            "documents": sum(sources.values()),
            "vectors": vectors,
            "sources": sources,
            "speech_groups": speech_groups,
            "fts": bool(self._fts_token or self._fts_trigram),
            "trigram": bool(self._fts_trigram),
            "device_local": True,
            "rebuildable": True,
        }
