import { useCallback, useEffect, useMemo, useState } from "react";
import type { ProjectSummary } from "../../api/host";
import {
  currentTaskStates,
  isTaskActive,
  isTaskSuperseded,
  taskAttemptTimestamp,
} from "../../api/taskSemantics";
import { DeviceTaskClient, ProjectTaskClient, type ProjectTaskRecord } from "../../api/tasks";

export type ProjectActivityState = "idle" | "active";

export interface ProjectActivitySummary {
  state: ProjectActivityState;
  label: string;
  stage: string;
  message: string;
  done: number | null;
  total: number | null;
  activeCount?: number;
  attentionCount?: number;
}

export interface StatusBadgeSummary {
  runningCount: number;
  attentionCount: number;
}

const EMPTY_ACTIVITY: ProjectActivitySummary = {
  state: "idle",
  label: "",
  stage: "",
  message: "",
  done: null,
  total: null,
  activeCount: 0,
  attentionCount: 0,
};
const EMPTY_STATUS_SUMMARY: StatusBadgeSummary = { runningCount: 0, attentionCount: 0 };
const ACTIVE_POLL_MS = 2000;
const IDLE_FULL_POLL_MS = 15000;
const ACTIVE_TICKS_BEFORE_FULL_REFRESH = 5;
const DISMISSED_TASK_IDS_KEY = "mirrororder.status.dismissed-task-ids.v1";
export const STATUS_TASKS_CHANGED_EVENT = "mirrororder:status-tasks-changed";

function loadDismissedTaskIds(): Set<string> {
  try {
    const raw = globalThis.localStorage?.getItem(DISMISSED_TASK_IDS_KEY);
    if (!raw) return new Set();
    const values = JSON.parse(raw);
    if (!Array.isArray(values)) return new Set();
    return new Set(values.filter((v): v is string => typeof v === "string" && Boolean(v.trim())));
  } catch {
    return new Set();
  }
}

function needsTaskAttention(task: ProjectTaskRecord): boolean {
  if (isTaskSuperseded(task)) return false;
  if (task.status === "cancelled" || task.status === "completed") return false;
  return task.status === "failed" || task.status === "interrupted" || Boolean(task.error);
}

function summarizeTaskBadgeCounts(tasks: ProjectTaskRecord[], dismissed: Set<string>): StatusBadgeSummary {
  const current = currentTaskStates(tasks);
  let runningCount = 0;
  let attentionCount = 0;
  for (const task of current) {
    if (isTaskActive(task)) {
      runningCount += 1;
    } else if (!dismissed.has(task.task_id) && needsTaskAttention(task)) {
      attentionCount += 1;
    }
  }
  return { runningCount, attentionCount };
}
const GENERIC_ACTIVE_STAGES = new Set([
  "queued",
  "starting",
  "running",
  "waiting_cpu",
  "waiting_sync",
  "waiting_mlx",
  "waiting_vision",
  "waiting_embedding",
]);

function stageLabel(stage: string): string {
  const labels: Record<string, string> = {
    queued: "等待开始",
    starting: "正在启动",
    running: "处理中",
    media_inventory: "素材扫描",
    waveform: "波形生成",
    sync: "多机位同步",
    analysis: "素材分析",
    resolve: "剧本归集",
    asr: "转写",
    evidence: "提取证据",
    perception_index: "内容索引",
    semantic_index: "语义索引",
    face_identity: "人物识别",
    speaker_identity: "声纹识别",
    waiting_cpu: "等待处理资源",
    waiting_sync: "等待多机位同步资源",
    waiting_mlx: "等待本地模型",
    waiting_vision: "等待视觉资源",
    waiting_embedding: "等待语义索引",
  };
  return labels[stage] || stage;
}

function taskTypeLabel(task: ProjectTaskRecord): string {
  const labels: Record<string, string> = {
    prepare_project: "项目整理",
    media_inventory_scan: "素材扫描",
    waveform_build: "波形生成",
    multicam_sync: "多机位同步",
    align_recordings: "独立录音对齐",
    incremental_analyze: "素材分析",
    auto_resolve: "剧本归集",
    transcribe: "转写",
    evidence_extract: "提取证据",
    identity_index: "人物 / 声纹索引",
    semantic_index: "语义索引",
    audit: "素材审计",
    perception: "内容识别",
  };
  return labels[task.type] || task.type || "后台任务";
}

function taskLabel(task: ProjectTaskRecord): string {
  const type = taskTypeLabel(task);
  const stage = stageLabel(task.stage);
  if (!task.stage) return type;
  if (GENERIC_ACTIVE_STAGES.has(task.stage)) return `${type} · ${stage}`;
  return stage || type;
}

function taskProgress(task: ProjectTaskRecord): { done: number | null; total: number | null } {
  const value = task.progress ?? {};
  const done = value.done ?? value.audit_done ?? value.perception_done ?? value.face_done ?? value.speaker_done;
  const total = value.total ?? value.audit_total ?? value.perception_total ?? value.face_total ?? value.speaker_total;
  return {
    done: typeof done === "number" && Number.isFinite(done) ? done : null,
    total: typeof total === "number" && Number.isFinite(total) && total > 0 ? total : null,
  };
}

export function summarizeProjectActivity(tasks: ProjectTaskRecord[]): ProjectActivitySummary {
  // Current project chrome must never hide a real queued/running attempt merely
  // because a newer settled attempt exists in the same user-facing task family.
  const current = currentTaskStates(tasks).sort((left, right) => taskAttemptTimestamp(right) - taskAttemptTimestamp(left));
  const dismissed = loadDismissedTaskIds();
  const counts = summarizeTaskBadgeCounts(tasks, dismissed);
  const activeTask = current.find(isTaskActive);
  if (activeTask) {
    return {
      state: "active",
      label: taskLabel(activeTask),
      stage: activeTask.stage,
      message: activeTask.message || "",
      ...taskProgress(activeTask),
      activeCount: counts.runningCount,
      attentionCount: counts.attentionCount,
    };
  }

  // Project cards describe the project's current data state, not the lifetime
  // history of background jobs. Durable task failures belong in Status Center;
  // ProjectSummary.error and project statistics remain the project-health authority.
  const latest = current[0];
  return {
    state: "idle",
    label: "",
    stage: latest?.stage || "",
    message: "",
    done: null,
    total: null,
    activeCount: 0,
    attentionCount: counts.attentionCount,
  };
}

export function useProjectActivities(baseUrl: string, projects: ProjectSummary[]) {
  const client = useMemo(() => new ProjectTaskClient(baseUrl), [baseUrl]);
  const deviceClient = useMemo(() => new DeviceTaskClient(baseUrl), [baseUrl]);
  const [activities, setActivities] = useState<Record<string, ProjectActivitySummary>>({});
  const [deviceStatus, setDeviceStatus] = useState<StatusBadgeSummary>(EMPTY_STATUS_SUMMARY);

  const readProjects = useCallback(async (targets: ProjectSummary[]): Promise<Record<string, ProjectActivitySummary>> => {
    const rows = await Promise.all(targets.map(async (project) => {
      try {
        return [project.project_id, summarizeProjectActivity(await client.list(project.project_id))] as const;
      } catch {
        return [project.project_id, EMPTY_ACTIVITY] as const;
      }
    }));
    return Object.fromEntries(rows) as Record<string, ProjectActivitySummary>;
  }, [client]);

  const readDeviceStatus = useCallback(async (): Promise<StatusBadgeSummary> => {
    try {
      const tasks = await deviceClient.list();
      return summarizeTaskBadgeCounts(tasks, loadDismissedTaskIds());
    } catch {
      return EMPTY_STATUS_SUMMARY;
    }
  }, [deviceClient]);

  const refresh = useCallback(async (): Promise<{ projects: Record<string, ProjectActivitySummary>; device: StatusBadgeSummary }> => {
    const [nextProjects, nextDevice] = await Promise.all([
      projects.length ? readProjects(projects) : Promise.resolve({} as Record<string, ProjectActivitySummary>),
      readDeviceStatus(),
    ]);
    setActivities(nextProjects);
    setDeviceStatus(nextDevice);
    return { projects: nextProjects, device: nextDevice };
  }, [projects, readDeviceStatus, readProjects]);

  const refreshActive = useCallback(async (projectIds: string[]): Promise<{ projects: Record<string, ProjectActivitySummary>; device: StatusBadgeSummary }> => {
    const wanted = new Set(projectIds);
    const targets = projects.filter((project) => wanted.has(project.project_id));
    const [nextProjects, nextDevice] = await Promise.all([
      targets.length ? readProjects(targets) : Promise.resolve({} as Record<string, ProjectActivitySummary>),
      readDeviceStatus(),
    ]);
    if (targets.length) {
      setActivities((current) => ({ ...current, ...nextProjects }));
    }
    setDeviceStatus(nextDevice);
    return { projects: nextProjects, device: nextDevice };
  }, [projects, readDeviceStatus, readProjects]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof globalThis.setTimeout> | undefined;

    function activeIds(snapshot: Record<string, ProjectActivitySummary>): string[] {
      return Object.entries(snapshot).filter(([, item]) => item.state === "active").map(([projectId]) => projectId);
    }

    async function fullMonitor(): Promise<void> {
      const next = await refresh();
      if (cancelled) return;
      const active = activeIds(next.projects);
      const anyActive = active.length > 0 || next.device.runningCount > 0;
      if (!anyActive) {
        timer = globalThis.setTimeout(() => { void fullMonitor(); }, IDLE_FULL_POLL_MS);
        return;
      }
      timer = globalThis.setTimeout(() => { void activeMonitor(active, 0); }, ACTIVE_POLL_MS);
    }

    async function activeMonitor(projectIds: string[], tick: number): Promise<void> {
      const next = await refreshActive(projectIds);
      if (cancelled) return;
      const active = activeIds(next.projects);
      const anyActive = active.length > 0 || next.device.runningCount > 0;
      if (!anyActive || tick + 1 >= ACTIVE_TICKS_BEFORE_FULL_REFRESH) {
        timer = globalThis.setTimeout(() => { void fullMonitor(); }, anyActive ? ACTIVE_POLL_MS : IDLE_FULL_POLL_MS);
        return;
      }
      timer = globalThis.setTimeout(() => { void activeMonitor(active, tick + 1); }, ACTIVE_POLL_MS);
    }

    const handleTaskChange = () => {
      if (cancelled) return;
      if (timer !== undefined) globalThis.clearTimeout(timer);
      void fullMonitor();
    };

    globalThis.addEventListener?.(STATUS_TASKS_CHANGED_EVENT, handleTaskChange);
    void fullMonitor();
    return () => {
      cancelled = true;
      if (timer !== undefined) globalThis.clearTimeout(timer);
      globalThis.removeEventListener?.(STATUS_TASKS_CHANGED_EVENT, handleTaskChange);
    };
  }, [refresh, refreshActive]);

  const statusSummary = useMemo<StatusBadgeSummary>(() => {
    let runningCount = deviceStatus.runningCount;
    let attentionCount = deviceStatus.attentionCount;
    for (const item of Object.values(activities)) {
      runningCount += item.activeCount ?? (item.state === "active" ? 1 : 0);
      attentionCount += item.attentionCount ?? 0;
    }
    return { runningCount, attentionCount };
  }, [activities, deviceStatus]);

  return { activities, statusSummary, refreshActivities: refresh };
}
