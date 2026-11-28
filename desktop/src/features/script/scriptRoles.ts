import type { ReviewEpisode, ReviewPersonObservation, ReviewScriptBlock, ReviewTakeGroup } from "../../api/host";

export interface TakeRoleTag {
  key: string;
  identityId: string;
  displayName: string;
  roleName: string;
  label: string;
  confirmed: boolean;
  kinds: Array<"face" | "speaker">;
  clipIds: string[];
  maxConfidence: number;
  portraitAvailable: boolean;
  firstAppearanceSec: number;
  disposition: string;
}

const GENERIC_SPEAKERS = new Set(["旁白", "旁白/解说", "画外音", "os", "OS", "动作", "人物", "场头"]);

function pushObservation(
  map: Map<string, TakeRoleTag>,
  obs: ReviewPersonObservation,
  kind: "face" | "speaker",
): void {
  const roleName = (obs.role_name || "").trim();
  const label = (obs.label || "").trim();
  const identityId = (obs.identity_id || "").trim();
  const confirmed = Boolean(obs.confirmed);
  const clipId = (obs.clip_id || "").trim();
  const confidence = Number.isFinite(obs.confidence) ? obs.confidence : 0;
  const portraitAvailable = Boolean(obs.portrait_available);
  const startSec = Number.isFinite(obs.start) && obs.start >= 0 ? obs.start : 0;
  const disposition = String(obs.disposition || "active");

  const key = confirmed && roleName
    ? `role:${roleName.toLowerCase()}`
    : identityId
      ? `id:${identityId}`
      : `raw:${(roleName || label || "unknown").toLowerCase()}`;

  const existing = map.get(key);
  if (existing) {
    if (!existing.kinds.includes(kind)) existing.kinds.push(kind);
    if (clipId && !existing.clipIds.includes(clipId)) existing.clipIds.push(clipId);
    if (confidence > existing.maxConfidence) existing.maxConfidence = confidence;
    if (portraitAvailable) existing.portraitAvailable = true;
    if (startSec < existing.firstAppearanceSec) existing.firstAppearanceSec = startSec;
    if (confirmed && !existing.confirmed) existing.confirmed = true;
    if (roleName && (!existing.roleName || confirmed)) existing.roleName = roleName;
    if (label && !existing.label) existing.label = label;
    if (identityId && !existing.identityId) existing.identityId = identityId;
    existing.displayName = existing.roleName || existing.label || "未命名人物";
    return;
  }

  map.set(key, {
    key,
    identityId,
    displayName: roleName || label || "未命名人物",
    roleName,
    label,
    confirmed,
    kinds: [kind],
    clipIds: clipId ? [clipId] : [],
    maxConfidence: confidence,
    portraitAvailable,
    firstAppearanceSec: startSec,
    disposition,
  });
}

export function extractTakeRoles(take: ReviewTakeGroup): TakeRoleTag[] {
  const map = new Map<string, TakeRoleTag>();
  for (const face of take.people?.faces ?? []) {
    if (face && typeof face === "object") pushObservation(map, face as ReviewPersonObservation, "face");
  }
  for (const speaker of take.people?.speakers ?? []) {
    if (speaker && typeof speaker === "object") pushObservation(map, speaker as ReviewPersonObservation, "speaker");
  }
  return [...map.values()].sort((a, b) => {
    const aExtra = a.disposition === "extra" ? 1 : 0;
    const bExtra = b.disposition === "extra" ? 1 : 0;
    if (aExtra !== bExtra) return aExtra - bExtra;
    if (a.confirmed !== b.confirmed) return a.confirmed ? -1 : 1;
    if (b.maxConfidence !== a.maxConfidence) return b.maxConfidence - a.maxConfidence;
    return a.displayName.localeCompare(b.displayName, "zh-CN");
  });
}

export function rolesForClip(take: ReviewTakeGroup, clipId: string): TakeRoleTag[] {
  if (!clipId) return [];
  return extractTakeRoles(take).filter((tag) => tag.clipIds.includes(clipId));
}

export function extractScriptCharacters(episodes: ReviewEpisode[]): string[] {
  const counts = new Map<string, number>();
  for (const ep of episodes) {
    for (const scene of ep.scenes) {
      for (const block of scene.script_blocks) {
        const speaker = (block.speaker || "").trim();
        if (speaker && !GENERIC_SPEAKERS.has(speaker)) {
          counts.set(speaker, (counts.get(speaker) ?? 0) + 1);
        }
        if (block.type === "characters") {
          const raw = (block.text || block.raw_text || "").replace(/^人物[:：]?\s*/, "");
          for (const part of raw.split(/[,，、/\s]+/)) {
            const name = part.trim();
            if (name && !GENERIC_SPEAKERS.has(name)) {
              counts.set(name, (counts.get(name) ?? 0) + 1);
            }
          }
        }
      }
    }
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh-CN"))
    .map(([name]) => name);
}

export function scriptBlockCharacters(block: ReviewScriptBlock | null, projectCharacters: string[]): string[] {
  if (!block) return [];
  const result: string[] = [];
  const seen = new Set<string>();
  const speaker = (block.speaker || "").trim();
  if (speaker && !GENERIC_SPEAKERS.has(speaker)) {
    seen.add(speaker);
    result.push(speaker);
  }
  const haystack = `${block.text || ""} ${block.raw_text || ""}`;
  const byLen = [...projectCharacters].sort((a, b) => b.length - a.length);
  for (const name of byLen) {
    if (!seen.has(name) && haystack.includes(name)) {
      seen.add(name);
      result.push(name);
    }
  }
  return result;
}
