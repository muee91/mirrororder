from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from .config import ProjectConfig
from .face_quality import is_blurry_observation_meta
from .identity_index import _cosine, _decode_embedding, _normalize
from .identity_library import IdentityLibrary
from .script_parser import parse_script

_INSTALLED = False


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _candidate_ids(candidate: dict[str, Any]) -> list[str]:
    raw = candidate.get("script_segment_ids")
    if isinstance(raw, list):
        return [str(value) for value in raw if str(value)]
    value = str(candidate.get("script_segment_id", "") or "")
    return [value] if value else []


def _speaker_parts(value: object) -> tuple[str, bool]:
    from .cast_album import parse_script_speaker

    return parse_script_speaker(value)


def _project_config(library: IdentityLibrary) -> ProjectConfig | None:
    try:
        with library.database.connection() as connection:
            row = connection.execute(
                "SELECT config_path FROM projects WHERE project_id=? LIMIT 1",
                (library.project_id,),
            ).fetchone()
        if row is None:
            return None
        path = Path(str(row[0] or "")).expanduser()
        if not path.is_file():
            return None
        return ProjectConfig.from_file(path)
    except Exception:
        return None


def _script_segments(config: ProjectConfig) -> list[dict[str, Any]]:
    payload = _read_json(config.output_dir / "script.json")
    rows = payload.get("segments", []) if isinstance(payload.get("segments"), list) else []
    if rows:
        return [dict(row) for row in rows if isinstance(row, dict)]
    try:
        return [segment.to_dict() for segment in parse_script(config.script).segments] if config.script is not None else []
    except Exception:
        return []


def _identity_group_quality(library: IdentityLibrary, kind: str) -> tuple[dict[str, dict[str, float]], dict[str, int]]:
    """Return per-identity Take quality and number of identities visible per Take."""

    quality: dict[str, dict[str, float]] = defaultdict(dict)
    group_identities: dict[str, set[str]] = defaultdict(set)
    with library.database.connection() as connection:
        rows = connection.execute(
            """
            SELECT identity_id, group_id, confidence, metadata_json
            FROM identity_observations
            WHERE project_id=? AND kind=? AND identity_id IS NOT NULL
            """,
            (library.project_id, kind),
        ).fetchall()
    for row in rows:
        identity_id = str(row["identity_id"] or "")
        group_id = str(row["group_id"] or "")
        if not identity_id or not group_id:
            continue
        group_identities[group_id].add(identity_id)
        try:
            metadata = json.loads(str(row["metadata_json"] or "{}"))
            if not isinstance(metadata, dict):
                metadata = {}
        except ValueError:
            metadata = {}
        observation = max(0.0, min(1.0, float(row["confidence"] or 0)))
        try:
            similarity = max(0.0, min(1.0, float(metadata.get("cluster_similarity", observation))))
        except (TypeError, ValueError):
            similarity = observation
        score = min(observation, similarity) if similarity > 0 else observation
        quality[identity_id][group_id] = max(quality[identity_id].get(group_id, 0.0), score)
    return quality, {group_id: len(ids) for group_id, ids in group_identities.items()}


def _placement_speakers(
    review: dict[str, Any],
    group_id: str,
    segment_by_id: dict[str, dict[str, Any]],
) -> list[tuple[str, float, str, bool]]:
    placements = review.get("placements", {}) if isinstance(review.get("placements"), dict) else {}
    placement = placements.get(group_id, {}) if isinstance(placements.get(group_id), dict) else {}
    ids = placement.get("script_segment_ids", []) if isinstance(placement.get("script_segment_ids"), list) else []
    speakers_map: dict[str, bool] = {}
    for segment_id in ids:
        sp, is_off = _speaker_parts(segment_by_id.get(str(segment_id), {}).get("speaker"))
        if sp:
            speakers_map[sp] = speakers_map.get(sp, True) and is_off
    if not speakers_map:
        return []
    weight = 1.35 / max(1, len(speakers_map))
    return [(speaker, weight, "human_placement", is_off) for speaker, is_off in speakers_map.items()]


def _match_speakers(
    matches: dict[str, Any],
    group_id: str,
    segment_by_id: dict[str, dict[str, Any]],
) -> list[tuple[str, float, str, bool]]:
    groups = matches.get("groups", {}) if isinstance(matches.get("groups"), dict) else {}
    row = groups.get(group_id, {}) if isinstance(groups.get(group_id), dict) else {}
    candidates = [item for item in row.get("candidates", []) if isinstance(item, dict)]
    candidates.sort(key=lambda item: float(item.get("total_score", 0) or 0), reverse=True)
    evidence: list[tuple[str, float, str, bool]] = []
    for rank, candidate in enumerate(candidates[:2]):
        confidence = str(candidate.get("confidence", "") or "")
        score = max(0.0, min(1.0, float(candidate.get("total_score", 0) or 0)))
        if score < 0.42 or confidence == "context_only":
            continue
        factor = 1.0 if confidence in {"exact_dialogue", "manual"} else 0.68 if confidence == "possible_dialogue" else 0.45
        factor *= 1.0 if rank == 0 else 0.48
        speakers_map: dict[str, bool] = {}
        for segment_id in _candidate_ids(candidate):
            sp, is_off = _speaker_parts(segment_by_id.get(segment_id, {}).get("speaker"))
            if sp:
                speakers_map[sp] = speakers_map.get(sp, True) and is_off
        if not speakers_map:
            continue
        weight = max(0.22, score) * factor / len(speakers_map)
        evidence.extend((speaker, weight, "script_match", is_off) for speaker, is_off in speakers_map.items())
    return evidence


def _group_relation_evidence(
    config: ProjectConfig,
) -> tuple[dict[str, list[tuple[str, float, str]]], dict[str, dict[str, Any]]]:
    segments = _script_segments(config)
    segment_by_id = {
        str(row.get("segment_id", "")): row
        for row in segments
        if str(row.get("segment_id", ""))
    }
    if not segment_by_id:
        return {}, {}
    matches = _read_json(config.output_dir / "matches.json")
    review = _read_json(config.output_dir / "review.json")
    group_ids = set()
    if isinstance(matches.get("groups"), dict):
        group_ids.update(str(value) for value in matches["groups"])
    if isinstance(review.get("placements"), dict):
        group_ids.update(str(value) for value in review["placements"])
    result: dict[str, list[tuple[str, float, str]]] = {}
    for group_id in group_ids:
        human = _placement_speakers(review, group_id, segment_by_id)
        # Human exact placement outranks automatic matching. Do not duplicate it
        # with a possibly contradictory matcher candidate.
        result[group_id] = human or _match_speakers(matches, group_id, segment_by_id)
    return result, segment_by_id


def _ambiguity_factor(kind: str, visible_identities: int) -> float:
    if visible_identities <= 1:
        return 1.0
    if kind == "face":
        return 0.28 if visible_identities == 2 else 0.12
    return 0.42 if visible_identities == 2 else 0.22


def _role_candidates(
    identity_id: str,
    kind: str,
    group_quality: dict[str, float],
    visible_counts: dict[str, int],
    relations: dict[str, list[tuple[str, float, str]]],
    *,
    role_take_totals: dict[str, int] | None = None,
    total_relation_takes: int = 0,
) -> list[dict[str, Any]]:
    scores: dict[str, float] = defaultdict(float)
    support: dict[str, set[str]] = defaultdict(set)
    unambiguous: dict[str, set[str]] = defaultdict(set)
    human_placement_support: dict[str, set[str]] = defaultdict(set)
    for group_id, quality in group_quality.items():
        rows = relations.get(group_id, [])
        if not rows:
            continue
        visible = max(1, int(visible_counts.get(group_id, 1) or 1))
        ambiguity = _ambiguity_factor(kind, visible)
        for item in rows:
            role, relation_weight, source = item[0], item[1], item[2]
            is_offscreen = bool(item[3]) if len(item) > 3 else False
            if not role or (kind == "face" and is_offscreen):
                continue
            contribution = max(0.0, float(quality)) * ambiguity * max(0.0, float(relation_weight))
            if contribution <= 0:
                continue
            scores[role] += contribution
            support[role].add(group_id)
            if ambiguity >= 0.75:
                unambiguous[role].add(group_id)
            if source == "human_placement":
                human_placement_support[role].add(group_id)
    if not scores:
        return []

    face_matched_takes = sum(1 for gid in group_quality if gid in relations)
    effective_scores: dict[str, float] = {}
    lifts: dict[str, float] = {}
    recalls: dict[str, float] = {}
    for role, raw_score in scores.items():
        if role_take_totals and total_relation_takes > 0 and face_matched_takes > 0:
            role_total = max(1, int(role_take_totals.get(role, 1) or 1))
            p_role = role_total / max(1, total_relation_takes)
            p_given_face = len(support[role]) / max(1, face_matched_takes)
            lift = p_given_face / max(0.05, p_role)
            recall = len(support[role]) / role_total
            idf_boost = min(2.4, max(0.55, (lift ** 0.55) * (0.65 + 0.55 * recall)))
            effective_scores[role] = raw_score * idf_boost
            lifts[role] = lift
            recalls[role] = recall
        else:
            effective_scores[role] = raw_score

    ordered = sorted(effective_scores, key=lambda role: (-effective_scores[role], role))
    total = sum(effective_scores.values()) or 1.0
    result = []
    for role in ordered[:4]:
        groups = support[role]
        second_score = max((effective_scores[value] for value in ordered if value != role), default=0.0)
        dominance = effective_scores[role] / max(1e-9, effective_scores[role] + second_score)
        support_factor = min(1.0, len(groups) / 3.0)
        average_strength = min(1.0, effective_scores[role] / max(1, len(groups)))
        confidence = 0.45 * dominance + 0.35 * support_factor + 0.20 * average_strength
        if len(groups) < 2:
            confidence *= 0.72
        entry: dict[str, Any] = {
            "role_name": role,
            "confidence": round(max(0.0, min(0.98, confidence)), 4),
            "score": round(scores[role], 4),
            "share": round(effective_scores[role] / total, 4),
            "supporting_takes": len(groups),
            "unambiguous_takes": len(unambiguous[role]),
            "human_placement_takes": len(human_placement_support[role]),
            "source": "script_take_cooccurrence",
            "requires_confirmation": True,
        }
        if role in lifts:
            entry["lift"] = round(lifts[role], 3)
            entry["recall"] = round(recalls[role], 3)
        result.append(entry)
    return result


def _decode_unit_np(payload: Any) -> Any:
    """Fast zero-copy float32 unit-vector decode via NumPy (returns 1-D float32 ndarray or None)."""
    if payload is None:
        return None
    try:
        import numpy as np  # type: ignore[import-not-found]

        raw = bytes(payload)
        if not raw or (len(raw) & 3):
            return None
        arr = np.frombuffer(raw, dtype="<f4")
        if arr.size == 0:
            return None
        norm = float(np.linalg.norm(arr))
        if norm <= 1e-12:
            return None
        return (arr / norm).astype(np.float32, copy=False)
    except Exception:
        vec = _normalize(_decode_embedding(payload))
        return vec or None


def _select_diverse_prototypes(vectors: list[list[float]], limit: int = 12) -> list[list[float]]:
    """Select up to `limit` diverse prototypes (furthest-point sampling) using vectorized NumPy."""
    if len(vectors) <= limit:
        return list(vectors)
    pool = vectors[:48]
    try:
        import numpy as np  # type: ignore[import-not-found]

        mat = np.asarray(pool, dtype=np.float32)
        n = mat.shape[0]
        if n <= limit:
            return list(pool)
        selected_idx = [0]
        max_sim = mat @ mat[0]
        max_sim[0] = 2.0
        for _ in range(1, limit):
            nxt = int(np.argmin(max_sim))
            if max_sim[nxt] >= 1.5:
                break
            selected_idx.append(nxt)
            sims = mat @ mat[nxt]
            max_sim = np.maximum(max_sim, sims)
            max_sim[nxt] = 2.0
        return [pool[i] for i in selected_idx]
    except Exception:
        return list(pool[:limit])


def _select_diverse_np(mat: Any, limit: int = 12) -> Any:
    """Vectorized furthest-point sampling over a (N, D) float32 unit-norm ndarray."""
    import numpy as np  # type: ignore[import-not-found]

    if mat.shape[0] <= limit:
        return mat
    pool = mat[:48]
    n = pool.shape[0]
    selected_idx = [0]
    max_sim = pool @ pool[0]
    max_sim[0] = 2.0
    for _ in range(1, limit):
        nxt = int(np.argmin(max_sim))
        if max_sim[nxt] >= 1.5:
            break
        selected_idx.append(nxt)
        sims = pool @ pool[nxt]
        max_sim = np.maximum(max_sim, sims)
        max_sim[nxt] = 2.0
    return pool[selected_idx]


def _face_centroids_and_known_roles(
    library: IdentityLibrary,
    rows: list[dict[str, Any]],
) -> tuple[dict[str, list[float]], dict[str, list[list[float]]], dict[str, list[list[float]]], set[str]]:
    """Load normalized face centroids, observation vectors, and known role vectors (NumPy-accelerated)."""
    centroids: dict[str, list[float]] = {}
    obs_vectors_by_id: dict[str, list[list[float]]] = {}
    known_role_vectors: dict[str, list[list[float]]] = defaultdict(list)
    album_role_names: set[str] = set()
    try:
        with library.database.connection() as connection:
            obs_rows = connection.execute(
                """
                SELECT identity_id, embedding, confidence, metadata_json
                FROM identity_observations
                WHERE project_id=? AND kind='face' AND identity_id IS NOT NULL AND embedding IS NOT NULL
                ORDER BY confidence DESC, observation_id
                """,
                (library.project_id,),
            ).fetchall()
            try:
                album_rows = connection.execute(
                    """
                    SELECT r.role_name, p.embedding
                    FROM cast_album_photos AS p
                    JOIN cast_album_roles AS r
                      ON r.project_id=p.project_id AND r.role_id=p.role_id
                    WHERE p.project_id=? AND p.embedding IS NOT NULL
                    """,
                    (library.project_id,),
                ).fetchall()
            except Exception:
                album_rows = []
    except Exception:
        return {}, {}, {}, set()

    try:
        import numpy as np  # type: ignore[import-not-found]
    except ImportError:
        np = None  # type: ignore[assignment]

    if np is not None:
        by_id_all: dict[str, list[Any]] = defaultdict(list)
        by_id_crisp: dict[str, list[Any]] = defaultdict(list)
        for obs in obs_rows:
            arr = _decode_unit_np(obs["embedding"])
            if arr is None:
                continue
            iid = str(obs["identity_id"] or "")
            raw_meta = obs["metadata_json"] if "metadata_json" in obs.keys() else "{}"
            meta_str = str(raw_meta or "")
            # Fast metadata check without disk JPEG decoding (GET must stay sub-100ms).
            is_blur = '"is_blurry":true' in meta_str or '"is_blurry": true' in meta_str
            by_id_all[iid].append(arr)
            if not is_blur:
                by_id_crisp[iid].append(arr)

        for iid, all_arrs in by_id_all.items():
            arrs = by_id_crisp.get(iid) or all_arrs
            width = int(arrs[0].shape[0])
            same = [a for a in arrs if int(a.shape[0]) == width]
            if not same:
                continue
            mat = np.stack(same, axis=0)
            mean_vec = np.mean(mat, axis=0)
            norm = float(np.linalg.norm(mean_vec))
            if norm > 1e-12:
                centroids[iid] = (mean_vec / norm).tolist()
            diverse = _select_diverse_np(mat, limit=16)
            obs_vectors_by_id[iid] = diverse.tolist()

        for row in rows:
            if (
                str(row.get("kind", "")) == "face"
                and row.get("confirmed")
                and str(row.get("disposition", "active") or "active") != "ignored"
            ):
                rname = str(row.get("role_name", "") or "").strip()
                iid = str(row.get("identity_id", "") or "")
                if rname and iid in centroids:
                    known_role_vectors[rname].append(centroids[iid])
                    for obs_v in obs_vectors_by_id.get(iid, [])[:12]:
                        known_role_vectors[rname].append(obs_v)

        for arow in album_rows:
            rname = str(arow["role_name"] or "").strip()
            arr = _decode_unit_np(arow["embedding"])
            if rname and arr is not None:
                album_role_names.add(rname)
                known_role_vectors[rname].append(arr.tolist())

        return centroids, obs_vectors_by_id, dict(known_role_vectors), album_role_names

    by_id: dict[str, list[tuple[list[float], dict[str, Any]]]] = defaultdict(list)
    for obs in obs_rows:
        vec = _normalize(_decode_embedding(obs["embedding"]))
        if vec:
            raw_meta = obs["metadata_json"] if "metadata_json" in obs.keys() else "{}"
            try:
                meta = json.loads(str(raw_meta or "{}"))
            except (TypeError, ValueError):
                meta = {}
            by_id[str(obs["identity_id"] or "")].append((vec, meta if isinstance(meta, dict) else {}))
    for iid, items in by_id.items():
        all_vecs = [v for v, _ in items]
        crisp = [v for v, meta in items if not is_blurry_observation_meta(meta, use_crop_cache=False)]
        vecs = crisp or all_vecs
        width = len(vecs[0])
        same = [v for v in vecs if len(v) == width]
        if same:
            obs_vectors_by_id[iid] = _select_diverse_prototypes(same, limit=16)
            cent = _normalize([sum(v[i] for v in same) / len(same) for i in range(width)])
            if cent:
                centroids[iid] = cent

    for row in rows:
        if (
            str(row.get("kind", "")) == "face"
            and row.get("confirmed")
            and str(row.get("disposition", "active") or "active") != "ignored"
        ):
            rname = str(row.get("role_name", "") or "").strip()
            iid = str(row.get("identity_id", "") or "")
            if rname and iid in centroids:
                known_role_vectors[rname].append(centroids[iid])
                for obs_v in _select_diverse_prototypes(obs_vectors_by_id.get(iid, []), limit=12):
                    known_role_vectors[rname].append(obs_v)

    for arow in album_rows:
        rname = str(arow["role_name"] or "").strip()
        vec = _normalize(_decode_embedding(arow["embedding"]))
        if rname and vec:
            album_role_names.add(rname)
            known_role_vectors[rname].append(vec)

    return centroids, obs_vectors_by_id, dict(known_role_vectors), album_role_names


def _visual_role_matches(
    identity_id: str,
    centroids: dict[str, list[float]],
    obs_vectors_by_id: dict[str, list[list[float]]],
    known_role_vectors: dict[str, list[list[float]]],
    album_role_names: set[str],
    threshold: float | None = None,
    *,
    role_matrices: dict[tuple[str, int], Any] | None = None,
) -> list[dict[str, Any]]:
    """Score an unconfirmed face against confirmed face clusters and Cast Album (NumPy-accelerated)."""
    cent = centroids.get(identity_id)
    obs_vecs = obs_vectors_by_id.get(identity_id) or ([cent] if cent else [])
    if not cent and not obs_vecs:
        return []
    width = len(cent) if cent else len(obs_vecs[0])
    eff_threshold = float(threshold) if threshold is not None else (0.34 if width >= 256 else 0.35)
    matches: list[dict[str, Any]] = []
    try:
        import numpy as np  # type: ignore[import-not-found]
    except ImportError:
        np = None  # type: ignore[assignment]

    if np is not None:
        cent_np = np.asarray(cent, dtype=np.float32) if cent else None
        same_obs = [v for v in obs_vecs if len(v) == width]
        obs_np = np.asarray(same_obs, dtype=np.float32) if same_obs else None
        for rname, refs in known_role_vectors.items():
            ref_np = role_matrices.get((rname, width)) if role_matrices is not None else None
            if ref_np is None:
                same_refs = [ref for ref in refs if len(ref) == width]
                if not same_refs:
                    continue
                ref_np = np.asarray(same_refs, dtype=np.float32)
            best_c = float(np.max(ref_np @ cent_np)) if cent_np is not None else -1.0
            if obs_np is not None and obs_np.shape[0] > 0:
                sim_mat = obs_np @ ref_np.T  # (n_obs, n_refs)
                if sim_mat.shape[0] == 1:
                    best_obs = float(np.max(sim_mat))
                else:
                    top2 = np.partition(sim_mat, -2, axis=0)[-2:, :]
                    best_obs = float(np.max(np.mean(top2, axis=0)))
            else:
                best_obs = -1.0
            sim = 0.55 * best_c + 0.45 * best_obs if cent_np is not None else best_obs
            if sim >= eff_threshold:
                matches.append(
                    {
                        "role_name": rname,
                        "confidence": round(sim, 4),
                        "source": "cast_album" if rname in album_role_names else "visual_match",
                    }
                )
        matches.sort(key=lambda item: (-item["confidence"], item["role_name"]))
        return matches

    for rname, refs in known_role_vectors.items():
        same_refs = [ref for ref in refs if len(ref) == width]
        if not same_refs:
            continue
        best_c = max((_cosine(cent, ref) for ref in same_refs), default=-1.0) if cent else -1.0
        best_obs = -1.0
        for ref in same_refs:
            obs_sims = sorted((_cosine(v, ref) for v in obs_vecs if len(v) == width), reverse=True)
            top_obs = sum(obs_sims[:2]) / len(obs_sims[:2]) if obs_sims else -1.0
            if top_obs > best_obs:
                best_obs = top_obs
        sim = 0.55 * best_c + 0.45 * best_obs if cent else best_obs
        if sim >= eff_threshold:
            matches.append(
                {
                    "role_name": rname,
                    "confidence": round(sim, 4),
                    "source": "cast_album" if rname in album_role_names else "visual_match",
                }
            )
    matches.sort(key=lambda item: (-item["confidence"], item["role_name"]))
    return matches


def enrich_identity_rows(library: IdentityLibrary, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    config = _project_config(library)
    if config is None or not rows:
        return rows
    try:
        relations, _segments = _group_relation_evidence(config)
        kinds = {str(row.get("kind", "")) for row in rows if str(row.get("kind", "")) in {"face", "speaker"}}
        quality_by_kind: dict[str, dict[str, dict[str, float]]] = {}
        counts_by_kind: dict[str, dict[str, int]] = {}
        role_take_totals: dict[str, int] = defaultdict(int)
        total_relation_takes = len(relations)
        if relations:
            for kind in kinds:
                quality_by_kind[kind], counts_by_kind[kind] = _identity_group_quality(library, kind)
            for _gid, rel_rows in relations.items():
                for item in rel_rows:
                    role = item[0]
                    if role:
                        role_take_totals[role] += 1
        album_scores: dict[str, list[dict[str, Any]]] = {}
        try:
            from .cast_album import CastAlbumStore

            album_scores = CastAlbumStore(library.database, library.project_id, config.output_dir).role_scores_by_identity()
        except Exception:
            album_scores = {}

        centroids, obs_vectors_by_id, known_role_vectors, album_role_names = _face_centroids_and_known_roles(library, rows)
        if not relations and not album_scores and not known_role_vectors:
            return rows

        raw_candidates_by_id: dict[str, list[dict[str, Any]]] = {}
        dominant_face_by_role: dict[str, tuple[str, float, int]] = {}
        for raw in rows:
            identity_id = str(raw.get("identity_id", "") or "")
            kind = str(raw.get("kind", "") or "")
            cands = (
                _role_candidates(
                    identity_id,
                    kind,
                    quality_by_kind.get(kind, {}).get(identity_id, {}),
                    counts_by_kind.get(kind, {}),
                    relations,
                    role_take_totals=role_take_totals,
                    total_relation_takes=total_relation_takes,
                )
                if relations
                else []
            )
            raw_candidates_by_id[identity_id] = cands
            if kind == "face" and str(raw.get("disposition", "active") or "active") != "ignored":
                for cand in cands:
                    rname = str(cand.get("role_name", "") or "")
                    score = float(cand.get("score", 0) or 0)
                    takes = int(cand.get("supporting_takes", 0) or 0)
                    prev = dominant_face_by_role.get(rname)
                    if prev is None or (score, takes) > (prev[1], prev[2]):
                        dominant_face_by_role[rname] = (identity_id, score, takes)

        total_known_roles = len(known_role_vectors)
        role_matrices: dict[tuple[str, int], Any] = {}
        try:
            import numpy as np  # type: ignore[import-not-found]

            for rname, refs in known_role_vectors.items():
                by_w: dict[int, list[list[float]]] = defaultdict(list)
                for ref in refs:
                    by_w[len(ref)].append(ref)
                for w, vecs in by_w.items():
                    role_matrices[(rname, w)] = np.asarray(vecs, dtype=np.float32)
        except Exception:
            role_matrices = {}
        result = []
        for raw in rows:
            row = dict(raw)
            identity_id = str(row.get("identity_id", "") or "")
            kind = str(row.get("kind", "") or "")
            example = row.get("example") if isinstance(row.get("example"), dict) else {}
            is_monochrome = bool(example.get("is_monochrome"))
            is_blurry = bool(example.get("is_blurry"))
            is_low_res = bool(example.get("is_low_res"))
            is_eyes_closed = bool(example.get("is_eyes_closed"))
            is_profile_only = bool(example.get("is_profile_only"))
            raw_qnorm = example.get("quality_norm")
            is_low_qnorm = isinstance(raw_qnorm, (int, float)) and float(raw_qnorm) < 15.5
            take_count = int(row.get("take_count", 0) or 0)
            is_degraded_face = is_monochrome or is_blurry or is_low_res or is_eyes_closed

            raw_cands = raw_candidates_by_id.get(identity_id, [])
            candidates: list[dict[str, Any]] = []
            for cand in raw_cands:
                if kind == "face":
                    if is_degraded_face or (is_profile_only and int(row.get("take_count", 0) or 0) <= 2):
                        continue
                    rname = str(cand.get("role_name", "") or "")
                    my_vec = centroids.get(identity_id)
                    is_high_dim = bool(my_vec and len(my_vec) >= 256)
                    known_vecs = known_role_vectors.get(rname)
                    if known_vecs and my_vec:
                        sims_known = sorted((_cosine(my_vec, ref) for ref in known_vecs if len(ref) == len(my_vec)), reverse=True)
                        # Compare against role centroid (known_vecs[0]) and top-2 consensus so a single noisy frame cannot override visual mismatch
                        top_known = sum(sims_known[:2]) / len(sims_known[:2]) if sims_known else -1.0
                        if top_known < (0.34 if is_high_dim else 0.34):
                            continue
                    dom = dominant_face_by_role.get(rname)
                    if dom is not None:
                        dom_id, dom_score, dom_takes = dom
                        if (
                            dom_id
                            and dom_id != identity_id
                            and dom_takes >= 4
                            and dom_score >= max(2.2, 2.2 * float(cand.get("score", 0) or 0))
                        ):
                            dom_vec = centroids.get(dom_id)
                            if my_vec and dom_vec:
                                if _cosine(my_vec, dom_vec) < (0.24 if is_high_dim else 0.30):
                                    continue
                            else:
                                cand = {**cand, "confidence": round(float(cand.get("confidence", 0) or 0) * 0.45, 4)}
                candidates.append(cand)

            if candidates and len(candidates) < len(raw_cands):
                surviving_total = sum(max(0.0, float(c.get("score", 0) or 0)) for c in candidates) or 1.0
                candidates = [
                    {**c, "share": round(max(0.0, float(c.get("score", 0) or 0)) / surviving_total, 4)}
                    for c in candidates
                ]

            # Merge Cast Album matches + confirmed-face visual propagation
            visual_by_role: dict[str, dict[str, Any]] = {}
            if kind == "face":
                for match in album_scores.get(identity_id, []):
                    rname = str(match["role_name"])
                    visual_by_role[rname] = {
                        "role_name": rname,
                        "confidence": float(match["confidence"]),
                        "supporting_takes": 1,
                        "unambiguous_takes": 1,
                        "share": 1.0,
                        "source": "cast_album",
                    }
                for vmatch in _visual_role_matches(
                    identity_id,
                    centroids,
                    obs_vectors_by_id,
                    known_role_vectors,
                    album_role_names,
                    role_matrices=role_matrices or None,
                ):
                    rname = vmatch["role_name"]
                    prev = visual_by_role.get(rname)
                    if prev is None or vmatch["confidence"] > prev["confidence"]:
                        visual_by_role[rname] = {
                            "role_name": rname,
                            "confidence": vmatch["confidence"],
                            "supporting_takes": 1,
                            "unambiguous_takes": 1,
                            "share": 1.0,
                            "source": prev["source"] if prev and prev["source"] == "cast_album" else vmatch["source"],
                        }

            visual_matches = sorted(
                visual_by_role.values(),
                key=lambda item: (-float(item["confidence"]), item["role_name"]),
            )
            candidates.extend(visual_matches)
            candidates.sort(key=lambda item: (-float(item.get("confidence", 0) or 0), str(item.get("role_name", ""))))
            row["role_candidates"] = candidates[:3]

            vis_best = visual_matches[0] if visual_matches else None
            vis_second = visual_matches[1] if len(visual_matches) > 1 else None
            my_vec = centroids.get(identity_id)
            is_high_dim = bool(my_vec and len(my_vec) >= 256)
            strict_visual = is_degraded_face or is_profile_only or is_low_qnorm
            if is_high_dim:
                vis_min_conf = 0.50 if strict_visual else 0.37
                vis_margin = 0.08 if strict_visual else 0.06
            else:
                vis_min_conf = 0.58 if strict_visual else (0.48 if total_known_roles == 1 else 0.40)
                vis_margin = 0.08 if strict_visual else 0.06
            block_degraded_singleton = bool(kind == "face" and (is_degraded_face or is_profile_only) and take_count <= 1)
            visual_safe = bool(
                (not block_degraded_singleton)
                and vis_best
                and float(vis_best["confidence"]) >= vis_min_conf
                and (vis_second is None or float(vis_best["confidence"]) - float(vis_second["confidence"]) >= vis_margin)
            )

            best = candidates[0] if candidates else None
            safe = bool(
                best
                and best.get("source") not in {"cast_album", "visual_match"}
                and best["supporting_takes"] >= 2
                and best["confidence"] >= 0.58
                and best["share"] >= 0.60
                and (
                    kind != "face"
                    or best["unambiguous_takes"] >= 1
                    or (best["supporting_takes"] >= 3 and float(best.get("lift", 0) or 0) >= 1.8 and float(best.get("recall", 0) or 0) >= 0.35)
                )
            )
            if visual_safe and not str(row.get("role_name", "") or "").strip():
                row["suggested_role_name"] = str(vis_best["role_name"])
                row["suggested_role_confidence"] = float(vis_best["confidence"])
                row["suggested_role_source"] = str(vis_best["source"])
            elif safe and not str(row.get("role_name", "") or "").strip():
                row["suggested_role_name"] = str(best["role_name"])
                row["suggested_role_confidence"] = float(best["confidence"])
                row["suggested_role_source"] = str(best["source"])
            else:
                row["suggested_role_name"] = ""
                row["suggested_role_confidence"] = 0.0
                row["suggested_role_source"] = ""
            result.append(row)
        return result
    except Exception:
        # Identity browsing must remain available even if script evidence is
        # incomplete. Suggestions are derived convenience, never authority.
        return rows


def install_identity_role_inference() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    original_list: Callable[..., list[dict[str, Any]]] = IdentityLibrary.list

    def list_with_role_candidates(self: IdentityLibrary, kind: str = "") -> list[dict[str, Any]]:
        return enrich_identity_rows(self, original_list(self, kind))

    IdentityLibrary.list = list_with_role_candidates  # type: ignore[method-assign]
    _INSTALLED = True


__all__ = ["enrich_identity_rows", "install_identity_role_inference"]
