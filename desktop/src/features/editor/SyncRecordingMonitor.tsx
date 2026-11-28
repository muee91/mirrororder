import { isTauri } from "@tauri-apps/api/core";
import { open as openDialog } from "@tauri-apps/plugin-dialog";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { DesktopClient } from "../../api/desktop";
import { errorMessage, HostConnection } from "../../api/host";
import { ProductionClient, type WaveformPayload } from "../../api/production";
import { ProjectTaskClient } from "../../api/tasks";
import {
  SyncTimelineClient,
  type MulticamSyncTimeline,
  type SyncRecordingCandidate,
  type SyncRecordingSuggestion,
  type SyncTriageBucket,
} from "../../api/syncTimeline";
import type { FrameRate } from "../../api/timeline";
import { recordingForMasterFrame, recordingKey, recordingSecondsAtMasterFrame, shouldSeekRecording } from "./syncRecordingClock";

interface Props {
  baseUrl: string;
  timeline: MulticamSyncTimeline;
  cursor: number;
  rate: FrameRate | null;
  playingVideo: boolean;
  onAudition: () => void;
  onStartVideo?: () => void;
  onFollowChange?: (following: boolean) => void;
  onSplitPanChange?: (split: boolean) => void;
  onTimelineUpdated?: () => void;
  selectedMediaId?: string;
  clipWaveform?: WaveformPayload | null;
  onSeekFrame?: (frame: number) => void;
}

type TriageFilter = "all" | SyncTriageBucket;

export function SyncRecordingMonitor({
  baseUrl,
  timeline,
  cursor,
  rate,
  playingVideo,
  onAudition,
  onStartVideo,
  onFollowChange,
  onSplitPanChange,
  onTimelineUpdated,
  selectedMediaId,
  clipWaveform,
  onSeekFrame,
}: Props) {
  const recordings = timeline.recordings!;
  const candidates = recordings.candidates ?? [];
  const triageSummary = recordings.triage_summary;
  const [triageFilter, setTriageFilter] = useState<TriageFilter>("all");
  const [preferredKey, setPreferredKey] = useState("");
  const [candidateKey, setCandidateKey] = useState("");
  const [selectedChannel, setSelectedChannel] = useState<"mix" | number>("mix");
  const [followVideo, setFollowVideo] = useState(false);
  const [splitPan, setSplitPan] = useState(false);
  const [error, setError] = useState("");
  const [loadKey, setLoadKey] = useState(0);
  const [confirming, setConfirming] = useState("");
  const [confirmError, setConfirmError] = useState("");
  const [recNudgeDraft, setRecNudgeDraft] = useState(0);
  const [recNudgeScope, setRecNudgeScope] = useState<"single" | "following" | "track">("single");
  const [recNudgeBusy, setRecNudgeBusy] = useState(false);
  const [recNudgeMessage, setRecNudgeMessage] = useState("");
  const [suggestBusy, setSuggestBusy] = useState(false);
  const [suggestion, setSuggestion] = useState<SyncRecordingSuggestion | null>(null);
  const [suggestError, setSuggestError] = useState("");
  const [recWaveform, setRecWaveform] = useState<WaveformPayload | null>(null);
  const [recWaveState, setRecWaveState] = useState<"idle" | "loading" | "missing" | "building" | "ready">("idle");
  const [recWaveNote, setRecWaveNote] = useState("");
  const [alignBusy, setAlignBusy] = useState(false);
  const [alignTaskId, setAlignTaskId] = useState("");
  const [alignStatusText, setAlignStatusText] = useState("");
  const [alignError, setAlignError] = useState("");
  const unscannedRootNames = timeline.unscanned_root_names ?? [];
  const followRef = useRef(false);
  const starting = useRef(false);
  const player = useRef<HTMLAudioElement | null>(null);
  const audioGraphRef = useRef<{
    ctx: AudioContext;
    source: MediaElementAudioSourceNode;
    splitter: ChannelSplitterNode | null;
    panner: StereoPannerNode;
    el: HTMLAudioElement;
  } | null>(null);

  const placement = useMemo(
    () => recordingForMasterFrame(recordings.placements, cursor, preferredKey, followVideo),
    [recordings.placements, cursor, preferredKey, followVideo],
  );
  const activeCandidate = useMemo(() => {
    if (candidateKey.startsWith("candidate:")) {
      const mid = candidateKey.slice("candidate:".length);
      return candidates.find(c => c.media_id === mid) ?? null;
    }
    return null;
  }, [candidateKey, candidates]);

  useEffect(() => {
    if (!selectedMediaId) return;
    const placed = recordings.placements.find(p => p.media_id === selectedMediaId);
    if (placed) {
      setPreferredKey(recordingKey(placed));
      setCandidateKey("");
    } else if (candidates.some(c => c.media_id === selectedMediaId && c.status === "unverified_candidate")) {
      setCandidateKey(`candidate:${selectedMediaId}`);
    }
  }, [selectedMediaId, recordings.placements, candidates]);

  const activeMediaId = activeCandidate?.media_id ?? placement?.media_id ?? "";
  const activeMeta = useMemo(
    () => candidates.find(c => c.media_id === activeMediaId),
    [candidates, activeMediaId],
  );
  const channelCount = Math.max(1, Number(activeMeta?.channels ?? recWaveform?.channel_count ?? 1));

  useEffect(() => {
    setSelectedChannel("mix");
    setSuggestion(null);
    setSuggestError("");
    setRecNudgeDraft(0);
  }, [activeMediaId]);

  const sourceSeconds = activeCandidate ? 0 : recordingSecondsAtMasterFrame(placement, cursor, rate);
  const taskId = timeline.task?.task_id || "";
  const playback = useMemo(() => {
    if (!taskId || !rate) return "";
    const targetId = activeCandidate?.media_id ?? placement?.media_id;
    if (!targetId) return "";
    return new HostConnection(baseUrl).mediaUrl(timeline.project_id, "sync-recording:" + targetId)
      + "?sync_task_id=" + encodeURIComponent(taskId);
  }, [baseUrl, timeline.project_id, taskId, activeCandidate, placement, rate]);

  const productionClient = useMemo(() => baseUrl ? new ProductionClient(baseUrl) : null, [baseUrl]);

  useEffect(() => {
    if (!productionClient || !activeMediaId) {
      setRecWaveform(null);
      setRecWaveState("idle");
      return;
    }
    let cancelled = false;
    setRecWaveState("loading");
    setRecWaveNote("");
    void productionClient.waveform(timeline.project_id, `sync-recording:${activeMediaId}`, 256, selectedChannel)
      .then((payload) => {
        if (cancelled) return;
        if (payload.peaks?.length) {
          setRecWaveform(payload);
          setRecWaveState("ready");
        } else {
          setRecWaveform(null);
          setRecWaveState("missing");
        }
      })
      .catch(() => {
        if (cancelled) return;
        setRecWaveform(null);
        setRecWaveState("missing");
      });
    return () => { cancelled = true; };
  }, [productionClient, timeline.project_id, activeMediaId, selectedChannel]);

  async function requestRecWaveform(): Promise<void> {
    if (!productionClient || !activeMediaId || recWaveState === "building") return;
    setRecWaveState("building");
    setRecWaveNote("正在后台提取同期 WAV 声波…");
    try {
      await productionClient.buildWaveform(timeline.project_id, `sync-recording:${activeMediaId}`, 256, selectedChannel);
      for (let i = 0; i < 15; i++) {
        await new Promise(resolve => globalThis.setTimeout(resolve, 900));
        try {
          const payload = await productionClient.waveform(timeline.project_id, `sync-recording:${activeMediaId}`, 256, selectedChannel);
          if (payload.peaks?.length) {
            setRecWaveform(payload);
            setRecWaveState("ready");
            setRecWaveNote("");
            return;
          }
        } catch {
          // continue polling
        }
      }
      setRecWaveNote("声波仍在后台提取中，请稍候切换声道或重选录音刷新。");
    } catch (reason) {
      setRecWaveState("missing");
      setRecWaveNote(reason instanceof Error ? reason.message : "无法生成录音波形");
    }
  }

  function setFollow(next: boolean, nextSplit = false): void {
    followRef.current = next;
    setFollowVideo(next);
    setSplitPan(next && nextSplit);
    onFollowChange?.(next);
    onSplitPanChange?.(next && nextSplit);
    setError("");
    if (!next) player.current?.pause();
  }

  // Route selected poly-WAV channel & stereo pan (+1 right ear in split-pan mode)
  useEffect(() => {
    const audio = player.current;
    if (!audio) return;
    const needGraph = splitPan || typeof selectedChannel === "number";
    if (!needGraph) {
      if (audioGraphRef.current && audioGraphRef.current.el === audio) {
        audioGraphRef.current.panner.pan.value = 0;
      }
      return;
    }
    try {
      const AudioCtx = globalThis.AudioContext || (globalThis as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!AudioCtx) return;
      if (!audioGraphRef.current || audioGraphRef.current.el !== audio) {
        const ctx = new AudioCtx();
        const source = ctx.createMediaElementSource(audio);
        const panner = ctx.createStereoPanner();
        source.connect(panner).connect(ctx.destination);
        audioGraphRef.current = { ctx, source, splitter: null, panner, el: audio };
      }
      const graph = audioGraphRef.current;
      if (graph.ctx.state === "suspended") void graph.ctx.resume().catch(() => undefined);
      graph.source.disconnect();
      if (graph.splitter) graph.splitter.disconnect();
      if (typeof selectedChannel === "number" && channelCount > 1 && typeof graph.ctx.createChannelSplitter === "function") {
        const splitter = graph.ctx.createChannelSplitter(channelCount);
        graph.splitter = splitter;
        graph.source.connect(splitter);
        splitter.connect(graph.panner, Math.min(selectedChannel, channelCount - 1), 0);
      } else {
        graph.source.connect(graph.panner);
      }
      graph.panner.pan.value = splitPan ? 1 : 0;
    } catch {
      // Fallback: continue normal playback if Web Audio routing is unavailable.
    }
  }, [splitPan, selectedChannel, channelCount, playback]);

  const beginAudio = useCallback((audio: HTMLAudioElement) => {
    if (starting.current) return;
    starting.current = true;
    try {
      void Promise.resolve(audio.play()).catch((reason: unknown) => {
        if (audio !== player.current || (reason instanceof DOMException && reason.name === "AbortError")) return;
        followRef.current = false;
        setFollowVideo(false);
        onFollowChange?.(false);
        setError(reason instanceof DOMException && reason.name === "NotAllowedError"
          ? "系统阻止了自动播放。可点击下方录音播放器授权，或独立试听。"
          : "同期录音未能跟随画面播放。可切换为独立试听。");
      }).finally(() => { starting.current = false; });
    } catch {
      starting.current = false;
      followRef.current = false;
      setFollowVideo(false);
      onFollowChange?.(false);
      setError("同期录音未能启动。请检查本机媒体。");
    }
  }, [onFollowChange]);

  useEffect(() => {
    if (!followVideo || activeCandidate) return;
    const audio = player.current;
    if (!audio) return;
    if (sourceSeconds === null) { audio.pause(); return; }
    if (audio.readyState < 1) return;
    const end = Number.isFinite(audio.duration) ? Math.max(0, audio.duration - 0.000001) : sourceSeconds;
    const wanted = Math.min(sourceSeconds, end);
    if (shouldSeekRecording(audio.currentTime, wanted, playingVideo)) audio.currentTime = wanted;
    if (!playingVideo) {
      if (!audio.paused) audio.pause();
    } else if (audio.paused) beginAudio(audio);
  }, [followVideo, activeCandidate, sourceSeconds, playingVideo, playback, beginAudio]);

  useEffect(() => () => {
    player.current?.pause();
    onFollowChange?.(false);
    onSplitPanChange?.(false);
    if (audioGraphRef.current) {
      void audioGraphRef.current.ctx.close().catch(() => undefined);
      audioGraphRef.current = null;
    }
  }, [onFollowChange, onSplitPanChange]);

  function openLinkedMode(enableSplit = false): void {
    if (!rate || !playback) return;
    setFollow(true, enableSplit);
    const audio = player.current;
    if (audio && sourceSeconds !== null) {
      if (audio.readyState >= 1) audio.currentTime = sourceSeconds;
      if (!playingVideo) onStartVideo?.();
      beginAudio(audio);
    }
  }

  async function confirmCandidate(candidate: SyncRecordingCandidate, atFrame: number): Promise<void> {
    if (!rate || confirming) return;
    setConfirming(candidate.media_id);
    setConfirmError("");
    try {
      await new SyncTimelineClient(baseUrl).confirmRecordingPlacement(timeline.project_id, {
        media_id: candidate.media_id,
        at: atFrame,
        source: 0,
        expected_revision: recordings.alignment_revision ?? 0,
      });
      setCandidateKey("");
      setSuggestion(null);
      onTimelineUpdated?.();
    } catch (reason) {
      setConfirmError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setConfirming("");
    }
  }

  async function runForceMatch(): Promise<void> {
    if (!activeCandidate || suggestBusy) return;
    setSuggestBusy(true);
    setSuggestError("");
    setSuggestion(null);
    try {
      const result = await new SyncTimelineClient(baseUrl).suggestRecordingNear(timeline.project_id, {
        media_id: activeCandidate.media_id,
        center_frame: cursor,
        window_seconds: 15,
        channel: selectedChannel,
      });
      setSuggestion(result);
    } catch (reason) {
      setSuggestError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setSuggestBusy(false);
    }
  }

  async function commitRecordingOffset(): Promise<void> {
    if (!placement || !recNudgeDraft || recNudgeBusy) return;
    setRecNudgeBusy(true);
    setRecNudgeMessage("");
    try {
      await new SyncTimelineClient(baseUrl).applyOffset(timeline.project_id, {
        target_kind: "recording",
        scope: recNudgeScope,
        delta_frames: recNudgeDraft,
        media_id: placement.media_id,
        expected_revision: timeline.offset_revision ?? 0,
      });
      setRecNudgeDraft(0);
      setRecNudgeMessage(`已保存录音偏移 r${(timeline.offset_revision ?? 0) + 1}。交付文件需重新生成。`);
      onTimelineUpdated?.();
    } catch (reason) {
      setRecNudgeMessage(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setRecNudgeBusy(false);
    }
  }

  async function undoRecordingOffset(): Promise<void> {
    if (recNudgeBusy || !(timeline.offset_revision ?? 0)) return;
    setRecNudgeBusy(true);
    setRecNudgeMessage("");
    try {
      await new SyncTimelineClient(baseUrl).undoOffset(timeline.project_id, timeline.offset_revision ?? 0);
      setRecNudgeDraft(0);
      setRecNudgeMessage("已回退上一版偏移修正");
      onTimelineUpdated?.();
    } catch (reason) {
      setRecNudgeMessage(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setRecNudgeBusy(false);
    }
  }

  const filteredCandidates = useMemo(() => {
    const unplaced = candidates.filter(
      c => c.status === "unverified_candidate" && !recordings.placements.some(p => p.media_id === c.media_id),
    );
    if (triageFilter === "all") return unplaced;
    return unplaced.filter(c => c.triage === triageFilter);
  }, [candidates, recordings.placements, triageFilter]);

  useEffect(() => {
    if (!baseUrl) return;
    let disposed = false;
    void new ProjectTaskClient(baseUrl).list(timeline.project_id).then((rows) => {
      if (disposed) return;
      const active = rows.find((item) => item.type === "align_recordings" && (item.status === "queued" || item.status === "running"));
      if (active?.task_id) {
        setAlignTaskId(active.task_id);
        setAlignStatusText(active.message || "正在扫描并自动对齐独立 WAV…");
      }
    }).catch(() => undefined);
    return () => { disposed = true; };
  }, [baseUrl, timeline.project_id]);

  useEffect(() => {
    if (!baseUrl || !alignTaskId) return;
    let disposed = false;
    let timer: ReturnType<typeof globalThis.setTimeout> | undefined;
    const taskClient = new ProjectTaskClient(baseUrl);
    const poll = async () => {
      try {
        const rows = await taskClient.list(timeline.project_id);
        if (disposed) return;
        const current = rows.find((item) => item.task_id === alignTaskId);
        if (!current) {
          setAlignTaskId("");
          return;
        }
        if (current.status === "queued" || current.status === "running") {
          setAlignStatusText(current.message || "正在扫描并自动对齐独立 WAV…");
          timer = globalThis.setTimeout(() => { void poll(); }, 1500);
          return;
        }
        setAlignTaskId("");
        if (current.status === "completed") {
          setAlignError("");
          setAlignStatusText(current.message || "独立录音对齐完成。");
          onTimelineUpdated?.();
        } else {
          setAlignStatusText("");
          setAlignError(current.error || current.message || "独立录音对齐未完成");
        }
      } catch {
        if (!disposed) timer = globalThis.setTimeout(() => { void poll(); }, 2500);
      }
    };
    timer = globalThis.setTimeout(() => { void poll(); }, 1000);
    return () => {
      disposed = true;
      if (timer !== undefined) globalThis.clearTimeout(timer);
    };
  }, [alignTaskId, baseUrl, onTimelineUpdated, timeline.project_id]);

  async function startRecordingAlign(): Promise<void> {
    if (!baseUrl || alignBusy || Boolean(alignTaskId)) return;
    setAlignBusy(true);
    setAlignError("");
    try {
      const task = await new DesktopClient(baseUrl).alignRecordings(timeline.project_id);
      setAlignTaskId(String(task.task_id || ""));
      setAlignStatusText("正在扫描已登记目录并自动对齐独立 WAV（不重跑视频同步）…");
    } catch (reason) {
      setAlignError(errorMessage(reason));
    } finally {
      setAlignBusy(false);
    }
  }

  async function addRecordingFolderAndAlign(): Promise<void> {
    if (!baseUrl || !isTauri() || alignBusy || Boolean(alignTaskId)) return;
    setAlignBusy(true);
    setAlignError("");
    try {
      const selected = await openDialog({
        directory: true,
        multiple: true,
        title: "选择同期录音文件夹（WAV 所在目录）",
      });
      const picked = Array.isArray(selected) ? selected : typeof selected === "string" ? [selected] : [];
      if (!picked.length) return;
      await new DesktopClient(baseUrl).saveSourceRoots(timeline.project_id, picked, false);
      const task = await new DesktopClient(baseUrl).alignRecordings(timeline.project_id);
      setAlignTaskId(String(task.task_id || ""));
      setAlignStatusText("已添加录音目录，正在扫描并自动对齐独立 WAV…");
    } catch (reason) {
      setAlignError(errorMessage(reason));
    } finally {
      setAlignBusy(false);
    }
  }

  const hasRecordedTime = Boolean(rate);
  return <div className="sync-recording-monitor multicam-sync-details">
    <p>{recordings.candidate_count} 条已发现 · {recordings.unplaced_count} 条未上轨
      {recordings.invalid_count > 0 && " · " + recordings.invalid_count + " 条空文件或无法读取"}</p>

    {(recordings.placements.length === 0 && candidates.length === 0) || unscannedRootNames.length > 0 || Boolean(alignTaskId) || Boolean(alignStatusText) || Boolean(alignError) ? (
      <section className="sync-recording-source-card" aria-label="同期录音来源与对齐">
        {alignTaskId ? (
          <p role="status">{alignStatusText || "正在扫描并自动对齐独立 WAV…"}</p>
        ) : unscannedRootNames.length > 0 ? (
          <p role="status">已登记新目录「{unscannedRootNames.join("、")}」，尚未扫描其中的独立 WAV 录音。</p>
        ) : alignStatusText ? (
          <p role="status">{alignStatusText}</p>
        ) : recordings.placements.length === 0 && candidates.length === 0 ? (
          <p role="status">当前同步目录未发现独立 WAV 录音；如果录音存放在独立文件夹，可直接添加目录并自动对轨（不重跑视频同步）。</p>
        ) : null}
        {alignError ? <p role="alert" className="sync-offset-status">{alignError}</p> : null}
        <div className="sync-recording-force-actions">
          {unscannedRootNames.length > 0 ? (
            <button type="button" disabled={alignBusy || Boolean(alignTaskId)} onClick={() => void startRecordingAlign()}>
              {alignTaskId ? "对齐中…" : `扫描并对齐「${unscannedRootNames.join("、")}」`}
            </button>
          ) : null}
          {isTauri() ? (
            <button
              type="button"
              className={unscannedRootNames.length > 0 ? "secondary" : undefined}
              disabled={alignBusy || Boolean(alignTaskId)}
              onClick={() => void addRecordingFolderAndAlign()}
            >
              {alignBusy ? "选择中…" : "添加录音目录…"}
            </button>
          ) : null}
          {unscannedRootNames.length === 0 && (recordings.placements.length > 0 || candidates.length > 0) ? (
            <button type="button" className="secondary" disabled={alignBusy || Boolean(alignTaskId)} onClick={() => void startRecordingAlign()}>
              {alignTaskId ? "对齐中…" : "重新扫描并对齐"}
            </button>
          ) : null}
        </div>
      </section>
    ) : null}

    {triageSummary && (
      <div className="sync-recording-triage-tabs" role="tablist" aria-label="录音分诊筛选">
        <button type="button" role="tab" aria-selected={triageFilter === "all"} onClick={() => setTriageFilter("all")}>全部</button>
        <button type="button" role="tab" aria-selected={triageFilter === "needs_review"} onClick={() => setTriageFilter("needs_review")}>需核对 {triageSummary.needs_review}</button>
        <button type="button" role="tab" aria-selected={triageFilter === "unmatched"} onClick={() => setTriageFilter("unmatched")}>未匹配 {triageSummary.unmatched}</button>
        <button type="button" role="tab" aria-selected={triageFilter === "locked"} onClick={() => setTriageFilter("locked")}>已锁定 {triageSummary.locked}</button>
      </div>
    )}

    {recordings.placements.length > 0 && <label>
      监听录音
      <select aria-label="监听录音" value={placement ? recordingKey(placement) : ""} onChange={(event) => {
        setError("");
        setCandidateKey("");
        setPreferredKey(event.target.value);
      }}>
        <option value="">选择已上轨录音</option>
        {recordings.placements.map((row) =>
          <option key={recordingKey(row)} value={recordingKey(row)}>
            {row.name} · 母版第 {row.at} 帧{row.triage === "needs_review" ? "（建议复核）" : ""}
          </option>)}
      </select>
    </label>}
    {recordings.placements.length === 0 && <p role="status">当前母版尚无可试听的同期声上轨片段。</p>}

    {filteredCandidates.length > 0 && <section className="sync-recording-candidates" aria-label="待确认录音">
      <label>
        待确认录音
        <select aria-label="待确认录音" value={candidateKey} onChange={(event) => setCandidateKey(event.target.value)}>
          <option value="">选择待确认 WAV</option>
          {filteredCandidates.map(candidate =>
            <option key={candidate.media_id} value={`candidate:${candidate.media_id}`}>
              {candidate.name}{candidate.channels && candidate.channels > 1 ? ` (${candidate.channels}ch)` : ""}{candidate.reason_label ? ` · ${candidate.reason_label}` : ""}
            </option>)}
        </select>
      </label>
      {activeCandidate && (
        <div className="sync-recording-force-actions">
          <button type="button" className="secondary" disabled={suggestBusy || !rate} onClick={() => void runForceMatch()}>
            {suggestBusy ? "吸附计算中…" : "在播放头附近自动寻找对齐 (±15s)"}
          </button>
          <button type="button" disabled={Boolean(confirming) || !rate} onClick={() => void confirmCandidate(activeCandidate, cursor)}>
            {confirming === activeCandidate.media_id ? "保存中…" : "放到播放头"}
          </button>
        </div>
      )}
      {suggestError && <p role="alert" className="sync-offset-status">{suggestError}</p>}
      {suggestion && (
        <div className="sync-recording-suggestion" role="status">
          {suggestion.matched && suggestion.suggested_at_frame !== undefined ? (
            <>
              <p>{suggestion.message}</p>
              <div className="sync-recording-force-actions">
                {onSeekFrame && (
                  <button type="button" className="secondary" onClick={() => onSeekFrame(suggestion.suggested_at_frame!)}>
                    跳到建议位置（第 {suggestion.suggested_at_frame} 帧）
                  </button>
                )}
                {activeCandidate && (
                  <button type="button" disabled={Boolean(confirming)} onClick={() => void confirmCandidate(activeCandidate, suggestion.suggested_at_frame!)}>
                    {confirming === activeCandidate.media_id ? "保存中…" : "确认写入建议位置"}
                  </button>
                )}
              </div>
            </>
          ) : (
            <p>{suggestion.reason || "附近窗口未找到可靠声波匹配。"}</p>
          )}
        </div>
      )}
      {confirmError && <p role="alert">{confirmError}</p>}
    </section>}

    {channelCount > 1 && activeMediaId && (
      <label className="sync-recording-channel-select">
        poly-WAV 声道
        <select aria-label="poly-WAV 声道" value={String(selectedChannel)} onChange={(e) => {
          const val = e.target.value;
          setSelectedChannel(val === "mix" ? "mix" : Number(val));
        }}>
          <option value="mix">全部声道混音 ({channelCount}ch)</option>
          {Array.from({ length: channelCount }, (_, idx) => (
            <option key={idx} value={String(idx)}>Ch {idx + 1}</option>
          ))}
        </select>
      </label>
    )}

    {recordings.placements.length > 0 && <div className="sync-recording-mode" role="group" aria-label="同期录音试听模式">
      <button type="button" aria-pressed={!followVideo} onClick={() => setFollow(false, false)}>独立试听</button>
      <button type="button" aria-pressed={followVideo && !splitPan} disabled={!hasRecordedTime || !playback}
        onClick={() => openLinkedMode(false)}>跟随画面</button>
      <button type="button" aria-pressed={followVideo && splitPan} disabled={!hasRecordedTime || !playback}
        title="左耳放机内参考音、右耳放同期 WAV，1 帧误差立刻可听出相位回声"
        onClick={() => openLinkedMode(true)}>声相分裂</button>
    </div>}

    {playback && <>
      <audio ref={player} key={playback + ":" + String(placement?.at ?? 0) + ":" + String(loadKey)} src={playback}
        preload="metadata" controls aria-label="同期录音播放器"
        onLoadedMetadata={(event) => {
          if (!followRef.current || sourceSeconds === null) return;
          event.currentTarget.currentTime = sourceSeconds;
          if (playingVideo) beginAudio(event.currentTarget);
        }}
        onPlay={() => {
          if (followRef.current && !playingVideo && !starting.current) {
            setFollow(false);
            onAudition();
          } else if (!followRef.current) onAudition();
        }}
        onError={() => {
          if (followRef.current) setFollow(false);
          setError("无法读取当前设备上的同期 WAV。");
        }} />
      {!activeCandidate && (
        <div className="sync-recording-force-actions">
          <button type="button" className="secondary" disabled={sourceSeconds === null}
            onClick={() => { if (player.current && sourceSeconds !== null) player.current.currentTime = sourceSeconds; }}>
            定位到画面播放头
          </button>
          {placement && onSeekFrame ? (
            <button type="button" className="secondary" onClick={() => onSeekFrame(placement.at)}>
              跳到该录音起点
            </button>
          ) : null}
        </div>
      )}
    </>}

    {activeMediaId && (
      <section className="sync-waveform-card" aria-label="双轨声波对照">
        <div className="sync-offset-head">
          <strong>同期 WAV 声波</strong>
          <span>{typeof selectedChannel === "number" ? `Ch ${selectedChannel + 1}` : "混音"}</span>
        </div>
        {clipWaveform?.peaks?.length ? (
          <div className="sync-waveform-canvas sync-waveform-reference" aria-label="机内参考音声波">
            <svg viewBox={`0 0 ${clipWaveform.peaks.length} 32`} preserveAspectRatio="none" aria-hidden="true">
              <line x1="0" y1="16" x2={clipWaveform.peaks.length} y2="16" className="sync-waveform-centerline" />
              {clipWaveform.peaks.map((peak, index) => {
                const half = Math.max(1, Math.min(14, peak * 14));
                return <line key={index} x1={index + 0.5} x2={index + 0.5} y1={16 - half} y2={16 + half} className="sync-waveform-bar" />;
              })}
            </svg>
          </div>
        ) : null}
        {recWaveState === "ready" && recWaveform?.peaks?.length ? (
          <div className="sync-waveform-canvas" aria-label="同期 WAV 声波">
            <svg viewBox={`0 0 ${recWaveform.peaks.length} 40`} preserveAspectRatio="none" aria-hidden="true">
              <line x1="0" y1="20" x2={recWaveform.peaks.length} y2="20" className="sync-waveform-centerline" />
              {recWaveform.peaks.map((peak, index) => {
                const half = Math.max(1, Math.min(18, peak * 18));
                return <line key={index} x1={index + 0.5} x2={index + 0.5} y1={20 - half} y2={20 + half} className={peak > 0.72 ? "sync-waveform-bar is-transient" : "sync-waveform-bar"} />;
              })}
            </svg>
          </div>
        ) : (
          <div className="sync-waveform-empty">
            <span>{recWaveNote || "尚未提取该录音波形，按需后台生成（不阻塞播放）。"}</span>
            <button type="button" className="secondary" disabled={recWaveState === "building"} onClick={() => void requestRecWaveform()}>
              {recWaveState === "building" ? "生成中…" : "生成录音波形"}
            </button>
          </div>
        )}
      </section>
    )}

    {placement && !activeCandidate && (
      <section className="sync-offset-card" aria-label="录音帧级偏移微调">
        <div className="sync-offset-head">
          <strong>录音帧级偏移微调</strong>
          <span>修正版 r{timeline.offset_revision ?? 0}</span>
        </div>
        <div className="sync-offset-nudge" role="group" aria-label="增减录音帧偏移">
          <button type="button" className="secondary" disabled={recNudgeBusy} onClick={() => setRecNudgeDraft(v => v - 5)}>−5f</button>
          <button type="button" className="secondary" disabled={recNudgeBusy} onClick={() => setRecNudgeDraft(v => v - 1)}>−1f</button>
          <span className="sync-offset-readout" data-dirty={recNudgeDraft !== 0 || undefined}>{recNudgeDraft > 0 ? `+${recNudgeDraft}f` : `${recNudgeDraft}f`}</span>
          <button type="button" className="secondary" disabled={recNudgeBusy} onClick={() => setRecNudgeDraft(v => v + 1)}>+1f</button>
          <button type="button" className="secondary" disabled={recNudgeBusy} onClick={() => setRecNudgeDraft(v => v + 5)}>+5f</button>
        </div>
        <label className="sync-offset-scope">
          <span>传播范围</span>
          <select value={recNudgeScope} disabled={recNudgeBusy} onChange={(e) => setRecNudgeScope(e.target.value as "single" | "following" | "track")}>
            <option value="single">仅当前录音</option>
            <option value="following">此后全部录音</option>
            <option value="track">全部录音统一偏移</option>
          </select>
        </label>
        <div className="sync-offset-actions">
          <button type="button" disabled={recNudgeBusy || recNudgeDraft === 0} onClick={() => void commitRecordingOffset()}>
            {recNudgeBusy ? "保存中…" : `保存录音偏移 r${(timeline.offset_revision ?? 0) + 1}`}
          </button>
          {(timeline.offset_revision ?? 0) > 0 && (
            <button type="button" className="secondary" disabled={recNudgeBusy} onClick={() => void undoRecordingOffset()}>撤销上一版</button>
          )}
        </div>
        {recNudgeMessage && <p className="sync-offset-status" role="status">{recNudgeMessage}</p>}
      </section>
    )}

    <p className="sync-recording-status" role="status">
      {!hasRecordedTime ? "母版时间基未确认，暂时只能独立试听。"
        : followVideo && sourceSeconds === null ? "当前播放头没有已上轨的同期声，移动到有效区间后将自动跟随。"
          : followVideo && splitPan ? "声相分裂监听中：左声道机内参考音 / 右声道同期 WAV；对齐瞬间声音会聚回正中干声。"
            : followVideo ? "跟随画面播放与暂停；机内声音暂时静音。"
              : "独立试听不会修改同步母版。选择跟随画面或声相分裂可精准对口型。"}
    </p>
    {error && <p role="alert">{error} <button className="secondary" type="button" onClick={() => {
      setError("");
      setLoadKey(value => value + 1);
    }}>重新加载</button></p>}
  </div>;
}
