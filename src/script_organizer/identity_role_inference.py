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


def _scene_cast_and_group_scenes(
    config: ProjectConfig,
    segment_by_id: dict[str, dict[str, Any]],
) -> tuple[dict[str, set[str]], dict[str, dict[str, float]]]:
    """Build scene -> on-screen speaking roles and group_id -> {matched scene_id: score}."""
    scene_speakers: dict[str, set[str]] = defaultdict(set)
    seg_to_scene: dict[str, str] = {}
    for seg_id, seg in segment_by_id.items():
        scene_id = str(seg.get("scene_id") or seg.get("scene_no") or "").strip()
        if not scene_id:
            continue
        seg_to_scene[seg_id] = scene_id
        sp, is_off = _speaker_parts(seg.get("speaker"))
        if sp and not is_off:
            scene_speakers[scene_id].add(sp)
    if not scene_speakers:
        return {}, {}

    matches = _read_json(config.output_dir / "matches.json")
    review = _read_json(config.output_dir / "review.json")
    placements = review.get("placements", {}) if isinstance(review.get("placements"), dict) else {}
    groups = matches.get("groups", {}) if isinstance(matches.get("groups"), dict) else {}
    group_scenes: dict[str, dict[str, float]] = defaultdict(dict)
    for gid, placement in placements.items():
        if not isinstance(placement, dict):
            continue
        for seg_id in placement.get("script_segment_ids", []) or []:
            sc = seg_to_scene.get(str(seg_id))
            if sc:
                group_scenes[str(gid)][sc] = max(group_scenes[str(gid)].get(sc, 0.0), 1.0)
    for gid, row in groups.items():
        gid_s = str(gid)
        if gid_s in group_scenes or not isinstance(row, dict):
            continue
        candidates = [item for item in row.get("candidates", []) if isinstance(item, dict)]
        candidates.sort(key=lambda item: float(item.get("total_score", 0) or 0), reverse=True)
        for rank, cand in enumerate(candidates[:4]):
            conf = str(cand.get("confidence", "") or "")
            score = max(0.0, min(1.0, float(cand.get("total_score", 0) or 0)))
            min_req = 0.42 if rank == 0 else 0.55
            if score < min_req or conf == "context_only":
                continue
            rank_weight = score * (1.0 if rank == 0 else 0.85)
            for seg_id in _candidate_ids(cand):
                sc = seg_to_scene.get(seg_id)
                if sc:
                    group_scenes[gid_s][sc] = max(group_scenes[gid_s].get(sc, 0.0), rank_weight)
    return dict(scene_speakers), dict(group_scenes)


def _coactor_and_scene_elimination(
    rows: list[dict[str, Any]],
    face_quality: dict[str, dict[str, float]],
    scene_speakers: dict[str, set[str]],
    group_scenes: dict[str, dict[str, float]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Infer role candidates for unconfirmed faces by eliminating confirmed co-actors in the same Takes/Scenes."""
    confirmed_role_by_id: dict[str, str] = {}
    for raw in rows:
        if (
            str(raw.get("kind", "")) == "face"
            and raw.get("confirmed")
            and str(raw.get("disposition", "active") or "active") != "ignored"
        ):
            rname = str(raw.get("role_name", "") or "").strip()
            iid = str(raw.get("identity_id", "") or "")
            if iid and rname:
                confirmed_role_by_id[iid] = rname
    confirmed_roles = set(confirmed_role_by_id.values())

    role_scene_counts: dict[str, int] = defaultdict(int)
    for sc, srs in scene_speakers.items():
        for sr in srs:
            role_scene_counts[sr] += 1

    group_faces: dict[str, set[str]] = defaultdict(set)
    for iid, gmap in face_quality.items():
        for gid in gmap:
            group_faces[gid].add(iid)

    co_actors_by_id: dict[str, list[dict[str, Any]]] = {}
    elim_cands_by_id: dict[str, list[dict[str, Any]]] = {}
    graph_cands_by_id: dict[str, list[dict[str, Any]]] = {}

    if not confirmed_role_by_id:
        return co_actors_by_id, elim_cands_by_id, graph_cands_by_id

    for raw in rows:
        if str(raw.get("kind", "")) != "face" or raw.get("confirmed"):
            continue
        iid = str(raw.get("identity_id", "") or "")
        if not iid or str(raw.get("disposition", "active") or "active") == "ignored":
            continue
        gids = list(face_quality.get(iid, {}).keys())
        if not gids:
            continue

        co_counts: dict[str, int] = defaultdict(int)
        elim_scores: dict[str, float] = defaultdict(float)
        elim_takes: dict[str, set[str]] = defaultdict(set)
        solo_elim: dict[str, int] = defaultdict(int)
        verified_solo_elim: dict[str, int] = defaultdict(int)
        graph_scores: dict[str, float] = defaultdict(float)
        graph_takes: dict[str, set[str]] = defaultdict(set)

        for gid in gids:
            others = group_faces.get(gid, set()) - {iid}
            conf_in_take = {confirmed_role_by_id[o] for o in others if o in confirmed_role_by_id}
            unconf_others = [o for o in others if o not in confirmed_role_by_id]
            for cr in conf_in_take:
                co_counts[cr] += 1

            # 1. Scene-cast elimination (Take matched to one or more candidate script scenes)
            sc_map = group_scenes.get(gid)
            if sc_map and scene_speakers:
                for sc, sc_weight in sc_map.items():
                    sc_roles = scene_speakers.get(sc, set())
                    rem = [sr for sr in sc_roles if sr not in confirmed_roles]
                    if not rem:
                        continue
                    overlap_cnt = len(conf_in_take & sc_roles)
                    w = max(0.35, float(sc_weight)) * (1.0 / len(rem)) * (1.0 / max(1, 1 + len(unconf_others)))
                    w *= 1.0 + 0.5 * overlap_cnt
                    for sr in rem:
                        elim_scores[sr] += w
                        elim_takes[sr].add(gid)
                        if len(rem) == 1 and len(unconf_others) == 0:
                            solo_elim[sr] += 1
                            if overlap_cnt >= 2:
                                verified_solo_elim[sr] += 1

            # 2. Pure co-actor graph (works even when this Take has 0 matched lines!)
            if scene_speakers and len(conf_in_take) >= 2:
                matching_scs = [sc for sc, srs in scene_speakers.items() if conf_in_take.issubset(srs)]
                if 1 <= len(matching_scs) <= 12:
                    for sc in matching_scs:
                        rem = [sr for sr in scene_speakers[sc] if sr not in confirmed_roles]
                        if not rem:
                            continue
                        w_g = 1.0 / (len(matching_scs) * len(rem))
                        for sr in rem:
                            graph_scores[sr] += w_g
                            graph_takes[sr].add(gid)

        if co_counts:
            top_co = sorted(co_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
            co_actors_by_id[iid] = [{"role_name": r, "takes": int(cnt)} for r, cnt in top_co]

        if elim_scores:
            ordered = sorted(elim_scores.items(), key=lambda kv: (-kv[1], kv[0]))
            total_s = sum(v for _, v in ordered) or 1.0
            cands: list[dict[str, Any]] = []
            for r, sc_val in ordered[:3]:
                second_val = max((v for rr, v in ordered if rr != r), default=0.0)
                dom = sc_val / max(1e-9, sc_val + second_val)
                share = sc_val / total_s
                n_takes = len(elim_takes[r])
                n_solo = int(solo_elim.get(r, 0))
                n_vsolo = int(verified_solo_elim.get(r, 0))
                r_scenes = int(role_scene_counts.get(r, 99))
                conf = min(0.95, 0.42 * dom + 0.30 * min(1.0, n_takes / 4.0) + 0.28 * min(1.0, n_solo / 2.0))
                if n_vsolo >= 1 and r_scenes <= 2 and dom >= 0.85:
                    conf = max(conf, min(0.88, 0.55 + 0.25 * dom))
                if n_solo == 0 and n_takes < 2:
                    conf *= 0.72
                cands.append(
                    {
                        "role_name": r,
                        "confidence": round(max(0.0, conf), 4),
                        "share": round(share, 4),
                        "score": round(sc_val, 4),
                        "supporting_takes": n_takes,
                        "unambiguous_takes": n_solo,
                        "solo_elimination_takes": n_solo,
                        "source": "scene_cast_elimination",
                        "requires_confirmation": True,
                        "_dominance": dom,
                        "_verified_solo": n_vsolo,
                        "_role_scene_count": r_scenes,
                    }
                )
            elim_cands_by_id[iid] = cands

        if graph_scores:
            ordered_g = sorted(graph_scores.items(), key=lambda kv: (-kv[1], kv[0]))
            total_g = sum(v for _, v in ordered_g) or 1.0
            gcands: list[dict[str, Any]] = []
            for r, gval in ordered_g[:2]:
                if gval < 0.20:
                    continue
                second_g = max((v for rr, v in ordered_g if rr != r), default=0.0)
                dom_g = gval / max(1e-9, gval + second_g)
                n_gt = len(graph_takes[r])
                conf_g = min(0.75, 0.38 * dom_g + 0.37 * min(1.0, gval / 2.0))
                gcands.append(
                    {
                        "role_name": r,
                        "confidence": round(max(0.0, conf_g), 4),
                        "share": round(gval / total_g, 4),
                        "score": round(gval, 4),
                        "supporting_takes": n_gt,
                        "unambiguous_takes": 0,
                        "source": "coactor_graph",
                        "requires_confirmation": True,
                        "_dominance": dom_g,
                    }
                )
            graph_cands_by_id[iid] = gcands

    return co_actors_by_id, elim_cands_by_id, graph_cands_by_id


def _ambiguity_factor(kind: str, visible_identities: int) -> float:
    if visible_identities <= 1:
        return 1.0
    if kind == "face":
        return 0.28 if visible_identities == 2 else 0.12
    return 0.42 if visible_identities == 2 else 0.22


def _score_candidate_list(
    raw_entries: list[dict[str, Any]],
    total_effective_score: float,
    *,
    limit: int = 4,
) -> list[dict[str, Any]]:
    if not raw_entries:
        return []
    ordered = sorted(
        raw_entries,
        key=lambda item: (-float(item.get("_effective_score", 0.0) or 0.0), str(item.get("role_name", ""))),
    )
    surviving_sum = sum(max(0.0, float(item.get("_effective_score", 0.0) or 0.0)) for item in ordered)
    denominator = max(surviving_sum, float(total_effective_score or 0.0)) or 1.0
    result: list[dict[str, Any]] = []
    for item in ordered[:limit]:
        role = str(item.get("role_name", ""))
        eff = max(0.0, float(item.get("_effective_score", 0.0) or 0.0))
        second_eff = max(
            (
                max(0.0, float(other.get("_effective_score", 0.0) or 0.0))
                for other in ordered
                if str(other.get("role_name", "")) != role
            ),
            default=0.0,
        )
        supporting_takes = int(item.get("supporting_takes", 0) or 0)
        dominance = eff / max(1e-9, eff + second_eff) if eff > 0 else 0.0
        support_factor = min(1.0, supporting_takes / 3.0)
        average_strength = min(1.0, eff / max(1, supporting_takes))
        confidence = 0.45 * dominance + 0.35 * support_factor + 0.20 * average_strength
        if supporting_takes < 2:
            confidence *= 0.72
        entry = {
            **item,
            "confidence": round(max(0.0, min(0.98, confidence)), 4),
            "share": round(eff / denominator, 4),
            "_dominance": dominance,
        }
        result.append(entry)
    return result


def _strip_internal_candidate_fields(cand: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in cand.items() if not k.startswith("_")}


def _role_candidates_with_totals(
    identity_id: str,
    kind: str,
    group_quality: dict[str, float],
    visible_counts: dict[str, int],
    relations: dict[str, list[tuple[str, float, str]]],
    *,
    role_take_totals: dict[str, int] | None = None,
    total_relation_takes: int = 0,
    limit: int = 4,
) -> tuple[list[dict[str, Any]], float]:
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
        return [], 0.0

    face_matched_takes = sum(1 for gid in group_quality if gid in relations)
    effective_scores: dict[str, float] = {}
    lifts: dict[str, float] = {}
    recalls: dict[str, float] = {}
    precisions: dict[str, float] = {}
    for role, raw_score in scores.items():
        precision = len(support[role]) / max(1, face_matched_takes) if face_matched_takes > 0 else 0.0
        precisions[role] = precision
        if role_take_totals and total_relation_takes > 0 and face_matched_takes > 0:
            role_total = max(1, int(role_take_totals.get(role, 1) or 1))
            p_role = role_total / max(1, total_relation_takes)
            lift = precision / max(0.05, p_role)
            recall = len(support[role]) / role_total
            idf_boost = min(2.4, max(0.55, (lift ** 0.55) * (0.65 + 0.55 * recall)))
            # Cap IDF inflation when a small bit-part role appears in only a tiny
            # fraction of a major actor's matched takes (prevents bit-part hijacking).
            if face_matched_takes >= 12 and precision < 0.25:
                idf_boost = min(idf_boost, 1.0 + 2.0 * precision)
            effective_scores[role] = raw_score * idf_boost
            lifts[role] = lift
            recalls[role] = recall
        else:
            effective_scores[role] = raw_score

    ordered = sorted(effective_scores, key=lambda role: (-effective_scores[role], role))
    total_eff = sum(effective_scores.values()) or 1.0
    raw_entries: list[dict[str, Any]] = []
    for role in ordered[: max(limit, 6)]:
        groups = support[role]
        entry: dict[str, Any] = {
            "role_name": role,
            "score": round(scores[role], 4),
            "_effective_score": effective_scores[role],
            "_precision": round(precisions.get(role, 0.0), 4),
            "_face_matched_takes": int(face_matched_takes),
            "supporting_takes": len(groups),
            "unambiguous_takes": len(unambiguous[role]),
            "human_placement_takes": len(human_placement_support[role]),
            "source": "script_take_cooccurrence",
            "requires_confirmation": True,
        }
        if role in lifts:
            entry["lift"] = round(lifts[role], 3)
            entry["recall"] = round(recalls[role], 3)
        raw_entries.append(entry)
    return _score_candidate_list(raw_entries, total_eff, limit=limit), total_eff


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
    scored, _total = _role_candidates_with_totals(
        identity_id,
        kind,
        group_quality,
        visible_counts,
        relations,
        role_take_totals=role_take_totals,
        total_relation_takes=total_relation_takes,
        limit=4,
    )
    return [_strip_internal_candidate_fields(item) for item in scored]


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
    eff_threshold = float(threshold) if threshold is not None else (0.45 if width >= 256 else 0.35)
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
        relations, segment_by_id = _group_relation_evidence(config)
        scene_speakers, group_scenes = _scene_cast_and_group_scenes(config, segment_by_id)
        kinds = {str(row.get("kind", "")) for row in rows if str(row.get("kind", "")) in {"face", "speaker"}}
        quality_by_kind: dict[str, dict[str, dict[str, float]]] = {}
        counts_by_kind: dict[str, dict[str, int]] = {}
        role_take_totals: dict[str, int] = defaultdict(int)
        total_relation_takes = len(relations)
        if relations or scene_speakers:
            for kind in kinds:
                quality_by_kind[kind], counts_by_kind[kind] = _identity_group_quality(library, kind)
        if relations:
            for _gid, rel_rows in relations.items():
                for item in rel_rows:
                    role = item[0]
                    if role:
                        role_take_totals[role] += 1
        co_actors_by_id, elim_cands_by_id, graph_cands_by_id = _coactor_and_scene_elimination(
            rows,
            quality_by_kind.get("face", {}),
            scene_speakers,
            group_scenes,
        )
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
        raw_total_eff_by_id: dict[str, float] = {}
        row_flags_by_id: dict[str, tuple[bool, bool, bool, int]] = {}
        for raw in rows:
            identity_id = str(raw.get("identity_id", "") or "")
            kind = str(raw.get("kind", "") or "")
            example = raw.get("example") if isinstance(raw.get("example"), dict) else {}
            is_degraded_face = bool(
                example.get("is_monochrome")
                or example.get("is_static_prop")
                or example.get("is_blurry")
                or example.get("is_low_res")
                or example.get("is_eyes_closed")
            )
            is_profile_only = bool(example.get("is_profile_only"))
            raw_qnorm = example.get("quality_norm")
            is_low_qnorm = isinstance(raw_qnorm, (int, float)) and float(raw_qnorm) < 15.5
            take_count = int(raw.get("take_count", 0) or 0)
            row_flags_by_id[identity_id] = (is_degraded_face, is_profile_only, is_low_qnorm, take_count)

            if relations:
                cands, total_eff = _role_candidates_with_totals(
                    identity_id,
                    kind,
                    quality_by_kind.get(kind, {}).get(identity_id, {}),
                    counts_by_kind.get(kind, {}),
                    relations,
                    role_take_totals=role_take_totals,
                    total_relation_takes=total_relation_takes,
                    limit=6,
                )
            else:
                cands, total_eff = [], 0.0
            raw_candidates_by_id[identity_id] = cands
            raw_total_eff_by_id[identity_id] = total_eff

        # Pre-filter face co-occurrence candidates by quality and confirmed/album visual consistency
        # before resolving per-role dominant faces, so confirmed actors immediately unblock their
        # scene partners and protagonists never hijack secondary co-occurring roles.
        surviving_by_id: dict[str, list[dict[str, Any]]] = {}
        for raw in rows:
            identity_id = str(raw.get("identity_id", "") or "")
            kind = str(raw.get("kind", "") or "")
            is_degraded_face, is_profile_only, _is_low_qnorm, take_count = row_flags_by_id[identity_id]
            raw_cands = raw_candidates_by_id.get(identity_id, [])
            if kind != "face":
                surviving_by_id[identity_id] = list(raw_cands)
                continue
            if is_degraded_face or (is_profile_only and take_count <= 2):
                surviving_by_id[identity_id] = []
                continue
            my_vec = centroids.get(identity_id)
            is_high_dim = bool(my_vec and len(my_vec) >= 256)
            kept: list[dict[str, Any]] = []
            for cand in raw_cands:
                rname = str(cand.get("role_name", "") or "")
                known_vecs = known_role_vectors.get(rname)
                if known_vecs and my_vec:
                    sims_known = sorted((_cosine(my_vec, ref) for ref in known_vecs if len(ref) == len(my_vec)), reverse=True)
                    # Compare against role centroid and top-2 consensus so a single noisy frame cannot override visual mismatch
                    top_known = sum(sims_known[:2]) / len(sims_known[:2]) if sims_known else -1.0
                    if top_known < (0.34 if is_high_dim else 0.34):
                        continue
                kept.append(cand)
            surviving_by_id[identity_id] = kept

        # Two-pass top-1 dominant-face resolution:
        # Only a face's leading surviving role can claim dominant ownership of that role,
        # preventing a lead actor (appearing in hundreds of takes with every co-star) from
        # hijacking a co-star's role via rank-2/3 co-occurrence while still blocking
        # offscreen reaction shots from copying the lead's role.
        for _pass in range(2):
            dominant_face_by_role: dict[str, tuple[str, float, int]] = {}
            for raw in rows:
                identity_id = str(raw.get("identity_id", "") or "")
                if str(raw.get("kind", "") or "") != "face":
                    continue
                if str(raw.get("disposition", "active") or "active") == "ignored":
                    continue
                cands = surviving_by_id.get(identity_id, [])
                if not cands:
                    continue
                top = cands[0]
                rname = str(top.get("role_name", "") or "")
                score = float(top.get("score", 0) or 0)
                takes = int(top.get("supporting_takes", 0) or 0)
                prev = dominant_face_by_role.get(rname)
                if prev is None or (score, takes) > (prev[1], prev[2]):
                    dominant_face_by_role[rname] = (identity_id, score, takes)

            next_surviving: dict[str, list[dict[str, Any]]] = {}
            for raw in rows:
                identity_id = str(raw.get("identity_id", "") or "")
                kind = str(raw.get("kind", "") or "")
                cands = surviving_by_id.get(identity_id, [])
                if kind != "face" or not cands:
                    next_surviving[identity_id] = cands
                    continue
                my_vec = centroids.get(identity_id)
                is_high_dim = bool(my_vec and len(my_vec) >= 256)
                kept = []
                for cand in cands:
                    rname = str(cand.get("role_name", "") or "")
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
                            elif _pass == 1:
                                penalized_eff = float(cand.get("_effective_score", 0.0) or 0.0) * 0.45
                                cand = {
                                    **cand,
                                    "_effective_score": penalized_eff,
                                    "confidence": round(float(cand.get("confidence", 0) or 0) * 0.45, 4),
                                }
                    kept.append(cand)
                next_surviving[identity_id] = kept
            surviving_by_id = next_surviving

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
        confirmed_cluster_centroids: dict[str, list[list[float]]] = defaultdict(list)
        for raw in rows:
            if (
                str(raw.get("kind", "")) == "face"
                and raw.get("confirmed")
                and str(raw.get("disposition", "active") or "active") != "ignored"
            ):
                rname = str(raw.get("role_name", "") or "").strip()
                iid = str(raw.get("identity_id", "") or "")
                if rname and iid in centroids:
                    confirmed_cluster_centroids[rname].append(centroids[iid])

        result = []
        for raw in rows:
            row = dict(raw)
            identity_id = str(row.get("identity_id", "") or "")
            kind = str(row.get("kind", "") or "")
            is_degraded_face, is_profile_only, is_low_qnorm, take_count = row_flags_by_id[identity_id]

            raw_cands = raw_candidates_by_id.get(identity_id, [])
            kept_cands = surviving_by_id.get(identity_id, [])
            kept_names = {str(c.get("role_name", "")) for c in kept_cands}
            removed_eff = sum(
                max(0.0, float(c.get("_effective_score", 0.0) or 0.0))
                for c in raw_cands
                if str(c.get("role_name", "")) not in kept_names
            )
            adjusted_total_eff = max(0.0, raw_total_eff_by_id.get(identity_id, 0.0) - removed_eff)
            candidates = _score_candidate_list(kept_cands, adjusted_total_eff, limit=4)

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

            # Attach co-actor list & scene-cast elimination / co-actor graph candidates
            if kind == "face" and not raw.get("confirmed"):
                row["co_actors"] = co_actors_by_id.get(identity_id, [])
            elim_cands = [] if (is_degraded_face or (is_profile_only and take_count <= 2)) else elim_cands_by_id.get(identity_id, [])
            graph_cands = [] if (is_degraded_face or (is_profile_only and take_count <= 2)) else graph_cands_by_id.get(identity_id, [])
            existing_roles = {str(c.get("role_name", "")) for c in candidates}
            for ec in elim_cands:
                if str(ec.get("role_name", "")) not in existing_roles:
                    candidates.append(ec)
                    existing_roles.add(str(ec.get("role_name", "")))
            if not candidates:
                for gc in graph_cands:
                    if str(gc.get("role_name", "")) not in existing_roles:
                        candidates.append(gc)
                        existing_roles.add(str(gc.get("role_name", "")))

            candidates.sort(key=lambda item: (-float(item.get("confidence", 0) or 0), str(item.get("role_name", ""))))
            row["role_candidates"] = [_strip_internal_candidate_fields(item) for item in candidates[:3]]

            vis_best = visual_matches[0] if visual_matches else None
            vis_second = visual_matches[1] if len(visual_matches) > 1 else None
            my_vec = centroids.get(identity_id)
            is_high_dim = bool(my_vec and len(my_vec) >= 256)
            strict_visual = is_degraded_face or is_profile_only or is_low_qnorm
            if is_high_dim:
                # 512-D WebFace600K lookalikes can touch 0.52 against a single cast-album
                # photo while their actual cluster centroid cosine is ~0.43; true same-actor
                # splits score >= 0.60+. Require >= 0.58 (0.62 for degraded/profile faces)
                # AND cluster-centroid agreement (>= 0.50) whenever that role is already confirmed.
                vis_min_conf = 0.62 if strict_visual else 0.58
                vis_margin = 0.08 if strict_visual else 0.06
            else:
                vis_min_conf = 0.58 if strict_visual else (0.48 if total_known_roles == 1 else 0.40)
                vis_margin = 0.08 if strict_visual else 0.06
            cluster_centroid_ok = True
            if is_high_dim and vis_best and my_vec:
                conf_cents = confirmed_cluster_centroids.get(str(vis_best["role_name"]), [])
                same_cents = [c for c in conf_cents if len(c) == len(my_vec)]
                if same_cents and max(_cosine(my_vec, c) for c in same_cents) < 0.50:
                    cluster_centroid_ok = False
            block_degraded_singleton = bool(kind == "face" and (is_degraded_face or is_profile_only) and take_count <= 1)
            visual_safe = bool(
                (not block_degraded_singleton)
                and (not is_degraded_face)
                and cluster_centroid_ok
                and vis_best
                and float(vis_best["confidence"]) >= vis_min_conf
                and (vis_second is None or float(vis_best["confidence"]) - float(vis_second["confidence"]) >= vis_margin)
            )

            best = candidates[0] if candidates else None
            best_cooc = next(
                (item for item in candidates if item.get("source") == "script_take_cooccurrence"),
                None,
            )
            best_elim = elim_cands[0] if elim_cands else None
            elim_safe = bool(
                kind == "face"
                and best_elim is not None
                and (
                    (
                        int(best_elim.get("solo_elimination_takes", 0) or 0) >= 2
                        and float(best_elim.get("score", 0) or 0) >= 2.5
                        and float(best_elim.get("_dominance", 0) or 0) >= 0.72
                        and float(best_elim.get("share", 0) or 0) >= 0.55
                    )
                    or (
                        int(best_elim.get("_verified_solo", 0) or 0) >= 1
                        and int(best_elim.get("_role_scene_count", 99) or 99) <= 2
                        and float(best_elim.get("_dominance", 0) or 0) >= 0.85
                        and float(best_elim.get("share", 0) or 0) >= 0.80
                    )
                )
            )
            best_dominance = float(best_cooc.get("_dominance", 0.0) or 0.0) if best_cooc else 0.0
            best_precision = float(best_cooc.get("_precision", 1.0) or 0.0) if best_cooc else 0.0
            best_face_matched = int(best_cooc.get("_face_matched_takes", 0) or 0) if best_cooc else 0
            precision_ok = bool(
                best_cooc
                and (
                    best_face_matched < 15
                    or best_precision >= 0.12
                    or (best_cooc["share"] >= 0.65 and best_cooc["supporting_takes"] >= 4)
                    or int(best_cooc.get("human_placement_takes", 0) or 0) >= 2
                )
            )
            clear_lead = bool(
                best_cooc
                and (
                    best_cooc["share"] >= 0.60
                    or (best_dominance >= 0.62 and best_cooc["supporting_takes"] >= 4 and best_cooc["share"] >= 0.32)
                )
            )
            safe = bool(
                best_cooc
                and best_cooc["supporting_takes"] >= 2
                and best_cooc["confidence"] >= 0.58
                and clear_lead
                and precision_ok
                and (
                    kind != "face"
                    or best_cooc["unambiguous_takes"] >= 1
                    or (
                        best_cooc["supporting_takes"] >= 3
                        and float(best_cooc.get("lift", 0) or 0) >= 1.8
                        and float(best_cooc.get("recall", 0) or 0) >= 0.35
                    )
                    or (
                        best_cooc["supporting_takes"] >= 6
                        and float(best_cooc.get("lift", 0) or 0) >= 2.5
                        and float(best_cooc.get("recall", 0) or 0) >= 0.12
                    )
                )
            )
            # Do not let a moderate visual guess override a rock-solid contradictory dialogue match.
            strong_dialogue_wins = bool(
                safe
                and best_cooc is not None
                and vis_best is not None
                and str(best_cooc.get("role_name", "")) != str(vis_best.get("role_name", ""))
                and float(best_cooc.get("confidence", 0) or 0) >= 0.72
                and float(vis_best.get("confidence", 0) or 0) < 0.65
            )
            if visual_safe and not strong_dialogue_wins and not str(row.get("role_name", "") or "").strip():
                row["suggested_role_name"] = str(vis_best["role_name"])
                row["suggested_role_confidence"] = float(vis_best["confidence"])
                row["suggested_role_source"] = str(vis_best["source"])
            elif safe and best_cooc is not None and not str(row.get("role_name", "") or "").strip():
                row["suggested_role_name"] = str(best_cooc["role_name"])
                row["suggested_role_confidence"] = float(best_cooc["confidence"])
                row["suggested_role_source"] = str(best_cooc["source"])
            elif elim_safe and best_elim is not None and not str(row.get("role_name", "") or "").strip():
                row["suggested_role_name"] = str(best_elim["role_name"])
                row["suggested_role_confidence"] = float(best_elim["confidence"])
                row["suggested_role_source"] = str(best_elim["source"])
                # Ensure the winning scene_cast_elimination candidate is represented in role_candidates
                if not any(c.get("role_name") == best_elim["role_name"] for c in row["role_candidates"]):
                    row["role_candidates"] = [_strip_internal_candidate_fields(best_elim)] + row["role_candidates"][:2]
            else:
                row["suggested_role_name"] = ""
                row["suggested_role_confidence"] = 0.0
                row["suggested_role_source"] = ""
            result.append(row)

        # Global 1-to-1 uniqueness guard for unconfirmed dialogue & scene-elimination suggestions:
        # Never suggest the same crowd/bit-part role (e.g. 村民甲) simultaneously on 2-4
        # visually unrelated people. Candidates remain visible in Inspector's role_candidates.
        cooc_by_role: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in result:
            if (
                str(item.get("kind", "")) == "face"
                and not item.get("confirmed")
                and str(item.get("disposition", "active") or "active") != "ignored"
                and str(item.get("suggested_role_source", "")) in {"script_take_cooccurrence", "scene_cast_elimination"}
                and str(item.get("suggested_role_name", "")).strip()
            ):
                cooc_by_role[str(item["suggested_role_name"]).strip()].append(item)

        for rname, claimants in cooc_by_role.items():
            if len(claimants) < 2:
                continue

            def _claim_key(row_item: dict[str, Any]) -> tuple[float, int, int, str]:
                top_sup = 0
                for c in row_item.get("role_candidates") or []:
                    if str(c.get("role_name", "")) == rname and c.get("source") in {"script_take_cooccurrence", "scene_cast_elimination"}:
                        top_sup = int(c.get("supporting_takes", 0) or 0)
                        break
                return (
                    float(row_item.get("suggested_role_confidence", 0) or 0),
                    top_sup,
                    int(row_item.get("take_count", 0) or 0),
                    str(row_item.get("identity_id", "")),
                )

            ordered_claimants = sorted(claimants, key=_claim_key, reverse=True)
            winner = ordered_claimants[0]
            winner_id = str(winner.get("identity_id", ""))
            winner_vec = centroids.get(winner_id)
            winner_high_dim = bool(winner_vec and len(winner_vec) >= 256)
            same_face_thresh = 0.52 if winner_high_dim else 0.65
            distinct_runner_up: dict[str, Any] | None = None
            for other in ordered_claimants[1:]:
                other_id = str(other.get("identity_id", ""))
                other_vec = centroids.get(other_id)
                sim = _cosine(winner_vec, other_vec) if (winner_vec and other_vec and len(winner_vec) == len(other_vec)) else 0.0
                if sim >= same_face_thresh:
                    continue
                if distinct_runner_up is None:
                    distinct_runner_up = other
                other["suggested_role_name"] = ""
                other["suggested_role_confidence"] = 0.0
                other["suggested_role_source"] = ""
            # If the top two visually distinct claimants are nearly tied, don't guess either.
            if distinct_runner_up is not None:
                w_conf, w_sup, _, _ = _claim_key(winner)
                r_conf, r_sup, _, _ = _claim_key(distinct_runner_up)
                if (w_conf - r_conf) < 0.06 and w_sup <= r_sup + 2:
                    winner["suggested_role_name"] = ""
                    winner["suggested_role_confidence"] = 0.0
                    winner["suggested_role_source"] = ""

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
