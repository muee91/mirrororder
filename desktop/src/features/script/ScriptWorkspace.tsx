import { isTauri } from "@tauri-apps/api/core";
import { open as openDialog } from "@tauri-apps/plugin-dialog";
import { DesktopClient } from "../../api/desktop";
import { ProductionClient, type CastAlbumRole, type SlateBoard, type SlateRecord } from "../../api/production";
import { ProjectTaskClient } from "../../api/tasks";
import { readCurrentOperator, requestCurrentOperator } from "../../components/CurrentOperatorControl";
import { SlateStatusIndicator } from "../../components/StatusIndicators";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type DragEvent } from "react";
import type { ProductionNavigationIntent, ProductionSelectionContext } from "../production/productionNavigation";
import type {
  ProjectSummary,
  ReviewEpisode,
  ReviewScriptBlock,
  ReviewTakeGroup,
} from "../../api/host";
import { RoughPlacementClient, type RoughPlacementPayload } from "../../api/roughPlacement";
import { ScriptAssignmentDecision } from "./ScriptAssignmentDecision";
import { ActionDialoguePlacement } from "./ActionDialoguePlacement";
import { ScriptEpisodeView, dragGroupId, scriptDomId } from "../material-script/ScriptEpisodeView";
import type { ScriptProjectionMode } from "../material-script/ScriptBlock";
import { mappingLabel, takeDisplayLabel } from "../material-script/TakeCard";
import { isPlaceableScriptBlock } from "./scriptSemantics";
import { extractScriptCharacters, extractTakeRoles, rolesForClip, scriptBlockCharacters } from "./scriptRoles";
import { ScriptPoolVirtualList } from "./ScriptPoolVirtualList";
import { ScriptPreviewDock, type ScriptPreviewDockHandle } from "./ScriptPreviewDock";
import { DRAG_TAKE_MIME, VirtualTakeList, episodeLabel } from "../material-script/VirtualTakeList";
import {
  candidateTakeIds,
  mappedTakeIds,
  preferredScriptSegmentId,
  projectionOf,
  relatedTakeIds,
  takeEpisodeIds,
} from "../material-script/model";
import {
  reviewModelErrorMessage,
  reviewWriteNeedsRefresh,
  useReviewModelSnapshot,
} from "../material-script/useReviewModelSnapshot";
import "../material-script/material-script.css";

// Cross-workspace labels remain part of the Material workspace contract. >在素材中打开</button> >在审阅中打开</button> >到时间线</button>

type DrawerView = "pool" | "segment" | "excluded" | "batch";
type WriteState = "idle" | "saving" | "error";

interface FloatingToast {
  id: number;
  tone: "info" | "saving" | "error";
  message: string;
  undoLabel?: string;
  onUndo?: () => void;
}

interface Props {
  baseUrl: string;
  project: ProjectSummary;
  initialGroupId?: string | null;
  initialClipId?: string | null;
  initialScriptSegmentId?: string | null;
  playbackFocus?: ProductionSelectionContext;
  focusIntent?: ProductionNavigationIntent | null;
  onSelectionChange?: (groupId: string | null, clipId: string | null, scriptSegmentId: string | null) => void;
  onOpenMaterial?: (groupId: string, clipId?: string | null, scriptSegmentId?: string | null) => void;
  onOpenIdentity?: () => void;
  onOpenSlate?: (groupId: string, clipId?: string | null, scriptSegmentId?: string | null) => void;
  onOpenReview?: (groupId: string, clipId?: string | null, scriptSegmentId?: string | null) => void;
  onOpenTimeline?: (groupId: string, clipId?: string | null, scriptSegmentId?: string | null) => void;
}

const PROJECTION_OPTIONS: Array<{ value: ScriptProjectionMode; label: string }> = [
  { value: "script", label: "正文" },
  { value: "coverage", label: "覆盖" },
  { value: "issues", label: "问题" },
];

const SCRIPT_ALIGNMENT_DEFAULT_WIDTH = 420;
const SCRIPT_ALIGNMENT_MIN_WIDTH = 320;
const SCRIPT_ALIGNMENT_MAX_WIDTH = 720;
const SCRIPT_DOCK_TILE_MIN_HEIGHT = 68;
const SCRIPT_DOCK_TILE_MAX_HEIGHT = 340;

function alignmentWidthKey(projectId: string): string {
  return `mirrororder.script.alignment-width:${projectId}`;
}

function readAlignmentWidth(projectId: string): number {
  try {
    const raw = globalThis.localStorage?.getItem(alignmentWidthKey(projectId));
    const parsed = raw ? Number(raw) : NaN;
    if (Number.isFinite(parsed) && parsed >= SCRIPT_ALIGNMENT_MIN_WIDTH && parsed <= SCRIPT_ALIGNMENT_MAX_WIDTH) {
      return Math.round(parsed);
    }
  } catch {
    // Ignore storage unavailability in sandboxed environments.
  }
  return SCRIPT_ALIGNMENT_DEFAULT_WIDTH;
}

function writeAlignmentWidth(projectId: string, width: number): void {
  try {
    globalThis.localStorage?.setItem(alignmentWidthKey(projectId), String(Math.round(width)));
  } catch {
    // Persisting pane width is best-effort convenience.
  }
}

function dockTileHeightKey(projectId: string): string {
  return `mirrororder.script.dock-tile-height:${projectId}`;
}

function readDockTileHeight(projectId: string): number | null {
  try {
    const raw = globalThis.localStorage?.getItem(dockTileHeightKey(projectId));
    const parsed = raw ? Number(raw) : NaN;
    if (Number.isFinite(parsed) && parsed >= SCRIPT_DOCK_TILE_MIN_HEIGHT && parsed <= SCRIPT_DOCK_TILE_MAX_HEIGHT) {
      return Math.round(parsed);
    }
  } catch {
    // Ignore storage unavailability in sandboxed environments.
  }
  return null;
}

function writeDockTileHeight(projectId: string, height: number | null): void {
  try {
    if (height === null) {
      globalThis.localStorage?.removeItem(dockTileHeightKey(projectId));
    } else {
      globalThis.localStorage?.setItem(dockTileHeightKey(projectId), String(Math.round(height)));
    }
  } catch {
    // Persisting dock height is best-effort convenience.
  }
}

function roughPreviewLabel(plan: RoughPlacementPayload["plans"][number]): string {
  const range = plan.take_start === plan.take_end ? `T${plan.take_start}` : `T${plan.take_start}–T${plan.take_end}`;
  return `${range} → EP${plan.episode}`;
}

function firstPlaceableBlock(episode: ReviewEpisode | null): ReviewScriptBlock | null {
  if (!episode) return null;
  for (const scene of episode.scenes) {
    const block = scene.script_blocks.find(isPlaceableScriptBlock);
    if (block) return block;
  }
  return null;
}

function episodeHasSegment(episode: ReviewEpisode | null, segmentId: string | null): boolean {
  if (!episode || !segmentId) return false;
  return episode.scenes.some((scene) => scene.script_blocks.some((block) => block.segment_id === segmentId));
}

function findScriptBlock(episodes: ReviewEpisode[], segmentId: string | null | undefined): ReviewScriptBlock | null {
  if (!segmentId) return null;
  for (const episode of episodes) {
    for (const scene of episode.scenes) {
      const block = scene.script_blocks.find((item) => item.segment_id === segmentId);
      if (block) return block;
    }
  }
  return null;
}

function scriptBlockSearchText(sceneHeading: string, block: ReviewScriptBlock): string {
  return [sceneHeading, block.speaker, block.type, block.text, block.raw_text, ...block.issues.map((issue) => issue.label)]
    .filter(Boolean)
    .join(" ")
    .toLocaleLowerCase("zh-CN");
}

function takeSearchText(take: ReviewTakeGroup): string {
  const roleTerms = extractTakeRoles(take).flatMap((role) => [role.displayName, role.roleName, role.label]);
  return [
    takeDisplayLabel(take),
    take.transcript.text,
    mappingLabel(take),
    ...roleTerms,
    ...take.angles.flatMap((angle) => [angle.name, angle.camera, angle.shot_type || ""]),
  ].join(" ").toLocaleLowerCase("zh-CN");
}

function slateRecordForTake(board: SlateBoard | null, take: ReviewTakeGroup): SlateRecord | null {
  if (!board) return null;
  const angles = new Set(take.angles.map((angle) => angle.clip_id).filter(Boolean));
  return Object.values(board.records).find((record) => (
    record.source_group_id === take.group_id
    || record.attachments.some((attachment) => angles.has(attachment.clip_id))
  )) ?? null;
}

function slateCoordinates(record: SlateRecord): string {
  return `场 ${record.scene || record.script_scene_id || "—"} · 镜 ${record.shot || "—"} · 次 ${record.take_number ?? "—"}`;
}

function slateStatusLabel(record: SlateRecord): string {
  return { usable: "可用", partial: "部分可用", ng: "NG", unmarked: "未标" }[record.status];
}

function normalizeSceneKey(value: string): string {
  const match = value.trim().match(/\b(\d+)\s*[-－]\s*(\d+)\b/);
  return match ? `${match[1]}-${match[2]}` : value.trim().toLocaleLowerCase("zh-CN");
}

function sceneRecordMatches(record: SlateRecord, episode: number, sceneKey: string): boolean {
  if (record.episode !== episode) return false;
  return [record.scene, record.script_scene_id].some((value) => normalizeSceneKey(value) === sceneKey);
}

function ScriptSlateLinkage({
  record,
  groupId,
  clipId,
  scriptSegmentId,
  onOpenSlate,
}: {
  record: SlateRecord;
  groupId: string;
  clipId?: string | null;
  scriptSegmentId?: string | null;
  onOpenSlate?: Props["onOpenSlate"];
}) {
  return (
    <div className="script-slate-linkage" aria-label="关联场记">
      <div className="script-slate-linkage-copy">
        <span className="script-slate-linkage-coordinates">{slateCoordinates(record)}</span>
        <SlateStatusIndicator state={record.status} label={slateStatusLabel(record)} />
        {record.note.trim() ? <small title={record.note}>{record.note.trim()}</small> : null}
      </div>
      {onOpenSlate ? (
        <button
          type="button"
          className="secondary script-slate-linkage-action"
          onClick={() => onOpenSlate(groupId, clipId, scriptSegmentId)}
        >
          在场记中打开
        </button>
      ) : null}
    </div>
  );
}

export function ScriptWorkspace({
  baseUrl,
  project,
  initialGroupId = null,
  initialClipId = null,
  initialScriptSegmentId = null,
  playbackFocus,
  focusIntent = null,
  onSelectionChange,
  onOpenIdentity,
  onOpenSlate,
  onOpenReview,
}: Props) {
  const { connection, loadState, message, model, refresh } = useReviewModelSnapshot(baseUrl, project.project_id);
  const [slateBoard, setSlateBoard] = useState<SlateBoard | null>(null);
  const [castAlbumRoles, setCastAlbumRoles] = useState<CastAlbumRole[]>([]);
  const roughPlacement = useMemo(() => new RoughPlacementClient(baseUrl), [baseUrl]);
  const [activeEpisode, setActiveEpisode] = useState<number | null>(null);
  const [projectionMode, setProjectionMode] = useState<ScriptProjectionMode>("script");
  const [query, setQuery] = useState("");
  const [selectedScriptSegmentId, setSelectedScriptSegmentId] = useState<string | null>(initialScriptSegmentId);
  const [selectedGroupId, setSelectedGroupId] = useState<string | null>(initialGroupId);
  const [selectedClipId, setSelectedClipId] = useState<string | null>(initialClipId);
  const [draggingGroupId, setDraggingGroupId] = useState<string | null>(null);
  const [actor, setActor] = useState(readCurrentOperator);
  const [drawerOpen, setDrawerOpen] = useState(true);
  const [alignmentWidth, setAlignmentWidth] = useState(() => readAlignmentWidth(project.project_id));
  const [resizingAlignment, setResizingAlignment] = useState(false);
  const alignmentResizeStartRef = useRef<{ x: number; width: number } | null>(null);
  const [dockTileHeight, setDockTileHeight] = useState<number | null>(() => readDockTileHeight(project.project_id));
  const [resizingDock, setResizingDock] = useState(false);
  const dockResizeStartRef = useRef<{ y: number; height: number; factor: number } | null>(null);
  const alignmentPaneRef = useRef<HTMLElement | null>(null);
  const [drawerView, setDrawerView] = useState<DrawerView>("pool");
  const [poolQuery, setPoolQuery] = useState("");
  const [poolSceneOnly, setPoolSceneOnly] = useState(false);
  const [poolFilterNoDialogue, setPoolFilterNoDialogue] = useState(false);
  const [poolFilterShort, setPoolFilterShort] = useState(false);
  const [poolRoleFilter, setPoolRoleFilter] = useState("");
  const [identityTaskState, setIdentityTaskState] = useState<"idle" | "submitting" | "submitted" | "error">("idle");
  const [dockCollapsed, setDockCollapsed] = useState(false);
  const [dockExpandedVideo, setDockExpandedVideo] = useState(false);
  const [autoPlayOnStep, setAutoPlayOnStep] = useState(true);
  const [autoPlayNonce, setAutoPlayNonce] = useState(0);
  const [checkedGroupIds, setCheckedGroupIds] = useState<Set<string>>(() => new Set());
  const lastCheckedIndexRef = useRef<number | null>(null);
  const [optimisticExcluded, setOptimisticExcluded] = useState<Record<string, boolean>>({});
  const [toast, setToast] = useState<FloatingToast | null>(null);
  const toastSeqRef = useRef(0);
  const reviewRevisionRef = useRef<number | undefined>(undefined);
  const previewVideoRef = useRef<HTMLVideoElement | null>(null);
  const previewPlaybackRef = useRef<ScriptPreviewDockHandle | null>(null);
  const [writeState, setWriteState] = useState<WriteState>("idle");
  const [scriptPath, setScriptPath] = useState("");
  const [attachState, setAttachState] = useState<"idle" | "saving" | "submitted" | "error">("idle");
  const [attachMessage, setAttachMessage] = useState("");
  const attaching = useRef(false);
  const [autoMatchState, setAutoMatchState] = useState<"idle" | "submitting" | "submitted" | "error">("idle");
  const [autoMatchMessage, setAutoMatchMessage] = useState("");
  const [autoMatchDismissed, setAutoMatchDismissed] = useState(false);
  const [roughText, setRoughText] = useState("");
  const [roughPreview, setRoughPreview] = useState<RoughPlacementPayload | null>(null);
  const [auditionIndex, setAuditionIndex] = useState(0);
  const [auditionAutoAdvance, setAuditionAutoAdvance] = useState(true);
  const appliedFocusKey = useRef("");
  const lastEmittedSelectionRef = useRef<string | null>(null);
  const appliedIntentNonceRef = useRef<number | null>(null);
  const pendingScrollSegmentRef = useRef<string | null>(null);
  const splitWorkbenchRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setAlignmentWidth(readAlignmentWidth(project.project_id));
    setDockTileHeight(readDockTileHeight(project.project_id));
  }, [project.project_id]);

  const maxAlignmentWidth = useCallback((): number => {
    const containerWidth = splitWorkbenchRef.current?.clientWidth || 1200;
    return Math.max(SCRIPT_ALIGNMENT_MIN_WIDTH, Math.min(SCRIPT_ALIGNMENT_MAX_WIDTH, Math.floor(containerWidth * 0.56)));
  }, []);

  const updateAlignmentWidth = useCallback((nextWidth: number, persist: boolean) => {
    const clamped = Math.max(SCRIPT_ALIGNMENT_MIN_WIDTH, Math.min(maxAlignmentWidth(), Math.round(nextWidth)));
    setAlignmentWidth(clamped);
    if (persist) writeAlignmentWidth(project.project_id, clamped);
  }, [maxAlignmentWidth, project.project_id]);

  const updateDockTileHeight = useCallback((nextHeight: number | null, persist: boolean) => {
    if (nextHeight === null) {
      setDockTileHeight(null);
      if (persist) writeDockTileHeight(project.project_id, null);
      return;
    }
    const clamped = Math.max(SCRIPT_DOCK_TILE_MIN_HEIGHT, Math.min(SCRIPT_DOCK_TILE_MAX_HEIGHT, Math.round(nextHeight)));
    setDockTileHeight(clamped);
    if (persist) writeDockTileHeight(project.project_id, clamped);
  }, [project.project_id]);

  useEffect(() => {
    if (!resizingAlignment) return;
    const onMove = (event: PointerEvent) => {
      const start = alignmentResizeStartRef.current;
      if (start) updateAlignmentWidth(start.width + start.x - event.clientX, false);
    };
    const onEnd = (event: PointerEvent) => {
      const start = alignmentResizeStartRef.current;
      if (start) updateAlignmentWidth(start.width + start.x - event.clientX, true);
      alignmentResizeStartRef.current = null;
      setResizingAlignment(false);
    };
    globalThis.addEventListener("pointermove", onMove);
    globalThis.addEventListener("pointerup", onEnd);
    globalThis.addEventListener("pointercancel", onEnd);
    return () => {
      globalThis.removeEventListener("pointermove", onMove);
      globalThis.removeEventListener("pointerup", onEnd);
      globalThis.removeEventListener("pointercancel", onEnd);
    };
  }, [resizingAlignment, updateAlignmentWidth]);

  useEffect(() => {
    if (!resizingDock) return;
    const onMove = (event: PointerEvent) => {
      const start = dockResizeStartRef.current;
      if (start) updateDockTileHeight(start.height + (event.clientY - start.y) / start.factor, false);
    };
    const onEnd = (event: PointerEvent) => {
      const start = dockResizeStartRef.current;
      if (start) updateDockTileHeight(start.height + (event.clientY - start.y) / start.factor, true);
      dockResizeStartRef.current = null;
      setResizingDock(false);
    };
    globalThis.addEventListener("pointermove", onMove);
    globalThis.addEventListener("pointerup", onEnd);
    globalThis.addEventListener("pointercancel", onEnd);
    return () => {
      globalThis.removeEventListener("pointermove", onMove);
      globalThis.removeEventListener("pointerup", onEnd);
      globalThis.removeEventListener("pointercancel", onEnd);
    };
  }, [resizingDock, updateDockTileHeight]);

  const showToast = useCallback((
    tone: FloatingToast["tone"],
    text: string,
    undo?: { label: string; action: () => void },
  ) => {
    toastSeqRef.current += 1;
    setToast({
      id: toastSeqRef.current,
      tone,
      message: text,
      undoLabel: undo?.label,
      onUndo: undo?.action,
    });
  }, []);

  useEffect(() => {
    if (typeof model?.revisions?.review === "number") {
      reviewRevisionRef.current = model.revisions.review;
    }
  }, [model?.revisions?.review]);

  useEffect(() => {
    if (!toast || toast.tone === "saving") return;
    const timer = globalThis.setTimeout(() => {
      setToast((current) => (current?.id === toast.id ? null : current));
    }, 5200);
    return () => globalThis.clearTimeout(timer);
  }, [toast]);

  useEffect(() => {
    let active = true;
    void new ProductionClient(baseUrl)
      .scriptSupervisor(project.project_id)
      .then((board) => { if (active) setSlateBoard(board); })
      .catch(() => { if (active) setSlateBoard(null); });
    void new ProductionClient(baseUrl)
      .castAlbum(project.project_id)
      .then((album) => { if (active) setCastAlbumRoles(album.roles); })
      .catch(() => { if (active) setCastAlbumRoles([]); });
    return () => { active = false; };
  }, [baseUrl, project.project_id]);

  // The top-level operator control is shared by every workspace. Keep the
  // Script placement and assignment-decision writes in sync when that control
  // changes without requiring a workspace remount or manual refresh.
  useEffect(() => {
    const sync = () => setActor(readCurrentOperator());
    globalThis.addEventListener("mirrororder:operator-change", sync);
    globalThis.addEventListener("storage", sync);
    return () => {
      globalThis.removeEventListener("mirrororder:operator-change", sync);
      globalThis.removeEventListener("storage", sync);
    };
  }, []);

  const selectedTake = selectedGroupId
    ? model?.take_groups.find((take) => take.group_id === selectedGroupId) ?? null
    : null;
  const selectedEpisode = model?.episodes.find((episode) => episode.episode === activeEpisode) ?? model?.episodes[0] ?? null;

  const selectedBlock = useMemo(() => {
    if (!model) return null;
    return findScriptBlock(model.episodes, selectedScriptSegmentId);
  }, [model, selectedScriptSegmentId]);
  const actionTakes = model && selectedBlock ? projectionOf(model).dialogueByActionTake.get(selectedBlock.segment_id) : undefined;

  useEffect(() => {
    setAuditionIndex(0);
  }, [selectedScriptSegmentId]);

  const auditionTakes = useMemo(() => {
    if (!model || !selectedBlock) return [];
    const ids = relatedTakeIds(model, selectedBlock.segment_id);
    const byId = new Map(model.take_groups.map((item) => [item.group_id, item]));
    return ids.map((id) => byId.get(id)).filter((item): item is ReviewTakeGroup => Boolean(item));
  }, [model, selectedBlock]);

  const activeAuditionTake = auditionTakes[Math.min(auditionIndex, Math.max(0, auditionTakes.length - 1))] ?? null;
  const activeAuditionAngle = activeAuditionTake?.angles.find((angle) => Boolean(angle.playback?.url)) ?? activeAuditionTake?.angles[0] ?? null;
  const activeAuditionUrl = activeAuditionAngle?.playback?.url ?? "";
  const activeAuditionStart = activeAuditionAngle?.playback?.source_start ?? activeAuditionAngle?.source_start ?? 0;
  const activeAuditionSlate = activeAuditionTake ? slateRecordForTake(slateBoard, activeAuditionTake) : null;

  useEffect(() => {
    if (!model) return;
    const focusGroupId = focusIntent?.groupId ?? initialGroupId;
    const focusClipId = focusIntent?.clipId ?? initialClipId;
    const focusSegmentId = focusIntent?.scriptSegmentId ?? initialScriptSegmentId;
    const focusKey = `${project.project_id}:${focusGroupId ?? ""}:${focusClipId ?? ""}:${focusSegmentId ?? ""}`;
    const hasNewIntent = Boolean(
      focusIntent
      && focusIntent.projectId === project.project_id
      && focusIntent.nonce !== appliedIntentNonceRef.current,
    );
    const shouldApplyInitial = !focusIntent
      && Boolean(focusGroupId || focusSegmentId)
      && appliedFocusKey.current !== focusKey
      && lastEmittedSelectionRef.current !== focusKey;
    const shouldApplyFocus = hasNewIntent || shouldApplyInitial;
    const focused = focusGroupId && shouldApplyFocus
      ? model.take_groups.find((take) => take.group_id === focusGroupId) ?? null
      : null;
    const requestedBlock = shouldApplyFocus ? findScriptBlock(model.episodes, focusSegmentId) : null;

    if (focused || requestedBlock) {
      const segmentId = requestedBlock?.segment_id ?? (focused ? preferredScriptSegmentId(focused) : null);
      const episode = requestedBlock?.episode
        ?? focused?.effective_mapping.episode_ids[0]
        ?? (focused ? takeEpisodeIds(focused)[0] : null)
        ?? model.episodes[0]?.episode
        ?? null;
      const resolvedSegmentId = segmentId ?? firstPlaceableBlock(model.episodes.find((item) => item.episode === episode) ?? null)?.segment_id ?? null;
      setSelectedGroupId(focused?.group_id ?? null);
      setSelectedClipId(
        focused && focusClipId && focused.angles.some((angle) => angle.clip_id === focusClipId)
          ? focusClipId
          : focused?.angles[0]?.clip_id ?? null,
      );
      setActiveEpisode(episode);
      setSelectedScriptSegmentId(resolvedSegmentId);
      setDrawerView(
        focused?.editorial_state?.excluded
          ? "excluded"
          : focused && focused.effective_mapping.script_segment_ids.length > 0
            ? "segment"
            : "pool",
      );
      setDrawerOpen(true);
      appliedFocusKey.current = focusKey;
      if (hasNewIntent && focusIntent) appliedIntentNonceRef.current = focusIntent.nonce;
      pendingScrollSegmentRef.current = resolvedSegmentId;
      return;
    }

    if (hasNewIntent && focusIntent) appliedIntentNonceRef.current = focusIntent.nonce;
    setActiveEpisode((current) => {
      if (current !== null) return current;
      const fallbackEpisode = model.episodes[0]?.episode ?? null;
      setSelectedScriptSegmentId((seg) => seg ?? firstPlaceableBlock(model.episodes[0] ?? null)?.segment_id ?? null);
      return fallbackEpisode;
    });
    setSelectedGroupId((current) => current && model.take_groups.some((take) => take.group_id === current) ? current : null);
  }, [focusIntent, initialClipId, initialGroupId, initialScriptSegmentId, model, project.project_id]);

  useEffect(() => {
    if (!selectedScriptSegmentId || pendingScrollSegmentRef.current !== selectedScriptSegmentId) return;
    pendingScrollSegmentRef.current = null;
    const targetId = scriptDomId(selectedScriptSegmentId);
    const frame = globalThis.requestAnimationFrame(() => {
      const element = document.getElementById(targetId);
      if (!element) return;
      const canvas = splitWorkbenchRef.current?.querySelector<HTMLElement>(".script-primary-canvas") ?? null;
      if (canvas) {
        const canvasRect = canvas.getBoundingClientRect();
        const elementRect = element.getBoundingClientRect();
        if (canvasRect.height > 0 && (elementRect.top < canvasRect.top || elementRect.bottom > canvasRect.bottom)) {
          const targetTop = elementRect.top - canvasRect.top + canvas.scrollTop - Math.max(24, (canvasRect.height - elementRect.height) / 3);
          canvas.scrollTop = Math.max(0, targetTop);
        }
        return;
      }
      element.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    });
    return () => globalThis.cancelAnimationFrame(frame);
  }, [activeEpisode, selectedScriptSegmentId]);

  useEffect(() => {
    if (!model) return;
    const emittedKey = `${project.project_id}:${selectedTake?.group_id ?? ""}:${selectedClipId ?? ""}:${selectedScriptSegmentId ?? ""}`;
    if (lastEmittedSelectionRef.current === emittedKey) return;
    lastEmittedSelectionRef.current = emittedKey;
    onSelectionChange?.(selectedTake?.group_id ?? null, selectedClipId, selectedScriptSegmentId);
  }, [model, project.project_id, selectedTake?.group_id, selectedClipId, selectedScriptSegmentId]);

  const visibleEpisode = useMemo(() => {
    if (!selectedEpisode || !model) return null;
    const needle = query.trim().toLocaleLowerCase("zh-CN");
    const scenes = selectedEpisode.scenes.flatMap((scene) => {
      const sceneMatches = Boolean(needle && scene.heading.toLocaleLowerCase("zh-CN").includes(needle));
      const scriptBlocks = scene.script_blocks.filter((block) => {
        const canPlace = isPlaceableScriptBlock(block);
        const mapped = mappedTakeIds(model, block.segment_id);
        const issueProjection = projectionMode !== "issues" || (canPlace && (mapped.length === 0 || block.issues.length > 0));
        if (!issueProjection) return false;
        if (!needle || sceneMatches) return true;
        return scriptBlockSearchText(scene.heading, block).includes(needle);
      });
      return scriptBlocks.length ? [{ ...scene, script_blocks: scriptBlocks }] : [];
    });
    return { ...selectedEpisode, scenes };
  }, [model, projectionMode, query, selectedEpisode]);

  const episodeStats = useMemo(() => {
    const result = { blocks: 0, mapped: 0, candidate: 0, attention: 0 };
    if (!selectedEpisode || !model) return result;
    for (const scene of selectedEpisode.scenes) {
      for (const block of scene.script_blocks) {
        if (!isPlaceableScriptBlock(block)) continue;
        result.blocks += 1;
        const mapped = mappedTakeIds(model, block.segment_id).length;
        const candidates = candidateTakeIds(model, block.segment_id).length;
        if (mapped) result.mapped += 1;
        if (candidates) result.candidate += 1;
        if (!mapped || block.issues.length) result.attention += 1;
      }
    }
    return result;
  }, [model, selectedEpisode]);

  useEffect(() => {
    if (!selectedEpisode || !visibleEpisode) return;
    const isFiltered = Boolean(query.trim()) || projectionMode === "issues";
    if (isFiltered) {
      if (selectedScriptSegmentId && episodeHasSegment(visibleEpisode, selectedScriptSegmentId)) return;
      const next = firstPlaceableBlock(visibleEpisode)?.segment_id ?? null;
      if (next !== selectedScriptSegmentId) setSelectedScriptSegmentId(next);
      return;
    }
    if (selectedScriptSegmentId && episodeHasSegment(selectedEpisode, selectedScriptSegmentId)) return;
    const next = firstPlaceableBlock(selectedEpisode)?.segment_id ?? null;
    if (next !== selectedScriptSegmentId) setSelectedScriptSegmentId(next);
  }, [projectionMode, query, selectedEpisode, selectedScriptSegmentId, visibleEpisode]);

  const selectedMappedTakeIds = selectedScriptSegmentId && model ? mappedTakeIds(model, selectedScriptSegmentId) : [];
  const selectedCandidateTakeIds = selectedScriptSegmentId && model ? candidateTakeIds(model, selectedScriptSegmentId) : [];
  const selectedTakeMappedHere = Boolean(selectedTake && selectedScriptSegmentId && selectedTake.effective_mapping.script_segment_ids.includes(selectedScriptSegmentId));

  const selectedScene = useMemo(() => selectedEpisode?.scenes.find((scene) => scene.script_blocks.some((block) => block.segment_id === selectedScriptSegmentId)) ?? null, [selectedEpisode, selectedScriptSegmentId]);
  const selectedSceneKey = selectedScene ? normalizeSceneKey(selectedScene.heading || selectedScene.scene_id) : "";
  const isTakeExcluded = useCallback(
    (take: ReviewTakeGroup) => optimisticExcluded[take.group_id] ?? (take.editorial_state?.excluded === true),
    [optimisticExcluded],
  );
  const excludedTakes = useMemo(
    () => model?.take_groups.filter((take) => isTakeExcluded(take)) ?? [],
    [isTakeExcluded, model],
  );
  const unmappedTakes = useMemo(
    () => model?.take_groups.filter((take) => !isTakeExcluded(take) && take.effective_mapping.script_segment_ids.length === 0) ?? [],
    [isTakeExcluded, model],
  );
  const autoMatchSummary = useMemo(() => {
    const takes = model?.take_groups ?? [];
    return {
      totalMappedCount: takes.filter((take) => take.effective_mapping.script_segment_ids.length > 0).length,
      totalCandidateCount: takes.filter((take) => take.candidates.length > 0).length,
    };
  }, [model]);
  const needsAutoMatch = Boolean(model?.episodes.length && model.take_groups.length && autoMatchSummary.totalMappedCount === 0 && autoMatchSummary.totalCandidateCount === 0);
  const scenePoolCount = useMemo(() => {
    if (!selectedSceneKey || !selectedEpisode) return 0;
    return unmappedTakes.filter((take) => {
      const record = slateRecordForTake(slateBoard, take);
      return record ? sceneRecordMatches(record, selectedEpisode.episode, selectedSceneKey) : false;
    }).length;
  }, [selectedEpisode, selectedSceneKey, slateBoard, unmappedTakes]);
  const noDialoguePoolCount = useMemo(
    () => unmappedTakes.filter((take) => {
      const text = take.transcript.text?.trim() ?? "";
      return !text || text === "无可靠对白";
    }).length,
    [unmappedTakes],
  );
  const shortPoolCount = useMemo(
    () => unmappedTakes.filter((take) => take.duration < 5).length,
    [unmappedTakes],
  );
  const projectCharacters = useMemo(() => extractScriptCharacters(model?.episodes ?? []), [model]);
  const blockCharacters = useMemo(
    () => scriptBlockCharacters(selectedBlock, projectCharacters),
    [projectCharacters, selectedBlock],
  );
  const orderedScriptCharacters = useMemo(() => {
    const seen = new Set(blockCharacters);
    return [...blockCharacters, ...projectCharacters.filter((name) => !seen.has(name))];
  }, [blockCharacters, projectCharacters]);
  const hasAnyProjectIdentities = useMemo(
    () => (model?.take_groups ?? []).some((take) => (take.people?.faces?.length ?? 0) > 0 || (take.people?.speakers?.length ?? 0) > 0),
    [model],
  );
  const recognizedRolesInPool = useMemo(() => {
    const counts = new Map<string, number>();
    for (const take of unmappedTakes) {
      const seenInTake = new Set<string>();
      for (const role of extractTakeRoles(take)) {
        const name = role.displayName;
        if (!name || seenInTake.has(name)) continue;
        seenInTake.add(name);
        counts.set(name, (counts.get(name) ?? 0) + 1);
      }
    }
    return [...counts.entries()]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh-CN"))
      .map(([name, count]) => ({ name, count }));
  }, [unmappedTakes]);
  const suggestedBlockRole = useMemo(() => {
    for (const name of blockCharacters) {
      const match = recognizedRolesInPool.find((item) => item.name === name);
      if (match) return match;
    }
    return null;
  }, [blockCharacters, recognizedRolesInPool]);
  const poolTakes = useMemo(() => {
    const needle = poolQuery.trim().toLocaleLowerCase("zh-CN");
    const isExcludedTab = drawerView === "excluded";
    const sourceTakes = isExcludedTab ? excludedTakes : unmappedTakes;
    return sourceTakes.filter((take) => {
      const record = slateRecordForTake(slateBoard, take);
      const searchable = [
        takeSearchText(take),
        record ? slateCoordinates(record) : "",
        record?.note ?? "",
      ].join(" ").toLocaleLowerCase("zh-CN");
      if (needle && !searchable.includes(needle)) return false;
      if (!isExcludedTab && poolSceneOnly && selectedEpisode && selectedSceneKey) {
        if (!record || !sceneRecordMatches(record, selectedEpisode.episode, selectedSceneKey)) return false;
      }
      if (!isExcludedTab && poolFilterNoDialogue) {
        const text = take.transcript.text?.trim() ?? "";
        if (text && text !== "无可靠对白") return false;
      }
      if (!isExcludedTab && poolFilterShort && take.duration >= 5) return false;
      if (!isExcludedTab && poolRoleFilter) {
        const hasRole = extractTakeRoles(take).some(
          (role) => role.displayName === poolRoleFilter || role.roleName === poolRoleFilter,
        );
        if (!hasRole) return false;
      }
      return true;
    });
  }, [drawerView, excludedTakes, poolFilterNoDialogue, poolFilterShort, poolQuery, poolRoleFilter, poolSceneOnly, selectedEpisode, selectedSceneKey, slateBoard, unmappedTakes]);

  function selectTake(take: ReviewTakeGroup, triggerAutoPlay = false): void {
    setSelectedGroupId(take.group_id);
    setSelectedClipId((current) => (
      take.angles.some((angle) => angle.clip_id === current) ? current : take.angles[0]?.clip_id ?? null
    ));
    if (triggerAutoPlay) {
      setAutoPlayNonce((n) => n + 1);
    }
  }

  function selectBlock(block: ReviewScriptBlock): void {
    setSelectedScriptSegmentId(block.segment_id);
  }

  function openBlockContext(block: ReviewScriptBlock): void {
    setSelectedScriptSegmentId(block.segment_id);
    setDrawerView("segment");
    setDrawerOpen(true);
  }

  async function runAutoMatch(): Promise<void> {
    if (autoMatchState === "submitting") return;
    setAutoMatchState("submitting");
    setAutoMatchMessage("");
    try {
      await new ProjectTaskClient(baseUrl).submit(project.project_id, {
        type: "incremental_analyze",
        targets: { visual_cross_check: true },
        actor: "desktop-v2",
        idempotencyKey: `script-match:${project.project_id}:${model?.revisions?.analysis ?? "initial"}`,
      });
      setAutoMatchState("submitted");
      setAutoMatchMessage("后台转写与匹配任务已提交");
    } catch (error) {
      setAutoMatchState("error");
      setAutoMatchMessage(reviewModelErrorMessage(error));
    }
  }

  async function runIdentityIndex(): Promise<void> {
    if (identityTaskState === "submitting") return;
    setIdentityTaskState("submitting");
    try {
      await new ProjectTaskClient(baseUrl).submit(project.project_id, {
        type: "identity_index",
        targets: { kind: "both" },
        actor: "desktop-v2",
        idempotencyKey: `script-identity:${project.project_id}:${model?.revisions?.analysis ?? "initial"}`,
      });
      setIdentityTaskState("submitted");
      showToast("info", "已提交镜头人脸与声纹角色识别任务");
    } catch (error) {
      setIdentityTaskState("error");
      showToast("error", reviewModelErrorMessage(error));
    }
  }

  async function confirmTakeIdentity(
    identityId: string,
    label: string,
    roleName: string,
    disposition: "active" | "extra" | "ignored" = "active",
  ): Promise<void> {
    try {
      await new ProductionClient(baseUrl).confirmIdentity(project.project_id, {
        identityId,
        label,
        roleName,
        disposition,
        mergeSameRole: disposition === "active",
      });
      await refresh();
      showToast(
        "info",
        disposition === "ignored"
          ? "已忽略此废人脸"
          : disposition === "extra"
            ? "已标为群演"
            : `已标记角色：${roleName}`,
      );
    } catch (error) {
      showToast("error", reviewModelErrorMessage(error));
    }
  }

  async function addFaceToCastAlbum(roleName: string, sourceIdentityId: string, actorName = ""): Promise<void> {
    try {
      const client = new ProductionClient(baseUrl);
      await client.addCastAlbumPhoto(project.project_id, {
        roleName,
        actorName,
        sourceIdentityId,
      });
      const updated = await client.castAlbum(project.project_id);
      setCastAlbumRoles(updated.roles);
    } catch {
      // Best-effort album enrichment; role confirmation already succeeded.
    }
  }

  async function refreshAutoMatch(): Promise<void> {
    try {
      await refresh();
      setAutoMatchState("idle");
      setAutoMatchMessage("");
      setAutoMatchDismissed(false);
    } catch (error) {
      setAutoMatchState("error");
      setAutoMatchMessage(reviewModelErrorMessage(error));
    }
  }

  function beginDrag(event: DragEvent<HTMLElement>, groupId: string): void {
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData(DRAG_TAKE_MIME, groupId);
    event.dataTransfer.setData("text/plain", groupId);
    setDraggingGroupId(groupId);
  }

  async function refreshSelectionAfterWrite(groupId: string): Promise<void> {
    const next = await refresh();
    const refreshed = next.take_groups.find((take) => take.group_id === groupId) ?? null;
    setSelectedGroupId(refreshed?.group_id ?? null);
    setSelectedClipId((current) => refreshed?.angles.some((angle) => angle.clip_id === current) ? current : refreshed?.angles[0]?.clip_id ?? null);
  }

  async function placeTake(
    groupId: string,
    episodeIds: number[],
    addedSegmentIds: string[],
    interaction: "drag" | "click",
    sourceSurface: string,
    sourceClipId?: string,
  ): Promise<void> {
    if (!model) return;
    if (!actor.trim()) {
      requestCurrentOperator();
      setWriteState("error");
      showToast("error", "先填写审核昵称，再写入人工归集。");
      return;
    }
    setWriteState("saving");
    showToast("saving", "正在写入人工归集…");
    try {
      const take = model.take_groups.find((item) => item.group_id === groupId);
      // One group may span several script lines. Adding a line preserves previously
      // confirmed human placements, including an inherited placement on a split Take.
      const existing = addedSegmentIds.length && take?.effective_mapping.source === "human" ? take.effective_mapping : undefined;
      const segmentIds = [...new Set([...(existing?.script_segment_ids ?? []), ...addedSegmentIds])];
      const saved = await connection.setGroupPlacement(project.project_id, {
        groupId,
        actor,
        expectedRevision: reviewRevisionRef.current ?? model.revisions.review,
        episodeIds: [...new Set([...(existing?.episode_ids ?? []), ...episodeIds])],
        scriptSegmentIds: segmentIds,
        interaction,
        sourceSurface,
        sourceClipId: sourceClipId ?? (groupId === selectedGroupId ? selectedClipId ?? undefined : undefined),
      });
      if (typeof saved?.revision === "number") reviewRevisionRef.current = saved.revision;
      const label = take ? takeDisplayLabel(take) : "Take";
      const summary = sourceSurface === "desktop-script-action-dialogue" ? `已确认 ${label} 同时拍到动作与台词` : segmentIds.length
        ? `已人工归集 ${label} → 当前剧本段`
        : `已人工粗归集 ${label} → ${episodeIds.map(episodeLabel).join(" / ")}`;
      // 写入已落库；随后的只读刷新失败不能改写成功结果，只报告刷新失败。
      setWriteState("idle");
      showToast("info", summary);
      try {
        await refreshSelectionAfterWrite(groupId);
      } catch {
        showToast("error", `${summary}；界面刷新失败，请手动刷新核对状态。`);
      }
    } catch (error) {
      setWriteState("error");
      if (reviewWriteNeedsRefresh(error)) {
        try {
          await refresh();
          showToast("error", "制作状态已变化并刷新；请重新操作。");
        } catch {
          showToast("error", reviewModelErrorMessage(error));
        }
      } else {
        showToast("error", reviewModelErrorMessage(error));
      }
    } finally {
      setDraggingGroupId(null);
    }
  }

  async function placeTakeOnSelectedBlock(take: ReviewTakeGroup): Promise<void> {
    if (!selectedBlock) return;
    setSelectedGroupId(take.group_id);
    if (take.group_id !== selectedGroupId) setSelectedClipId(take.angles[0]?.clip_id ?? null);
    await placeTake(
      take.group_id,
      selectedBlock.episode > 0 ? [selectedBlock.episode] : [],
      [selectedBlock.segment_id],
      "click",
      "desktop-script-segment-context",
    );
  }

  function actionDialoguePlacement(take: ReviewTakeGroup, clipId: string | null) {
    const dialogue = actionTakes?.get(take.group_id);
    if (!model || !selectedBlock || !dialogue?.length) return null;
    const automaticBlocks = take.effective_mapping.source === "automatic"
      ? take.effective_mapping.script_segment_ids.flatMap(id => findScriptBlock(model.episodes, id) ?? []) : [];
    return <ActionDialoguePlacement key={JSON.stringify([take.group_id, selectedBlock.segment_id])} action={selectedBlock}
      dialogue={dialogue} take={take} automaticBlocks={automaticBlocks} saving={writeState === "saving"} onConfirm={blocks => {
        setSelectedGroupId(take.group_id);
        setSelectedClipId(clipId);
        void placeTake(take.group_id, blocks.map(block => block.episode).filter(episode => episode > 0), blocks.map(block => block.segment_id),
          "click", "desktop-script-action-dialogue", clipId ?? undefined);
      }} />;
  }

  async function applyExclusions(takes: ReviewTakeGroup[], excluded: boolean, advanceAfter = false): Promise<void> {
    if (!model || !takes.length) return;
    if (!actor.trim()) {
      requestCurrentOperator();
      setWriteState("error");
      showToast("error", "先填写审核昵称，再写入排除状态。");
      return;
    }
    const targetIds = new Set(takes.map((item) => item.group_id));
    const currentList = drawerView === "excluded" ? poolTakes : drawerView === "segment" ? auditionTakes : poolTakes;
    let nextCandidate: ReviewTakeGroup | null = null;
    if (advanceAfter || (selectedGroupId && targetIds.has(selectedGroupId))) {
      const anchorIdx = currentList.findIndex((item) => item.group_id === selectedGroupId || targetIds.has(item.group_id));
      if (anchorIdx >= 0) {
        nextCandidate = currentList.slice(anchorIdx + 1).find((item) => !targetIds.has(item.group_id))
          ?? [...currentList.slice(0, anchorIdx)].reverse().find((item) => !targetIds.has(item.group_id))
          ?? null;
      }
    }

    setOptimisticExcluded((prev) => {
      const next = { ...prev };
      for (const item of takes) next[item.group_id] = excluded;
      return next;
    });
    setCheckedGroupIds((prev) => {
      const next = new Set(prev);
      for (const id of targetIds) next.delete(id);
      return next;
    });
    if (advanceAfter || (selectedGroupId && targetIds.has(selectedGroupId))) {
      setSelectedGroupId(nextCandidate?.group_id ?? null);
      setSelectedClipId(nextCandidate?.angles[0]?.clip_id ?? null);
      if (nextCandidate) setAutoPlayNonce((n) => n + 1);
    }

    const label = takes.length === 1 ? takeDisplayLabel(takes[0]) : `${takes.length} 条 Take`;
    setWriteState("saving");
    showToast("saving", excluded ? `正在排除 ${label}…` : `正在恢复 ${label}…`);

    try {
      let currentRev = reviewRevisionRef.current ?? model.revisions.review;
      for (const item of takes) {
        const saved = await connection.setGroupExclusion(project.project_id, {
          groupId: item.group_id,
          actor,
          excluded,
          expectedRevision: currentRev,
          sourceSurface: "desktop-script-pool",
          sourceClipId: item.angles[0]?.clip_id,
        });
        if (typeof saved?.revision === "number") {
          currentRev = saved.revision;
        } else if (typeof currentRev === "number") {
          currentRev += 1;
        }
      }
      reviewRevisionRef.current = currentRev;
      const summary = excluded ? `已排除 ${label}` : `已恢复 ${label} 到待归集`;
      setWriteState("idle");
      showToast("info", summary, {
        label: "撤销",
        action: () => void applyExclusions(takes, !excluded, false),
      });
      try {
        await refresh();
      } catch {
        showToast("error", `${summary}；界面刷新失败，请手动刷新核对状态。`);
      } finally {
        setOptimisticExcluded((prev) => {
          const next = { ...prev };
          for (const id of targetIds) delete next[id];
          return next;
        });
      }
    } catch (error) {
      setOptimisticExcluded((prev) => {
        const next = { ...prev };
        for (const id of targetIds) delete next[id];
        return next;
      });
      setWriteState("error");
      if (reviewWriteNeedsRefresh(error)) {
        try {
          await refresh();
          showToast("error", "制作状态已变化并刷新；请重新操作。");
        } catch {
          showToast("error", reviewModelErrorMessage(error));
        }
      } else {
        showToast("error", reviewModelErrorMessage(error));
      }
    }
  }

  async function placeTakesBatch(takes: ReviewTakeGroup[]): Promise<void> {
    if (!model || !selectedBlock || !takes.length) return;
    if (takes.length === 1) {
      await placeTakeOnSelectedBlock(takes[0]);
      return;
    }
    if (!actor.trim()) {
      requestCurrentOperator();
      setWriteState("error");
      showToast("error", "先填写审核昵称，再写入人工归集。");
      return;
    }
    setWriteState("saving");
    showToast("saving", `正在批量归集 ${takes.length} 条 Take…`);
    try {
      let currentRev = reviewRevisionRef.current ?? model.revisions.review;
      for (const take of takes) {
        const existing = take.effective_mapping.source === "human" ? take.effective_mapping : undefined;
        const segmentIds = [...new Set([...(existing?.script_segment_ids ?? []), selectedBlock.segment_id])];
        const episodeIds = [...new Set([...(existing?.episode_ids ?? []), ...(selectedBlock.episode > 0 ? [selectedBlock.episode] : [])])];
        const saved = await connection.setGroupPlacement(project.project_id, {
          groupId: take.group_id,
          actor,
          expectedRevision: currentRev,
          episodeIds,
          scriptSegmentIds: segmentIds,
          interaction: "click",
          sourceSurface: "desktop-script-pool-batch",
          sourceClipId: take.angles[0]?.clip_id,
        });
        if (typeof saved?.revision === "number") {
          currentRev = saved.revision;
        } else if (typeof currentRev === "number") {
          currentRev += 1;
        }
      }
      reviewRevisionRef.current = currentRev;
      setCheckedGroupIds(new Set());
      setWriteState("idle");
      showToast("info", `已批量归集 ${takes.length} 条 Take → 当前剧本段`);
      await refresh();
    } catch (error) {
      setWriteState("error");
      showToast("error", reviewModelErrorMessage(error));
    }
  }

  async function clearPlacement(): Promise<void> {
    if (!selectedTake || !model) return;
    if (!actor.trim()) {
      requestCurrentOperator();
      setWriteState("error");
      showToast("error", "先填写审核昵称，再清除人工归集。");
      return;
    }
    setWriteState("saving");
    try {
      const saved = await connection.clearGroupPlacement(project.project_id, {
        groupId: selectedTake.group_id,
        actor,
        expectedRevision: reviewRevisionRef.current ?? model.revisions.review,
        sourceSurface: "desktop-script",
      });
      if (typeof saved?.revision === "number") reviewRevisionRef.current = saved.revision;
      const summary = `已清除 ${takeDisplayLabel(selectedTake)} 的人工归集；自动状态未改动。`;
      setWriteState("idle");
      showToast("info", summary);
      try {
        await refreshSelectionAfterWrite(selectedTake.group_id);
      } catch {
        showToast("error", `${summary}；界面刷新失败，请手动刷新核对状态。`);
      }
    } catch (error) {
      setWriteState("error");
      if (reviewWriteNeedsRefresh(error)) {
        try {
          await refresh();
          showToast("error", "制作状态已变化并刷新；请重新操作。");
        } catch {
          showToast("error", reviewModelErrorMessage(error));
        }
      } else {
        showToast("error", reviewModelErrorMessage(error));
      }
    }
  }

  async function previewRoughPlacement(): Promise<void> {
    if (!roughText.trim()) return;
    setWriteState("saving");
    showToast("saving", "正在解析批量归集范围…");
    try {
      const preview = await roughPlacement.preview(project.project_id, roughText);
      setRoughPreview(preview);
      setWriteState("idle");
      showToast("info", `已识别 ${preview.plans.length} 段范围；确认前不会写入。`);
    } catch (error) {
      setWriteState("error");
      showToast("error", reviewModelErrorMessage(error));
    }
  }

  async function applyRoughPlacement(): Promise<void> {
    if (!model || !roughPreview || !actor.trim()) {
      if (!actor.trim()) requestCurrentOperator();
      setWriteState("error");
      showToast("error", "先预览批量归集并填写审核昵称。");
      return;
    }
    setWriteState("saving");
    showToast("saving", "正在确认批量归集…");
    try {
      const result = await roughPlacement.apply(project.project_id, roughText, actor, reviewRevisionRef.current ?? model.revisions.review);
      const summary = `已批量归集 ${result.resolved_groups} 个 Take`;
      setRoughPreview(null);
      setWriteState("idle");
      showToast("info", summary);
      try {
        await refresh();
      } catch {
        showToast("error", `${summary}；界面刷新失败，请手动刷新核对状态。`);
      }
      setDrawerView("pool");
    } catch (error) {
      setWriteState("error");
      if (reviewWriteNeedsRefresh(error)) {
        await refresh().catch(() => null);
        setRoughPreview(null);
        showToast("error", "制作状态已变化，预览已作废；请重新预览后确认。");
      } else {
        showToast("error", reviewModelErrorMessage(error));
      }
    }
  }

  async function chooseScript(): Promise<void> {
    try {
      const file = await openDialog({ multiple: false,
        filters: [{ name: "剧本", extensions: ["docx", "txt", "md", "markdown"] }] });
      if (typeof file === "string") setScriptPath(file);
    } catch (error) {
      setAttachState("error");
      setAttachMessage(reviewModelErrorMessage(error));
    }
  }

  async function attachScript(): Promise<void> {
    if (attaching.current || !scriptPath.trim()) return;
    attaching.current = true;
    setAttachState("saving");
    setAttachMessage("");
    try {
      const result = await new DesktopClient(baseUrl).attachScript(project.project_id, scriptPath.trim());
      setAttachState("submitted");
      setAttachMessage(result.task?.task_id
        ? "剧本已保存。后台关联已提交，完成后刷新此页查看。"
        : "剧本已保存，请刷新剧本关联。");
    } catch (error) {
      setAttachState("error");
      setAttachMessage(reviewModelErrorMessage(error));
    } finally {
      attaching.current = false;
    }
  }

  const { hasDuplicateTakeIndex, takeSequenceByGroupId } = useMemo(() => {
    const seen = new Set<number>();
    let duplicate = false;
    const sequence = new Map<string, number>();
    for (const [index, take] of (model?.take_groups ?? []).entries()) {
      sequence.set(take.group_id, index + 1);
      if (take.take_index > 0) {
        if (seen.has(take.take_index)) duplicate = true;
        else seen.add(take.take_index);
      }
    }
    return { hasDuplicateTakeIndex: duplicate, takeSequenceByGroupId: sequence };
  }, [model]);

  function poolTakeLabel(take: ReviewTakeGroup): string {
    if (!hasDuplicateTakeIndex) return takeDisplayLabel(take);
    const seq = takeSequenceByGroupId.get(take.group_id) ?? 1;
    const clipStem = take.angles[0]?.name?.replace(/\.[^.]+$/, "").trim();
    return clipStem ? `#${seq} · ${clipStem}` : `#${seq}`;
  }

  function handleToggleCheck(groupId: string, index: number, shiftKey: boolean): void {
    setCheckedGroupIds((prev) => {
      const next = new Set(prev);
      if (shiftKey && lastCheckedIndexRef.current !== null && lastCheckedIndexRef.current !== index) {
        const start = Math.min(lastCheckedIndexRef.current, index);
        const end = Math.max(lastCheckedIndexRef.current, index);
        const shouldCheck = !prev.has(groupId);
        for (let i = start; i <= end; i += 1) {
          const item = poolTakes[i];
          if (!item) continue;
          if (shouldCheck) next.add(item.group_id);
          else next.delete(item.group_id);
        }
      } else {
        if (next.has(groupId)) next.delete(groupId);
        else next.add(groupId);
      }
      lastCheckedIndexRef.current = index;
      return next;
    });
  }

  const activeListTakes = drawerView === "segment" ? auditionTakes : poolTakes;
  const activePreviewTake = useMemo(() => {
    if (selectedTake) return selectedTake;
    return activeListTakes[0] ?? null;
  }, [activeListTakes, selectedTake]);

  const activePreviewIndex = activePreviewTake
    ? activeListTakes.findIndex((item) => item.group_id === activePreviewTake.group_id)
    : -1;

  useEffect(() => {
    if (!drawerOpen || (drawerView !== "pool" && drawerView !== "segment" && drawerView !== "excluded")) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.tagName === "SELECT" || target.isContentEditable)) {
        return;
      }
      if (event.key === "ArrowDown" || event.key === "j" || event.key === "J") {
        if (!activeListTakes.length) return;
        event.preventDefault();
        const nextIdx = activePreviewIndex >= 0 ? Math.min(activeListTakes.length - 1, activePreviewIndex + 1) : 0;
        const nextTake = activeListTakes[nextIdx];
        if (nextTake) selectTake(nextTake, true);
        return;
      }
      if (event.key === "ArrowUp" || event.key === "k" || event.key === "K") {
        if (!activeListTakes.length) return;
        event.preventDefault();
        const prevIdx = activePreviewIndex >= 0 ? Math.max(0, activePreviewIndex - 1) : 0;
        const prevTake = activeListTakes[prevIdx];
        if (prevTake) selectTake(prevTake, true);
        return;
      }
      if (event.key === " ") {
        if (previewPlaybackRef.current) {
          event.preventDefault();
          previewPlaybackRef.current.togglePlay();
          return;
        }
        const video = previewVideoRef.current;
        if (!video) return;
        event.preventDefault();
        if (video.paused) void video.play()?.catch(() => undefined);
        else video.pause();
        return;
      }
      if (/^[1-4]$/.test(event.key) && activePreviewTake) {
        event.preventDefault();
        if (previewPlaybackRef.current) {
          previewPlaybackRef.current.selectSlot(Number(event.key) - 1);
        } else {
          const angle = activePreviewTake.angles[Number(event.key) - 1];
          if (angle) setSelectedClipId(angle.clip_id);
        }
        return;
      }
      if ((event.key === "x" || event.key === "X") && drawerView !== "excluded") {
        const targets = checkedGroupIds.size > 0
          ? poolTakes.filter((item) => checkedGroupIds.has(item.group_id))
          : activePreviewTake ? [activePreviewTake] : [];
        if (targets.length) {
          event.preventDefault();
          void applyExclusions(targets, true, true);
        }
        return;
      }
      if ((event.key === "r" || event.key === "R") && drawerView === "excluded") {
        const targets = checkedGroupIds.size > 0
          ? poolTakes.filter((item) => checkedGroupIds.has(item.group_id))
          : activePreviewTake ? [activePreviewTake] : [];
        if (targets.length) {
          event.preventDefault();
          void applyExclusions(targets, false, true);
        }
        return;
      }
      if (event.key === "Enter" && drawerView !== "excluded") {
        if (target && (target.tagName === "BUTTON" || target.tagName === "A" || target.tagName === "SUMMARY")) return;
        if (activePreviewTake && selectedBlock && isPlaceableScriptBlock(selectedBlock)) {
          event.preventDefault();
          void placeTakeOnSelectedBlock(activePreviewTake);
        }
      }
    }
    globalThis.addEventListener("keydown", onKeyDown);
    return () => globalThis.removeEventListener("keydown", onKeyDown);
  });

  if (loadState !== "ready" || !model) {
    return (
      <section className="script-workspace">
        <div className={`projection-status ${loadState === "error" ? "is-error" : ""}`} role={loadState === "error" ? "alert" : "status"}>{message}
          {loadState === "error" && <button type="button" className="secondary" onClick={() => void refresh().catch(() => null)}>重新读取</button>}
        </div>
      </section>
    );
  }

  return (
    <section className="script-workspace">
      {!model.episodes.length && project.input_kind === "media-directory" && <section className="script-source-intake">
        <h2>导入剧本</h2>
        <p>将剧本关联到已有 Take。同步母版和工程文件会保留。</p>
        {attachState !== "submitted" && <form onSubmit={(event) => { event.preventDefault(); void attachScript(); }}>
          <label>剧本文件<input value={scriptPath} onChange={(event) => setScriptPath(event.target.value)} disabled={attachState === "saving"} /></label>
          {isTauri() && <button type="button" className="secondary" onClick={() => void chooseScript()} disabled={attachState === "saving"}>选择文件…</button>}
          <button disabled={!scriptPath.trim() || attachState === "saving"}>导入并关联</button>
        </form>}
        {attachMessage && <p role={attachState === "error" ? "alert" : "status"}>{attachMessage}</p>}
        <button type="button" className="secondary" onClick={() => void refresh().catch((error) => {
          setAttachState("error"); setAttachMessage(reviewModelErrorMessage(error));
        })}>刷新剧本关联</button>
      </section>}
      <header className="script-command-bar">
        <div className="script-projection-switch mo-segmented" role="group" aria-label="剧本显示模式">
          {PROJECTION_OPTIONS.map((option) => (
            <button
              type="button"
              className={projectionMode === option.value ? "is-active" : ""}
              aria-pressed={projectionMode === option.value}
              key={option.value}
              title={{
                script: "按剧本正文查看已关联实拍素材",
                coverage: "查看已归集、候选和待核对的剧本段",
                issues: "只显示缺拍或待处理的剧本段",
              }[option.value]}
              onClick={() => setProjectionMode(option.value)}
            >
              {option.label}
            </button>
          ))}
        </div>
        <input
          className="script-search"
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="搜索剧本、角色或场景"
          aria-label="搜索剧本"
        />
        <div className="workspace-toolbar-actions">
          {model.episodes.length > 0 && model.take_groups.length > 0 ? (
            <button
              type="button"
              className={needsAutoMatch ? "script-auto-match-primary" : "secondary"}
              disabled={autoMatchState === "submitting"}
              onClick={() => void runAutoMatch()}
            >
              {autoMatchState === "submitting" ? "提交中…" : "自动匹配"}
            </button>
          ) : null}
          <button type="button" className="secondary" disabled={!selectedBlock} title="为当前剧本段挑选对应实拍素材" onClick={() => selectedBlock && openBlockContext(selectedBlock)}>匹配素材</button>
          <button type="button" className="secondary" title="按场次范围一次性归集多条素材" onClick={() => { setDrawerView("batch"); setRoughPreview(null); setDrawerOpen(true); }}>批量归集</button>
        </div>
      </header>

      <div className="script-episode-bar">
        <div className="episode-strip" aria-label="剧本集数">
          {model.episodes.map((episode) => (
            <button
              type="button"
              className={`${episode.episode === selectedEpisode?.episode ? "is-active" : ""} ${draggingGroupId ? "is-drop-target" : ""}`}
              key={episode.episode}
              onClick={() => {
                setActiveEpisode(episode.episode);
                setSelectedScriptSegmentId(firstPlaceableBlock(episode)?.segment_id ?? null);
                const canvas = splitWorkbenchRef.current?.querySelector<HTMLElement>(".script-primary-canvas");
                if (canvas) canvas.scrollTop = 0;
              }}
              onDragOver={(event) => {
                if (!draggingGroupId) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = "move";
              }}
              onDrop={(event) => {
                event.preventDefault();
                const groupId = dragGroupId(event);
                if (!groupId) return;
                // set_group_placement 是整项替换：把已有精确剧本归集的 Take
                // 拖到集数条会把它降级为 episode-only。先确认，防止误拖销毁
                // 人工精确归集。
                const dragged = model.take_groups.find((item) => item.group_id === groupId);
                if (
                  dragged
                  && dragged.effective_mapping.script_segment_ids.length > 0
                  && !globalThis.confirm(
                    `${takeDisplayLabel(dragged)} 已精确归集到 ${dragged.effective_mapping.script_segment_ids.length} 个剧本段。拖到 ${episodeLabel(episode.episode)} 会替换为仅集数粗归集。继续？`,
                  )
                ) {
                  return;
                }
                void placeTake(groupId, [episode.episode], [], "drag", "desktop-script-episode");
              }}
            >
              {episodeLabel(episode.episode)}
            </button>
          ))}
        </div>
        {selectedTake ? (
          <div
            className="script-current-take"
            draggable
            onDragStart={(event) => beginDrag(event, selectedTake.group_id)}
            onDragEnd={() => setDraggingGroupId(null)}
            title="当前从其它工作区带入的 Take；可拖到集数或剧本段"
          >
            <span>当前 Take</span><strong>{takeDisplayLabel(selectedTake)}</strong>
          </div>
        ) : null}
      </div>

      {needsAutoMatch && !autoMatchDismissed ? (
        <div className="script-auto-match-banner" role="status">
          <span>尚未完成对白转写与剧本自动匹配 · 共 {model.take_groups.length} 条实拍素材待关联（不影响已交付同步母版）</span>
          <button type="button" onClick={() => void runAutoMatch()} disabled={autoMatchState === "submitting"}>
            {autoMatchState === "submitting" ? "提交中…" : "自动转写并匹配剧本"}
          </button>
          <button type="button" className="secondary script-auto-match-dismiss" onClick={() => setAutoMatchDismissed(true)}>稍后</button>
        </div>
      ) : null}
      {autoMatchMessage ? (
        <div className={`script-auto-match-status is-${autoMatchState}`} role={autoMatchState === "error" ? "alert" : "status"}>
          <span>{autoMatchMessage}</span>
          {autoMatchState === "submitted" ? <button type="button" className="secondary" onClick={() => void refreshAutoMatch()}>刷新结果</button> : null}
        </div>
      ) : null}

      <div className="script-coverage-summary" aria-label="当前集剧本归集摘要">
        <span><strong>{episodeStats.blocks}</strong>剧本段</span>
        <span><strong>{episodeStats.mapped}</strong>已归集</span>
        <span><strong>{episodeStats.candidate}</strong>有候选</span>
        <span className={episodeStats.attention ? "needs-attention" : ""}><strong>{episodeStats.attention}</strong>需处理</span>
      </div>

      <div
        className={`script-split-workbench${drawerOpen ? "" : " is-alignment-collapsed"}${resizingAlignment ? " is-resizing" : ""}`}
        ref={splitWorkbenchRef}
        style={drawerOpen ? { "--script-alignment-width": `${alignmentWidth}px` } as CSSProperties : undefined}
      >
        <main className="script-primary-canvas">
          {visibleEpisode && visibleEpisode.scenes.length ? (
            <ScriptEpisodeView
              episode={visibleEpisode}
              model={model}
              selectedSegmentId={selectedScriptSegmentId}
              projectionMode={projectionMode}
              draggingGroupId={draggingGroupId}
              placementGroupId={selectedTake?.group_id ?? null}
              onSelectBlock={selectBlock}
              onOpenContext={openBlockContext}
              onShowTake={(groupId) => {
                const take = model.take_groups.find((item) => item.group_id === groupId);
                if (take) selectTake(take, true);
              }}
              onDropPlacement={(groupId, block) => {
                setSelectedScriptSegmentId(block.segment_id);
                void placeTake(groupId, block.episode > 0 ? [block.episode] : [], [block.segment_id], "drag", "desktop-script-segment");
              }}
              onClickPlacement={(block: ReviewScriptBlock) => {
                setSelectedScriptSegmentId(block.segment_id);
                if (!selectedTake) {
                  openBlockContext(block);
                  return;
                }
                void placeTake(selectedTake.group_id, block.episode > 0 ? [block.episode] : [], [block.segment_id], "click", "desktop-script-segment");
              }}
            />
          ) : <p className="empty-copy">当前搜索 / 显示模式下没有剧本段。</p>}
        </main>

        {drawerOpen ? (
          <div
            className="script-split-grip"
            role="separator"
            aria-label="调整剧本素材对齐栏宽度"
            aria-orientation="vertical"
            aria-valuemin={SCRIPT_ALIGNMENT_MIN_WIDTH}
            aria-valuemax={maxAlignmentWidth()}
            aria-valuenow={alignmentWidth}
            tabIndex={0}
            title="左右拖动调节右栏宽度，双击恢复默认"
            onDoubleClick={() => updateAlignmentWidth(SCRIPT_ALIGNMENT_DEFAULT_WIDTH, true)}
            onPointerDown={(event) => {
              if (event.button !== 0) return;
              event.preventDefault();
              event.currentTarget.focus();
              alignmentResizeStartRef.current = { x: event.clientX, width: alignmentWidth };
              setResizingAlignment(true);
            }}
            onKeyDown={(event) => {
              const next = event.key === "ArrowLeft" ? alignmentWidth + 20
                : event.key === "ArrowRight" ? alignmentWidth - 20
                  : event.key === "Home" ? SCRIPT_ALIGNMENT_MIN_WIDTH
                    : event.key === "End" ? maxAlignmentWidth()
                      : null;
              if (next === null) return;
              event.preventDefault();
              event.stopPropagation();
              updateAlignmentWidth(next, true);
            }}
          />
        ) : null}

        <aside
          ref={alignmentPaneRef}
          className={"script-alignment-pane" + (drawerOpen ? "" : " is-collapsed") + (resizingDock ? " is-resizing-dock" : "")}
          style={dockTileHeight !== null ? ({ "--script-dock-tile-h": `${dockTileHeight}px` } as CSSProperties) : undefined}
          aria-label="剧本素材对齐"
        >
          {!drawerOpen ? (
            <button type="button" className="script-alignment-reopen" onClick={() => setDrawerOpen(true)}>展开素材对齐</button>
          ) : (
            <>
              <header className="script-alignment-heading">
                <strong>
                  {drawerView === "batch"
                    ? "批量归集"
                    : drawerView === "excluded"
                      ? "已排除素材"
                      : "剧本素材对齐"}
                </strong>
                <button type="button" className="secondary" onClick={() => setDrawerOpen(false)} aria-label="收起剧本素材对齐">收起</button>
              </header>

              <div className="script-alignment-body">
              {drawerView !== "batch" && selectedBlock ? (
                <div className="script-target-anchor" aria-label="当前目标剧本段">
                  <span className={`script-target-badge${isPlaceableScriptBlock(selectedBlock) ? "" : " is-muted"}`}>
                    {isPlaceableScriptBlock(selectedBlock) ? "目标段" : "非可挂段"}
                  </span>
                  <div className="script-target-copy">
                    <strong>{selectedBlock.speaker || (selectedBlock.type === "action" ? "动作" : "剧本段")}</strong>
                    <p title={selectedBlock.raw_text || selectedBlock.text || "—"}>{selectedBlock.raw_text || selectedBlock.text || "—"}</p>
                  </div>
                  <span className="script-target-count">已挂 {selectedMappedTakeIds.length}</span>
                </div>
              ) : null}

              <nav className="script-alignment-tabs" aria-label="剧本素材对齐视图">
                <button type="button" className={drawerView === "pool" ? "is-active" : ""} onClick={() => {
                  setDrawerView("pool");
                  setCheckedGroupIds(new Set());
                  if (!selectedTake || !unmappedTakes.some((t) => t.group_id === selectedTake.group_id)) {
                    const first = unmappedTakes[0] ?? null;
                    setSelectedGroupId(first?.group_id ?? null);
                    setSelectedClipId(first?.angles[0]?.clip_id ?? null);
                  }
                }}>待归集 <strong>{unmappedTakes.length}</strong></button>
                <button type="button" className={drawerView === "segment" ? "is-active" : ""} onClick={() => {
                  setDrawerView("segment");
                  setCheckedGroupIds(new Set());
                  if (!selectedTake || !auditionTakes.some((t) => t.group_id === selectedTake.group_id)) {
                    const first = auditionTakes[0] ?? null;
                    setSelectedGroupId(first?.group_id ?? null);
                    setSelectedClipId(first?.angles[0]?.clip_id ?? null);
                  }
                }}>当前段 <strong>{selectedMappedTakeIds.length + selectedCandidateTakeIds.length}</strong></button>
                <button type="button" className={drawerView === "excluded" ? "is-active" : ""} onClick={() => {
                  setDrawerView("excluded");
                  setCheckedGroupIds(new Set());
                  if (!selectedTake || !excludedTakes.some((t) => t.group_id === selectedTake.group_id)) {
                    const first = excludedTakes[0] ?? null;
                    setSelectedGroupId(first?.group_id ?? null);
                    setSelectedClipId(first?.angles[0]?.clip_id ?? null);
                  }
                }}>已排除 <strong>{excludedTakes.length}</strong></button>
              </nav>

              {drawerView !== "batch" ? (() => {
                const previewTake = activePreviewTake;
                const previewSlate = previewTake ? slateRecordForTake(slateBoard, previewTake) : null;
                const previewExcluded = previewTake ? isTakeExcluded(previewTake) : false;
                const previewMappedHere = Boolean(
                  previewTake
                  && selectedBlock
                  && previewTake.effective_mapping.script_segment_ids.includes(selectedBlock.segment_id),
                );
                const canPlacePreview = Boolean(selectedBlock && isPlaceableScriptBlock(selectedBlock));
                const previewAngle = previewTake?.angles.find((a) => a.clip_id === selectedClipId) ?? previewTake?.angles[0] ?? null;
                const canClearPreview = Boolean(
                  previewTake
                  && previewTake.effective_mapping.source === "human"
                  && !previewTake.effective_mapping.inherited,
                );
                return (
                  <ScriptPreviewDock
                    baseUrl={baseUrl}
                    connection={connection}
                    projectId={project.project_id}
                    take={previewTake}
                    selectedClipId={previewAngle?.clip_id ?? null}
                    playbackFocus={playbackFocus}
                    listIndex={activePreviewIndex}
                    listCount={activeListTakes.length}
                    collapsed={dockCollapsed}
                    onToggleCollapsed={() => setDockCollapsed((v) => !v)}
                    expandedVideo={dockExpandedVideo}
                    onToggleExpandedVideo={() => {
                      updateDockTileHeight(null, true);
                      setDockExpandedVideo((v) => !v);
                    }}
                    autoPlayOnStep={autoPlayOnStep}
                    onToggleAutoPlayOnStep={() => setAutoPlayOnStep((v) => !v)}
                    autoPlayNonce={autoPlayNonce}
                    isSegmentMode={drawerView === "segment"}
                    auditionAutoAdvance={auditionAutoAdvance}
                    onToggleAuditionAutoAdvance={() => setAuditionAutoAdvance((v) => !v)}
                    onAuditionStepNext={() => {
                      if (activeListTakes.length <= 1) return;
                      const nextIdx = (Math.max(0, activePreviewIndex) + 1) % activeListTakes.length;
                      const nextTake = activeListTakes[nextIdx];
                      if (nextTake) selectTake(nextTake, true);
                    }}
                    videoRef={previewVideoRef}
                    playbackControlRef={previewPlaybackRef}
                    isExcluded={previewExcluded}
                    isMappedToSelectedBlock={previewMappedHere}
                    canPlaceOnSelectedBlock={canPlacePreview}
                    placeLabel={previewTake && actionTakes?.has(previewTake.group_id) ? "仅关联当前动作" : "挂到当前段"}
                    canClearPlacement={canClearPreview}
                    saving={writeState === "saving"}
                    displayLabel={previewTake ? poolTakeLabel(previewTake) : ""}
                    slateLinkage={previewTake && previewSlate ? (
                      <ScriptSlateLinkage
                        record={previewSlate}
                        groupId={previewTake.group_id}
                        clipId={previewAngle?.clip_id ?? null}
                        scriptSegmentId={selectedScriptSegmentId}
                        onOpenSlate={onOpenSlate}
                      />
                    ) : null}
                    actionDialogue={previewTake ? actionDialoguePlacement(previewTake, previewAngle?.clip_id ?? null) : null}
                    assignmentDecision={previewTake && selectedBlock && previewMappedHere ? (
                      <ScriptAssignmentDecision
                        baseUrl={baseUrl}
                        projectId={project.project_id}
                        groupId={previewTake.group_id}
                        segmentId={selectedBlock.segment_id}
                        actor={actor}
                        onDecisionChange={refresh}
                      />
                    ) : null}
                    roles={previewTake ? extractTakeRoles(previewTake) : []}
                    clipRoles={previewTake ? (clipId) => rolesForClip(previewTake, clipId) : undefined}
                    scriptCharacters={orderedScriptCharacters}
                    castAlbumRoles={castAlbumRoles}
                    hasAnyProjectIdentities={hasAnyProjectIdentities}
                    identityTaskState={identityTaskState}
                    onConfirmIdentity={confirmTakeIdentity}
                    onAddToCastAlbum={addFaceToCastAlbum}
                    onOpenIdentity={onOpenIdentity}
                    onRunIdentityIndex={() => void runIdentityIndex()}
                    onRefreshIdentities={() => void refresh()}
                    onSelectClip={(clipId) => setSelectedClipId(clipId)}
                    onPrev={() => {
                      if (activeListTakes.length <= 1) return;
                      const prevIdx = activePreviewIndex > 0 ? activePreviewIndex - 1 : activeListTakes.length - 1;
                      const prevTake = activeListTakes[prevIdx];
                      if (prevTake) selectTake(prevTake, true);
                    }}
                    onNext={() => {
                      if (activeListTakes.length <= 1) return;
                      const nextIdx = (Math.max(-1, activePreviewIndex) + 1) % activeListTakes.length;
                      const nextTake = activeListTakes[nextIdx];
                      if (nextTake) selectTake(nextTake, true);
                    }}
                    onPlace={() => { if (previewTake) void placeTakeOnSelectedBlock(previewTake); }}
                    onExclude={() => { if (previewTake) void applyExclusions([previewTake], true, true); }}
                    onRestore={() => { if (previewTake) void applyExclusions([previewTake], false, true); }}
                    onClearPlacement={() => { void clearPlacement(); }}
                    onOpenReview={previewTake && onOpenReview ? () => onOpenReview(previewTake.group_id, previewAngle?.clip_id ?? null, selectedScriptSegmentId) : undefined}
                    onOpenSlate={previewTake && previewSlate && onOpenSlate ? () => onOpenSlate(previewTake.group_id, previewAngle?.clip_id ?? null, selectedScriptSegmentId) : undefined}
                  />
                );
              })() : null}

              {drawerView !== "batch" && !dockCollapsed ? (
                <div
                  className="script-dock-resize-grip"
                  role="separator"
                  aria-label="上下拖动调节看片区与素材列表高度"
                  aria-orientation="horizontal"
                  aria-valuemin={SCRIPT_DOCK_TILE_MIN_HEIGHT}
                  aria-valuemax={SCRIPT_DOCK_TILE_MAX_HEIGHT}
                  aria-valuenow={dockTileHeight ?? (dockExpandedVideo ? 248 : 120)}
                  tabIndex={0}
                  title="上下拖动调节看片区高度，双击恢复默认"
                  onDoubleClick={() => updateDockTileHeight(null, true)}
                  onPointerDown={(event) => {
                    if (event.button !== 0) return;
                    event.preventDefault();
                    event.currentTarget.focus();
                    const pane = alignmentPaneRef.current;
                    const sampleTile = pane?.querySelector<HTMLElement>(".script-dock-tile, .script-dock-single-frame, .script-dock-video");
                    const measured = sampleTile?.getBoundingClientRect().height ?? 0;
                    const baseHeight = measured >= 40 ? measured : (dockTileHeight ?? (dockExpandedVideo ? 248 : 120));
                    const isFourCamGrid = Boolean(pane?.querySelector('.script-dock-multicam-grid[data-cam-count="4"]'));
                    dockResizeStartRef.current = {
                      y: event.clientY,
                      height: baseHeight,
                      factor: isFourCamGrid ? 2 : 1,
                    };
                    setResizingDock(true);
                  }}
                  onKeyDown={(event) => {
                    const current = dockTileHeight ?? (dockExpandedVideo ? 248 : 120);
                    const next = event.key === "ArrowDown" ? current + 18
                      : event.key === "ArrowUp" ? current - 18
                        : event.key === "Home" ? SCRIPT_DOCK_TILE_MIN_HEIGHT
                          : event.key === "End" ? SCRIPT_DOCK_TILE_MAX_HEIGHT
                            : null;
                    if (next === null) return;
                    event.preventDefault();
                    event.stopPropagation();
                    updateDockTileHeight(next, true);
                  }}
                />
              ) : null}

              {drawerView === "pool" || drawerView === "excluded" ? (
                <section className="script-pool-panel" aria-label={drawerView === "excluded" ? "已排除素材" : "待归集素材"}>
                  <div className="script-pool-controls">
                    <input
                      className="script-candidate-search"
                      type="search"
                      value={poolQuery}
                      onChange={(event) => setPoolQuery(event.target.value)}
                      placeholder={drawerView === "excluded" ? "搜索已排除文件名、对白、场记" : "搜索文件名、对白、场记"}
                      aria-label={drawerView === "excluded" ? "搜索已排除素材" : "搜索待归集素材"}
                    />
                    <div className="script-pool-filters">
                      <label className="script-pool-select-all">
                        <input
                          type="checkbox"
                          checked={poolTakes.length > 0 && poolTakes.every((item) => checkedGroupIds.has(item.group_id))}
                          onChange={(event) => {
                            if (event.target.checked) {
                              setCheckedGroupIds(new Set(poolTakes.map((item) => item.group_id)));
                            } else {
                              setCheckedGroupIds(new Set());
                            }
                          }}
                        />
                        <span>全选</span>
                      </label>
                      {drawerView === "pool" && selectedSceneKey && scenePoolCount > 0 ? (
                        <button type="button" className={"script-scene-filter" + (poolSceneOnly ? " is-active" : "")} aria-pressed={poolSceneOnly} onClick={() => setPoolSceneOnly((value) => !value)}>
                          本场记 ({scenePoolCount})
                        </button>
                      ) : null}
                      {drawerView === "pool" && noDialoguePoolCount > 0 ? (
                        <button type="button" className={"script-scene-filter" + (poolFilterNoDialogue ? " is-active" : "")} aria-pressed={poolFilterNoDialogue} onClick={() => setPoolFilterNoDialogue((value) => !value)}>
                          无对白 ({noDialoguePoolCount})
                        </button>
                      ) : null}
                      {drawerView === "pool" && shortPoolCount > 0 ? (
                        <button type="button" className={"script-scene-filter" + (poolFilterShort ? " is-active" : "")} aria-pressed={poolFilterShort} onClick={() => setPoolFilterShort((value) => !value)}>
                          &lt;5s ({shortPoolCount})
                        </button>
                      ) : null}
                      {drawerView === "pool" && suggestedBlockRole ? (
                        <button
                          type="button"
                          className={"script-scene-filter" + (poolRoleFilter === suggestedBlockRole.name ? " is-active" : "")}
                          aria-pressed={poolRoleFilter === suggestedBlockRole.name}
                          onClick={() => setPoolRoleFilter((cur) => (cur === suggestedBlockRole.name ? "" : suggestedBlockRole.name))}
                        >
                          含「{suggestedBlockRole.name}」 ({suggestedBlockRole.count})
                        </button>
                      ) : null}
                      {drawerView === "pool" && recognizedRolesInPool.length > 0 ? (
                        <select
                          className="script-role-select"
                          aria-label="按涉及角色筛选"
                          value={poolRoleFilter}
                          onChange={(event) => setPoolRoleFilter(event.target.value)}
                        >
                          <option value="">全部角色</option>
                          {recognizedRolesInPool.map((item) => (
                            <option key={item.name} value={item.name}>{item.name} ({item.count})</option>
                          ))}
                        </select>
                      ) : null}
                      {drawerView === "pool" && !hasAnyProjectIdentities && model.take_groups.length > 0 ? (
                        identityTaskState === "submitted" ? (
                          <button type="button" className="script-scene-filter" onClick={() => void refresh()}>
                            刷新角色
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="script-scene-filter"
                            disabled={identityTaskState === "submitting"}
                            onClick={() => void runIdentityIndex()}
                          >
                            {identityTaskState === "submitting" ? "识别中…" : "识别镜头角色"}
                          </button>
                        )
                      ) : null}
                    </div>
                  </div>
                  <ScriptPoolVirtualList
                    takes={poolTakes}
                    selectedGroupId={activePreviewTake?.group_id ?? null}
                    checkedGroupIds={checkedGroupIds}
                    isExcludedView={drawerView === "excluded"}
                    canPlaceOnSelectedBlock={Boolean(selectedBlock && isPlaceableScriptBlock(selectedBlock))}
                    saving={writeState === "saving"}
                    labelForTake={poolTakeLabel}
                    rolesForTake={extractTakeRoles}
                    slateRecordForTake={(take) => slateRecordForTake(slateBoard, take)}
                    slateSummaryForRecord={(record) => `${slateCoordinates(record)} · ${slateStatusLabel(record)}${record.note.trim() ? ` · ${record.note.trim()}` : ""}`}
                    onSelect={(take) => selectTake(take, true)}
                    onToggleCheck={handleToggleCheck}
                    onPlace={(take) => void placeTakeOnSelectedBlock(take)}
                    onExclude={(take) => void applyExclusions([take], true, true)}
                    onRestore={(take) => void applyExclusions([take], false, true)}
                    onDragBegin={beginDrag}
                    onDragFinish={() => setDraggingGroupId(null)}
                  />
                </section>
              ) : drawerView === "batch" ? (
                <section className="rough-placement-tool script-batch-panel">
                  <div className="script-batch-header">
                    <strong>按 Take 范围粗归集到集数</strong>
                    <button type="button" className="secondary" onClick={() => setDrawerView("pool")}>返回待归集</button>
                  </div>
                  <div className="rough-placement-copy">
                    <p>例如：1-10 第1集；11-20 第2集。确认前不会写入。</p>
                  </div>
                  <textarea value={roughText} onChange={(event) => { setRoughText(event.target.value); setRoughPreview(null); }} placeholder="1-10 第1集；11-20 第2集" rows={5} />
                  <div className="rough-placement-actions">
                    <button type="button" className="secondary" disabled={writeState === "saving" || !roughText.trim()} onClick={() => void previewRoughPlacement()}>预览</button>
                    <button type="button" disabled={writeState === "saving" || !roughPreview} onClick={() => void applyRoughPlacement()}>确认归集</button>
                  </div>
                  {roughPreview ? <div className="rough-placement-preview">{roughPreview.plans.map((plan, index) => <span key={plan.take_start + "-" + plan.take_end + "-" + index}>{roughPreviewLabel(plan)}</span>)}</div> : null}
                </section>
              ) : (
                <section className="script-segment-context">
                  {selectedBlock ? (
                    <div className="script-current-takes">
                      {auditionTakes.length ? <VirtualTakeList variant="compact" takes={auditionTakes} selectedGroupId={selectedGroupId} onSelect={(take) => selectTake(take, true)} onDragBegin={(groupId) => setDraggingGroupId(groupId)} onDragFinish={() => setDraggingGroupId(null)} detailForTake={(take) => mappingLabel(take)} actionForTake={(take) => actionTakes?.has(take.group_id) || take.effective_mapping.script_segment_ids.includes(selectedBlock.segment_id) ? () => selectTake(take, true) : () => void placeTakeOnSelectedBlock(take)} actionLabelForTake={(take) => actionTakes?.has(take.group_id) ? "核对同拍" : take.effective_mapping.script_segment_ids.includes(selectedBlock.segment_id) ? "预览" : "归集到此段"} /> : <div className="script-alignment-empty">当前段暂无已归集或候选 Take。</div>}
                    </div>
                  ) : <div className="script-alignment-empty">先在剧本正文选择一个可归集剧本段。</div>}
                </section>
              )}
              </div>

              {checkedGroupIds.size > 0 && (drawerView === "pool" || drawerView === "excluded") ? (
                <div className="script-batch-selection-bar" role="region" aria-label="批量操作">
                  <span>已选 <strong>{checkedGroupIds.size}</strong> 条</span>
                  <button type="button" className="secondary" onClick={() => setCheckedGroupIds(new Set())}>取消</button>
                  {drawerView === "excluded" ? (
                    <button
                      type="button"
                      disabled={writeState === "saving"}
                      onClick={() => {
                        const targets = poolTakes.filter((item) => checkedGroupIds.has(item.group_id));
                        void applyExclusions(targets, false, true);
                      }}
                    >
                      批量恢复 ({checkedGroupIds.size})
                    </button>
                  ) : (
                    <>
                      <button
                        type="button"
                        disabled={!selectedBlock || !isPlaceableScriptBlock(selectedBlock) || writeState === "saving"}
                        onClick={() => {
                          const targets = poolTakes.filter((item) => checkedGroupIds.has(item.group_id));
                          void placeTakesBatch(targets);
                        }}
                      >
                        批量挂段
                      </button>
                      <button
                        type="button"
                        className="secondary is-danger-subtle"
                        disabled={writeState === "saving"}
                        onClick={() => {
                          const targets = poolTakes.filter((item) => checkedGroupIds.has(item.group_id));
                          void applyExclusions(targets, true, true);
                        }}
                      >
                        批量排除 ({checkedGroupIds.size})
                      </button>
                    </>
                  )}
                </div>
              ) : null}

              {toast ? (
                <div
                  className={`script-floating-toast is-${toast.tone}${checkedGroupIds.size > 0 ? " above-batch-bar" : ""}`}
                  role={toast.tone === "error" ? "alert" : "status"}
                >
                  <span>{toast.message}</span>
                  {toast.undoLabel && toast.onUndo ? (
                    <button type="button" className="secondary script-toast-undo" onClick={() => { toast.onUndo?.(); }}>
                      {toast.undoLabel}
                    </button>
                  ) : null}
                  <button type="button" className="secondary script-toast-close" onClick={() => setToast(null)} aria-label="关闭提示">×</button>
                </div>
              ) : null}
            </>
          )}
        </aside>
      </div>
    </section>
  );
}
