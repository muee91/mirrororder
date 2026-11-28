"""Global constrained hierarchical clustering for speaker turns.

Pure numpy + stdlib implementation:
- Duration-weighted L2-normalized centroids.
- Symmetric Cannot-Link constraints for simultaneously overlapping turns
  within the same (group_id, clip_id) with overlap >= 0.25s.
- Two-stage clustering: core turns (>= min_core_duration) first, then short-turn
  attachment to non-conflicting core clusters (keeping unmatched short turns as
  singletons so supporting characters are preserved).
"""
from __future__ import annotations

from typing import Any

import numpy as np


def _l2_normalize(vec: np.ndarray) -> np.ndarray | None:
    norm = float(np.linalg.norm(vec))
    if not np.isfinite(norm) or norm <= 1e-12:
        return None
    return (vec / norm).astype(np.float64, copy=False)


def cluster_speaker_turns(
    turns: list[dict[str, Any]],
    *,
    core_threshold: float = 0.65,
    attach_threshold: float | None = None,
    min_core_duration: float = 1.2,
) -> dict[str, Any]:
    if not turns:
        return {"clusters": [], "dropped_indices": []}

    effective_attach = (
        float(attach_threshold)
        if attach_threshold is not None
        else max(0.50, float(core_threshold) - 0.06)
    )

    valid_indices: list[int] = []
    dropped_indices: list[int] = []
    vectors: list[np.ndarray] = []
    durations: list[float] = []
    weights: list[float] = []

    for idx, turn in enumerate(turns):
        raw = turn.get("embedding")
        if raw is None:
            dropped_indices.append(idx)
            continue
        arr = np.asarray(raw, dtype=np.float64).ravel()
        if arr.size == 0:
            dropped_indices.append(idx)
            continue
        normed = _l2_normalize(arr)
        if normed is None:
            dropped_indices.append(idx)
            continue
        start = float(turn.get("start", 0.0) or 0.0)
        end = float(turn.get("end", start) or start)
        dur = max(0.0, end - start)
        weight = min(6.0, max(0.5, dur)) if dur > 0.0 else 1.0
        valid_indices.append(idx)
        vectors.append(normed)
        durations.append(dur)
        weights.append(weight)

    if not valid_indices:
        return {"clusters": [], "dropped_indices": dropped_indices}

    dim = vectors[0].size
    if any(v.size != dim for v in vectors):
        raise ValueError("speaker embeddings must share a single dimension")

    n_valid = len(valid_indices)
    conflicts: list[set[int]] = [set() for _ in range(n_valid)]
    by_clip: dict[tuple[str, str], list[tuple[int, float, float]]] = {}
    for local_idx, orig_idx in enumerate(valid_indices):
        turn = turns[orig_idx]
        group_id = str(turn.get("group_id", "") or "")
        clip_id = str(turn.get("clip_id", "") or "")
        if not group_id or not clip_id:
            continue
        start = float(turn.get("start", 0.0) or 0.0)
        end = float(turn.get("end", start) or start)
        by_clip.setdefault((group_id, clip_id), []).append((local_idx, start, end))

    for items in by_clip.values():
        if len(items) < 2:
            continue
        for pos_a in range(len(items)):
            ia, sa, ea = items[pos_a]
            for pos_b in range(pos_a + 1, len(items)):
                ib, sb, eb = items[pos_b]
                if min(ea, eb) - max(sa, sb) >= 0.25:
                    conflicts[ia].add(ib)
                    conflicts[ib].add(ia)

    core_local = [
        i for i in range(n_valid)
        if durations[i] >= min_core_duration
    ]
    if n_valid < 4 or not core_local:
        core_local = list(range(n_valid))
    core_set = set(core_local)
    short_local = [i for i in range(n_valid) if i not in core_set]

    # Stage 1: Constrained HAC over core turns
    V_core = np.vstack([vectors[i] for i in core_local])
    S = V_core @ V_core.T

    # Map core cluster index -> state
    clusters: dict[int, dict[str, Any]] = {}
    for pos, local_idx in enumerate(core_local):
        w = weights[local_idx]
        clusters[pos] = {
            "members": [local_idx],
            "weighted_sum": vectors[local_idx] * w,
            "centroid": vectors[local_idx].copy(),
            "conflicts": set(conflicts[local_idx]),
            "duration": durations[local_idx],
        }

    # Initial conflict matrix among core positions
    active_ids = list(clusters.keys())
    while len(active_ids) > 1:
        best_sim = float(core_threshold) - 1e-12
        best_pair: tuple[int, int] | None = None
        centroids = np.vstack([clusters[cid]["centroid"] for cid in active_ids])
        sim_mat = centroids @ centroids.T
        n_act = len(active_ids)
        # Mask lower triangle and diagonal
        iu = np.triu_indices(n_act, k=1)
        pair_sims = sim_mat[iu]
        order = np.argsort(pair_sims)[::-1]
        for idx_k in order:
            sim = float(pair_sims[idx_k])
            if sim < core_threshold:
                break
            ca = active_ids[int(iu[0][idx_k])]
            cb = active_ids[int(iu[1][idx_k])]
            if set(clusters[ca]["members"]) & clusters[cb]["conflicts"]:
                continue
            if set(clusters[cb]["members"]) & clusters[ca]["conflicts"]:
                continue
            best_sim = sim
            best_pair = (ca, cb)
            break
        if best_pair is None or best_sim < core_threshold:
            break
        ca, cb = best_pair
        clusters[ca]["members"].extend(clusters[cb]["members"])
        clusters[ca]["weighted_sum"] = clusters[ca]["weighted_sum"] + clusters[cb]["weighted_sum"]
        new_c = _l2_normalize(clusters[ca]["weighted_sum"])
        if new_c is not None:
            clusters[ca]["centroid"] = new_c
        clusters[ca]["conflicts"].update(clusters[cb]["conflicts"])
        clusters[ca]["duration"] += clusters[cb]["duration"]
        del clusters[cb]
        active_ids = list(clusters.keys())

    # Stage 2: Attach short turns to non-conflicting core clusters
    core_cluster_list = list(clusters.values())
    if short_local and core_cluster_list:
        core_centroids = np.vstack([c["centroid"] for c in core_cluster_list])
        V_short = np.vstack([vectors[i] for i in short_local])
        short_sims = V_short @ core_centroids.T
        for s_pos, local_idx in enumerate(short_local):
            sims_row = short_sims[s_pos]
            best_c_idx = -1
            best_c_sim = effective_attach - 1e-12
            for c_idx in np.argsort(sims_row)[::-1]:
                sim = float(sims_row[int(c_idx)])
                if sim < effective_attach:
                    break
                c_state = core_cluster_list[int(c_idx)]
                if local_idx in c_state["conflicts"]:
                    continue
                if conflicts[local_idx] & set(c_state["members"]):
                    continue
                best_c_idx = int(c_idx)
                best_c_sim = sim
                break
            if best_c_idx >= 0 and best_c_sim >= effective_attach:
                c_state = core_cluster_list[best_c_idx]
                c_state["members"].append(local_idx)
                c_state["conflicts"].update(conflicts[local_idx])
                c_state["duration"] += durations[local_idx]
            else:
                core_cluster_list.append({
                    "members": [local_idx],
                    "centroid": vectors[local_idx].copy(),
                    "conflicts": set(conflicts[local_idx]),
                    "duration": durations[local_idx],
                })
    elif short_local:
        for local_idx in short_local:
            core_cluster_list.append({
                "members": [local_idx],
                "centroid": vectors[local_idx].copy(),
                "conflicts": set(conflicts[local_idx]),
                "duration": durations[local_idx],
            })

    output_clusters = []
    for c_state in core_cluster_list:
        orig_members = sorted(valid_indices[m] for m in c_state["members"])
        output_clusters.append({
            "track_indices": orig_members,
            "centroid": [float(x) for x in c_state["centroid"].tolist()],
            "turn_count": len(orig_members),
            "total_duration": round(float(c_state["duration"]), 3),
        })

    output_clusters.sort(key=lambda c: (-c["turn_count"], -c["total_duration"], min(c["track_indices"])))
    return {
        "clusters": output_clusters,
        "dropped_indices": sorted(dropped_indices),
    }


__all__ = ["cluster_speaker_turns"]
