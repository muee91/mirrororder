import { useCallback, useEffect, useMemo, useState } from "react";
import type { ProjectSummary } from "../../api/host";
import { errorMessage } from "../../api/host";
import {
  currentTaskStates,
  isTaskActive,
  isTaskSuperseded,
  latestTaskAttempts,
} from "../../api/taskSemantics";
import type { ProductionPage } from "../../app/resumeState";
import { TaskStatusIndicator, type TaskIndicatorState } from "../../components/StatusIndicators";
import {
  DeviceTaskClient,
  ProjectTaskClient,
  canCancelTask,
  canRetryTask,
  type ProjectTaskRecord,
} from "../../api/tasks";
import "./status-center.css";
import "./status-center-task-status.css";

export { latestTaskAttempts };

interface Props {
  baseUrl: string;
  projects: ProjectSummary[];
  onOpenProject: (projectId: string) => void;
  onOpenProjectPage?: (projectId: string, page: ProductionPage) => void;
  onOpenSettings?: () => void;
}

interface ProjectTasks {
  project: ProjectSummary;
  tasks: ProjectTaskRecord[];
  error: string;
}

interface ReloadSnapshot {
  rows: ProjectTasks[];
  deviceTasks: ProjectTaskRecord[];
}

interface TaskContext {
  task: ProjectTaskRecord;
  project: ProjectSummary | null;
}

const ACTIVE_POLL_MS = 1000;
const IDLE_POLL_MS = 8000;
const DISMISSED_TASK_IDS_KEY = "mirrororder.status.dismissed-task-ids.v1";

function active(task: ProjectTaskRecord): boolean {
  return isTaskActive(task);
}

export function taskNeedsAttention(task: ProjectTaskRecord): boolean {
  if (isTaskSuperseded(task)) return false;
  if (task.status === "cancelled" || task.status === "completed") return false;
  return task.status === "failed" || task.status === "interrupted" || Boolean(task.error);
}

export function canDismissStatusTask(task: ProjectTaskRecord): boolean {
  return !active(task);
}

function loadDismissedTaskIds(): Set<string> {
  try {
    const storage = globalThis.localStorage;
    if (!storage) return new Set();
    const raw = storage.getItem(DISMISSED_TASK_IDS_KEY);
    if (!raw) return new Set();
    const values = JSON.parse(raw);
    if (!Array.isArray(values)) return new Set();
    return new Set(values.filter((value): value is string => typeof value === "string" && Boolean(value.trim())));
  } catch {
    return new Set();
  }
}

function saveDismissedTaskIds(values: Set<string>): void {
  try {
    globalThis.localStorage?.setItem(DISMISSED_TASK_IDS_KEY, JSON.stringify([...values]));
    globalThis.dispatchEvent?.(new Event("mirrororder:status-tasks-changed"));
  } catch {
    // Dismissing a status row is a local convenience; storage failures must not break task controls.
  }
}

function completed(task: ProjectTaskRecord): boolean {
  return task.status === "completed";
}

function completedOrCancelled(task: ProjectTaskRecord): boolean {
  return task.status === "completed" || task.status === "cancelled";
}

function firstTimestamp(values: Array<string | null | undefined>): number {
  for (const value of values) {
    if (!value) continue;
    const timestamp = Date.parse(value);
    if (Number.isFinite(timestamp)) return timestamp;
  }
  return 0;
}

function activityTimestamp(task: ProjectTaskRecord): number {
  return firstTimestamp([task.completed_at, task.started_at, task.created_at]);
}

export function statusPollDelay(hasActiveTasks: boolean): number {
  return hasActiveTasks ? ACTIVE_POLL_MS : IDLE_POLL_MS;
}

function progress(task: ProjectTaskRecord): { done: number; total: number } | null {
  const value = task.progress ?? {};
  const done = value.done ?? value.audit_done ?? value.perception_done ?? value.face_done ?? value.speaker_done;
  const total = value.total ?? value.audit_total ?? value.perception_total ?? value.face_total ?? value.speaker_total;
  if (typeof done !== "number" || typeof total !== "number" || !Number.isFinite(done) || !Number.isFinite(total) || total <= 0) return null;
  return { done, total };
}

function taskLabel(task: ProjectTaskRecord): string {
  if (task.type === "identity_runtime_prepare") {
    const kind = typeof task.targets?.kind === "string" ? task.targets.kind : "";
    if (kind === "face") return "人脸识别运行时准备";
    if (kind === "speaker") return "声纹识别运行时准备";
    return "身份识别运行时准备";
  }
  const labels: Record<string, string> = {
    local_vision_prepare: "本地视觉模型准备",
    prepare_project: "准备项目",
    media_inventory_scan: "素材扫描",
    waveform_build: "波形生成",
    multicam_sync: "多机位同步",
    align_recordings: "独立录音对齐",
    incremental_analyze: "增量素材分析",
    auto_resolve: "剧本归集整理",
    transcribe: "转写",
    evidence_extract: "证据提取",
    identity_index: "人物 / 声纹索引",
    semantic_index: "语义索引",
    audit: "素材审计",
    perception: "内容识别",
    face: "人物识别",
    speaker: "声纹识别",
    analysis: "素材分析",
    organize: "整理素材",
    transcription: "转写",
    multicam: "多机位同步",
  };
  return labels[task.type] || task.type || "后台任务";
}

function stageLabel(stage: string): string {
  const labels: Record<string, string> = {
    queued: "等待开始",
    starting: "正在启动",
    vision_prepare: "准备视觉模型",
    identity_prepare: "准备身份运行时",
    media_inventory: "素材扫描",
    waveform: "波形生成",
    sync: "同步",
    analysis: "素材分析",
    resolve: "剧本归集",
    asr: "转写",
    evidence: "证据提取",
    perception_index: "感知索引",
    semantic_index: "语义索引",
    face_identity: "人脸索引",
    speaker_identity: "声纹索引",
    waiting_cpu: "等待处理资源",
    waiting_sync: "等待多机位同步资源",
    waiting_mlx: "等待本地模型资源",
    waiting_vision: "等待视觉资源",
    waiting_embedding: "等待语义索引资源",
    completed: "完成",
    failed: "失败",
    cancelled: "已取消",
    interrupted: "已中断",
  };
  return labels[stage] || stage;
}

function statusLabel(task: ProjectTaskRecord): string {
  if (task.cancel_requested && active(task)) return "正在取消";
  return {
    queued: "排队中",
    running: "进行中",
    completed: "已完成",
    failed: "需要处理",
    cancelled: "已取消",
    interrupted: "已中断",
  }[task.status] ?? task.status;
}

export function taskIndicatorState(task: ProjectTaskRecord, historical = false): TaskIndicatorState {
  if (historical && (isTaskSuperseded(task) || taskNeedsAttention(task))) return "warning";
  if (task.status === "queued") return "queued";
  if (task.status === "running") return "running";
  if (task.status === "completed") return "complete";
  if (task.status === "cancelled") return "cancelled";
  if (task.status === "interrupted") return "warning";
  if (task.status === "failed") return "failed";
  return taskNeedsAttention(task) ? "failed" : "warning";
}

function sortTasks(tasks: ProjectTaskRecord[]): ProjectTaskRecord[] {
  const rank = (task: ProjectTaskRecord) => active(task) ? 0 : taskNeedsAttention(task) ? 1 : completedOrCancelled(task) ? 2 : 3;
  return [...tasks].sort((left, right) => rank(left) - rank(right) || activityTimestamp(right) - activityTimestamp(left));
}

function currentTasks(snapshot: ReloadSnapshot): ProjectTaskRecord[] {
  return [
    ...currentTaskStates(snapshot.deviceTasks),
    ...snapshot.rows.flatMap((row) => currentTaskStates(row.tasks)),
  ];
}

function hasActive(snapshot: ReloadSnapshot): boolean {
  return currentTasks(snapshot).some(active);
}

function summaryMessage(snapshot: ReloadSnapshot, deviceError = "", dismissedTaskIds: Set<string> = new Set()): string {
  const tasks = currentTasks(snapshot).filter((task) => active(task) || !dismissedTaskIds.has(task.task_id));
  const activeCount = tasks.filter(active).length;
  const attentionCount = tasks.filter(taskNeedsAttention).length
    + snapshot.rows.filter((row) => row.error).length
    + (deviceError ? 1 : 0);
  if (attentionCount) return `${attentionCount} 个当前事项需要处理${activeCount ? ` · ${activeCount} 个任务进行中` : ""}`;
  if (activeCount) return `${activeCount} 个任务正在处理`;
  return "后台工作当前正常。";
}

function relativeTime(task: ProjectTaskRecord): string {
  const timestamp = activityTimestamp(task);
  if (!timestamp) return "时间未知";
  const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (seconds < 10) return "刚刚";
  if (seconds < 60) return `${seconds} 秒前`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

function duration(task: ProjectTaskRecord): string {
  if (!task.started_at) return "";
  const start = Date.parse(task.started_at);
  const end = task.completed_at ? Date.parse(task.completed_at) : Date.now();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "";
  const seconds = Math.max(0, Math.floor((end - start) / 1000));
  if (seconds < 60) return `运行 ${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  const remaining = seconds % 60;
  if (minutes < 60) return `运行 ${minutes}:${String(remaining).padStart(2, "0")}`;
  const hours = Math.floor(minutes / 60);
  return `运行 ${hours} 小时 ${minutes % 60} 分钟`;
}

export function taskTarget(task: ProjectTaskRecord): { label: string; page?: ProductionPage; settings?: boolean } {
  if (task.scope === "device" || task.type === "local_vision_prepare" || task.type === "identity_runtime_prepare") {
    return { label: "本机智能设置", settings: true };
  }
  if (task.type === "media_inventory_scan") return { label: "本机素材", page: "media-binding" };
  if (["identity_index", "face", "speaker"].includes(task.type)) return { label: "人物", page: "identity" };
  if (["multicam_sync", "multicam"].includes(task.type)) return { label: "打开同步任务", page: "sync-task" };
  if (task.type === "align_recordings") return { label: "查看同步核对", page: "sync-inspect" };
  if (["auto_resolve", "semantic_index", "incremental_analyze", "transcribe", "transcription", "evidence_extract", "perception", "analysis", "audit"].includes(task.type)) {
    return { label: "素材 / 剧本", page: "takes" };
  }
  return { label: "打开项目" };
}

function compactError(value: string | null | undefined): string {
  const normalized = String(value || "").replace(/\s+/g, " ").trim();
  if (!normalized) return "";
  return normalized.length > 220 ? `${normalized.slice(0, 217)}…` : normalized;
}

function isRuntimeNoise(value: string): boolean {
  const normalized = value.toLowerCase();
  return normalized.includes("could not find platform dependent libraries") || normalized.includes("<exec_prefix>");
}

function taskPrimaryMessage(task: ProjectTaskRecord, historical = false): string {
  if (historical && isTaskSuperseded(task)) {
    return task.superseded_reason?.trim() || "该失败已被当前设置取代；仅保留用于追溯。";
  }
  if (historical && taskNeedsAttention(task)) return "该失败已被后续尝试取代；这里只保留用于追溯。";
  if (taskNeedsAttention(task)) {
    const detail = compactError(task.error);
    const message = String(task.message || "").trim();
    const generic = !message || ["任务失败", "素材扫描失败", "设备运行时准备失败"].includes(message);
    if (detail && generic) return detail;
    if (detail && !message.includes(detail)) return `${message}：${detail}`;
    return message || detail || "任务没有完成。可重新尝试，或打开相关位置检查输入与本机能力。";
  }
  if (active(task) && isRuntimeNoise(String(task.message || ""))) {
    return "正在准备同步运行环境；完成后结果会显示在时间线中。若长时间没有进展，可取消后重试。";
  }
  if (task.status === "cancelled") return task.message || "任务已按请求停止。";
  if (completed(task)) return task.message || "任务已完成。";
  return task.message || "后台处理中。";
}

function contextId(context: TaskContext): string {
  return `${context.project?.project_id || "device"}:${context.task.task_id}`;
}

export function StatusCenterWorkbench({ baseUrl, projects, onOpenProject, onOpenProjectPage, onOpenSettings }: Props) {
  const projectClient = useMemo(() => new ProjectTaskClient(baseUrl), [baseUrl]);
  const deviceClient = useMemo(() => new DeviceTaskClient(baseUrl), [baseUrl]);
  const [rows, setRows] = useState<ProjectTasks[]>([]);
  const [deviceTasks, setDeviceTasks] = useState<ProjectTaskRecord[]>([]);
  const [deviceError, setDeviceError] = useState("");
  const [message, setMessage] = useState("正在读取所有后台工作…");
  const [busy, setBusy] = useState(false);
  const [actionTaskIds, setActionTaskIds] = useState<Set<string>>(() => new Set());
  const [showHistory, setShowHistory] = useState(false);
  const [dismissedTaskIds, setDismissedTaskIds] = useState<Set<string>>(() => loadDismissedTaskIds());

  const reload = useCallback(async (quiet = false): Promise<ReloadSnapshot> => {
    if (!quiet) setBusy(true);
    try {
      const [nextRows, nextDevice] = await Promise.all([
        Promise.all(projects.map(async (project): Promise<ProjectTasks> => {
          try {
            const attempts = latestTaskAttempts(await projectClient.list(project.project_id));
            return { project, tasks: sortTasks(attempts), error: "" };
          } catch (error) {
            return { project, tasks: [], error: errorMessage(error) };
          }
        })),
        deviceClient.list()
          .then((tasks) => ({ tasks: sortTasks(latestTaskAttempts(tasks)), error: "" }))
          .catch((error) => ({ tasks: [] as ProjectTaskRecord[], error: errorMessage(error) })),
      ]);
      const snapshot = { rows: nextRows, deviceTasks: nextDevice.tasks };
      setRows(nextRows);
      setDeviceTasks(nextDevice.tasks);
      setDeviceError(nextDevice.error);
      setMessage(summaryMessage(snapshot, nextDevice.error, dismissedTaskIds));
      return snapshot;
    } finally {
      if (!quiet) setBusy(false);
    }
  }, [deviceClient, dismissedTaskIds, projectClient, projects]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof globalThis.setTimeout> | undefined;

    async function monitor(initial = false): Promise<void> {
      const next = await reload(!initial);
      if (cancelled) return;
      timer = globalThis.setTimeout(() => { void monitor(); }, statusPollDelay(hasActive(next)));
    }

    void monitor(true);
    return () => {
      cancelled = true;
      if (timer !== undefined) globalThis.clearTimeout(timer);
    };
  }, [reload]);

  const allContexts = useMemo<TaskContext[]>(() => [
    ...deviceTasks.map((task) => ({ task, project: null })),
    ...rows.flatMap((row) => row.tasks.map((task) => ({ task, project: row.project }))),
  ], [deviceTasks, rows]);

  const visibleContexts = useMemo(
    () => allContexts.filter(({ task }) => active(task) || !dismissedTaskIds.has(task.task_id)),
    [allContexts, dismissedTaskIds],
  );

  const currentContexts = useMemo<TaskContext[]>(() => [
    ...currentTaskStates(deviceTasks)
      .filter((task) => active(task) || !dismissedTaskIds.has(task.task_id))
      .map((task) => ({ task, project: null })),
    ...rows.flatMap((row) => currentTaskStates(row.tasks)
      .filter((task) => active(task) || !dismissedTaskIds.has(task.task_id))
      .map((task) => ({ task, project: row.project }))),
  ], [deviceTasks, dismissedTaskIds, rows]);

  const currentIds = useMemo(() => new Set(currentContexts.map(contextId)), [currentContexts]);
  const activeTasks = useMemo(() => currentContexts.filter(({ task }) => active(task)).sort((left, right) => activityTimestamp(right.task) - activityTimestamp(left.task)), [currentContexts]);
  const attentionTasks = useMemo(() => currentContexts.filter(({ task }) => taskNeedsAttention(task)).sort((left, right) => activityTimestamp(right.task) - activityTimestamp(left.task)), [currentContexts]);
  const historyTasks = useMemo(() => visibleContexts.filter((context) => {
    if (active(context.task)) return false;
    if (currentIds.has(contextId(context))) return completedOrCancelled(context.task);
    return true;
  }).sort((left, right) => activityTimestamp(right.task) - activityTimestamp(left.task)), [currentIds, visibleContexts]);
  const projectErrors = rows.filter((row) => row.error);
  const dismissibleCount = useMemo(
    () => allContexts.filter(({ task }) => canDismissStatusTask(task) && !dismissedTaskIds.has(task.task_id)).length,
    [allContexts, dismissedTaskIds],
  );

  const totals = useMemo(() => ({
    active: activeTasks.length,
    attention: attentionTasks.length + projectErrors.length + (deviceError ? 1 : 0),
    history: historyTasks.length,
  }), [activeTasks.length, attentionTasks.length, deviceError, historyTasks.length, projectErrors.length]);

  function actionBusy(taskId: string): boolean {
    return actionTaskIds.has(taskId);
  }

  function beginAction(taskId: string): void {
    setActionTaskIds((current) => new Set(current).add(taskId));
  }

  function endAction(taskId: string): void {
    setActionTaskIds((current) => {
      const next = new Set(current);
      next.delete(taskId);
      return next;
    });
  }

  function dismissTask(context: TaskContext): void {
    if (!canDismissStatusTask(context.task) || actionBusy(context.task.task_id)) return;
    setDismissedTaskIds((current) => {
      const next = new Set(current);
      next.add(context.task.task_id);
      saveDismissedTaskIds(next);
      return next;
    });
    setMessage(`${taskLabel(context.task)} 已从状态中心删除；后台审计记录仍保留。`);
  }

  function clearSettledRecords(): void {
    const ids = allContexts
      .filter(({ task }) => canDismissStatusTask(task))
      .map(({ task }) => task.task_id);
    if (!ids.length) return;
    setDismissedTaskIds((current) => {
      const next = new Set(current);
      ids.forEach((taskId) => next.add(taskId));
      saveDismissedTaskIds(next);
      return next;
    });
    setShowHistory(false);
    setMessage(`已从状态中心删除 ${ids.length} 条已结束记录；运行中的任务仍保留。`);
  }

  async function cancelProject(projectId: string, task: ProjectTaskRecord): Promise<void> {
    if (!canCancelTask(task) || actionBusy(task.task_id)) return;
    beginAction(task.task_id);
    setMessage(`正在取消 ${taskLabel(task)}…`);
    try {
      await projectClient.cancel(projectId, task.task_id);
      await reload(true);
      setMessage(`${taskLabel(task)} 已提交取消请求；其他任务仍可独立操作。`);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      endAction(task.task_id);
    }
  }

  async function retryProject(projectId: string, task: ProjectTaskRecord): Promise<void> {
    if (!canRetryTask(task) || actionBusy(task.task_id)) return;
    beginAction(task.task_id);
    setMessage(`正在重新排队 ${taskLabel(task)}…`);
    try {
      await projectClient.retry(projectId, task);
      await reload(true);
      setMessage(`${taskLabel(task)} 已重新排队。`);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      endAction(task.task_id);
    }
  }

  async function cancelDevice(task: ProjectTaskRecord): Promise<void> {
    if (!canCancelTask(task) || actionBusy(task.task_id)) return;
    beginAction(task.task_id);
    setMessage(`正在取消 ${taskLabel(task)}…`);
    try {
      await deviceClient.cancel(task.task_id);
      await reload(true);
      setMessage(`${taskLabel(task)} 已提交取消请求。`);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      endAction(task.task_id);
    }
  }

  async function retryDevice(task: ProjectTaskRecord): Promise<void> {
    if (!canRetryTask(task) || actionBusy(task.task_id)) return;
    beginAction(task.task_id);
    setMessage(`正在重新排队 ${taskLabel(task)}…`);
    try {
      await deviceClient.retry(task);
      await reload(true);
      setMessage(`${taskLabel(task)} 已重新排队。`);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      endAction(task.task_id);
    }
  }

  function openTarget(context: TaskContext): void {
    const target = taskTarget(context.task);
    if (target.settings) {
      onOpenSettings?.();
      return;
    }
    if (!context.project) return;
    if (target.page && onOpenProjectPage) {
      onOpenProjectPage(context.project.project_id, target.page);
      return;
    }
    onOpenProject(context.project.project_id);
  }

  function renderTask(context: TaskContext, historical = false) {
    const { task, project } = context;
    const taskProgress = progress(task);
    const stage = task.stage ? stageLabel(task.stage) : "";
    const target = taskTarget(task);
    const elapsed = duration(task);
    const source = project ? (project.name || project.project_id) : "本机运行时";
    const displayedStatus = historical && isTaskSuperseded(task)
      ? "历史已解除"
      : historical && taskNeedsAttention(task)
        ? (task.status === "interrupted" ? "历史中断" : "历史失败")
        : statusLabel(task);
    const operating = actionBusy(task.task_id);
    const indicatorProgress = taskProgress && active(task) ? (taskProgress.done / taskProgress.total) * 100 : null;
    return (
      <article className={`status-center-task status-${task.status}${historical ? " is-history" : ""}`} key={`${project?.project_id || "device"}:${task.task_id}`}>
        <div className="status-center-task-main">
          <div className="status-center-task-name">
            <strong>{taskLabel(task)}</strong>
            <span>{source}{stage && stage !== displayedStatus ? ` · ${stage}` : ""}</span>
          </div>
          <TaskStatusIndicator state={taskIndicatorState(task, historical)} label={displayedStatus} progress={indicatorProgress} />
        </div>
        <div className="status-center-task-body">
          <p>{taskPrimaryMessage(task, historical)}</p>
          <div className="status-center-task-meta"><span>{relativeTime(task)}</span>{elapsed ? <span>{elapsed}</span> : null}</div>
          {taskProgress && active(task) ? <div className="status-center-progress status-center-progress-count-only"><span>{taskProgress.done} / {taskProgress.total}</span></div> : null}
          {task.error ? <details className="status-center-technical"><summary>技术详情</summary><code>{task.error}</code></details> : null}
        </div>
        <div className="status-center-actions">
          {!historical && canCancelTask(task) ? <button type="button" className="secondary" disabled={operating || Boolean(task.cancel_requested)} onClick={() => project ? void cancelProject(project.project_id, task) : void cancelDevice(task)}>{task.cancel_requested ? "正在取消" : operating ? "处理中" : "取消"}</button> : null}
          {!historical && canRetryTask(task) ? <button type="button" disabled={operating} onClick={() => project ? void retryProject(project.project_id, task) : void retryDevice(task)}>{operating ? "处理中" : task.status === "cancelled" ? "重新开始" : "重试"}</button> : null}
          {(project || target.settings) ? <button type="button" className="secondary" onClick={() => openTarget(context)}>{target.label}</button> : null}
          {canDismissStatusTask(task) ? <button type="button" className="secondary" disabled={operating} onClick={() => dismissTask(context)}>删除记录</button> : null}
        </div>
      </article>
    );
  }

  const noCurrentWork = !deviceError && !projectErrors.length && !attentionTasks.length && !activeTasks.length;

  return (
    <section className="status-center-workbench">
      <header className="production-heading status-center-heading">
        <div className="status-center-heading-copy">
          <h2>任务状态</h2>
          <span className="production-state">{message}</span>
        </div>
        <div className="assistant-heading-actions">
          <button type="button" className="secondary" disabled={!dismissibleCount} title="清理已结束的显示记录，底层任务审计仍保留" onClick={clearSettledRecords}>删除已结束</button>
          <button type="button" className="secondary" disabled={busy} onClick={() => void reload(false)}>刷新</button>
        </div>
      </header>

      <div className="status-center-summary">
        <span><strong>{totals.active}</strong>正在处理</span>
        <span className={totals.attention ? "needs-attention" : ""}><strong>{totals.attention}</strong>需要处理</span>
        <button type="button" className={showHistory ? "is-active" : ""} aria-pressed={showHistory} onClick={() => setShowHistory((value) => !value)}><strong>{totals.history}</strong>{showHistory ? "隐藏历史记录" : "显示历史记录"}</button>
      </div>

      <div className="status-center-sections">
        {activeTasks.length ? (
          <section className="status-center-section is-active">
            <header><div><span className="status-center-section-dot" /><strong>正在处理</strong></div><small>{activeTasks.length}</small></header>
            <div className="status-center-task-list">{activeTasks.map((context) => renderTask(context))}</div>
          </section>
        ) : null}

        {deviceError || projectErrors.length || attentionTasks.length ? (
          <section className="status-center-section is-attention">
            <header><div><span className="status-center-section-dot" /><strong>当前需要处理</strong></div><small>{totals.attention}</small></header>
            {deviceError ? <article className="status-center-read-error"><div><strong>本机运行时状态读取失败</strong><span>{deviceError}</span></div>{onOpenSettings ? <button type="button" className="secondary" onClick={onOpenSettings}>本机智能设置</button> : null}</article> : null}
            {projectErrors.map((row) => <article className="status-center-read-error" key={`error:${row.project.project_id}`}><div><strong>{row.project.name || row.project.project_id}</strong><span>无法读取后台任务：{row.error}</span></div><button type="button" className="secondary" onClick={() => onOpenProject(row.project.project_id)}>打开项目</button></article>)}
            <div className="status-center-task-list">{attentionTasks.map((context) => renderTask(context))}</div>
          </section>
        ) : null}

        {showHistory ? (
          <section className="status-center-section is-recent">
            <header><div><span className="status-center-section-dot" /><strong>历史记录</strong></div><small>{historyTasks.length}</small></header>
            <p className="status-center-section-note">包含已完成、已取消，以及被后续尝试或当前设置已经取代的旧失败。“历史已解除”表示当时确实失败，但按当前设置已经不需要处理；历史记录不提供重试入口，可按需删除。</p>
            {historyTasks.length ? <div className="status-center-task-list">{historyTasks.map((context) => renderTask(context, true))}</div> : <div className="status-center-section-empty">当前没有历史任务记录。</div>}
          </section>
        ) : null}

        {noCurrentWork && !showHistory ? <div className="status-center-empty"><strong>后台工作正常</strong><span>当前没有运行中或需要处理的任务。可通过“显示历史记录”查看已经结束或被后续尝试、当前设置取代的任务。</span></div> : null}
      </div>
    </section>
  );
}
