import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useMemo, useState } from "react";
import { DesktopClient, type MediaBindingSummary } from "../../api/desktop";
import { PlatformClient } from "../../api/platform";
import { syncRecordingStatusLabel, type MulticamSyncTimeline as SyncTimeline } from "../../api/syncTimeline";
import { SyncInspectionWorkbench } from "./SyncInspectionWorkbench";
import "./multicam-sync-timeline.css";

interface Props {
  syncTimeline: SyncTimeline;
  baseUrl?: string;
  onMulticamSync?: () => void;
  onInspect?: () => void;
  onOpenDelivery?: () => void;
  onRestart?: () => void;
  onRebaseOffsets?: () => void;
  onCancel?: () => void;
  onRepair?: () => void;
  onOpenStatus?: () => void;
  command?: "start" | "cancel" | "";
  submissionError?: string;
}

const SYNC_STEPS = [
  ["确认原始目录", "确认摄影机原片和同期录音可读"],
  ["计算多机位同步", "将各机位原片放到同一条时间线上"],
  ["建立媒体索引", "关联原片，供核对与重连使用"],
  ["核对与交付", "对照音画，再打开目标工程"],
] as const;

function stageLabel(phase: SyncTimeline["phase"], stage: string): string {
  if (phase === "loading") return "正在读取任务状态";
  if (phase === "unavailable") return "无法读取任务状态";
  if (phase === "failed") return "同步任务失败";
  if (phase === "cancelled") return "任务已取消";
  if (phase === "interrupted") return "任务被中断";
  if (phase === "invalid") return "上次同步结果不可用";
  if (phase === "required") return "准备开始同步";
  if (stage === "analysis") return "正在建立媒体身份索引";
  if (stage === "queued") return "任务已排队";
  if (stage === "starting") return "正在启动同步引擎";
  if (stage === "sync") return "正在计算多机位同步";
  return phase === "running" ? "同步任务正在执行" : "等待开始";
}

function activityLabel(value: string | undefined): string {
  if (!value) return "尚未记录";
  const timestamp = new Date(value);
  return Number.isNaN(timestamp.getTime()) ? value : timestamp.toLocaleString("zh-CN");
}

function mediaTypeCounts(sources: MediaBindingSummary | null): { video: number; audio: number } | null {
  if (!sources) return null;
  if (sources.scan && Number.isFinite(sources.scan.video_files) && Number.isFinite(sources.scan.audio_files)) {
    return {
      video: Number(sources.scan.video_files),
      audio: Number(sources.scan.audio_files),
    };
  }
  if (!sources.items.length) return null;
  let video = 0;
  let audio = 0;
  for (const item of sources.items) {
    const name = item.name.toLocaleLowerCase("en-US");
    if (/\.(wav|aif|aiff|m4a)$/.test(name)) audio += 1;
    else video += 1;
  }
  return { video, audio };
}

function folderDisplayName(rootPath: string): string {
  const trimmed = rootPath.replace(/[\\/]+$/, "");
  if (!trimmed) return rootPath;
  const parts = trimmed.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || trimmed;
}

function liveInventoryVideoCount(message: string | undefined): number | null {
  if (!message) return null;
  const match = message.match(/已盘点\s*(\d+)\s*条视频/);
  if (!match) return null;
  const count = Number(match[1]);
  return Number.isFinite(count) && count > 0 ? count : null;
}

export function SyncTaskWorkspace({ syncTimeline, baseUrl, onMulticamSync, onInspect, onOpenDelivery, onRestart, onRebaseOffsets, onCancel, onRepair, onOpenStatus, command, submissionError }: Props) {
  const platform = useMemo(() => new PlatformClient(), []);
  const [sources, setSources] = useState<MediaBindingSummary | null>(null);
  const [sourcesUnreadable, setSourcesUnreadable] = useState(false);
  const [alignNotice, setAlignNotice] = useState("");
  const [alignSubmitting, setAlignSubmitting] = useState(false);
  const unscannedRootNames = syncTimeline.unscanned_root_names ?? [];

  async function alignNewRoots(): Promise<void> {
    if (!baseUrl || alignSubmitting) return;
    setAlignSubmitting(true);
    setAlignNotice("");
    try {
      await new DesktopClient(baseUrl).alignRecordings(syncTimeline.project_id);
      setAlignNotice("已提交独立录音对齐任务，不重跑视频同步；可在同步核对的「同期录音」抽屉或状态中心查看进度。");
    } catch (reason) {
      setAlignNotice(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setAlignSubmitting(false);
    }
  }
  useEffect(() => {
    if (!baseUrl || !syncTimeline.project_id) return;
    let active = true;
    void new DesktopClient(baseUrl).mediaBinding(syncTimeline.project_id).then(({ summary }) => {
      if (active) { setSources(summary); setSourcesUnreadable(false); }
    }).catch(() => { if (active) setSourcesUnreadable(true); });
    return () => { active = false; };
  }, [baseUrl, syncTimeline.project_id, syncTimeline.phase]);
  const task = syncTimeline.task;
  const phase = syncTimeline.phase;
  const complete = syncTimeline.ready && phase === "completed";
  const running = phase === "running";
  const loading = phase === "loading";
  const unreadable = phase === "unavailable";
  const problem = ["failed", "cancelled", "interrupted", "invalid"].includes(phase);
  // The worker reports algorithm checkpoints, not the number of media files
  // processed. Do not turn these counts into an invented overall percentage.
  const rawDone = task?.progress?.done;
  const rawTotal = task?.progress?.total;
  const done = typeof rawDone === "number" && Number.isFinite(rawDone) && rawDone >= 0 ? rawDone : null;
  const total = typeof rawTotal === "number" && Number.isFinite(rawTotal) && rawTotal >= 5 ? rawTotal : null;
  const hasCheckpoints = running && task?.stage === "sync" && done !== null && total !== null && done <= total;
  const stepIndex = complete ? 3 : loading || unreadable ? -1
    : task?.stage === "analysis" ? 2 : task?.stage === "sync" ? 1 : problem ? -1 : 0;
  const sourceRootList = !sourcesUnreadable ? sources?.roots ?? [] : [];
  const unavailableRootSet = new Set(!sourcesUnreadable ? sources?.unavailable_roots ?? [] : []);
  const sourceRoots = sourcesUnreadable ? "暂不可读" : sources ? `${sourceRootList.length} 个` : "读取中";
  const inaccessible = unavailableRootSet.size;
  const lastActivity = task?.updated_at || task?.completed_at;
  const latestMessage = unreadable ? "等待状态恢复" : task?.message || syncTimeline.message;
  const primaryLabel = complete ? "进入同步核对"
    : command === "start" ? "正在提交…"
      : running ? "同步正在运行" : loading ? "检查状态中" : unreadable ? "状态暂不可读"
        : problem || submissionError ? "重新执行同步" : "开始多机位同步";
  const phaseLabel = complete ? "同步任务完成"
    : submissionError && !running ? "同步提交失败" : stageLabel(phase, task?.stage ?? "");
  const footage = syncTimeline.ready ? `${syncTimeline.clip_count.toLocaleString()} 个片段` : "同步后统计";
  const cameras = syncTimeline.cameras.length ? syncTimeline.cameras.join(" / ") : "待识别";
  const recordingStatus = syncRecordingStatusLabel(syncTimeline);
  const sourceMediaCounts = sourcesUnreadable ? null : mediaTypeCounts(sources);
  const liveScannedVideos = running ? liveInventoryVideoCount(task?.message) : null;
  const preflightVideo = sourceMediaCounts
    ? `${sourceMediaCounts.video.toLocaleString()} 个文件`
    : liveScannedVideos !== null
      ? `已盘点 ${liveScannedVideos.toLocaleString()} 条`
      : running
        ? "同步盘点中…"
        : sourcesUnreadable
          ? "暂不可读"
          : sources
            ? "同步时自动盘点"
            : "读取中";
  const preflightAudio = sourceMediaCounts
    ? `${sourceMediaCounts.audio.toLocaleString()} 个文件`
    : running
      ? "同步盘点中…"
      : sourcesUnreadable
        ? "暂不可读"
        : sources
          ? "同步时自动盘点"
          : "读取中";
  const preflightCameras = running ? "同步识别中…" : "同步时自动识别";
  const repairButtonLabel = inaccessible > 0
    ? "修复素材目录…"
    : running
      ? "查看素材目录 / 换盘重连"
      : "管理素材目录 / 换盘重连";

  return (
    <section className="multicam-sync-gate" aria-label="多机位同步任务">
      <div className="sync-task-content">
        <header className="sync-task-heading">
          <div>
            <span className="sync-task-state" data-phase={submissionError && !running && !complete ? "failed" : phase} role="status">{phaseLabel}</span>
            <h1>{complete ? "同步母版已就绪" : "同步原始素材"}</h1>
            <p>{complete ? "可核对机位与同期录音，或直接导出工程。" : "将摄影机原片和同期录音整理到同一条同步母版。"}</p>
          </div>
          <div className="sync-task-actions">
            <button type="button"
              disabled={complete ? !onInspect : Boolean(command) || running || loading || unreadable || !onMulticamSync}
              onClick={complete ? onInspect : onMulticamSync}>
              {primaryLabel}
            </button>
            {complete && onOpenDelivery && <button type="button" className="secondary" onClick={onOpenDelivery}>导出到剪辑软件…</button>}
            {running && task && onCancel && <button type="button" className="secondary" disabled={Boolean(command) || task.cancel_requested}
              onClick={onCancel}>{task.cancel_requested || command === "cancel" ? "正在取消…" : "取消同步"}</button>}
            {syncTimeline.stale_offset_revision ? <button type="button" className="secondary" disabled={Boolean(command)} onClick={onRebaseOffsets}>
              应用上一版偏移 r{syncTimeline.stale_offset_revision}
            </button> : null}
            {(task || problem || submissionError || unreadable) && onOpenStatus && <button type="button" className="secondary" onClick={onOpenStatus}>任务详情</button>}
            {!complete && onInspect && <button type="button" className="secondary" onClick={onInspect}>查看上次有效母版</button>}
          </div>
        </header>

        <div className="sync-task-body">
          <section className="sync-task-sources" aria-labelledby="sync-task-sources-title">
            <h2 id="sync-task-sources-title">素材来源</h2>
            {sourceRootList.length > 0 ? (
              <ul className="sync-task-root-list" aria-label="原始素材目录">
                {sourceRootList.map((root) => {
                  const missingRoot = unavailableRootSet.has(root);
                  return (
                    <li key={root} className={`sync-task-root-item${missingRoot ? " is-missing" : ""}`}>
                      <div className="sync-task-root-head">
                        <strong title={root}>{folderDisplayName(root)}</strong>
                        <span className={`sync-task-root-badge${missingRoot ? " is-missing" : " is-ok"}`}>
                          {missingRoot ? "无法读取" : "可读"}
                        </span>
                      </div>
                      <code title={root}>{root}</code>
                      {isTauri() && !missingRoot ? (
                        <button
                          type="button"
                          className="secondary sync-task-root-reveal"
                          onClick={() => void platform.reveal(root).catch(() => undefined)}
                        >
                          在 Finder 中打开
                        </button>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            ) : null}
            <dl>
              <div><dt>原始目录</dt><dd>{sourceRoots}</dd></div>
              <div><dt>视频</dt><dd>{syncTimeline.ready ? footage : preflightVideo}</dd></div>
              <div><dt>机位</dt><dd>{syncTimeline.ready ? cameras : preflightCameras}</dd></div>
              <div><dt>同期录音</dt><dd data-state={syncTimeline.ready ? recordingStatus.state : undefined}>{syncTimeline.ready ? recordingStatus.label : preflightAudio}</dd></div>
            </dl>
            {inaccessible > 0 && <p className="sync-task-warning" role="status">{inaccessible} 个原始目录不可访问，请检查外接硬盘连接或更换目录。</p>}
            {complete && baseUrl && unscannedRootNames.length > 0 && (
              <div className="sync-task-sources-footer">
                <button type="button" disabled={alignSubmitting} onClick={() => void alignNewRoots()}>
                  {alignSubmitting ? "正在提交录音对齐…" : `对齐新增目录「${unscannedRootNames.join("、")}」的录音`}
                </button>
                <small>{alignNotice || "新增目录只扫描并对齐独立 WAV 录音，不重跑视频同步。"}</small>
              </div>
            )}
            {onRepair && (
              <div className="sync-task-sources-footer">
                <button type="button" className={inaccessible > 0 ? "" : "secondary"} onClick={onRepair}>{repairButtonLabel}</button>
                <small>{inaccessible > 0 ? "硬盘盘符或目录变动时可在此重连。" : "仅在换硬盘或移动素材文件夹时需要。"}</small>
              </div>
            )}
          </section>

          <section className="sync-task-stages" aria-labelledby="sync-task-stages-title">
            <h2 id="sync-task-stages-title">制作进度</h2>
            <ol>
              {SYNC_STEPS.map(([label, hint], index) => {
                const current = index === stepIndex;
                const done = index < stepIndex && !unreadable;
                const stageStatus = stepIndex < 0 ? "待确认" : done ? "已完成" : current ? complete ? "下一步" : phaseLabel : "待执行";
                return <li key={label} data-state={done ? "done" : current ? "current" : "upcoming"} aria-current={current ? "step" : undefined}>
                  <div className="sync-task-step"><strong>{label}</strong><small>{hint}</small></div>
                  <span className="sync-task-step-status">{stageStatus}</span>
                </li>;
              })}
            </ol>
          </section>
        </div>

        <section className="multicam-sync-live" aria-label="最近活动" aria-live="polite">
          <header><h2>最近活动</h2>{lastActivity && <time>{activityLabel(lastActivity)}</time>}</header>
          <p>{latestMessage}</p>
          {submissionError && <p className="multicam-sync-error" role="alert">{submissionError}</p>}
          {task?.cancel_requested && <p role="status">已请求取消，正在等待安全中断点。</p>}
          {hasCheckpoints && <div className="multicam-sync-progress">
            <div><span>同步算法检查点</span><strong>{done} / {total}</strong></div>
            <progress value={done ?? 0} max={total ?? 1} aria-label="同步算法检查点进度" />
          </div>}
          {problem && task?.error && <p className="multicam-sync-error" role="alert">{task.error}</p>}
          {unreadable && <p className="multicam-sync-error" role="alert">{syncTimeline.message}</p>}
          {task?.started_at && <small>开始时间 {activityLabel(task.started_at)}</small>}
        </section>
        {complete && onRestart && <button type="button" className="secondary" disabled={Boolean(command)} onClick={onRestart}>重新计算同步…</button>}
      </div>
    </section>
  );
}


export function MulticamSyncTimeline(props: Props) {
  const { syncTimeline } = props;
  if (syncTimeline.phase === "not-required") return null;
  if (!syncTimeline.ready) return <SyncTaskWorkspace {...props} />;
  return <SyncInspectionWorkbench {...props} />;
}
