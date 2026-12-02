import { isTauri } from "@tauri-apps/api/core";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { errorMessage, type ProjectSummary } from "../../api/host";
import { DesktopClient } from "../../api/desktop";
import type { AssistantSelection } from "../../api/production";
import { ProjectTaskClient, canCancelTask, canRetryTask, type ProjectTaskRecord } from "../../api/tasks";
import { SyncTimelineClient } from "../../api/syncTimeline";
import {
  listenXiaoJingVisibilityChanged, readXiaoJingWindowState, syncXiaoJingContext, toggleXiaoJingWindow,
  type XiaoJingContextSnapshot, type XiaoJingMainAction,
} from "../../api/xiaojingWindow";
import { EvidencePreview } from "./EvidencePreview";
import { evidenceLocation, type EvidenceReference } from "./evidenceLocation";
import { canonicalProductionPage, hasRememberedProjectPage, readProjectPage, rememberProjectPage, readSyncSubmissionIssue, rememberSyncSubmissionIssue, type ProductionPage } from "../../app/resumeState";
import { StudioIcon } from "../../components/StudioIcons";
import { AssistantWorkbench } from "../assistant/AssistantWorkbench";
import { diagnosticPage } from "../assistant/assistantPresentation";
import { SemanticSearchPalette } from "../search/SemanticSearchPalette";
import { TimelineWorkbench } from "../editor/TimelineWorkbench";
import { SyncTaskWorkspace } from "../editor/MulticamSyncTimeline";
import { SyncInspectionWorkbench } from "../editor/SyncInspectionWorkbench";
import { SyncDeliveryWorkspace } from "../editor/SyncDeliveryWorkspace";
import { ProjectModuleNavigation, canOpenProductionModule } from "./ProjectModuleNavigation";
import { MaterialWorkspace, type MaterialView } from "../material/MaterialWorkspace";
import type { SlateDraftSession } from "../slate/slateDraftSession";
import "../media/media.css";
import { ReviewWorkspace, type ReviewSession } from "../review/ReviewWorkspace";
import { useShowRoughCutPreference } from "../../app/desktopPreferences";
import { ScriptWorkspace } from "../script/ScriptWorkspace";
import "../script/script-workspace.css";
import type {
  ProductionNavigationIntent,
  ProductionSelectionContext,
  ProductionWorkspace,
} from "./productionNavigation";
import { useMulticamSyncGate } from "./useMulticamSyncGate";
import "./production.css";
import "./assistant-drawer.css";
import "./product-experience.css";
import "./professional-project-workbench.css";
import "./production-workspaces.css";

interface Props {
  baseUrl: string;
  project: ProjectSummary;
  workspaceId?: string;
  slateDraftSession?: SlateDraftSession;
  active?: boolean;
  projectNavigation?: ReactNode;
  pageRequest?: { page: ProductionPage; nonce: number } | null;
  externalXiaoJingAction?: (XiaoJingMainAction & { nonce: number }) | null;
  xiaojingWorkspace?: Pick<XiaoJingContextSnapshot, "workspace_name" | "projects" | "appearance">;
  onXiaoJingError?: (message: string) => void;
  onOpenTeamReview?: () => void;
  onTaskChanged?: () => void;
  onOpenStatus?: () => void;
  onOpenSettings?: () => void;
  onPageChange?: (page: ProductionPage) => void;
  onSyncStatusChange?: (projectId: string, ready: boolean, phase: string) => void;
  showModuleRail?: boolean;
}

type ProductionArea = ProductionWorkspace;

interface AreaPageDefinition {
  page: ProductionPage;
  label: string;
}

interface AreaDefinition {
  label: string;
  defaultPage: ProductionPage;
  pages: AreaPageDefinition[];
}

type ProductionSelectionValues = {
  groupId?: string | null;
  clipId?: string | null;
  mediaId?: string | null;
  recordId?: string | null;
  sourceRange?: ProductionSelectionContext["sourceRange"];
  scriptSegmentId?: string | null;
  timelineClipId?: string | null;
};

const AREAS: Record<ProductionArea, AreaDefinition> = {
  material: {
    label: "素材",
    defaultPage: "slate",
    pages: [
      { page: "slate", label: "场记" },
      { page: "media-library", label: "素材库" },
      { page: "takes", label: "Take" },
      { page: "identity", label: "人物" },
      { page: "media-binding", label: "本机素材" },
    ],
  },
  script: {
    label: "剧本",
    defaultPage: "script",
    pages: [{ page: "script", label: "剧本" }],
  },
  timeline: {
    label: "时间线",
    defaultPage: "timeline",
    pages: [{ page: "timeline", label: "时间线" }],
  },
  review: {
    label: "审阅",
    defaultPage: "watch",
    pages: [{ page: "watch", label: "看片" }],
  },
};

const ALL_PAGES = new Set<ProductionPage>(Object.values(AREAS).flatMap((area) => area.pages.map((item) => item.page)));

function safeProductionPage(page: ProductionPage): ProductionPage {
  const canonical = canonicalProductionPage(page);
  if (canonical === "sync-task" || canonical === "sync-inspect" || canonical === "sync-delivery") return canonical;
  return ALL_PAGES.has(canonical) ? canonical : "slate";
}

function areaForPage(page: ProductionPage): ProductionArea {
  const canonical = safeProductionPage(page);
  if (canonical === "sync-task" || canonical === "sync-inspect" || canonical === "sync-delivery") return "timeline";
  for (const [key, area] of Object.entries(AREAS) as Array<[ProductionArea, AreaDefinition]>) {
    if (area.pages.some((item) => item.page === canonical)) return key;
  }
  return "material";
}

function pageLabel(page: ProductionPage): string {
  const canonical = safeProductionPage(page);
  if (canonical === "sync-task") return "同步任务";
  if (canonical === "sync-inspect") return "同步核对";
  if (canonical === "sync-delivery") return "同步工程交付";
  if (canonical === "identity") return "演员图库";
  if (canonical === "takes") return "素材库 / Take 详情";
  if (canonical === "timeline") return "选片组接";
  for (const area of Object.values(AREAS)) {
    const item = area.pages.find((candidate) => candidate.page === canonical);
    if (item) return item.label;
  }
  return "场记";
}

function materialViewForPage(page: ProductionPage): MaterialView {
  if (page === "media-library") return "library";
  if (page === "takes") return "takes";
  if (page === "identity") return "people";
  if (page === "media-binding") return "repair";
  return "slate";
}

function pageForMaterialView(view: MaterialView): ProductionPage {
  if (view === "library") return "media-library";
  if (view === "takes") return "takes";
  if (view === "people") return "identity";
  if (view === "repair") return "media-binding";
  return "slate";
}

function normalizedContext(
  projectId: string,
  values: ProductionSelectionValues,
): ProductionSelectionContext {
  const groupId = values.groupId?.trim();
  const clipId = values.clipId?.trim();
  const scriptSegmentId = values.scriptSegmentId?.trim();
  const timelineClipId = values.timelineClipId?.trim();
  return {
    projectId,
    ...(groupId ? { groupId } : {}),
    ...(clipId ? { clipId } : {}),
    ...(values.mediaId ? { mediaId: values.mediaId } : {}),
    ...(values.recordId ? { recordId: values.recordId } : {}),
    ...(values.sourceRange ? { sourceRange: values.sourceRange } : {}),
    ...(scriptSegmentId ? { scriptSegmentId } : {}),
    ...(timelineClipId ? { timelineClipId } : {}),
  };
}

function assistantSelectionSummary(selection: AssistantSelection): string {
  const { camera, clip_id, media_id, sync_clip_id, group_id, script_segment_id } = selection;
  return [
    camera ? `${camera} 机位` : (clip_id || media_id || sync_clip_id) && "素材已选",
    group_id && "Take 已选",
    script_segment_id && "剧本段落",
  ].filter(Boolean).join(" · ");
}

function activeBackgroundTaskLabel(task: ProjectTaskRecord): string {
  const done = typeof task.progress?.done === "number" ? task.progress.done : null;
  const total = typeof task.progress?.total === "number" && task.progress.total > 0 ? task.progress.total : null;
  const ratio = done !== null && total !== null ? ` ${done}/${total}` : "";
  switch (task.type) {
    case "align_recordings":
      return "同期录音对轨中";
    case "transcribe":
      return `对白转写${ratio}`;
    case "semantic_index":
      return "索引更新中";
    case "evidence_extract":
      return `画面分析${ratio}`;
    case "identity_index":
      return `演员归类${ratio}`;
    case "incremental_analyze":
    case "prepare_project":
    case "auto_resolve":
      return "剧本整理中";
    default:
      return "后台整理中";
  }
}

export function ProjectWorkbench({
  baseUrl, project, workspaceId = baseUrl, slateDraftSession, active = true, projectNavigation,
  pageRequest = null, externalXiaoJingAction, xiaojingWorkspace, onXiaoJingError,
  onOpenTeamReview, onTaskChanged, onOpenStatus, onOpenSettings, onPageChange, onSyncStatusChange,
  showModuleRail = true,
}: Props) {
  const [showRoughCut] = useShowRoughCutPreference();
  const desktopHud = isTauri();
  const [page, setPage] = useState<ProductionPage>(() => {
    const saved = safeProductionPage(readProjectPage(project.project_id));
    if (project.input_kind === "media-directory") {
      if (!hasRememberedProjectPage(project.project_id)) return "sync-task";
    }
    return saved;
  });
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [assistantWide, setAssistantWide] = useState(false);
  const [selection, setSelection] = useState<ProductionSelectionContext>(() => ({ projectId: project.project_id }));
  const [navigationIntent, setNavigationIntent] = useState<ProductionNavigationIntent | null>(null);
  const [deliveryRequestNonce, setDeliveryRequestNonce] = useState(0);
  const [inspectionStart, setInspectionStart] = useState<"audio">();
  const [returnPage, setReturnPage] = useState<ProductionPage | null>(null);
  const [evidence, setEvidence] = useState<{ selection: ProductionSelectionContext; snippet?: string } | null>(null);
  const [slateFocus, setSlateFocus] = useState<ProductionSelectionContext | null>(null);
  const [takeFilterQuery, setTakeFilterQuery] = useState<{ text: string; key: number } | null>(null);
  const [bgTaskNonce, setBgTaskNonce] = useState(0);
  const [activeBackgroundTask, setActiveBackgroundTask] = useState<ProjectTaskRecord | null>(null);
  const [alignBusy, setAlignBusy] = useState(false);
  const [dismissedAttemptId, setDismissedAttemptId] = useState("");
  const prevBgTaskTypeRef = useRef<string>("");
  const bgTaskClient = useMemo(() => new ProjectTaskClient(baseUrl), [baseUrl]);
  const [slateVisited, setSlateVisited] = useState(false);
  const [command, setCommand] = useState<"start" | "cancel" | "">("");
  const [commandError, setCommandError] = useState("");
  const [submissionIssue, setSubmissionIssue] = useState(() => readSyncSubmissionIssue(workspaceId, project.project_id));
  const commanding = useRef(false);
  const assistantToggle = useRef<HTMLButtonElement>(null);
  const assistantDraft = useMemo(() => ({ text: "", includeSelection: false }), [baseUrl, project.project_id]);
  const reviewSession = useMemo<ReviewSession>(() => ({}), [baseUrl, project.project_id]);
  const navigationNonce = useRef(0);
  const handledPageRequest = useRef<number | undefined>(undefined);
  const handledXiaoJingAction = useRef<number | undefined>(undefined);
  const scheduleContextSync = useRef<(() => void) | null>(null);
  const { syncTimeline, snapshot, readError, refreshSyncTimeline } = useMulticamSyncGate(baseUrl, project.project_id, project.input_kind);

  useEffect(() => {
    const shouldCheckTasks = bgTaskNonce > 0
      || (project.input_kind === "media-directory" && (syncTimeline.phase === "completed" || syncTimeline.phase === "running"));
    if (!active || !shouldCheckTasks) {
      setActiveBackgroundTask(null);
      return;
    }
    let cancelled = false;
    let timer: ReturnType<typeof globalThis.setTimeout> | null = null;
    const poll = () => {
      void bgTaskClient.list(project.project_id).then((tasks) => {
        if (cancelled) return;
        const running = tasks.find((row) => canCancelTask(row) && row.type !== "multicam_sync") ?? null;
        const prevType = prevBgTaskTypeRef.current;
        prevBgTaskTypeRef.current = running?.type ?? "";
        setActiveBackgroundTask(running);
        if (prevType === "align_recordings" && running?.type !== "align_recordings") {
          void refreshSyncTimeline();
        }
        if (running) {
          timer = globalThis.setTimeout(poll, 3000);
        }
      }).catch(() => undefined);
    };
    poll();
    return () => {
      cancelled = true;
      if (timer !== null) globalThis.clearTimeout(timer);
    };
  }, [active, bgTaskClient, bgTaskNonce, project.input_kind, project.project_id, syncTimeline.phase]);
  const master = syncTimeline.ready ? syncTimeline : snapshot?.timeline ?? syncTimeline;
  const syncBlocked = project.input_kind === "media-directory" && !master.ready;
  const visiblePage = syncBlocked
    && !["sync-task", "media-library", "media-binding", "identity"].includes(page) ? "sync-task" : page;

  const area = areaForPage(visiblePage);
  const currentSelection = selection.projectId === project.project_id ? selection : { projectId: project.project_id };
  const pageFocus = useMemo<{ current: AssistantSelection | null }>(() => ({ current: null }), [project.project_id, visiblePage]);
  const [focusSummary, setFocusSummary] = useState<{ pageFocus: typeof pageFocus; label: string } | null>(null);
  const inspectSelection = useCallback((next: AssistantSelection) => {
    const label = assistantSelectionSummary(next);
    if (!pageFocus.current || assistantSelectionSummary(pageFocus.current) !== label) setFocusSummary({ pageFocus, label });
    pageFocus.current = next;
    scheduleContextSync.current?.();
  }, [pageFocus]);
  const selectionContext = useMemo<AssistantSelection>(() => ({
    group_id: currentSelection.groupId, clip_id: currentSelection.clipId,
    media_id: currentSelection.mediaId, script_segment_id: currentSelection.scriptSegmentId,
  }), [currentSelection.groupId, currentSelection.clipId, currentSelection.mediaId, currentSelection.scriptSegmentId]);
  const selectionSummary = focusSummary?.pageFocus === pageFocus
    ? focusSummary.label : assistantSelectionSummary(selectionContext);
  const currentIntent = navigationIntent?.projectId === project.project_id ? navigationIntent : null;

  const updateSelection = useCallback((values: ProductionSelectionValues): void => {
    setSelection((previous) => {
      const next = normalizedContext(project.project_id, {
        groupId: values.groupId,
        clipId: values.clipId,
        mediaId: values.mediaId !== undefined ? values.mediaId : previous.mediaId,
        recordId: values.recordId !== undefined ? values.recordId : previous.recordId,
        sourceRange: values.sourceRange !== undefined ? values.sourceRange : previous.sourceRange,
        scriptSegmentId: values.scriptSegmentId !== undefined ? values.scriptSegmentId : previous.scriptSegmentId,
        timelineClipId: values.timelineClipId !== undefined ? values.timelineClipId : previous.timelineClipId,
      });
      if (
        previous.projectId === next.projectId
        && previous.groupId === next.groupId
        && previous.clipId === next.clipId
        && previous.mediaId === next.mediaId
        && previous.recordId === next.recordId
        && previous.sourceRange === next.sourceRange
        && previous.scriptSegmentId === next.scriptSegmentId
        && previous.timelineClipId === next.timelineClipId
      ) {
        return previous;
      }
      return next;
    });
  }, [project.project_id]);

  const selectReviewTake = useCallback((groupId: string | null, clipId: string | null) => {
    updateSelection({ groupId, clipId, scriptSegmentId: currentSelection.scriptSegmentId });
  }, [currentSelection.scriptSegmentId, updateSelection]);

  const selectSlateRecord = useCallback((value: ProductionSelectionContext) => {
    setSelection((previous) => ({ ...value,
      sourceRange: value.sourceRange ?? (previous.recordId === value.recordId && previous.clipId === value.clipId
        && previous.mediaId === value.mediaId ? previous.sourceRange : undefined),
      scriptSegmentId: previous.groupId === value.groupId ? previous.scriptSegmentId : undefined,
    }));
  }, []);

  function openEvidence(reference: EvidenceReference) {
    setEvidence({ selection: { ...evidenceLocation(project.project_id, reference), returnPage: visiblePage }, snippet: reference.snippet });
  }

  function closeAssistant() {
    setAssistantOpen(false);
    assistantToggle.current?.focus();
  }

  const toggleAssistant = useCallback(() => {
    if (desktopHud) {
      void toggleXiaoJingWindow().catch((error) => onXiaoJingError?.(`无法切换小镜窗口：${errorMessage(error)}`));
      return;
    }
    setAssistantOpen((value) => !value);
    if (assistantOpen) assistantToggle.current?.focus();
  }, [assistantOpen, desktopHud, onXiaoJingError]);

  function nextIntent(
    workspace: ProductionWorkspace,
    context: ProductionSelectionContext = currentSelection,
  ): ProductionNavigationIntent {
    navigationNonce.current += 1;
    return {
      ...context,
      projectId: project.project_id,
      workspace,
      nonce: navigationNonce.current,
    };
  }

  function navigate(next: ProductionPage, initialInspector?: "audio"): void {
    if (next.startsWith("sync-") && project.input_kind !== "media-directory") {
      setPage("slate");
      return;
    }
    if (syncBlocked && !["sync-task", "media-library", "media-binding"].includes(next)) return;
    if (next === "delivery") {
      setDeliveryRequestNonce((value) => value + 1);
      setPage("timeline");
      return;
    }
    if (next === "media-binding" && visiblePage !== "media-binding") setReturnPage(visiblePage);
    if (next === "sync-inspect") setInspectionStart(initialInspector);
    setPage(safeProductionPage(next));
  }

  function switchArea(next: ProductionArea, target?: ProductionPage): void {
    if (syncBlocked && next !== "timeline" && next !== "material") return;
    if (next !== area && (next !== "review" || !reviewSession.snapshot?.monitor)) {
      const position = visiblePage === "watch" ? reviewSession.currentLocation?.() : undefined;
      const context = position ? { ...currentSelection, ...position } : currentSelection;
      if (position) setSelection(context);
      setNavigationIntent(nextIntent(next, context));
    }
    navigate(target ?? (syncBlocked && next === "material" ? "media-library" : AREAS[next].defaultPage));
  }

  async function changeSyncTask(action: "start" | "cancel", restart = false): Promise<void> {
    if (commanding.current || readError) return;
    const projectId = project.project_id;
    const task = syncTimeline.task;
    if (action === "start" && syncTimeline.phase === "running") return;
    if (restart && master.ready && !globalThis.confirm("要在草稿区重新计算全部视频同步吗？完成后才会替换当前母版，中途取消不影响现有同步与交付。")) return;
    commanding.current = true;
    setCommand(action);
    setCommandError("");
    try {
      const tasks = new ProjectTaskClient(baseUrl);
      if (action === "cancel" && task) {
        await tasks.cancel(projectId, task.task_id);
      } else if (action === "start") {
        setPage("sync-task");
        const latest = task && canRetryTask(task) ? (await tasks.list(projectId)).find((row) => row.task_id === task.task_id) : null;
        if (latest?.type === "multicam_sync" && canRetryTask(latest)) await tasks.retry(projectId, latest);
        else await new DesktopClient(baseUrl).multicamSync(projectId);
        rememberSyncSubmissionIssue(workspaceId, projectId, "");
        setSubmissionIssue("");
      }
      onTaskChanged?.();
    } catch (error) {
      setCommandError(errorMessage(error));
    } finally {
      await refreshSyncTimeline();
      commanding.current = false;
      setCommand("");
    }
  }

  async function rebaseSyncOffsets(): Promise<void> {
    if (commanding.current || !syncTimeline.stale_offset_revision) return;
    commanding.current = true;
    setCommandError("");
    try {
      await new SyncTimelineClient(baseUrl).rebaseOffsets(project.project_id, syncTimeline.stale_offset_revision);
      await refreshSyncTimeline();
    } catch (error) {
      setCommandError(errorMessage(error));
    } finally {
      commanding.current = false;
    }
  }

  function runMulticamSync(): void { void changeSyncTask("start", master.ready); }

  const aligningRecordings = alignBusy || activeBackgroundTask?.type === "align_recordings";

  async function runRecordingAlignment(): Promise<void> {
    if (aligningRecordings || readError || !master.ready) return;
    setAlignBusy(true);
    setCommandError("");
    try {
      await bgTaskClient.submit(project.project_id, {
        type: "align_recordings",
        idempotencyKey: `desktop:align-recordings:${Date.now()}`,
        actor: "desktop",
      });
      setBgTaskNonce((n) => n + 1);
      onTaskChanged?.();
    } catch (error) {
      setCommandError(errorMessage(error));
    } finally {
      setAlignBusy(false);
    }
  }

  function focusTake(
    groupId: string,
    destination: ProductionWorkspace,
    clipId?: string | null,
    scriptSegmentId?: string | null,
    location = currentSelection,
  ): void {
    const value = groupId.trim();
    if (!value) return;
    const target = destination === "material" ? "takes" : destination === "script" ? "script" : destination === "review" ? "watch" : "timeline";
    if (syncBlocked) return;
    const sameTake = location.groupId === value;
    const sameClip = sameTake && (!clipId || location.clipId === clipId);
    const context = normalizedContext(project.project_id, {
      groupId: value,
      clipId: clipId ?? (sameTake ? location.clipId : undefined),
      scriptSegmentId: scriptSegmentId ?? (currentSelection.groupId === value ? currentSelection.scriptSegmentId : undefined),
      mediaId: sameClip ? location.mediaId : undefined,
      recordId: sameTake ? location.recordId : undefined,
      sourceRange: sameClip ? location.sourceRange : undefined,
    });
    if (target !== visiblePage) setReturnPage(visiblePage);
    setSelection(context);
    setNavigationIntent(nextIntent(destination, context));
    navigate(target);
  }

  function openReviewWithoutSelection(): void {
    const context = { projectId: project.project_id };
    setSelection(context);
    setNavigationIntent(nextIntent("review", context));
    navigate("watch");
  }

  useEffect(() => {
    if (selection.projectId !== project.project_id) {
      setSelection({ projectId: project.project_id });
      setNavigationIntent(null);
    }
  }, [project.project_id, selection.projectId]);

  useEffect(() => {
    rememberProjectPage(project.project_id, page);
  }, [page, project.project_id]);

  useEffect(() => {
    if (active) onPageChange?.(visiblePage);
  }, [active, onPageChange, visiblePage]);

  useEffect(() => {
    onSyncStatusChange?.(project.project_id, master.ready, syncTimeline.phase);
  }, [master.ready, onSyncStatusChange, project.project_id, syncTimeline.phase]);

  useEffect(() => {
    if (visiblePage === "slate") setSlateVisited(true);
  }, [visiblePage]);

  useEffect(() => {
    if (!syncTimeline.task?.task_id || !submissionIssue) return;
    rememberSyncSubmissionIssue(workspaceId, project.project_id, "");
    setSubmissionIssue("");
  }, [workspaceId, project.project_id, syncTimeline.task?.task_id, submissionIssue]);

  useEffect(() => {
    if (!active || !pageRequest || handledPageRequest.current === pageRequest.nonce) return;
    if (syncTimeline.phase === "loading" && !["sync-task", "media-library", "media-binding"].includes(pageRequest.page)) return;
    handledPageRequest.current = pageRequest.nonce;
    navigate(pageRequest.page);
  }, [active, pageRequest?.nonce, syncTimeline.phase]);

  useEffect(() => {
    if (!desktopHud || !active || !externalXiaoJingAction || handledXiaoJingAction.current === externalXiaoJingAction.nonce) return;
    const action = externalXiaoJingAction;
    if (action.project_id && action.project_id !== project.project_id) return;
    const diagnostic = action.kind === "open_diagnostic" ? diagnosticPage(action.page) : undefined;
    if (syncTimeline.phase === "loading" && (action.kind === "focus_take" || diagnostic === "sync-delivery")) return;
    handledXiaoJingAction.current = action.nonce;
    if (diagnostic) navigate(diagnostic);
    if (action.kind === "focus_take" && action.group_id) {
      if (syncBlocked) {
        onXiaoJingError?.("同步完成后可在主窗口定位 Take。");
        return;
      }
      const destination = action.destination === "script" || action.destination === "review" || action.destination === "timeline"
        ? action.destination : "material";
      focusTake(action.group_id, destination, action.clip_id);
    }
  }, [active, desktopHud, externalXiaoJingAction, project.project_id, syncBlocked, syncTimeline.phase]);

  useEffect(() => {
    if (!active || !desktopHud) return;
    let sent = "";
    let timer: number | undefined;
    function publish() {
      timer = undefined;
      const contextSelection = pageFocus.current ?? selectionContext;
      const serialized = JSON.stringify(contextSelection);
      if (serialized === sent) return;
      sent = serialized;
      void syncXiaoJingContext({
        base_url: baseUrl,
        workspace_id: workspaceId,
        workspace_name: xiaojingWorkspace?.workspace_name ?? "",
        projects: xiaojingWorkspace?.projects ?? [{ project_id: project.project_id, name: project.name, input_kind: project.input_kind }],
        project_id: project.project_id,
        project_name: project.name,
        current_page: visiblePage,
        selection: contextSelection,
        selection_summary: assistantSelectionSummary(contextSelection),
        appearance: xiaojingWorkspace?.appearance ?? "system",
      }).catch((error) => console.error("无法同步小镜上下文", error));
    }
    publish();
    // Sample the latest monitor position without invoking IPC on every
    // playback frame or introducing a React render for each playhead update.
    scheduleContextSync.current = () => { timer ??= window.setTimeout(publish, 100); };
    return () => {
      scheduleContextSync.current = null;
      window.clearTimeout(timer);
    };
  }, [active, baseUrl, desktopHud, pageFocus, project, selectionContext, visiblePage, workspaceId, xiaojingWorkspace]);

  useEffect(() => {
    if (!active || !desktopHud) return;
    let current = true;
    let receivedVisibility = false;
    let stop: (() => void) | undefined;
    void listenXiaoJingVisibilityChanged((visible) => {
      if (!current) return;
      receivedVisibility = true;
      setAssistantOpen(visible);
    }).then((unlisten) => {
      if (current) stop = unlisten;
      else unlisten();
    }).catch((error) => console.error("无法监听小镜窗口状态", error)).then(async () => {
      if (!current) return;
      const state = await readXiaoJingWindowState();
      if (current && !receivedVisibility) setAssistantOpen(state.visible);
    }).catch((error) => console.error("无法读取小镜窗口状态", error));
    return () => { current = false; stop?.(); };
  }, [active, desktopHud]);

  useEffect(() => {
    if (!active || desktopHud) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.repeat) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "j") {
        event.preventDefault();
        toggleAssistant();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [active, desktopHud, toggleAssistant]);

  const assistantVisible = active && assistantOpen;
  const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘J" : "Ctrl+J";

  return (
    <section
      className={`project-production-workbench professional-project-workbench${!desktopHud && assistantVisible ? " has-assistant-drawer" : ""}${!desktopHud && assistantVisible && assistantWide ? " has-assistant-wide" : ""}`}
      data-sync-read-error={Boolean(readError || (!syncTimeline.ready && snapshot)) || undefined}
      aria-label={`项目工作台：${project.name || project.project_id}`}
    >
      <header className="professional-project-toolbar" data-tauri-drag-region>
        <div className="professional-project-identity" data-tauri-drag-region>
          {projectNavigation ?? <strong>{project.name || project.project_id}</strong>}
          {visiblePage.startsWith("sync-") ? (
            <nav className="workbench-subbar sync-workbench-subbar" aria-label="同步工作区" data-tauri-drag-region="no-drag">
              {(!master.ready || syncTimeline.phase === "running" || visiblePage === "sync-task") ? (
                <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "sync-task" ? "page" : undefined} onClick={() => navigate("sync-task")}>同步任务</button>
              ) : null}
              <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "sync-inspect" ? "page" : undefined} disabled={!master.ready} title={master.ready ? "听看核对与漂移修正" : "同步完成后开放核对"} onClick={() => navigate("sync-inspect")}>同步核对</button>
              <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "sync-delivery" ? "page" : undefined} disabled={!master.ready} title={master.ready ? "导出多轨同步母版与 NLE 工程" : "同步完成后开放导出"} onClick={() => navigate("sync-delivery")}>导出工程</button>
            </nav>
          ) : ["media-library", "takes", "media-binding"].includes(visiblePage) ? (
            <nav className="workbench-subbar material-workbench-subbar" aria-label="素材工作区" data-tauri-drag-region="no-drag">
              {visiblePage === "media-binding" ? <>
                <button type="button" className="workbench-subbar-link" onClick={() => navigate("media-library")}>← 返回素材库</button>
                <span className="professional-project-context-subtitle" aria-live="polite">换盘重连</span>
              </> : <>
                <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "media-library" ? "page" : undefined} onClick={() => navigate("media-library")}>素材库</button>
                <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "takes" ? "page" : undefined} disabled={!master.ready} title={master.ready ? "按台词、场记与机位筛选全部 Take" : "同步完成后开放 Take 镜次"} onClick={() => navigate("takes")}>Take 镜次</button>
              </>}
            </nav>
          ) : visiblePage === "watch" || visiblePage === "timeline" ? (
            <nav className="workbench-subbar review-workbench-subbar" aria-label="审阅工作区" data-tauri-drag-region="no-drag">
              <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "watch" ? "page" : undefined} onClick={() => navigate("watch")}>看片审阅</button>
              {showRoughCut || visiblePage === "timeline" ? <button type="button" className="workbench-subbar-link" aria-current={visiblePage === "timeline" ? "page" : undefined} onClick={() => navigate("timeline")}>粗剪组接</button> : null}
              {onOpenTeamReview ? <button type="button" className="workbench-subbar-link" onClick={onOpenTeamReview}>局域网共享</button> : null}
            </nav>
          ) : (
            <span className="professional-project-context-subtitle" aria-live="polite">{pageLabel(visiblePage)}</span>
          )}
          {returnPage && returnPage !== visiblePage && visiblePage !== "media-binding" && !(returnPage === "media-library" && visiblePage === "takes") && !syncBlocked && <button type="button" className="secondary"
            data-tauri-drag-region="no-drag"
            onClick={() => { navigate(returnPage); setReturnPage(null); }}>返回{pageLabel(returnPage)}</button>}
        </div>
        <div className="professional-project-tools" data-tauri-drag-region>
          <span data-tauri-drag-region="no-drag">
            <SemanticSearchPalette
              active={active}
              baseUrl={baseUrl}
              projectId={project.project_id}
              onOpenEvidence={openEvidence}
              onFocusTake={syncBlocked ? undefined : (groupId, clipId) => focusTake(groupId, "material", clipId)}
              onFilterTakes={syncBlocked ? undefined : (text) => {
                setTakeFilterQuery({ text, key: Date.now() });
                setReturnPage(visiblePage);
                navigate("takes");
              }}
              onTaskSubmitted={() => {
                setBgTaskNonce((n) => n + 1);
                onTaskChanged?.();
              }}
            />
          </span>
          <button type="button" ref={assistantToggle} className={`professional-assistant-toggle${assistantOpen ? " is-active" : ""}`} aria-expanded={assistantOpen}
            aria-keyshortcuts="Meta+J Control+J" data-tauri-drag-region="no-drag" onClick={toggleAssistant}>
            <StudioIcon name="sparkle" size={13.5} />
            <span>小镜</span>
            <kbd aria-hidden="true">{shortcut}</kbd>
          </button>
          {(syncTimeline.phase === "running" || activeBackgroundTask || readError || commandError) ? (
            <button
              type="button"
              data-tauri-drag-region="no-drag"
              className={`professional-task-indicator${readError || commandError ? " is-error" : ""}`}
              role="status"
              title="查看后台任务进度与管理"
              onClick={() => {
                if (onOpenStatus) onOpenStatus();
                else navigate("sync-task");
              }}
            >
              <span className="professional-task-indicator-dot" aria-hidden="true" />
              {readError || commandError
                ? "任务需处理"
                : syncTimeline.phase === "running"
                  ? "同步中"
                  : activeBackgroundTask
                    ? activeBackgroundTaskLabel(activeBackgroundTask)
                    : "运行中"}
            </button>
          ) : null}
        </div>
      </header>

      {(readError || (!syncTimeline.ready && snapshot)) && <div className="production-connection-notice" role={readError ? "alert" : "status"}>
        <span>{readError ? "同步状态读取失败。" : "本次同步尚未产生可核对的母版。"}
          {snapshot ? ` 正在显示 ${new Date(snapshot.readAt).toLocaleString()} 确认的母版。` : ` ${readError}`}</span>
        <button type="button" className="secondary" onClick={() => void refreshSyncTimeline()}>重新读取</button>
      </div>}
      {!readError && syncTimeline.ready && syncTimeline.latest_attempt && syncTimeline.latest_attempt.task_id !== dismissedAttemptId ? (
        <div className="production-connection-notice" role="status">
          <span>
            {syncTimeline.latest_attempt.status === "cancelled"
              ? "上次重算已取消，当前继续使用已确认的同步母版。"
              : syncTimeline.latest_attempt.status === "interrupted"
                ? "上次后台对轨被中断，当前视频同步母版未受影响。"
                : "上次后台重算未完成，当前继续使用已确认的同步母版。"}
          </span>
          <button type="button" className="secondary" onClick={() => setDismissedAttemptId(syncTimeline.latest_attempt?.task_id ?? "")}>知道了</button>
        </div>
      ) : null}
      <div className={`project-production-layout${showModuleRail ? "" : " without-module-rail"}`}>
        {showModuleRail ? <nav className="project-module-rail" aria-label="制作区域">
          <ProjectModuleNavigation inputKind={project.input_kind}
            selected={visiblePage} syncReady={master.ready} syncPhase={syncTimeline.phase}
            onNavigate={(target) => {
              if (canOpenProductionModule(target, project.input_kind, master.ready)) {
                switchArea(areaForPage(target), target);
              }
            }} />
          <div className="project-module-system" aria-label="系统工具">
            {onOpenStatus ? <button type="button" className="project-module-system-link" data-tauri-drag-region="no-drag" title="状态中心" onClick={onOpenStatus}>
              <StudioIcon name="activity" size={16} /><span>状态</span>
            </button> : null}
            {onOpenSettings ? <button type="button" className="project-module-system-link" data-tauri-drag-region="no-drag" title="设置" onClick={onOpenSettings}>
              <StudioIcon name="settings" size={16} /><span>设置</span>
            </button> : null}
          </div>
        </nav> : null}
      <div className="project-workbench-canvas">
        <div className="project-workbench-main owns-chrome">
          {active && visiblePage === "sync-task" ? (
            <SyncTaskWorkspace syncTimeline={syncTimeline} baseUrl={baseUrl} command={command}
              submissionError={commandError || submissionIssue}
              onMulticamSync={() => void changeSyncTask("start")}
              onRestart={runMulticamSync}
              onRebaseOffsets={() => void rebaseSyncOffsets()}
              onCancel={() => void changeSyncTask("cancel")}
              onRepair={() => navigate("media-binding")} onOpenStatus={onOpenStatus}
              onOpenDelivery={() => navigate("sync-delivery")}
              onOpenTakes={master.ready ? () => navigate("takes") : undefined}
              onTaskSubmitted={() => {
                setBgTaskNonce((n) => n + 1);
                onTaskChanged?.();
              }}
              onInspect={master.ready ? () => navigate("sync-inspect") : undefined} />
          ) : null}
          {active && visiblePage === "sync-inspect" && master.ready ? (
            <SyncInspectionWorkbench syncTimeline={master} baseUrl={baseUrl} onInspectSelection={inspectSelection}
              initialInspector={inspectionStart}
              onMulticamSync={runMulticamSync}
              onAlignRecordings={() => void runRecordingAlignment()}
              aligningRecordings={aligningRecordings}
              onOpenTakes={master.ready ? () => navigate("takes") : undefined}
              onTaskSubmitted={() => {
                setBgTaskNonce((n) => n + 1);
                onTaskChanged?.();
              }}
              showDelivery={false}
              onTimelineUpdated={() => void refreshSyncTimeline()}
              onRepair={() => navigate("media-binding")}
              onOpenDelivery={() => navigate("sync-delivery")}
              onOpenSyncTask={() => navigate("sync-task")} />
          ) : null}
          {active && visiblePage === "sync-delivery" && master.ready ? (
            <SyncDeliveryWorkspace baseUrl={baseUrl} syncTimeline={master} canGenerate={syncTimeline.ready && !readError} onRepair={() => navigate("media-binding")}
              onAlignRecordings={() => void runRecordingAlignment()}
              aligningRecordings={aligningRecordings}
              onTaskSubmitted={() => {
                setBgTaskNonce((n) => n + 1);
                onTaskChanged?.();
              }}
              onInspect={syncTimeline.ready && master.recordings ? () => navigate("sync-inspect", "audio") : undefined}
              onSyncTask={() => navigate("sync-task")} />
          ) : null}

          {((active && area === "material") || slateVisited) ? (
            <MaterialWorkspace
              baseUrl={baseUrl}
              project={project}
              slateDraftSession={slateDraftSession}
              active={active && area === "material"}
              keepSlate={slateVisited}
              showViewNavigation={false}
              view={materialViewForPage(visiblePage)}
              canOpenTakes={!syncBlocked}
              slateFocus={slateFocus}
              onOpenEvidence={openEvidence}
              onSlateSelection={selectSlateRecord}
              onOpenSlateTake={(destination, location) => {
                if (location.groupId) focusTake(location.groupId, destination, location.clipId, undefined, location);
              }}
              repairReturnLabel={returnPage && returnPage !== "media-binding" ? `返回${pageLabel(returnPage)}` : undefined}
              onReturnFromRepair={returnPage && returnPage !== "media-binding" ? () => {
                navigate(returnPage);
                setReturnPage(null);
              } : undefined}
              onInspectSelection={inspectSelection}
              initialGroupId={currentSelection.groupId ?? null}
              initialClipId={currentSelection.clipId ?? null}
              initialTakeQuery={takeFilterQuery}
              playbackFocus={currentSelection}
              onSelectionChange={(groupId, clipId) => updateSelection({ groupId, clipId })}
              onViewChange={(view, groupId) => {
                if (groupId?.trim()) updateSelection({ groupId });
                if (view === "takes") setReturnPage(visiblePage);
                navigate(pageForMaterialView(view));
              }}
              onOpenScript={(groupId, clipId) => focusTake(groupId, "script", clipId)}
              onOpenReview={(groupId, clipId) => groupId ? focusTake(groupId, "review", clipId) : openReviewWithoutSelection()}
              onOpenTimeline={(groupId, clipId) => focusTake(groupId, "timeline", clipId)}
            />
          ) : null}

          {active && visiblePage === "script" ? (
            <ScriptWorkspace
              baseUrl={baseUrl}
              project={project}
              initialGroupId={currentSelection.groupId ?? null}
              initialClipId={currentSelection.clipId ?? null}
              initialScriptSegmentId={currentSelection.scriptSegmentId ?? null}
              playbackFocus={currentSelection}
              focusIntent={currentIntent?.workspace === "script" ? currentIntent : null}
              onSelectionChange={(groupId, clipId, scriptSegmentId) => updateSelection({ groupId, clipId, scriptSegmentId })}
              onOpenMaterial={(groupId, clipId) => focusTake(groupId, "material", clipId, currentSelection.scriptSegmentId)}
              onOpenIdentity={() => navigate("identity")}
              onOpenSlate={(groupId, clipId, scriptSegmentId) => {
                focusTake(groupId, "material", clipId, scriptSegmentId);
                setSlateFocus({
                  projectId: project.project_id,
                  groupId,
                  clipId: clipId ?? undefined,
                  scriptSegmentId: scriptSegmentId ?? undefined,
                });
                navigate("slate");
              }}
              onOpenReview={(groupId, clipId, scriptSegmentId) => focusTake(groupId, "review", clipId, scriptSegmentId)}
              onOpenTimeline={(groupId, clipId, scriptSegmentId) => focusTake(groupId, "timeline", clipId, scriptSegmentId)}
            />
          ) : null}

          {active && visiblePage === "timeline" ? (
            <TimelineWorkbench
              baseUrl={baseUrl}
              projectId={project.project_id}
              syncTimeline={master}
              initialAssemblyExpanded={project.input_kind === "media-directory"}
              onMulticamSync={runMulticamSync}
              focusIntent={currentIntent?.workspace === "timeline" ? currentIntent : null}
              deliveryRequestNonce={deliveryRequestNonce}
              onSelectionChange={(groupId, clipId, timelineClipId) => updateSelection({ groupId, clipId, timelineClipId, scriptSegmentId: currentSelection.scriptSegmentId })}
              onOpenRepair={() => navigate("media-binding")}
            />
          ) : null}

          {active && visiblePage === "watch" ? (
            <ReviewWorkspace
              key={project.project_id}
              baseUrl={baseUrl}
              project={project}
              syncTimeline={master}
              session={reviewSession}
              initialGroupId={currentSelection.groupId ?? null}
              initialClipId={currentSelection.clipId ?? null}
              playbackFocus={currentSelection}
              focusIntent={currentIntent?.workspace === "review" ? currentIntent : null}
              onSelectionChange={selectReviewTake}
              onOpenSlate={(groupId, clipId, recordId) => {
                const previous = reviewSession.currentLocation?.();
                const sameClip = previous?.groupId === groupId && (!clipId || previous.clipId === clipId);
                const location = normalizedContext(project.project_id, { ...(sameClip ? previous : undefined), groupId,
                  clipId: clipId ?? (sameClip ? previous?.clipId : undefined), recordId });
                setSelection(location);
                setSlateFocus(location);
                setReturnPage("watch");
                navigate("slate");
              }}
              onOpenMaterial={(groupId, clipId, location) => focusTake(groupId, "material", clipId, currentSelection.scriptSegmentId, location)}
              onOpenScript={(groupId, clipId, location) => focusTake(groupId, "script", clipId, location?.scriptSegmentId, location)}
              onOpenTimeline={(groupId, clipId, location) => focusTake(groupId, "timeline", clipId, currentSelection.scriptSegmentId, location)}
              onOpenRepair={() => navigate("media-binding")}
              onOpenEvidence={openEvidence}
              showRoughCut={showRoughCut}
            />
          ) : null}
        </div>

        {!desktopHud && assistantVisible ? (
          <aside className="assistant-context-drawer" {...(assistantWide && { className: "assistant-context-drawer is-wide" })}
            aria-label="小镜上下文助手" onKeyDown={(event) => {
            if (event.key === "Escape" && !event.nativeEvent.isComposing) { event.stopPropagation(); closeAssistant(); }
          }}>
            <div className="assistant-drawer-heading">
              <div><strong>小镜</strong><span>{pageLabel(visiblePage)}</span></div>
              <div className="assistant-drawer-tools">
                <button type="button" className="secondary" aria-pressed={assistantWide}
                  onClick={() => setAssistantWide((value) => !value)}>{assistantWide ? "标准" : "加宽"}</button>
                <button type="button" className="secondary" onClick={closeAssistant} aria-label="关闭小镜">关闭</button>
              </div>
            </div>
            <AssistantWorkbench
              baseUrl={baseUrl}
              projectId={project.project_id}
              active={assistantVisible}
              currentPage={visiblePage}
              selectionSummary={selectionSummary}
              draft={assistantDraft}
              readContext={(includeSelection) => ({
                project_id: project.project_id,
                page: visiblePage,
                ...(includeSelection ? (pageFocus.current ?? selectionContext) : {}),
              })}
              onOpenEvidence={openEvidence}
              onOpenDiagnostic={(target) => { closeAssistant(); navigate(target); }}
              onOpenSettings={onOpenSettings}
              onOpenStatus={onOpenStatus}
              onTaskSubmitted={onTaskChanged}
              onFocusTake={syncBlocked ? undefined : (groupId, destination, clipId) => {
                closeAssistant();
                focusTake(groupId, destination ?? "material", clipId);
              }}
            />
          </aside>
        ) : null}
      </div>
      </div>
      {active && evidence && <EvidencePreview baseUrl={baseUrl} selection={evidence.selection} snippet={evidence.snippet}
        onClose={() => setEvidence(null)}
        onRepair={() => { setEvidence(null); navigate("media-binding"); }}
        onOpenTake={evidence.selection.groupId && !syncBlocked ? () => {
          const location = evidence.selection;
          if (!location.groupId) return;
          focusTake(location.groupId, "review", location.clipId, location.scriptSegmentId, location);
          setEvidence(null);
        } : undefined}
        onOpenObject={evidence.selection.recordId && !syncBlocked ? () => {
          setSelection(evidence.selection);
          setSlateFocus(evidence.selection);
          setReturnPage(evidence.selection.returnPage ?? null);
          setEvidence(null);
          navigate("slate");
        } : evidence.selection.groupId && !syncBlocked ? () => {
          setSelection(evidence.selection);
          setReturnPage(evidence.selection.returnPage ?? null);
          setEvidence(null);
          navigate("takes");
        } : undefined} />}
    </section>
  );
}
