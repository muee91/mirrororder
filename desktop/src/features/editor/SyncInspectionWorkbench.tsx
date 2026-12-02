import { isTauri } from "@tauri-apps/api/core";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";
import { DesktopClient, type LocalRuntimePayload } from "../../api/desktop";
import { errorMessage } from "../../api/host";
import { ProductionClient, type AssistantSelection, type WaveformPayload } from "../../api/production";
import {
  SyncTimelineClient,
  syncDeliveryFileLabel,
  type MulticamSyncClip,
  type MulticamSyncTimeline,
  type SyncDeliveryArtifacts,
} from "../../api/syncTimeline";
import { ProjectTaskClient, canCancelTask, type ProjectTaskRecord } from "../../api/tasks";
import { SyncRecordingMonitor } from "./SyncRecordingMonitor";
import { PlatformClient } from "../../api/platform";
import { SyncAnglePreview, type SyncPreviewClock } from "./SyncAnglePreview";
import { SyncTimelineViewport } from "./SyncTimelineViewport";
import {
  activeClip, cameraColor, clamp, compactSyncTimeline, confirmedSyncRate, firstClipFrame, indexClips,
  indexReviewGaps, timecode, toFrame, toMasterFrame, toReviewFrame, toSeconds,
} from "./syncTimelineNavigation";
const MILLISECOND_GRID = { numerator: 1000, denominator: 1 };
type SplitView = { kind: "all" };
type MonitorView = SplitView | { kind: "single"; trackId: string; previous: SplitView };
type InspectorTab = "clip" | "audio" | "manage";

interface Props {
  syncTimeline: MulticamSyncTimeline;
  baseUrl?: string;
  onMulticamSync?: () => void;
  onAlignRecordings?: () => void;
  aligningRecordings?: boolean;
  showDelivery?: boolean;
  initialInspector?: "audio";
  onOpenDelivery?: () => void;
  onOpenSyncTask?: () => void;
  onOpenTakes?: () => void;
  onTaskSubmitted?: () => void;
  onRepair?: () => void;
  onInspectSelection?: (selection: AssistantSelection) => void;
  onTimelineUpdated?: () => void;
}

function computeOptimalMonitorColumns(
  count: number,
  stageWidth: number,
  stageHeight: number,
  aspectRatio: number | null,
): number {
  if (count <= 1) return 1;
  if (aspectRatio === null || stageWidth <= 0 || stageHeight <= 0) {
    if (count >= 3) return count === 4 ? 2 : 3;
    return count;
  }
  const gap = 4;
  const captionH = 26;
  const usableW = Math.max(120, stageWidth - 10);
  const usableH = Math.max(80, stageHeight - 10);
  let bestCols = 1;
  let bestScore = -1;
  for (let cols = 1; cols <= count; cols += 1) {
    const rows = Math.ceil(count / cols);
    const cellW = (usableW - gap * (cols - 1)) / cols;
    const cellH = (usableH - gap * (rows - 1)) / rows;
    if (cellW < 92 || cellH < 64) continue;
    const picH = Math.max(1, cellH - captionH);
    const vidW = Math.min(cellW, picH * aspectRatio);
    const vidH = Math.min(picH, cellW / aspectRatio);
    const area = vidW * vidH;
    // Slight preference for balanced rows with fewer blank trailing slots.
    const wastedSlots = cols * rows - count;
    const score = area * (1 - wastedSlots * 0.015);
    if (score > bestScore + 1) {
      bestScore = score;
      bestCols = cols;
    }
  }
  return bestCols;
}

function secondsLabel(value: number): string {
  const seconds = Math.max(0, Math.floor(value));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = seconds % 60;
  return hours
    ? `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
    : `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
}

function readMonitorSize(projectId: string, dimension: "preview-height" | "inspector-width"): number | null {
  try {
    const value = Number(globalThis.localStorage?.getItem(`mirrororder.sync-${dimension}.${projectId}`));
    return Number.isFinite(value) && value >= 120 ? value : null;
  } catch { return null; }
}

function rememberMonitorSize(projectId: string, dimension: "preview-height" | "inspector-width", size: number): void {
  try { globalThis.localStorage?.setItem(`mirrororder.sync-${dimension}.${projectId}`, String(size)); }
  catch { /* A layout preference must not block source inspection. */ }
}

function sourcePosition(clip: MulticamSyncClip | undefined, position: number): number {
  return clip ? clamp(position - clip.timeline_start, 0, Math.max(0, clip.duration - 0.000001)) : 0;
}

export function SyncInspectionWorkbench({
  syncTimeline,
  baseUrl,
  onMulticamSync,
  onAlignRecordings,
  aligningRecordings = false,
  showDelivery = true,
  initialInspector,
  onOpenDelivery,
  onOpenSyncTask,
  onOpenTakes,
  onTaskSubmitted,
  onRepair,
  onInspectSelection,
  onTimelineUpdated,
}: Props) {
  const duration = Math.max(syncTimeline.duration_seconds, 0.1);
  const firstPosition = syncTimeline.tracks[0]?.clips[0]?.timeline_start ?? 0;
  const confirmedRate = useMemo(() => confirmedSyncRate(syncTimeline), [syncTimeline.timebase]);
  const rate = confirmedRate ?? MILLISECOND_GRID;
  const totalFrames = Math.max(1, Math.ceil(duration * rate.numerator / rate.denominator));
  const reviewGaps = useMemo(() => indexReviewGaps(confirmedRate ? syncTimeline.review_gaps ?? [] : []),
    [syncTimeline.review_gaps, confirmedRate]);
  const [showOriginalGaps, setShowOriginalGaps] = useState(false);
  const compactView = !showOriginalGaps && reviewGaps.length > 0;
  // Playback and assistant selections stay on the master. Only the ruler and track view move.
  const reviewTimeline = useMemo(() => compactView ? compactSyncTimeline(syncTimeline, rate, reviewGaps) : syncTimeline,
    [compactView, syncTimeline, rate, reviewGaps]);
  const [cursor, setCursor] = useState(() => firstClipFrame(firstPosition, rate));
  const reviewCursor = compactView ? toReviewFrame(cursor, reviewGaps) : cursor;
  const position = toSeconds(cursor, rate);
  const [seekRevision, setSeekRevision] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [followingRecording, setFollowingRecording] = useState(false);
  const [splitPanAudition, setSplitPanAudition] = useState(false);
  const [nudgeDraft, setNudgeDraft] = useState(0);
  const [nudgeScope, setNudgeScope] = useState<"single" | "following" | "track">("single");
  const [nudgeBusy, setNudgeBusy] = useState(false);
  const [nudgeMessage, setNudgeMessage] = useState("");
  const [clipWaveform, setClipWaveform] = useState<WaveformPayload | null>(null);
  const [waveformState, setWaveformState] = useState<"idle" | "loading" | "missing" | "building" | "ready">("idle");
  const [waveformNote, setWaveformNote] = useState("");
  const waveformPollRef = useRef<ReturnType<typeof globalThis.setTimeout> | null>(null);
  const waveformTokenRef = useRef(0);
  const cancelWaveformPoll = useCallback(() => {
    waveformTokenRef.current += 1;
    if (waveformPollRef.current !== null) {
      globalThis.clearTimeout(waveformPollRef.current);
      waveformPollRef.current = null;
    }
  }, []);
  const [presented, setPresented] = useState<{ source: string; seconds: number } | null>(null);
  const [frameCallbackSupported, setFrameCallbackSupported] = useState(true);
  const seeking = useRef(false);
  const playingRef = useRef(false);
  playingRef.current = playing;
  const clockAnchorRef = useRef<{ frame: number; timeMs: number } | null>(null);
  const [previewHeight, setPreviewHeight] = useState<number | null>(() => readMonitorSize(syncTimeline.project_id, "preview-height"));
  const [preferredInspectorWidth, setInspectorWidth] = useState(() => readMonitorSize(syncTimeline.project_id, "inspector-width") ?? 296);
  const [deskSize, setDeskSize] = useState({ height: 0, width: 0, chrome: 110, row: 36 });
  const canvasRef = useRef<HTMLDivElement | null>(null);
  const resizeStart = useRef<{ y: number; height: number } | null>(null);
  const inspectorResizeStart = useRef<{ x: number; width: number } | null>(null);
  const minInspectorWidth = 228;
  const maxInspectorWidth = Math.max(minInspectorWidth, Math.min(448, Math.floor((deskSize.width || 1180) * 0.44)));
  const inspectorWidth = clamp(preferredInspectorWidth, minInspectorWidth, maxInspectorWidth);
  const minPreviewHeight = 120;
  const minimumRows = Math.min(3, syncTimeline.tracks.length);
  const maxPreviewHeight = Math.max(minPreviewHeight, deskSize.height - deskSize.chrome - minimumRows * deskSize.row);
  const preferredHeight = Math.round(deskSize.height * 0.53);
  const pictureHeight = clamp(previewHeight ?? preferredHeight, minPreviewHeight, maxPreviewHeight);
  const [trackId, setTrackId] = useState(syncTimeline.tracks[0]?.track_id ?? "");
  const [monitorView, setMonitorView] = useState<MonitorView>({ kind: "all" });
  const [hideEmptyAngles, setHideEmptyAngles] = useState(false);
  const [videoAspect, setVideoAspect] = useState<number | null>(null);
  const handleVideoAspect = useCallback((ratio: number) => {
    const safe = clamp(ratio, 0.45, 2.4);
    setVideoAspect((prev) => (prev !== null && Math.abs(prev - safe) < 0.04 ? prev : safe));
  }, []);
  const [playbackError, setPlaybackError] = useState("");
  const [artifacts, setArtifacts] = useState<SyncDeliveryArtifacts | null>(null);
  const [artifactError, setArtifactError] = useState("");
  const [revealBusy, setRevealBusy] = useState("");
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const platform = useMemo(() => new PlatformClient(), []);
  const productionClient = useMemo(() => baseUrl ? new ProductionClient(baseUrl) : null, [baseUrl]);
  const tracks = syncTimeline.tracks;
  const selectedTrack = tracks.find(track => track.track_id === trackId) ?? tracks[0];
  const selectedTrackId = selectedTrack?.track_id ?? "";
  const indices = useMemo(() => new Map(syncTimeline.tracks.map(track => [track.track_id, indexClips(track.clips)])), [syncTimeline.tracks]);
  const clip = activeClip(indices.get(selectedTrackId), position);
  useLayoutEffect(() => {
    onInspectSelection?.({
      sync_clip_id: clip?.clip_id, clip_id: clip?.media_clip_id || undefined,
      camera: selectedTrack?.camera, playhead_frame: confirmedRate ? cursor : undefined,
      sync_task_id: syncTimeline.task?.task_id,
    });
  }, [onInspectSelection, clip, selectedTrack?.camera, confirmedRate, cursor, syncTimeline.task?.task_id]);
  const mediaUrl = useCallback((item: MulticamSyncClip | undefined) => baseUrl && item?.media_clip_id
    ? `${baseUrl.replace(/\/+$/, "")}/api/v1/projects/${encodeURIComponent(syncTimeline.project_id)}/media/${encodeURIComponent(item.media_clip_id)}`
    : "", [baseUrl, syncTimeline.project_id]);
  const playbackUrl = mediaUrl(clip);
  const playbackKey = clip && playbackUrl ? `${clip.clip_id}:${clip.timeline_start}:${playbackUrl}` : "";
  const sourceTime = sourcePosition(clip, position);
  const activeTracksAtPlayhead = useMemo(
    () => tracks.filter((track) => Boolean(activeClip(indices.get(track.track_id), position))),
    [indices, position, tracks],
  );
  const emptyTrackCount = tracks.length - activeTracksAtPlayhead.length;
  const displayTracks = useMemo(() => {
    if (monitorView.kind === "all") {
      if (hideEmptyAngles && activeTracksAtPlayhead.length > 0) return activeTracksAtPlayhead;
      return tracks;
    }
    const ids = monitorView.kind === "single" ? [monitorView.trackId] : tracks.map(track => track.track_id);
    const visible = ids.flatMap(id => tracks.find(track => track.track_id === id) ?? []);
    return visible.length === ids.length ? visible : tracks;
  }, [activeTracksAtPlayhead, hideEmptyAngles, monitorView, tracks]);
  const viewKind = monitorView.kind === "single" && displayTracks.length === 1 ? "single" : "all";
  const selectedVisible = displayTracks.some(track => track.track_id === selectedTrackId);
  const displayedTime = selectedVisible && presented?.source === playbackKey ? presented.seconds : null;
  const presentedFrame = displayedTime !== null && clip ? toFrame(clip.timeline_start + displayedTime, rate) : undefined;
  const reviewPresentedFrame = presentedFrame !== undefined && compactView ? toReviewFrame(presentedFrame, reviewGaps) : presentedFrame;
  // A timeline selection can listen to a camera outside the current monitor view.
  const mountedTracks = selectedTrack && !selectedVisible ? [...displayTracks, selectedTrack] : displayTracks;
  const recordingsAvailable = Boolean(
    baseUrl
    && syncTimeline.recordings
    && ((syncTimeline.recordings.placements?.length ?? 0) > 0 || (syncTimeline.recordings.unplaced_count ?? 0) > 0),
  );
  const [inspector, setInspector] = useState<InspectorTab | null>(initialInspector ?? null);
  const inspectorOpen = Boolean(
    inspector && (inspector === "clip" || inspector === "manage" || recordingsAvailable || Boolean(baseUrl && onAlignRecordings)),
  );
  const desktopClient = useMemo(() => (baseUrl ? new DesktopClient(baseUrl) : null), [baseUrl]);
  const taskClient = useMemo(() => (baseUrl ? new ProjectTaskClient(baseUrl) : null), [baseUrl]);
  const [runtimeSettings, setRuntimeSettings] = useState<LocalRuntimePayload | null>(null);
  const [runtimeSaving, setRuntimeSaving] = useState(false);
  const [runtimeNotice, setRuntimeNotice] = useState("");
  const [transcribeTask, setTranscribeTask] = useState<ProjectTaskRecord | null>(null);
  const [transcribeBusy, setTranscribeBusy] = useState(false);

  useEffect(() => {
    if (inspector !== "manage" || !desktopClient || !taskClient || !syncTimeline.project_id) return;
    let cancelled = false;
    let timer: ReturnType<typeof globalThis.setTimeout> | null = null;
    void desktopClient.localRuntime().then((payload) => {
      if (!cancelled) setRuntimeSettings(payload);
    }).catch(() => undefined);
    const poll = () => {
      void taskClient.list(syncTimeline.project_id).then((tasks) => {
        if (cancelled) return;
        const latest = tasks.find((row) => row.type === "transcribe") ?? null;
        setTranscribeTask(latest);
        if (latest && canCancelTask(latest)) {
          timer = globalThis.setTimeout(poll, 2500);
        }
      }).catch(() => undefined);
    };
    poll();
    return () => {
      cancelled = true;
      if (timer !== null) globalThis.clearTimeout(timer);
    };
  }, [desktopClient, inspector, syncTimeline.project_id, taskClient]);

  const transcribeActive = Boolean(transcribeTask && canCancelTask(transcribeTask));
  const transcribeDone = typeof transcribeTask?.progress?.done === "number" ? transcribeTask.progress.done : null;
  const transcribeTotal = typeof transcribeTask?.progress?.total === "number" && transcribeTask.progress.total > 0 ? transcribeTask.progress.total : null;

  async function toggleManageRuntime(field: "auto_transcribe_after_sync" | "local_vision_enabled" | "identity", checked: boolean): Promise<void> {
    if (!desktopClient || runtimeSaving) return;
    setRuntimeSaving(true);
    setRuntimeNotice("");
    try {
      let next: LocalRuntimePayload;
      if (field === "identity") {
        next = await desktopClient.updateLocalRuntime({
          action: "set",
          face_identity_enabled: checked,
          speaker_identity_enabled: checked,
        });
        if (checked) {
          next = await desktopClient.updateLocalRuntime({ action: "prepare_identity", kind: "face" });
          next = await desktopClient.updateLocalRuntime({ action: "prepare_identity", kind: "speaker" });
        }
      } else {
        next = await desktopClient.updateLocalRuntime({ action: "set", [field]: checked });
        if (field === "local_vision_enabled" && checked) {
          next = await desktopClient.updateLocalRuntime({ action: "prepare" });
        }
      }
      setRuntimeSettings(next);
    } catch (error) {
      setRuntimeNotice(errorMessage(error));
    } finally {
      setRuntimeSaving(false);
    }
  }

  async function startManageTranscribe(): Promise<void> {
    if (!taskClient || !syncTimeline.project_id || transcribeBusy || transcribeActive) return;
    setTranscribeBusy(true);
    setRuntimeNotice("");
    try {
      const created = await taskClient.submit(syncTimeline.project_id, {
        type: "transcribe",
        targets: { scope: "project_takes" },
        idempotencyKey: `desktop:transcribe-takes:${Date.now()}`,
        actor: "desktop",
      });
      setTranscribeTask(created);
      onTaskSubmitted?.();
    } catch (error) {
      setRuntimeNotice(errorMessage(error));
    } finally {
      setTranscribeBusy(false);
    }
  }

  async function cancelManageTranscribe(): Promise<void> {
    if (!taskClient || !syncTimeline.project_id || !transcribeTask || !canCancelTask(transcribeTask) || transcribeBusy) return;
    setTranscribeBusy(true);
    setRuntimeNotice("");
    try {
      const updated = await taskClient.cancel(syncTimeline.project_id, transcribeTask.task_id);
      setTranscribeTask(updated);
    } catch (error) {
      setRuntimeNotice(errorMessage(error));
    } finally {
      setTranscribeBusy(false);
    }
  }
  const monitorStageWidth = Math.max(320, (deskSize.width || 1180) - (inspectorOpen ? inspectorWidth + 7 : 0));
  const isPortraitFootage = videoAspect !== null && videoAspect < 0.92;
  const gridColumns = viewKind === "single"
    ? 1
    : computeOptimalMonitorColumns(displayTracks.length, monitorStageWidth, pictureHeight, videoAspect);
  const narrowGridColumns = isPortraitFootage ? Math.min(3, gridColumns) : Math.min(2, gridColumns);
  const [selectedTriageMediaId, setSelectedTriageMediaId] = useState<string>("");
  const [triageCursorIndex, setTriageCursorIndex] = useState(0);
  const [spotCheckIndex, setSpotCheckIndex] = useState(-1);
  const clipInspectorButton = useRef<HTMLButtonElement>(null);
  const inspectorId = useId();

  const spotChecks = syncTimeline.spot_checks ?? [];
  const activeSpotCheck = spotCheckIndex >= 0 && spotCheckIndex < spotChecks.length ? spotChecks[spotCheckIndex] : null;

  function jumpToSpotCheck(nextIndex: number): void {
    if (!spotChecks.length) return;
    const normalized = ((nextIndex % spotChecks.length) + spotChecks.length) % spotChecks.length;
    setSpotCheckIndex(normalized);
    const target = spotChecks[normalized];
    setPlaying(false);
    setCursor(clamp(toFrame(target.timeline_start, rate), 0, Math.max(0, totalFrames - 1)));
    if (target.track_id) setTrackId(target.track_id);
    if (target.kind === "low_confidence_wav" && target.media_id) {
      setSelectedTriageMediaId(target.media_id);
      setInspector("audio");
    }
  }

  const triageTargets = useMemo(() => {
    const items: Array<
      | { kind: "video"; trackId: string; frame: number; label: string }
      | { kind: "recording"; mediaId: string; label: string }
    > = [];
    for (const v of syncTimeline.anomalies?.unknown_camera_clips ?? []) {
      items.push({ kind: "video", trackId: v.track_id, frame: toFrame(v.timeline_start, rate), label: v.name });
    }
    for (const c of syncTimeline.recordings?.candidates ?? []) {
      if (c.triage === "needs_review" || c.triage === "unmatched") {
        items.push({ kind: "recording", mediaId: c.media_id, label: c.name });
      }
    }
    return items;
  }, [syncTimeline.anomalies, syncTimeline.recordings, rate]);

  function closeInspector() {
    setInspector(null);
    clipInspectorButton.current?.focus();
  }

  useEffect(() => {
    cancelWaveformPoll();
    if (inspector !== "clip" || !productionClient || !clip?.media_clip_id) {
      setClipWaveform(null);
      setWaveformState("idle");
      setWaveformNote("");
      return cancelWaveformPoll;
    }
    let cancelled = false;
    setWaveformState("loading");
    setWaveformNote("");
    void productionClient.waveform(syncTimeline.project_id, clip.media_clip_id, 256)
      .then((payload) => {
        if (cancelled) return;
        if (payload.peaks?.length) {
          setClipWaveform(payload);
          setWaveformState("ready");
        } else {
          setClipWaveform(null);
          setWaveformState("missing");
        }
      })
      .catch(() => {
        if (cancelled) return;
        setClipWaveform(null);
        setWaveformState("missing");
      });
    return () => {
      cancelled = true;
      cancelWaveformPoll();
    };
  }, [cancelWaveformPoll, inspector, productionClient, syncTimeline.project_id, clip?.media_clip_id]);

  async function requestClipWaveform(): Promise<void> {
    if (!productionClient || !clip?.media_clip_id || waveformState === "building") return;
    cancelWaveformPoll();
    const token = waveformTokenRef.current;
    const projectId = syncTimeline.project_id;
    const mediaClipId = clip.media_clip_id;
    setWaveformState("building");
    setWaveformNote("正在生成实时声波，完成后将自动显示…");
    try {
      await productionClient.buildWaveform(projectId, mediaClipId, 256);
      if (token !== waveformTokenRef.current) return;
      const poll = (attempt: number) => {
        if (token !== waveformTokenRef.current) return;
        void productionClient.waveform(projectId, mediaClipId, 256)
          .then((payload) => {
            if (token !== waveformTokenRef.current) return;
            if (payload.peaks?.length) {
              setClipWaveform(payload);
              setWaveformState("ready");
              setWaveformNote("");
              return;
            }
            if (attempt >= 25) {
              setWaveformNote("声波仍在后台提取中，可点击「刷新波形」继续查看。");
              return;
            }
            waveformPollRef.current = globalThis.setTimeout(() => poll(attempt + 1), 1200);
          })
          .catch(() => {
            if (token !== waveformTokenRef.current) return;
            if (attempt >= 25) {
              setWaveformNote("声波仍在后台提取中，可点击「刷新波形」继续查看。");
              return;
            }
            waveformPollRef.current = globalThis.setTimeout(() => poll(attempt + 1), 1200);
          });
      };
      waveformPollRef.current = globalThis.setTimeout(() => poll(0), 1000);
    } catch (error) {
      if (token !== waveformTokenRef.current) return;
      setWaveformState("missing");
      setWaveformNote(error instanceof Error ? error.message : "无法提交波形生成任务");
    }
  }

  useEffect(() => {
    setNudgeDraft(0);
  }, [syncTimeline.project_id, selectedTrackId, clip?.clip_id]);

  useEffect(() => {
    setNudgeMessage("");
  }, [syncTimeline.project_id]);

  function resizeInspector(width: number, persist: boolean): void {
    const next = clamp(width, minInspectorWidth, maxInspectorWidth);
    setInspectorWidth(next);
    if (persist) rememberMonitorSize(syncTimeline.project_id, "inspector-width", next);
  }

  useEffect(() => {
    setPlaying(false);
    clockAnchorRef.current = null;
    setCursor(firstClipFrame(firstPosition, rate));
    setSeekRevision(value => value + 1);
    setPreviewHeight(readMonitorSize(syncTimeline.project_id, "preview-height"));
    setInspectorWidth(readMonitorSize(syncTimeline.project_id, "inspector-width") ?? 296);
    setTrackId(syncTimeline.tracks[0]?.track_id ?? "");
    setMonitorView({ kind: "all" });
    setFollowingRecording(false);
  }, [syncTimeline.project_id, rate.numerator, rate.denominator]);

  useEffect(() => {
    setInspector(initialInspector ?? null);
  }, [initialInspector, syncTimeline.project_id]);

  useEffect(() => {
    const canvas = canvasRef.current;
    const desk = canvas?.parentElement;
    if (!canvas || !desk) return;
    const bars = Array.from(canvas.querySelectorAll<HTMLElement>(
      ".multicam-sync-divider, .multicam-sync-controls, .multicam-sync-overview, .multicam-sync-ruler"));
    const lane = canvas.querySelector<HTMLElement>(".multicam-sync-track");
    const measure = () => {
      const height = canvas.clientHeight;
      const width = desk.clientWidth;
      const chrome = bars.reduce((sum, bar) => sum + bar.offsetHeight, 2);
      const row = lane?.offsetHeight || 36;
      setDeskSize(previous => previous.height === height && previous.width === width && previous.chrome === chrome && previous.row === row
        ? previous : { height, width, chrome, row });
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(canvas);
    observer.observe(desk);
    bars.forEach(bar => observer.observe(bar));
    if (lane) observer.observe(lane);
    return () => observer.disconnect();
  }, [syncTimeline.tracks.length]);

  useEffect(() => {
    const video = videoRef.current;
    const failed = Boolean(video?.error);
    setPlaybackError(failed ? "媒体读取或解码失败，请检查本机绑定或该视频编码。" : "");
    seeking.current = false;
    if (failed && video && !video.paused) {
      seeking.current = true;
      video.pause();
    }
  }, [playbackKey, selectedTrackId]);

  const target = useRef({ sourceTime, clip, cursor, selectedTrackId, rate, totalFrames });
  target.current = { sourceTime, clip, cursor, selectedTrackId, rate, totalFrames };

  const playVideo = useCallback((video: HTMLVideoElement) => {
    void video.play().catch((error: unknown) => {
      if (video !== videoRef.current || (error instanceof DOMException && error.name === "AbortError")) return;
      setPlaybackError("原片无法开始播放，请检查媒体状态。");
    });
  }, []);

  const seekMedia = useCallback((video: HTMLVideoElement) => {
    if (video !== videoRef.current || !target.current.clip || video.readyState < 1) return;
    const wanted = Math.max(0, Math.min(target.current.sourceTime, Number.isFinite(video.duration) ? video.duration - 0.000001 : Infinity));
    if (Math.abs(video.currentTime - wanted) <= 0.04 && playingRef.current && !video.paused) {
      seeking.current = false;
      return;
    }
    if (Math.abs(video.currentTime - wanted) <= 0.0000001) {
      seeking.current = false;
      return;
    }
    seeking.current = true;
    video.currentTime = wanted;
  }, []);

  const syncPlayingVideo = useCallback((video: HTMLVideoElement) => {
    if (!playingRef.current || video !== videoRef.current || video.readyState < 1 || video.seeking) return;
    if (video.paused) playVideo(video);
  }, [playVideo]);

  // Independent NLE master clock: keeps playback rolling seamlessly anywhere on the
  // timeline — across empty gaps, clip cuts, and camera switches — so Play/Space
  // ALWAYS works regardless of whether the listening camera has a clip under playhead.
  useEffect(() => {
    if (!playing) {
      clockAnchorRef.current = null;
      return;
    }
    const fps = rate.numerator / Math.max(1, rate.denominator);
    clockAnchorRef.current = { frame: target.current.cursor, timeMs: performance.now() };
    let bufferStartMs: number | null = null;
    let rafId = 0;
    const tick = (now: number) => {
      const video = videoRef.current;
      const active = target.current.clip;
      // When the listening clip's video is actively playing smoothly, anchor wall clock to video clock.
      if (video && active && !video.paused && !video.seeking && !seeking.current && video.readyState >= 2 && !video.error) {
        bufferStartMs = null;
        const videoFrame = clamp(toFrame(active.timeline_start + video.currentTime, target.current.rate), 0, target.current.totalFrames - 1);
        clockAnchorRef.current = { frame: videoFrame, timeMs: now };
        if (videoFrame !== target.current.cursor) {
          setCursor(videoFrame);
        }
      } else if (video && active && !video.error && !video.ended && (video.seeking || seeking.current || video.readyState < 2)) {
        // Hold steady briefly while the active clip seeks/buffers to avoid backward snap; free-run if stalled > 700ms.
        if (bufferStartMs === null) bufferStartMs = now;
        if (now - bufferStartMs < 700) {
          clockAnchorRef.current = { frame: target.current.cursor, timeMs: now };
        } else {
          const anchor = clockAnchorRef.current ?? { frame: target.current.cursor, timeMs: now };
          clockAnchorRef.current = anchor;
          const elapsedSec = Math.max(0, (now - anchor.timeMs) / 1000);
          const nextFrame = clamp(Math.floor(anchor.frame + elapsedSec * fps), 0, target.current.totalFrames - 1);
          if (nextFrame !== target.current.cursor) setCursor(nextFrame);
          if (nextFrame >= target.current.totalFrames - 1) { setPlaying(false); return; }
        }
      } else {
        bufferStartMs = null;
        const anchor = clockAnchorRef.current ?? { frame: target.current.cursor, timeMs: now };
        clockAnchorRef.current = anchor;
        const elapsedSec = Math.max(0, (now - anchor.timeMs) / 1000);
        const nextFrame = clamp(Math.floor(anchor.frame + elapsedSec * fps), 0, target.current.totalFrames - 1);
        if (nextFrame !== target.current.cursor) {
          setCursor(nextFrame);
        }
        if (nextFrame >= target.current.totalFrames - 1) {
          setPlaying(false);
          return;
        }
      }
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [playing, rate.numerator, rate.denominator]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    setPresented(null);
    const supported = typeof video.requestVideoFrameCallback === "function";
    setFrameCallbackSupported(supported);
    if (!supported) return;
    let stopped = false, callback = 0, lastUpdate = 0;
    const frame = (now: number, metadata: VideoFrameCallbackMetadata) => {
      if (stopped) return;
      if (video.paused || now - lastUpdate >= 80) {
        setPresented({ source: playbackKey, seconds: metadata.mediaTime });
        if (video === videoRef.current && !video.paused && !video.seeking && !seeking.current
          && playingRef.current && target.current.clip) {
          const next = clamp(toFrame(target.current.clip.timeline_start + metadata.mediaTime, rate), 0, totalFrames - 1);
          clockAnchorRef.current = { frame: next, timeMs: performance.now() };
          setCursor(next);
        }
        lastUpdate = now;
      }
      callback = video.requestVideoFrameCallback(frame);
    };
    callback = video.requestVideoFrameCallback(frame);
    return () => { stopped = true; video.cancelVideoFrameCallback(callback); };
  }, [playbackKey, selectedTrackId, rate, totalFrames]);

  const onSeek = useCallback((frame: number, camera?: string) => {
    const targetFrame = Math.round(frame);
    const next = clamp(compactView ? toMasterFrame(targetFrame, reviewGaps) : targetFrame, 0, totalFrames - 1);
    if (next !== target.current.cursor || (camera && camera !== target.current.selectedTrackId)) {
      seeking.current = Boolean(videoRef.current && target.current.clip);
      clockAnchorRef.current = playingRef.current ? { frame: next, timeMs: performance.now() } : null;
      setCursor(next);
      setSeekRevision(value => value + 1);
    }
    if (camera) setTrackId(camera);
  }, [totalFrames, compactView, reviewGaps]);

  const jumpToTriage = useCallback((nextIndex: number) => {
    if (!triageTargets.length) return;
    const wrapped = ((nextIndex % triageTargets.length) + triageTargets.length) % triageTargets.length;
    setTriageCursorIndex(wrapped);
    const targetItem = triageTargets[wrapped];
    if (targetItem.kind === "video") {
      onSeek(compactView ? toReviewFrame(targetItem.frame, reviewGaps) : targetItem.frame, targetItem.trackId);
    } else {
      setSelectedTriageMediaId(targetItem.mediaId);
      setInspector("audio");
    }
  }, [triageTargets, onSeek, compactView, reviewGaps]);

  function toggleGaps(): void {
    if (showOriginalGaps) {
      // A position in a removed gap lands on the first surviving frame after the cut.
      onSeek(toMasterFrame(toReviewFrame(cursor, reviewGaps), reviewGaps));
    }
    setShowOriginalGaps(!showOriginalGaps);
  }

  useEffect(() => {
    const video = videoRef.current;
    if (!video || video.error) return;
    seekMedia(video);
    if (playing) syncPlayingVideo(video);
    else if (!video.paused) {
      seeking.current = true;
      video.pause();
    }
  }, [seekRevision, playbackKey, selectedTrackId, playing, seekMedia, syncPlayingVideo]);

  const togglePlay = useCallback(() => {
    if (playingRef.current) {
      setPlaying(false);
      const video = videoRef.current;
      if (video && !video.paused) {
        seeking.current = true;
        video.pause();
      }
      return;
    }
    if (target.current.cursor >= target.current.totalFrames - 1) {
      const reset = firstClipFrame(firstPosition, target.current.rate);
      setCursor(reset);
      clockAnchorRef.current = { frame: reset, timeMs: performance.now() };
      setSeekRevision(value => value + 1);
    } else {
      clockAnchorRef.current = { frame: target.current.cursor, timeMs: performance.now() };
    }
    setPlaying(true);
    const video = videoRef.current;
    if (video && video.paused && video.readyState >= 1) {
      playVideo(video);
    }
  }, [firstPosition, playVideo]);

  const selectAngle = useCallback((id: string) => {
    if (id === target.current.selectedTrackId) return;
    const video = videoRef.current;
    if (playingRef.current && video && target.current.clip && !video.paused) {
      const frame = clamp(toFrame(target.current.clip.timeline_start + video.currentTime, target.current.rate), 0, target.current.totalFrames - 1);
      clockAnchorRef.current = { frame, timeMs: performance.now() };
      setCursor(frame);
    }
    setTrackId(id);
  }, []);

  function toggleSingleAngle(id: string): void {
    selectAngle(id);
    setMonitorView(current => current.kind === "single" && current.trackId === id
      ? current.previous
      : { kind: "single", trackId: id, previous: current.kind === "single" ? current.previous : current });
  }

  // Pro-editor shortcuts: Space play/pause anywhere, 1-6 switch camera, J/K/L shuttle, Left/Right step
  const editorKeysRef = useRef({ tracks, selectAngle, togglePlay, onSeek, cursor, rate, playing, compactView, reviewGaps });
  editorKeysRef.current = { tracks, selectAngle, togglePlay, onSeek, cursor, rate, playing, compactView, reviewGaps };
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
      if (document.querySelector("dialog[open], .semantic-search-palette")) return;
      const el = event.target as HTMLElement | null;
      if (el?.closest("input, textarea, select, [contenteditable=true]")) return;
      const current = editorKeysRef.current;
      if (event.key === " ") {
        // Leave clip buttons inside the track surface to native activation, and avoid double-triggering if viewport already handled Space.
        if (event.defaultPrevented || el?.closest(".multicam-sync-clip")) return;
        event.preventDefault();
        current.togglePlay();
        return;
      }
      if (/^[1-6]$/.test(event.key)) {
        const targetTrack = current.tracks[Number(event.key) - 1];
        if (targetTrack) {
          event.preventDefault();
          current.selectAngle(targetTrack.track_id);
        }
        return;
      }
      const lower = event.key.toLowerCase();
      if (lower === "k") {
        if (current.playing) { event.preventDefault(); current.togglePlay(); }
      } else if (lower === "l") {
        if (!current.playing) { event.preventDefault(); current.togglePlay(); }
      } else if (lower === "j") {
        event.preventDefault();
        const curReview = current.compactView ? toReviewFrame(current.cursor, current.reviewGaps) : current.cursor;
        current.onSeek(curReview - toFrame(1, current.rate));
      } else if ((event.key === "ArrowLeft" || event.key === "ArrowRight") && !event.defaultPrevented && !el?.closest(".sync-working-surface")) {
        event.preventDefault();
        const step = event.shiftKey ? toFrame(1, current.rate) : 1;
        const curReview = current.compactView ? toReviewFrame(current.cursor, current.reviewGaps) : current.cursor;
        current.onSeek(curReview + (event.key === "ArrowRight" ? step : -step));
      }
    };
    globalThis.addEventListener("keydown", onKeyDown);
    return () => globalThis.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => {
    if (!showDelivery || !baseUrl) return;
    let cancelled = false;
    setArtifacts(null);
    setArtifactError("");
    void new SyncTimelineClient(baseUrl).readArtifacts(syncTimeline.project_id).then((value) => {
      if (!cancelled) setArtifacts(value);
    }).catch((error: unknown) => {
      if (!cancelled) setArtifactError(error instanceof Error ? error.message : String(error));
    });
    return () => { cancelled = true; };
  }, [baseUrl, showDelivery, syncTimeline.project_id]);

  async function reveal(path: string, target: string): Promise<void> {
    setRevealBusy(target);
    setArtifactError("");
    try {
      await platform.reveal(path);
    } catch (error) {
      setArtifactError(error instanceof Error ? error.message : String(error));
    } finally {
      setRevealBusy("");
    }
  }

  async function commitOffset(targetKind: "clip" | "recording"): Promise<void> {
    if (!baseUrl || !nudgeDraft || nudgeBusy) return;
    setNudgeBusy(true);
    setNudgeMessage("");
    try {
      const client = new SyncTimelineClient(baseUrl);
      const firstRecording = syncTimeline.recordings?.placements.find(p => cursor >= p.at && cursor < p.at + p.frames)
        ?? syncTimeline.recordings?.placements[0];
      await client.applyOffset(syncTimeline.project_id, {
        target_kind: targetKind,
        scope: nudgeScope,
        delta_frames: nudgeDraft,
        track_id: selectedTrackId || undefined,
        clip_id: clip?.clip_id || undefined,
        media_id: firstRecording?.media_id || undefined,
        expected_revision: syncTimeline.offset_revision ?? 0,
      });
      setNudgeDraft(0);
      setNudgeMessage(`已保存修正版 r${(syncTimeline.offset_revision ?? 0) + 1}。已有工程文件需重新交付。`);
      onTimelineUpdated?.();
    } catch (reason) {
      setNudgeMessage(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setNudgeBusy(false);
    }
  }

  async function undoLastOffset(): Promise<void> {
    if (!baseUrl || nudgeBusy || !(syncTimeline.offset_revision ?? 0)) return;
    setNudgeBusy(true);
    setNudgeMessage("");
    try {
      await new SyncTimelineClient(baseUrl).undoOffset(syncTimeline.project_id, syncTimeline.offset_revision ?? 0);
      setNudgeDraft(0);
      setNudgeMessage("已回退上一版人工偏移修正");
      onTimelineUpdated?.();
    } catch (reason) {
      setNudgeMessage(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setNudgeBusy(false);
    }
  }

  function resizePicture(event: ReactPointerEvent<HTMLDivElement>): void {
    if (!resizeStart.current) return;
    setPreviewHeight(clamp(resizeStart.current.height + event.clientY - resizeStart.current.y,
      minPreviewHeight, maxPreviewHeight));
  }

  const clock: SyncPreviewClock | undefined = clip && playbackUrl ? {
    video: videoRef,
    onLoadedMetadata(event) {
        seekMedia(event.currentTarget);
        syncPlayingVideo(event.currentTarget);
    },
    onSeeked(event) {
        if (event.currentTarget !== videoRef.current) return;
        seeking.current = false;
        syncPlayingVideo(event.currentTarget);
    },
    onPlay(event) {
      if (event.currentTarget === videoRef.current) setPlaying(true);
    },
    onPause(event) {
        const video = event.currentTarget;
        if (video !== videoRef.current) return;
        if (seeking.current || video.seeking) return;
        // If clip reached its natural end while playing, let the master rAF clock continue smoothly into the next gap/clip.
        if (playingRef.current && video.ended) return;
        setPlaying(false);
        setCursor(clamp(toFrame(clip.timeline_start + video.currentTime, rate), 0, totalFrames - 1));
    },
    onEnded(event) {
      if (event.currentTarget !== videoRef.current) return;
      if (playingRef.current && target.current.cursor < target.current.totalFrames - 1) {
        const endFrame = clamp(toFrame(clip.timeline_start + clip.duration, rate) + 1, 0, totalFrames - 1);
        clockAnchorRef.current = { frame: endFrame, timeMs: performance.now() };
        setCursor(endFrame);
      } else {
        setPlaying(false);
      }
    },
    onTimeUpdate(event) {
        const video = event.currentTarget;
        if (video !== videoRef.current || video.paused || video.seeking || seeking.current || !playingRef.current) return;
        if (selectedVisible && typeof video.requestVideoFrameCallback === "function") return;
        const next = clamp(toFrame(clip.timeline_start + video.currentTime, rate), 0, totalFrames - 1);
        clockAnchorRef.current = { frame: next, timeMs: performance.now() };
        setCursor(next);
    },
    onError(event) {
        if (event.currentTarget !== videoRef.current) return;
        setPlaybackError("媒体读取或解码失败，请检查本机绑定或该视频编码。");
    },
  } : undefined;

  return (
    <section className={`multicam-sync-inspection${showDelivery ? " is-embedded" : ""}`} aria-label="多机位同步时间线检查">
      <header className="multicam-sync-inspection-heading">
        <div className="sync-master-heading">
          {showDelivery ? <h2>同步母版</h2> : null}
          <span>{syncTimeline.cameras.length} 机位 · {syncTimeline.clip_count.toLocaleString()} 个片段</span>
          {selectedTrack && <span className="sync-monitor-listening">监听 {selectedTrack.label}</span>}
        </div>
        <div className="multicam-sync-inspection-meta">
          {viewKind === "single" && <button type="button" className="secondary" onClick={() => setMonitorView({ kind: "all" })}>返回全部机位</button>}
          {((viewKind === "all" && (emptyTrackCount > 0 || hideEmptyAngles) && tracks.length >= 3) || reviewGaps.length > 0) && (
            <div className="sync-header-view-group" role="group" aria-label="视图选项">
              {viewKind === "all" && (emptyTrackCount > 0 || hideEmptyAngles) && tracks.length >= 3 && (
                <button
                  type="button"
                  className="secondary sync-active-only-toggle"
                  aria-pressed={hideEmptyAngles}
                  title="隐藏当前播放头处没有片段的空档机位，放大正在开机的机位画面"
                  onClick={() => setHideEmptyAngles((value) => !value)}
                >
                  {hideEmptyAngles ? `仅看开机 (${activeTracksAtPlayhead.length}/${tracks.length})` : "仅看开机"}
                </button>
              )}
              {reviewGaps.length > 0 && (
                <button
                  type="button"
                  className="secondary sync-gap-toggle"
                  aria-pressed={compactView}
                  title="只去除所有机位都停拍的间隙"
                  onClick={toggleGaps}
                >
                  {compactView ? "显示原始间隙" : "收紧停拍间隙"}
                </button>
              )}
            </div>
          )}
          <button
            type="button"
            className="secondary sync-inspector-toggle"
            ref={clipInspectorButton}
            aria-expanded={inspector === "clip" || inspector === "audio"}
            aria-controls={inspectorOpen ? inspectorId : undefined}
            onClick={() => setInspector((current) => (current === "clip" || current === "audio") ? null : "clip")}
          >
            {baseUrl ? "音轨与偏移" : "片段信息"}
          </button>
          {baseUrl && (
            <button
              type="button"
              className="secondary sync-manage-toggle"
              aria-expanded={inspector === "manage"}
              aria-controls={inspectorOpen ? inspectorId : undefined}
              onClick={() => setInspector((current) => current === "manage" ? null : "manage")}
            >
              同步与整理
            </button>
          )}
          {onOpenDelivery && <button type="button" className="sync-delivery-cta" onClick={onOpenDelivery}>导出到剪辑软件…</button>}
        </div>
      </header>

      {(triageTargets.length > 0 || spotChecks.length > 0) && (
        <div className="sync-triage-bar" role="region" aria-label="同步抽检与异常分诊">
          <div className="sync-triage-left">
            {triageTargets.length > 0 && (
              <span className="sync-triage-counts">
                {(syncTimeline.anomalies?.counts.recording_needs_review ?? 0) > 0 && (
                  <span>需核对录音 {syncTimeline.anomalies?.counts.recording_needs_review}</span>
                )}
                {(syncTimeline.anomalies?.counts.recording_unmatched ?? 0) > 0 && (
                  <span>未匹配录音 {syncTimeline.anomalies?.counts.recording_unmatched}</span>
                )}
                {(syncTimeline.anomalies?.counts.unknown_camera ?? 0) > 0 && (
                  <span>未分类机位 {syncTimeline.anomalies?.counts.unknown_camera}</span>
                )}
              </span>
            )}
            {spotChecks.length > 0 && (
              <span className="sync-spot-check-summary" title={activeSpotCheck?.detail || "按拍摄日开拍、大停拍恢复点与录音低置信度点快速抽检整剧同步"}>
                {activeSpotCheck
                  ? <>抽检 <strong>{spotCheckIndex + 1}/{spotChecks.length}</strong> · {activeSpotCheck.label} · <code>{activeSpotCheck.master_tc}</code></>
                  : <>快速抽检 <strong>{spotChecks.length}</strong> 个关键锚点（开拍 / 停拍恢复 / 录音边界）</>}
              </span>
            )}
          </div>
          <div className="sync-triage-actions">
            {spotChecks.length > 0 && (
              <>
                <button type="button" className="secondary" onClick={() => jumpToSpotCheck(spotCheckIndex <= 0 ? spotChecks.length - 1 : spotCheckIndex - 1)}>上一抽检</button>
                <button type="button" className="secondary" onClick={() => jumpToSpotCheck(spotCheckIndex + 1)}>
                  {spotCheckIndex < 0 ? "开始抽检" : "下一抽检"}
                </button>
              </>
            )}
            {triageTargets.length > 0 && (
              <>
                <button type="button" className="secondary" onClick={() => jumpToTriage(triageCursorIndex - 1)}>上一异常</button>
                <button type="button" className="secondary" onClick={() => jumpToTriage(triageCursorIndex + 1)}>下一异常</button>
              </>
            )}
          </div>
        </div>
      )}

      <div className="sync-inspection-desk" data-inspector={inspectorOpen ? inspector ?? undefined : undefined}
        style={{ "--sync-inspector-width": `${inspectorWidth}px` } as CSSProperties}>
      <div className="multicam-sync-inspection-canvas" ref={canvasRef}
        style={{ "--sync-preview-height": `${pictureHeight}px` } as CSSProperties}>
        <div className="multicam-sync-monitor sync-monitor-pane">
          <div className="multicam-sync-viewers multicam-sync-angle-grid"
            role="group" aria-label={{ all: "机位分屏", single: "单机画面" }[viewKind]}
            data-view={viewKind}
            data-orientation={isPortraitFootage ? "portrait" : undefined}
            style={{ "--sync-grid-columns": gridColumns, "--sync-grid-narrow-columns": narrowGridColumns } as CSSProperties}>
            {mountedTracks.map(track => {
              const active = track.track_id === selectedTrackId;
              const item = active ? clip : activeClip(indices.get(track.track_id), position);
              const url = mediaUrl(item);
              return <div key={track.track_id} className="sync-camera-cell" data-camera={track.camera}
                data-listening={active ? "" : undefined} data-empty={!item ? "" : undefined} hidden={active && !selectedVisible}
                onDoubleClick={() => { if (item) toggleSingleAngle(track.track_id); }}
                style={{ "--camera-color": cameraColor(track.camera) } as CSSProperties}>
                <div className="sync-camera-picture" onClick={() => { if (item) selectAngle(track.track_id); }}>
                  {item && url
                    ? <SyncAnglePreview key={`${item.clip_id}:${item.timeline_start}:${url}`}
                        src={url} sourceTime={sourcePosition(item, position)} playing={playing}
                        muteListening={active && inspector === "audio" && followingRecording && !splitPanAudition}
                        fallbackAudio={!clip && playing && track.track_id === activeTracksAtPlayhead[0]?.track_id}
                        panLeft={active && inspector === "audio" && followingRecording && splitPanAudition}
                        clock={active ? clock : undefined}
                        onVideoAspect={handleVideoAspect} />
                    : <span className="multicam-sync-angle-placeholder">
                        {item ? "尚未建立无歧义的素材身份" : "此处无片段"}
                      </span>}
                </div>
                <button type="button" className="sync-camera-caption" aria-label={track.camera === "?" ? track.label : `${track.camera} 机`}
                  aria-pressed={active} disabled={!item} onClick={() => selectAngle(track.track_id)}
                  title={item ? `${item.name}（双击放大/还原）` : "当前位置无片段"}>
                  <strong>{track.label}</strong>
                  <span>{item?.name ?? "空档"}</span>
                  {active && <em className="sync-tally-pill" aria-hidden="true">{playing ? "LIVE" : "监听"}</em>}
                </button>
              </div>;
            })}
            {!displayTracks.length && <div className="multicam-sync-preview-empty">当前母版没有可预览的机位。</div>}
          </div>
          {playbackError && <p role="alert" className="multicam-sync-error">{playbackError}</p>}
        </div>

      <div className="multicam-sync-divider" role="separator" aria-label="调整画面与轨道高度"
        aria-orientation="horizontal" aria-valuemin={minPreviewHeight} aria-valuemax={maxPreviewHeight}
        aria-valuenow={pictureHeight} tabIndex={0}
        onPointerDown={(event) => {
          if (event.button !== 0) return;
          event.preventDefault();
          event.currentTarget.focus();
          event.currentTarget.setPointerCapture(event.pointerId);
          resizeStart.current = { y: event.clientY, height: pictureHeight };
        }}
        onPointerMove={resizePicture}
        onPointerUp={(event) => {
          if (resizeStart.current) {
            const height = clamp(resizeStart.current.height + event.clientY - resizeStart.current.y,
              minPreviewHeight, maxPreviewHeight);
            setPreviewHeight(height);
            rememberMonitorSize(syncTimeline.project_id, "preview-height", height);
          }
          resizeStart.current = null;
          if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
        }}
        onLostPointerCapture={() => { resizeStart.current = null; }}
        onKeyDown={(event) => {
          const next = event.key === "ArrowUp" ? pictureHeight - 16
            : event.key === "ArrowDown" ? pictureHeight + 16
              : event.key === "Home" ? minPreviewHeight : event.key === "End" ? maxPreviewHeight : null;
          if (next === null) return;
          event.preventDefault();
          const height = clamp(next, minPreviewHeight, maxPreviewHeight);
          setPreviewHeight(height);
          rememberMonitorSize(syncTimeline.project_id, "preview-height", height);
        }}><span aria-hidden="true" /></div>
      <SyncTimelineViewport key={`${syncTimeline.project_id}:${compactView}`} timeline={reviewTimeline} rate={rate} frameAccurate={Boolean(confirmedRate)}
        cursor={reviewCursor} trackId={selectedTrack?.track_id ?? ""} playing={playing} canPlay={totalFrames > 1}
        onSeek={onSeek} onSelectTrack={selectAngle} onTogglePlay={togglePlay}
        onOpenRecordings={recordingsAvailable ? () => setInspector("audio") : undefined} />
      </div>
      {inspectorOpen && <>
        <div className="sync-inspection-grip" role="separator" aria-label="调整检查器宽度" aria-orientation="vertical"
          aria-valuemin={minInspectorWidth} aria-valuemax={maxInspectorWidth} aria-valuenow={inspectorWidth}
          aria-controls={inspectorId} tabIndex={0}
          onPointerDown={(event) => {
            if (event.button !== 0) return;
            event.preventDefault();
            event.currentTarget.focus();
            event.currentTarget.setPointerCapture(event.pointerId);
            inspectorResizeStart.current = { x: event.clientX, width: inspectorWidth };
          }}
          onPointerMove={(event) => {
            const start = inspectorResizeStart.current;
            if (start) resizeInspector(start.width + start.x - event.clientX, false);
          }}
          onPointerUp={(event) => {
            const start = inspectorResizeStart.current;
            if (start) resizeInspector(start.width + start.x - event.clientX, true);
            inspectorResizeStart.current = null;
          }}
          onLostPointerCapture={() => { inspectorResizeStart.current = null; }}
          onKeyDown={(event) => {
            const width = event.key === "ArrowLeft" ? inspectorWidth + 16
              : event.key === "ArrowRight" ? inspectorWidth - 16
                : event.key === "Home" ? minInspectorWidth : event.key === "End" ? maxInspectorWidth : null;
            if (width === null) return;
            event.preventDefault();
            event.stopPropagation();
            resizeInspector(width, true);
          }} />
        <aside className="sync-inspection-sidebar" id={inspectorId} aria-label="同步检查器" onKeyDown={(event) => {
          if (event.key === "Escape" && !event.nativeEvent.isComposing) { event.stopPropagation(); closeInspector(); }
        }}>
          <header>
            {baseUrl ? (
              <div className="sync-inspector-tabs" role="tablist" aria-label="检查器模式">
                <button type="button" role="tab" aria-selected={inspector === "clip"} onClick={() => setInspector("clip")}>片段偏移</button>
                {(recordingsAvailable || onAlignRecordings) && (
                  <button type="button" role="tab" aria-selected={inspector === "audio"} onClick={() => setInspector("audio")}>同期录音</button>
                )}
                <button type="button" role="tab" aria-selected={inspector === "manage"} onClick={() => setInspector("manage")}>同步整理</button>
              </div>
            ) : (
              <h3>片段信息</h3>
            )}
            <button type="button" className="secondary" aria-label="关闭检查器" onClick={closeInspector}>收起</button>
          </header>
          {inspector === "clip" ? <div className="multicam-sync-details">
            {clip ? (
              <dl className="sync-clip-summary">
                <dt>文件</dt><dd>{clip.name}</dd>
                <dt>机位 / 拍摄日</dt><dd>{clip.camera} / {clip.day}</dd>
                <dt>片段时长</dt><dd>{secondsLabel(clip.duration)}</dd>
              </dl>
            ) : <p>当前机位在播放头处没有片段。可在时间线上点选其他位置。</p>}
            {baseUrl && (clip || syncTimeline.offset_revision || nudgeMessage) ? (
              <section className="sync-offset-card" aria-label="帧级偏移修正">
                <div className="sync-offset-head">
                  <strong>帧级偏移修正</strong>
                  <span>修正版 r{syncTimeline.offset_revision ?? 0}</span>
                </div>
                {clip && <>
                  <div className="sync-offset-nudge" role="group" aria-label="增减帧偏移">
                    <button type="button" className="secondary" disabled={nudgeBusy} onClick={() => setNudgeDraft(v => v - 5)}>−5f</button>
                    <button type="button" className="secondary" disabled={nudgeBusy} onClick={() => setNudgeDraft(v => v - 1)}>−1f</button>
                    <span className="sync-offset-readout" data-dirty={nudgeDraft !== 0 || undefined}>{nudgeDraft > 0 ? `+${nudgeDraft}f` : `${nudgeDraft}f`}</span>
                    <button type="button" className="secondary" disabled={nudgeBusy} onClick={() => setNudgeDraft(v => v + 1)}>+1f</button>
                    <button type="button" className="secondary" disabled={nudgeBusy} onClick={() => setNudgeDraft(v => v + 5)}>+5f</button>
                  </div>
                  <label className="sync-offset-scope">
                    <span>传播范围</span>
                    <select value={nudgeScope} disabled={nudgeBusy} onChange={(e) => setNudgeScope(e.target.value as "single" | "following" | "track")}>
                      <option value="single">仅当前片段</option>
                      <option value="following">同机位此后全部（解决换电池漂移）</option>
                      <option value="track">整条机位轨道统一偏移</option>
                    </select>
                  </label>
                </>}
                <div className="sync-offset-actions">
                  {clip && <button type="button" disabled={nudgeBusy || nudgeDraft === 0} onClick={() => void commitOffset("clip")}>
                    {nudgeBusy ? "保存中…" : `保存为 r${(syncTimeline.offset_revision ?? 0) + 1}`}
                  </button>}
                  {clip && nudgeDraft !== 0 && <button type="button" className="secondary" disabled={nudgeBusy} onClick={() => setNudgeDraft(0)}>清零</button>}
                  {(syncTimeline.offset_revision ?? 0) > 0 && <button type="button" className="secondary" disabled={nudgeBusy} onClick={() => void undoLastOffset()}>撤销上一版</button>}
                </div>
                {nudgeMessage && <p className="sync-offset-status" role="status">{nudgeMessage}</p>}
              </section>
            ) : null}
            {clip && (
              <details className="sync-debug-telemetry">
                <summary>技术时间码详情</summary>
                <dl>
                  <dt>母版起点</dt><dd>{secondsLabel(clip.timeline_start)}</dd>
                  <dt>目标源内</dt><dd>{sourceTime.toFixed(6)}s</dd>
                  <dt>画面源内</dt><dd>{!selectedVisible ? "监听机位未显示" : displayedTime !== null ? `${displayedTime.toFixed(6)}s` : "等待画面"}</dd>
                  <dt>定位时间码</dt><dd>{confirmedRate ? timecode(reviewCursor, rate) : `${position.toFixed(3)}s`}</dd>
                  {compactView && <><dt>母版时间码</dt><dd>{timecode(cursor, rate)}</dd></>}
                  <dt>画面时间码</dt><dd data-testid="sync-presented-frame" data-frame={reviewPresentedFrame}>
                    {!selectedVisible ? "监听机位未显示" : reviewPresentedFrame !== undefined
                      ? confirmedRate ? timecode(reviewPresentedFrame, rate) : `${displayedTime?.toFixed(3)}s`
                      : frameCallbackSupported ? "等待画面定位" : "当前系统未提供显示帧时间"}</dd>
                  <dt>原始时码</dt><dd>{clip.timecode || "未记录"}</dd>
                  <dt>媒体匹配</dt><dd>{clip.media_clip_id ? "已关联项目媒体身份" : "待核实"}</dd>
                </dl>
              </details>
            )}
            {baseUrl && clip ? (
              <section className="sync-waveform-card" aria-label="声波峰值对齐预览">
                <div className="sync-offset-head">
                  <strong>音频声波峰值</strong>
                  <span>{waveformState === "ready" && clipWaveform ? `${clipWaveform.peaks.length} 采样点` : waveformState === "loading" ? "读取缓存…" : "按需生成"}</span>
                </div>
                {waveformState === "ready" && clipWaveform && clipWaveform.peaks.length > 0 ? (
                  <div
                    className="sync-waveform-canvas"
                    role="button"
                    tabIndex={0}
                    aria-label="点击声波跳转到对应位置"
                    onClick={(event) => {
                      const rect = event.currentTarget.getBoundingClientRect();
                      if (rect.width <= 0) return;
                      const ratio = clamp((event.clientX - rect.left) / rect.width, 0, 1);
                      const targetSec = clip.timeline_start + ratio * clip.duration;
                      const targetMasterFrame = toFrame(targetSec, rate);
                      onSeek(compactView ? toReviewFrame(targetMasterFrame, reviewGaps) : targetMasterFrame);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        togglePlay();
                      }
                    }}
                  >
                    <svg viewBox={`0 0 ${clipWaveform.peaks.length} 48`} preserveAspectRatio="none" aria-hidden="true">
                      <line x1="0" y1="24" x2={clipWaveform.peaks.length} y2="24" className="sync-waveform-centerline" />
                      {clipWaveform.peaks.map((peak, index) => {
                        const half = Math.max(1, Math.min(22, peak * 22));
                        return (
                          <line
                            key={index}
                            x1={index + 0.5}
                            x2={index + 0.5}
                            y1={24 - half}
                            y2={24 + half}
                            className={peak > 0.72 ? "sync-waveform-bar is-transient" : "sync-waveform-bar"}
                          />
                        );
                      })}
                    </svg>
                    <span
                      className="sync-waveform-playhead"
                      style={{ left: `${clamp((sourceTime / Math.max(0.01, clip.duration)) * 100, 0, 100)}%` }}
                    />
                  </div>
                ) : (
                  <div className="sync-waveform-empty">
                    <span>{waveformNote || (clip.media_clip_id ? "尚未缓存该片段声波，点击后通过后台任务生成（不阻塞检视）。" : "该片段尚未关联项目媒体 ID。")}</span>
                    {clip.media_clip_id ? (
                      <div className="sync-waveform-actions">
                        <button type="button" className="secondary" disabled={waveformState === "building"} onClick={() => void requestClipWaveform()}>
                          {waveformState === "building" ? "已提交任务…" : "生成实时声波"}
                        </button>
                        {waveformState === "building" ? (
                          <button type="button" className="secondary" onClick={() => {
                            if (!productionClient || !clip.media_clip_id) return;
                            void productionClient.waveform(syncTimeline.project_id, clip.media_clip_id, 256)
                              .then((payload) => { if (payload.peaks?.length) { setClipWaveform(payload); setWaveformState("ready"); setWaveformNote(""); } })
                              .catch(() => { setWaveformNote("波形仍在后台生成中，请稍候再试。"); });
                          }}>刷新波形</button>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                )}
              </section>
            ) : null}
            <div className="sync-master-info">
              <span>{syncTimeline.cameras.length ? `${syncTimeline.cameras.join(" / ")} 机位` : "暂无已识别机位"}</span>
            </div>
          </div> : inspector === "audio" ? (
            baseUrl && syncTimeline.recordings ? (
              <SyncRecordingMonitor
                baseUrl={baseUrl}
                timeline={syncTimeline}
                cursor={cursor}
                rate={confirmedRate}
                playingVideo={playing}
                onFollowChange={setFollowingRecording}
                onSplitPanChange={setSplitPanAudition}
                onTimelineUpdated={onTimelineUpdated}
                onAlignRecordings={onAlignRecordings}
                aligningRecordings={aligningRecordings}
                selectedMediaId={selectedTriageMediaId}
                clipWaveform={clipWaveform}
                onSeekFrame={(frame) => onSeek(compactView ? toReviewFrame(frame, reviewGaps) : frame)}
                onStartVideo={() => { const video = videoRef.current; if (video?.paused) playVideo(video); }}
                onAudition={() => videoRef.current?.pause()}
              />
            ) : (
              <div className="multicam-sync-details sync-manage-panel">
                <p>当前项目尚未完成独立原 WAV 录音对齐。</p>
                {onAlignRecordings && (
                  <button type="button" disabled={aligningRecordings} onClick={onAlignRecordings}>
                    {aligningRecordings ? "正在对轨…" : "立即自动对齐同期录音"}
                  </button>
                )}
              </div>
            )
          ) : (
            <div className="multicam-sync-details sync-manage-panel">
              <section className="sync-manage-section" aria-label="对轨与目录">
                <h4>对轨与素材目录</h4>
                {onAlignRecordings && (
                  <div className="sync-manage-action-row">
                    <div>
                      <strong>仅重新对齐同期录音</strong>
                      <small>保留现有 {syncTimeline.clip_count.toLocaleString()} 条视频同步，只用刚杆引擎重跑独立 WAV 对轨，打包为干净麦位轨。</small>
                    </div>
                    <button type="button" disabled={aligningRecordings} onClick={onAlignRecordings}>
                      {aligningRecordings ? "对轨中…" : "重新对轨"}
                    </button>
                  </div>
                )}
                <div className="sync-manage-secondary-actions">
                  {onRepair && <button type="button" className="secondary" onClick={onRepair}>素材目录 / 换盘重连</button>}
                  {onOpenSyncTask && <button type="button" className="secondary" onClick={onOpenSyncTask}>查看任务详情</button>}
                </div>
                {onMulticamSync && (
                  <div className="sync-manage-danger-row">
                    <small>重算全部视频在草稿区进行，完成后才替换当前母版，中途取消不影响现有同步。</small>
                    <button type="button" className="secondary" onClick={onMulticamSync}>重算全部视频同步…</button>
                  </div>
                )}
              </section>

              <section className="sync-manage-section" aria-label="同步后后台整理">
                <div className="sync-manage-section-head">
                  <h4>同步后后台整理</h4>
                  {transcribeActive ? (
                    <button type="button" className="secondary" disabled={transcribeBusy} onClick={() => void cancelManageTranscribe()}>
                      {transcribeBusy ? "停止中…" : "停止转写"}
                    </button>
                  ) : (
                    <button type="button" className="secondary" disabled={transcribeBusy} onClick={() => void startManageTranscribe()}>
                      {transcribeBusy ? "提交中…" : transcribeTask?.status === "completed" ? "补转未缓存 Take" : "立即转写对白"}
                    </button>
                  )}
                </div>
                <p className="sync-manage-hint">不影响同步工程交付；与「设置 → 本地 AI」共用同一套开关。</p>
                <div className="sync-manage-toggles">
                  <label className="sync-manage-toggle-row">
                    <input
                      type="checkbox"
                      checked={Boolean(runtimeSettings?.auto_transcribe_after_sync)}
                      disabled={runtimeSaving || !runtimeSettings}
                      onChange={(event) => void toggleManageRuntime("auto_transcribe_after_sync", event.target.checked)}
                    />
                    <span>
                      <strong>同步后自动转写对白</strong>
                      <small>每个 Take 转 1 条代表轨，完成后可按台词秒筛素材</small>
                    </span>
                  </label>
                  <label className="sync-manage-toggle-row">
                    <input
                      type="checkbox"
                      checked={Boolean(runtimeSettings?.local_vision_enabled)}
                      disabled={runtimeSaving || !runtimeSettings}
                      onChange={(event) => void toggleManageRuntime("local_vision_enabled", event.target.checked)}
                    />
                    <span>
                      <strong>画面与景别分析（按需）</strong>
                      <small>后台识别特写/近景与动作</small>
                    </span>
                  </label>
                  <label className="sync-manage-toggle-row">
                    <input
                      type="checkbox"
                      checked={Boolean(runtimeSettings?.face_identity_enabled || runtimeSettings?.speaker_identity_enabled)}
                      disabled={runtimeSaving || !runtimeSettings}
                      onChange={(event) => void toggleManageRuntime("identity", event.target.checked)}
                    />
                    <span>
                      <strong>人脸与声纹演员归类（按需）</strong>
                      <small>后台按演员自动聚合同角色镜头</small>
                    </span>
                  </label>
                </div>
                {transcribeActive ? (
                  <div className="multicam-sync-progress">
                    <div>
                      <span>{transcribeTask?.message || "正在后台转写对白…"}</span>
                      {transcribeDone !== null && transcribeTotal !== null ? <strong>{transcribeDone}/{transcribeTotal}</strong> : null}
                    </div>
                    {transcribeDone !== null && transcribeTotal !== null ? (
                      <progress value={transcribeDone} max={transcribeTotal} aria-label="对白转写进度" />
                    ) : null}
                  </div>
                ) : transcribeTask?.status === "completed" && onOpenTakes ? (
                  <button type="button" className="secondary" onClick={onOpenTakes}>去 Take 镜次按台词搜素材</button>
                ) : null}
                {runtimeNotice ? <p className="multicam-sync-error" role="alert">{runtimeNotice}</p> : null}
              </section>
            </div>
          )}
        </aside>
      </>}
      </div>

      {showDelivery ? <div className="multicam-sync-export">
        <div className="multicam-sync-export-heading">
          <div><strong>同步工程 · 已生成文件</strong><p>复用同步引擎的现有导出文件，不需要先完成场记或选片。</p></div>
          <span>外部 NLE 导入仍需实测</span>
        </div>
        {artifacts ? (
          <div className="multicam-sync-export-list">
            {artifacts.artifacts.map((item) => (
              <div className="multicam-sync-export-item" key={item.target}>
                <div><strong>{item.label}</strong><span>{item.format} · {item.filename}</span></div>
                <button type="button" className="secondary"
                  disabled={!item.available || !isTauri() || Boolean(revealBusy)}
                  onClick={() => void reveal(item.local_path, item.target)}
                >{revealBusy === item.target ? "打开中…" : item.available ? item.stale ? "显示旧版文件" : "显示工程文件" : syncDeliveryFileLabel(item)}</button>
              </div>
            ))}
          </div>
        ) : <p className="multicam-sync-export-hint">{artifactError ? "读取交付清单失败，请检查 Host 连接。" : "正在检查同步引擎生成的交付文件…"}</p>}
        {artifactError ? <p role="alert" className="multicam-sync-error">{artifactError}</p> : null}
        <p className="multicam-sync-export-hint">多轨可导入不等于原生多机位可切换；剪映版本兼容及四款剪辑软件的实际导入尚未验收。缺少文件时不要把工程标记为已交付。</p>
      </div> : null}
    </section>
  );
}
