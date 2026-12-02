import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useMemo, useState } from "react";
import {
  SyncTimelineClient,
  syncDeliveryFileLabel,
  syncRecordingStatusLabel,
  type MulticamSyncTimeline,
  type SyncDeliveryArtifacts,
  type SyncEnrichedDeliveryManifest,
} from "../../api/syncTimeline";
import { PlatformClient } from "../../api/platform";
import { ProjectTaskClient, type ProjectTaskRecord } from "../../api/tasks";
import "./sync-delivery-workspace.css";

interface Props {
  baseUrl: string;
  syncTimeline: MulticamSyncTimeline;
  onInspect?: () => void;
  onSyncTask: () => void;
  onRepair?: () => void;
  onAlignRecordings?: () => void;
  aligningRecordings?: boolean;
  onTaskSubmitted?: () => void;
  canGenerate?: boolean;
}

const TARGET_HELP: Record<string, string> = {
  davinci: "在 Resolve 媒体池中将视频时间线转换为多机位片段，再检查机位、源片与录音。",
  premiere: "导入 FCP7 XML 后核对原生多机位源序列",
  "final-cut": "FCPXML，须在目标 Final Cut Pro 版本检查机位切换",
  jianying: "国内剪映专业版 FCPXML 兼容路径，Windows/macOS 均需验收",
};

export function SyncDeliveryWorkspace({
  baseUrl,
  syncTimeline,
  onInspect,
  onSyncTask,
  onRepair,
  onAlignRecordings,
  aligningRecordings = false,
  onTaskSubmitted,
  canGenerate = true,
}: Props) {
  const [manifest, setManifest] = useState<SyncDeliveryArtifacts | null>(null);
  const [error, setError] = useState("");
  const [selectedTarget, setSelectedTarget] = useState("davinci");
  const [busyTarget, setBusyTarget] = useState("");
  const [lastRequest, setLastRequest] = useState(0);
  const [includeMarkers, setIncludeMarkers] = useState(true);
  const [splitByScene, setSplitByScene] = useState(true);
  const [exportSrt, setExportSrt] = useState(true);
  const [enrichedBusy, setEnrichedBusy] = useState(false);
  const [enrichedError, setEnrichedError] = useState("");
  const [enrichedManifest, setEnrichedManifest] = useState<SyncEnrichedDeliveryManifest | null>(null);
  const [asrBusy, setAsrBusy] = useState(false);
  const [asrTask, setAsrTask] = useState<ProjectTaskRecord | null>(null);
  const [asrError, setAsrError] = useState("");
  const platform = useMemo(() => new PlatformClient(), []);
  const client = useMemo(() => new SyncTimelineClient(baseUrl), [baseUrl]);
  const taskClient = useMemo(() => new ProjectTaskClient(baseUrl), [baseUrl]);

  async function startBackgroundTranscribe() {
    if (!canGenerate || asrBusy) return;
    setAsrBusy(true);
    setAsrError("");
    try {
      const created = await taskClient.submit(syncTimeline.project_id, {
        type: "transcribe",
        targets: { scope: "project_takes" },
        idempotencyKey: `desktop:delivery-transcribe:${Date.now()}`,
        actor: "desktop",
      });
      setAsrTask(created);
      onTaskSubmitted?.();
    } catch (reason) {
      setAsrError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setAsrBusy(false);
    }
  }

  useEffect(() => {
    if (!syncTimeline.ready) {
      setManifest(null);
      return;
    }
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let polling = lastRequest > 0;
    let consecutiveErrors = 0;
    setError("");
    async function load() {
      try {
        const result = await client.readArtifacts(syncTimeline.project_id);
        if (cancelled) return;
        consecutiveErrors = 0;
        setError("");
        setManifest(result);
        const rebuildActive = result.rebuild_task?.status === "queued" || result.rebuild_task?.status === "running";
        polling = rebuildActive || result.artifacts.some(item => item.task?.status === "queued" || item.task?.status === "running");
        if (polling) timer = setTimeout(() => void load(), 1200);
      } catch (reason) {
        if (cancelled) return;
        if (polling && ++consecutiveErrors <= 2) timer = setTimeout(() => void load(), 1200);
        else setError(reason instanceof Error ? reason.message : String(reason));
      }
    }
    void load();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [client, syncTimeline.project_id, syncTimeline.ready, syncTimeline.task?.task_id, lastRequest]);

  async function createResolveDelivery() {
    if (!canGenerate) return;
    setBusyTarget("davinci");
    setError("");
    try {
      await client.createResolveDelivery(syncTimeline.project_id);
      setLastRequest(value => value + 1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusyTarget("");
    }
  }

  async function rebuildStandard(targets?: Array<"premiere" | "final-cut" | "jianying">) {
    if (!canGenerate) return;
    const key = targets?.length === 1 ? targets[0] : "all-standard";
    setBusyTarget(key);
    setError("");
    try {
      await client.rebuildStandardDelivery(syncTimeline.project_id, targets);
      setLastRequest(value => value + 1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusyTarget("");
    }
  }

  async function createEnrichedPack() {
    if (!canGenerate || enrichedBusy) return;
    setEnrichedBusy(true);
    setEnrichedError("");
    try {
      const result = await client.createEnrichedDelivery(syncTimeline.project_id, {
        include_markers: includeMarkers,
        split_by_scene: splitByScene,
        export_srt: exportSrt,
      });
      setEnrichedManifest(result);
    } catch (reason) {
      setEnrichedError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setEnrichedBusy(false);
    }
  }

  async function revealArtifact(path: string, target: string) {
    if (!isTauri() || !path.trim()) return;
    setBusyTarget(target);
    setError("");
    try {
      await platform.reveal(path);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusyTarget("");
    }
  }

  if (!syncTimeline.ready) {
    return <section className="sync-delivery-workspace" aria-label="同步工程交付">
      <div className="sync-delivery-empty">
        <h2>先完成同步</h2>
        <p>同步完成后会在这里列出本次生成的工程文件。</p>
        <button type="button" onClick={onSyncTask}>查看同步任务</button>
      </div>
    </section>;
  }

  const item = manifest?.artifacts.find(artifact => artifact.target === selectedTarget) ?? manifest?.artifacts[0];
  const fcpxmlArtifact = manifest?.artifacts.find(artifact => artifact.target === "final-cut") ?? null;
  const running = item?.task?.status === "queued" || item?.task?.status === "running";
  const syncVersion = manifest?.sync_version || syncTimeline.task?.task_id;
  const recordingStatus = syncRecordingStatusLabel(syncTimeline);
  const { timebase } = syncTimeline;
  const frameRate = timebase?.status === "confirmed" && timebase.numerator && timebase.denominator
    ? timebase.denominator === 1 ? `${timebase.numerator} fps` : `${timebase.numerator}/${timebase.denominator} fps`
    : "待确认";

  return (
    <section className="sync-delivery-workspace" aria-label="同步工程交付">
      <div className="sync-delivery-content">
        <header className="sync-delivery-heading">
          <div>
            <h1>导出同步工程</h1>
            <p>选择剪辑软件。导入工程后，检查机位切换和音轨。</p>
          </div>
          {manifest?.recording_audit_csv_path ? (
            <button
              type="button"
              className="secondary"
              disabled={!isTauri() || Boolean(busyTarget)}
              onClick={() => void revealArtifact(manifest.recording_audit_csv_path!, "recording-audit-csv")}
            >
              {busyTarget === "recording-audit-csv" ? "打开中…" : "打开 录音复核.csv"}
            </button>
          ) : null}
        </header>

        <dl className="sync-delivery-summary">
          <div><dt>母版版本</dt><dd>{syncVersion ? <code title={syncVersion}>{syncVersion.slice(0, 12)}</code> : "待确认"}</dd></div>
          <div><dt>修正版本</dt><dd><code>r{manifest?.offset_revision ?? syncTimeline.offset_revision ?? 0}</code></dd></div>
          <div><dt>机位</dt><dd>{syncTimeline.cameras.join(" / ") || "待确认"}</dd></div>
          <div><dt>时间基</dt><dd>{frameRate}</dd></div>
        </dl>

        {manifest?.delivery_state === "stale" && (
          <div className="sync-delivery-stale-banner" role="status">
            <span>当前存在未同步到标准交换文件的人工偏移或录音确认，旧版文件已保留。</span>
            <button
              type="button"
              disabled={!canGenerate || Boolean(busyTarget) || manifest.rebuild_task?.status === "queued" || manifest.rebuild_task?.status === "running"}
              onClick={() => void rebuildStandard()}
            >
              {manifest.rebuild_task?.status === "running" || manifest.rebuild_task?.status === "queued"
                ? manifest.rebuild_task.message || "正在重生成全部标准工程…"
                : busyTarget === "all-standard"
                  ? "提交重生成中…"
                  : "一键按当前修正版重生成全部标准工程（PR / FCP / 剪映）"}
            </button>
          </div>
        )}
        {manifest?.rebuild_task?.status === "failed" && manifest.rebuild_task.error && (
          <div className="sync-delivery-error" role="alert">
            <span>重生成标准工程失败：{manifest.rebuild_task.error}</span>
          </div>
        )}

        {["unconfirmed", "partial"].includes(recordingStatus.state) && <div className="sync-delivery-recordings">
          <span>音轨 · {recordingStatus.label}</span>
          <div className="sync-delivery-recordings-actions">
            {onAlignRecordings && (
              <button type="button" className="secondary" disabled={aligningRecordings} onClick={onAlignRecordings}>
                {aligningRecordings ? "对轨中…" : "重新自动对轨"}
              </button>
            )}
            {onInspect && <button type="button" className="secondary" onClick={onInspect}>去核对音轨</button>}
          </div>
        </div>}
        {error && <div className="sync-delivery-error" role="alert"><span>{error}</span>
          <button type="button" className="secondary" onClick={() => setLastRequest(value => value + 1)}>重新读取</button>
        </div>}
        {manifest && item ? <div className="sync-delivery-body">
          <div className="sync-delivery-choices">
            <h3>目标软件</h3>
            <ul className="sync-delivery-targets" aria-label="工程文件">
              {manifest.artifacts.map(artifact => {
                const active = artifact.task?.status === "queued" || artifact.task?.status === "running";
                return <li key={artifact.target}>
                  <button type="button" className="sync-delivery-target" aria-pressed={item.target === artifact.target}
                    onClick={() => setSelectedTarget(artifact.target)}>
                    <strong>{artifact.label}</strong>
                    <span className="sync-delivery-file-state" data-ready={artifact.available && !artifact.stale && !active || undefined} data-stale={artifact.stale || undefined}>
                      {active ? "正在生成" : syncDeliveryFileLabel(artifact)}
                    </span>
                  </button>
                </li>;
              })}
            </ul>
          </div>

          <section className="sync-delivery-detail" aria-label={`${item.label} 工程详情`}>
            <header>
              <div><h3>{item.label}</h3><p>{item.format}</p></div>
              <span className="sync-delivery-file-state" role="status" data-ready={item.available && !item.stale && !running || undefined} data-stale={item.stale || undefined}>
                {running ? item.task?.message || "正在生成" : syncDeliveryFileLabel(item)}
              </span>
            </header>
            <dl className="sync-delivery-file">
              {item.filename && <div><dt>文件名</dt><dd title={item.filename}>{item.filename}</dd></div>}
              {item.receipt && (
                <div>
                  <dt>校验回执</dt>
                  <dd>
                    偏移 <code>r{item.receipt.offset_revision}</code> · 录音 <code>r{item.receipt.recording_alignment_revision}</code> ·{" "}
                    {item.receipt.validation_status === "passed" ? "校验通过" : item.receipt.validation_status} ·{" "}
                    <code>{item.receipt.sha256_prefix}</code>
                  </dd>
                </div>
              )}
              {item.details?.audio_segments !== undefined && <div><dt>外录音轨</dt><dd>{item.details.audio_segments ? `${item.details.audio_segments} 段` : "无"}</dd></div>}
              {item.details?.camera_audio_tracks !== undefined && <div><dt>机内音轨</dt><dd>{item.details.camera_audio_tracks} 条</dd></div>}
            </dl>

            <div className="sync-delivery-preflight">
              <h4>导入前预检</h4>
              {item.preflight_checks?.length ? (
                <ul className="sync-delivery-preflight-list">
                  {item.preflight_checks.map(check => (
                    <li key={check.code} data-level={check.level}>
                      <strong>{check.label}</strong>
                      <span>{check.message}</span>
                    </li>
                  ))}
                </ul>
              ) : (
                <p>{item.details?.conversion_instruction || TARGET_HELP[item.target] || "在目标软件中核对机位和音轨。"}</p>
              )}
              {item.details?.relocation_instruction && <p>{item.details.relocation_instruction}</p>}
              {item.details?.diagnostics?.map(diagnostic => <p key={diagnostic.code} role="status">{diagnostic.message}</p>)}
              {item.task?.error && !item.available && <p className="sync-delivery-error" role="alert">{item.task.error}</p>}
            </div>

            {item.target === "davinci" && fcpxmlArtifact && (
              <div className="sync-delivery-fast-card" aria-label="DaVinci Resolve 极速 FCPXML 导入">
                <div className="sync-delivery-fast-head">
                  <div>
                    <strong>推荐 · 标准 FCPXML 极速导入（1 秒出文件）</strong>
                    <p>保留全部机位画面与各自机内声、原生多机位及独立原 WAV；在 Resolve 菜单「文件 → 导入 → 时间线」选择即可秒开。</p>
                  </div>
                  <div className="sync-delivery-fast-actions">
                    {fcpxmlArtifact.available && !fcpxmlArtifact.stale ? (
                      <button
                        type="button"
                        disabled={!isTauri() || Boolean(busyTarget)}
                        onClick={() => void revealArtifact(fcpxmlArtifact.local_path, "davinci-fcpxml")}
                      >
                        {busyTarget === "davinci-fcpxml" ? "打开中…" : "显示 FCPXML（导入达芬奇）"}
                      </button>
                    ) : (
                      <button
                        type="button"
                        disabled={!canGenerate || !manifest.ready || Boolean(busyTarget) || manifest.rebuild_task?.status === "queued" || manifest.rebuild_task?.status === "running"}
                        onClick={() => void rebuildStandard(["final-cut"])}
                      >
                        {busyTarget === "final-cut" ? "生成中…" : fcpxmlArtifact.stale ? "生成新版 FCPXML" : "生成 FCPXML"}
                      </button>
                    )}
                  </div>
                </div>
              </div>
            )}

            <div className="sync-delivery-actions">
              {item.target === "davinci" ? (
                <>
                  {(!item.available || item.stale) && (
                    <button type="button"
                      className={fcpxmlArtifact ? "secondary" : undefined}
                      disabled={!canGenerate || !manifest.ready || !isTauri() || running || Boolean(busyTarget)}
                      onClick={() => void createResolveDelivery()}>
                      {running || busyTarget === "davinci" ? "生成中…" : item.stale ? "按当前修正版重新生成 Resolve 工程 (.drp)" : item.task?.error ? "重试 Resolve 交付 (.drp)" : "在 Resolve 生成原生 .drp"}
                    </button>
                  )}
                  {item.available && (
                    <button type="button" className="secondary"
                      disabled={!isTauri() || Boolean(busyTarget)}
                      aria-label={`显示 ${item.label} ${item.stale ? "旧版文件" : "工程文件"}`}
                      onClick={() => void revealArtifact(item.local_path, item.target)}>
                      {busyTarget === item.target ? "打开中…" : item.stale ? "显示旧版 .drp" : "显示 .drp 工程文件"}
                    </button>
                  )}
                </>
              ) : (
                <>
                  {(!item.available || item.stale) && (
                    <button type="button"
                      disabled={!canGenerate || !manifest.ready || Boolean(busyTarget) || manifest.rebuild_task?.status === "queued" || manifest.rebuild_task?.status === "running"}
                      onClick={() => void rebuildStandard([item.target as "premiere" | "final-cut" | "jianying"])}>
                      {busyTarget === item.target ? "提交中…" : item.stale ? `按当前修正版重新生成 ${item.label}` : `生成 ${item.label}`}
                    </button>
                  )}
                  {item.available && (
                    <button type="button" className={item.stale ? "secondary" : undefined}
                      disabled={!isTauri() || Boolean(busyTarget)}
                      aria-label={`显示 ${item.label} ${item.stale ? "旧版文件" : "工程文件"}`}
                      onClick={() => void revealArtifact(item.local_path, item.target)}>
                      {busyTarget === item.target ? "打开中…" : item.stale ? "显示旧版文件" : "显示工程文件"}
                    </button>
                  )}
                </>
              )}
              {item.unavailable_reason === "media_roots_unbound" && onRepair && <button type="button" className="secondary" onClick={onRepair}>检查本机目录</button>}
              {item.unavailable_reason === "file_missing" && <button type="button" className="secondary" onClick={onSyncTask}>检查同步任务</button>}
            </div>
          </section>
        </div> : !error && <p className="sync-delivery-loading" role="status">{manifest ? "当前版本暂无可列出的文件。" : "正在查找工程文件…"}</p>}

        {manifest?.ready ? (
          <section className="sync-delivery-asr-strip" aria-label="后台准备对白检索">
            <div className="sync-delivery-asr-copy">
              <strong>导出后顺手准备「剪辑中搜素材」</strong>
              <span>
                {(syncTimeline.recordings?.placements?.length ?? 0) > 0
                  ? "优先用刚对齐好的清晰无线麦 WAV 在后台转写全部 Take，不阻塞开剪；完成后按 ⌘K 搜台词直接复制母版 TC 跳回剪辑软件。"
                  : "后台静默转写全部 Take 对白，不阻塞开剪；完成后按 ⌘K 搜台词直接复制母版 TC 跳回剪辑软件。"}
              </span>
              {asrError ? <span className="sync-delivery-error" role="alert">{asrError}</span> : null}
              {asrTask ? <span className="sync-delivery-asr-status" role="status">{asrTask.message || "已提交后台转写，边转边可在 ⌘K 搜索。"}</span> : null}
            </div>
            <button
              type="button"
              className="secondary"
              disabled={!canGenerate || asrBusy || asrTask?.status === "queued" || asrTask?.status === "running"}
              onClick={() => void startBackgroundTranscribe()}
            >
              {asrBusy ? "提交中…" : asrTask ? "后台转写已启动" : "后台转写对白"}
            </button>
          </section>
        ) : null}

        <details className="sync-enriched-pack-details">
          <summary>
            <span className="sync-enriched-pack-summary-title">进阶：增强交付包</span>
            <span className="sync-enriched-pack-summary-subtitle">附带场记彩色 Marker、分场子序列与实际台词 SRT · 按需展开</span>
          </summary>
          <section className="sync-enriched-pack" aria-label="剪辑增强交付包">
            <header>
              <div>
                <h3>增强交付包（场记彩色 Marker · 分场子序列 · 实际台词 SRT）</h3>
                <p>
                  {(syncTimeline.offset_revision ?? 0) > 0
                    ? `写入独立版本号目录，不覆盖既有同步母版；已包含人工同步微调（第 ${syncTimeline.offset_revision} 版）。`
                    : "写入独立版本号目录，不覆盖既有同步母版。"}
                </p>
              </div>
              <button type="button" disabled={!canGenerate || enrichedBusy} onClick={() => void createEnrichedPack()}>
                {enrichedBusy ? "生成中…" : "生成增强交付包"}
              </button>
            </header>
            <div className="sync-enriched-options">
              <label><input type="checkbox" checked={includeMarkers} onChange={(e) => setIncludeMarkers(e.target.checked)} />写入场记状态 / 保条 ★ / 偏移 Marker</label>
              <label><input type="checkbox" checked={splitByScene} onChange={(e) => setSplitByScene(e.target.checked)} />按场次自动拆分子序列（FCPXML）</label>
              <label><input type="checkbox" checked={exportSrt} onChange={(e) => setExportSrt(e.target.checked)} />附带帧精确实际台词 .srt 字幕轨</label>
            </div>
            {enrichedError ? <p className="sync-delivery-error" role="alert">{enrichedError}</p> : null}
            {enrichedManifest ? (
              <div className="sync-enriched-result" role="status">
                <div className="sync-enriched-metrics">
                  <span><strong>{enrichedManifest.marker_count}</strong> 条 Marker</span>
                  <span><strong>{enrichedManifest.scene_sequences.length}</strong> 条分场序列</span>
                  <span><strong>{enrichedManifest.srt_cue_count}</strong> 条实际对白字幕</span>
                  <span>偏移版本 <code>r{enrichedManifest.offset_revision}</code></span>
                </div>
                <div className="sync-delivery-actions">
                  <button type="button" disabled={!isTauri() || Boolean(busyTarget)} onClick={() => void revealArtifact(enrichedManifest.master_fcpxml, "enriched-master")}>
                    显示带 Marker 母版 FCPXML
                  </button>
                  <button type="button" className="secondary" disabled={!isTauri() || Boolean(busyTarget)} onClick={() => void revealArtifact(enrichedManifest.bundle_dir, "enriched-dir")}>
                    打开完整增强包目录
                  </button>
                </div>
              </div>
            ) : null}
          </section>
        </details>
      </div>
    </section>
  );
}
