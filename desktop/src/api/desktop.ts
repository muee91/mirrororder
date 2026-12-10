import { HostConnectionError, type ProjectSummary } from "./host";
import type { PaperVlmCandidate } from "./paperIntake";
import { fetchWithTimeout } from "./requestWithTimeout";

export interface DesktopCommandStatus { name: string; available: boolean; path: string }
export interface DesktopModuleStatus { name: string; available: boolean; required: boolean }
export interface DesktopEnvironment {
  core_version?: string;
  core_build_revision?: string;
  host_contract_version?: string;
  packaged_runtime?: boolean;
  python: { executable: string; version: string };
  commands: DesktopCommandStatus[];
  python_modules: DesktopModuleStatus[];
  multicam_engine: Record<string, unknown>;
  workspaces: Array<{ path: string; exists: boolean; writable: boolean }>;
  media_directory_sync_ready: boolean;
  identity_runtime: { face: boolean; speaker: boolean };
  host: string;
  platform: string;
  data_root: string;
}
export interface DesktopStatusPayload {
  contract: "desktop_status.v1" | string;
  workspace: { workspace_id: string; name: string; path: string; projects: number };
  environment: DesktopEnvironment;
  device_media: { version: number; device_id: string; device_name: string; state_path: string };
}
export interface FrontendSettings {
  version: number;
  theme: "system" | "light" | "dark";
  density: "comfortable" | "compact";
  default_mode: "script" | "unassigned";
  default_episode: "first" | "all" | number;
  poll_interval_ms: 1000 | 2500 | 5000 | 10000;
  update_sound: boolean;
  show_unknown_count: boolean;
}
export interface RuntimeKindStatus {
  kind?: string;
  available: boolean;
  prepared?: boolean;
  preparing: boolean;
  status: string;
  cache_dir: string;
  cache_bytes: number;
  last_error?: string;
  artifacts?: Array<Record<string, unknown>>;
  dependencies?: Record<string, unknown>;
}
export interface ProjectTask { task_id?: string; status?: string; type?: string; scope?: string; [key: string]: unknown }
export interface LocalRuntimePayload {
  contract: "local_runtime.v1" | string;
  auto_transcribe_after_sync?: boolean;
  local_vision_enabled: boolean;
  local_vision_model: string;
  face_identity_enabled: boolean;
  speaker_identity_enabled: boolean;
  vision: RuntimeKindStatus & { running?: boolean; model?: string };
  identity: { face: RuntimeKindStatus; speaker: RuntimeKindStatus; root: string; python_runtime_root?: string };
  mlx_cache_bytes: number;
  model_root: string;
  environment: DesktopEnvironment;
  device_task?: ProjectTask;
}
export interface DesktopStorageDeviceAssets {
  models_bytes: number;
  speech_bytes: number;
  runtime_bytes: number;
  resolve_deliveries_bytes: number;
  workspace_db_bytes: number;
  frames_bytes: number;
  identity_frames_bytes: number;
  total_bytes: number;
}
export interface DesktopStorageProjectRow {
  project_id: string;
  name: string;
  authoritative_bytes: number;
  sync_audio_cache_bytes: number;
  transcript_cache_bytes: number;
  total_bytes: number;
  has_active_task: boolean;
}
export interface DesktopStorageSummaryPayload {
  contract: "desktop_storage.v1" | string;
  device_root: string;
  device_assets: DesktopStorageDeviceAssets;
  projects: DesktopStorageProjectRow[];
  reclaimable_sync_cache_bytes: number;
}
export interface ProjectCachePurgeResult {
  reclaimed_bytes: number;
  removed_paths: string[];
  kept_sync_master: boolean;
}
export type LocalRuntimeAction =
  | { action: "set"; auto_transcribe_after_sync?: boolean; local_vision_enabled?: boolean; local_vision_model?: string; face_identity_enabled?: boolean; speaker_identity_enabled?: boolean }
  | { action: "prepare" }
  | { action: "prepare_identity"; kind: "face" | "speaker" }
  | { action: "stop" };
export type CollaborationRole = "viewer" | "reviewer" | "manager";
export type CollaborationCapability = "read_review" | "write_review" | "manage_collaborators";
export type CollaborationStatus = "active" | "disabled";
export interface CollaborationUser {
  user_id: string;
  nickname: string;
  role: CollaborationRole;
  capabilities?: CollaborationCapability[];
  status: CollaborationStatus;
  created_at: string;
  updated_at: string;
  last_seen_at: string;
  last_ip: string;
  device_count: number;
}
export interface CollaborationAuditRow {
  at: string;
  event: string;
  user_id: string;
  nickname: string;
  role: CollaborationRole | string;
  ip: string;
  device_id: string;
}
export interface CollaborationPayload {
  contract: "desktop_collaboration.v1" | string;
  workspace_id: string;
  users: CollaborationUser[];
  audit: CollaborationAuditRow[];
  user?: CollaborationUser;
}
export interface MediaBindingItem {
  media_id: string;
  verified: boolean;
  name: string;
  source_media_path: string;
  clip_ids: string[];
  resolved_path: string;
  local_exists: boolean;
  candidate_path?: string;
  needs_confirmation?: boolean;
  identity_conflict?: boolean;
}
export interface MediaBindingSummary {
  ambiguous_content_count?: number;
  version: number; device_id: string; device_name: string; state_path: string; roots: string[];
  total: number; resolved: number; missing: number; items: MediaBindingItem[]; pending_analysis?: boolean;
  unavailable_roots?: string[];
  scan?: {
    files_seen: number;
    video_files?: number;
    audio_files?: number;
    verified_matches: number;
    ambiguous_content_candidates?: number;
    provisional_name_matches: number;
    provisional_name_candidates?: number;
    updated_at?: string;
  };
}
export interface MediaBindingPayload { contract: "media_binding.v1" | string; project_id: string; summary: MediaBindingSummary }
export interface MediaInventoryScanPayload { contract: "media_inventory_scan.v1" | string; project_id: string; task: ProjectTask }
export interface MediaRelinkPreviewItem {
  media_id: string;
  name: string;
  candidate_path?: string;
  confidence?: "exact_media_id" | "filename_only" | string;
  requires_confirmation: boolean;
  reason?: string;
  size_bytes?: number | null;
}
export interface MediaRelinkPreviewPayload {
  contract: "media_batch_relink_preview.v1" | string;
  scope: "device_local_response" | string;
  scan_root: string;
  truncated: boolean;
  files_scanned: number;
  symlinks_skipped: number;
  summary: {
    total_media: number;
    exact_count: number;
    filename_only_count: number;
    missing_count: number;
  };
  matched_exact: MediaRelinkPreviewItem[];
  matched_filename_only: MediaRelinkPreviewItem[];
  still_missing: MediaRelinkPreviewItem[];
}
export interface ClapperboardOcrProposal {
  contract: "clapperboard_ocr_proposal.v1" | string;
  authority: false;
  detected: boolean;
  clapper_time_seconds: number | null;
  episode: number | null;
  scene: string;
  shot: string;
  take: string;
  camera: string;
  roll: string;
  slate_note: string;
  confidence: number;
  provider: string;
  model: string;
  frames_inspected: number;
  warning: string;
}
export interface ProjectCreatePayload {
  name: string; project_id?: string; input_kind: "fcpxml" | "media-directory"; script?: string; slate?: string;
  fcpxml?: string; media_roots?: string[]; timeline_mode?: "sequential" | "timestamp" | string; camera_patterns?: Record<string, string>;
}
export interface ProjectPreflight { ready: boolean; errors: string[]; warnings: string[]; detected?: Record<string, unknown>; project_id?: string; [key: string]: unknown }
export interface ProjectTaskStatus {
  task_id: string;
  type: string;
  status: string;
  stage: string;
  message?: string | null;
  progress?: Record<string, number> | null;
  error?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
}
export interface ProjectDeleteResult { project_id: string; deleted: boolean; config_path: string }

/** Read model for the project's durable slate recognition, never an authority write. */
export interface SlateCandidateState {
  contract: string;
  project_id: string;
  slate_attached: boolean;
  slate_name: string;
  status: "none" | "queued" | "running" | "completed" | "failed" | "cancelled" | string;
  revision: number;
  pages_total: number;
  pages_done: number;
  candidates: PaperVlmCandidate[];
  warning: string;
  error: string;
  provider: string;
  model: string;
  started_at: string;
  completed_at: string;
  updated_at: string;
  task_id: string;
}

async function requestJson<T>(baseUrl: string, path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  headers.set("Accept", "application/json");
  if (init?.body !== undefined) headers.set("Content-Type", "application/json");
  try {
    const response = await fetchWithTimeout(`${baseUrl}${path}`, { ...init, method: init?.method ?? "GET", headers });
    if (!response.ok) {
      let message = `${response.status} ${response.statusText}`.trim();
      try { const payload = await response.json() as { error?: string }; message = payload.error || message; } catch { /* fallback */ }
      throw new HostConnectionError(message, { status: response.status });
    }
    return await response.json() as T;
  } catch (error) {
    if (error instanceof HostConnectionError) throw error;
    throw new HostConnectionError(`Desktop parity API 请求失败：${error instanceof Error ? error.message : String(error)}`, { cause: error });
  }
}
function projectPath(projectId: string): string {
  const value = projectId.trim();
  if (!value) throw new HostConnectionError("Desktop project API 需要 project_id");
  return `/api/v1/projects/${encodeURIComponent(value)}`;
}
function normalizeBaseUrl(baseUrl: string): string {
  const value = baseUrl.trim().replace(/\/+$/, "");
  if (!/^https?:\/\//i.test(value)) throw new HostConnectionError("Desktop Host 地址无效");
  return value;
}

export class DesktopClient {
  readonly baseUrl: string;
  constructor(baseUrl: string) { this.baseUrl = normalizeBaseUrl(baseUrl); }
  status(): Promise<DesktopStatusPayload> { return requestJson(this.baseUrl, "/api/v1/desktop-status"); }
  frontendSettings(): Promise<FrontendSettings> { return requestJson(this.baseUrl, "/api/v1/settings"); }
  saveFrontendSettings(settings: FrontendSettings): Promise<FrontendSettings> { return requestJson(this.baseUrl, "/api/v1/settings", { method: "POST", body: JSON.stringify(settings) }); }
  localRuntime(): Promise<LocalRuntimePayload> { return requestJson(this.baseUrl, "/api/v1/desktop-local-runtime"); }
  updateLocalRuntime(action: LocalRuntimeAction): Promise<LocalRuntimePayload> { return requestJson(this.baseUrl, "/api/v1/desktop-local-runtime", { method: "POST", body: JSON.stringify(action) }); }
  storageSummary(): Promise<DesktopStorageSummaryPayload> { return requestJson(this.baseUrl, "/api/v1/desktop-storage"); }
  purgeProjectCache(projectId: string): Promise<ProjectCachePurgeResult> {
    return requestJson(this.baseUrl, `${projectPath(projectId)}/cache/purge`, { method: "POST", body: JSON.stringify({}) });
  }
  collaboration(): Promise<CollaborationPayload> { return requestJson(this.baseUrl, "/api/v1/desktop-collaboration"); }
  updateCollaborator(userId: string, values: Partial<Pick<CollaborationUser, "nickname" | "role" | "status">>): Promise<CollaborationPayload> {
    const value = userId.trim();
    if (!value) throw new HostConnectionError("更新团队用户需要 user_id");
    return requestJson(this.baseUrl, `/api/v1/desktop-collaboration/${encodeURIComponent(value)}`, { method: "POST", body: JSON.stringify(values) });
  }
  mediaBinding(projectId: string): Promise<MediaBindingPayload> { return requestJson(this.baseUrl, `${projectPath(projectId)}/media-binding`); }
  scanMediaBinding(projectId: string, roots: string[], replace = false): Promise<MediaInventoryScanPayload> {
    const normalized = [...new Set(roots.map((root) => root.trim()).filter(Boolean))];
    if (!normalized.length) throw new HostConnectionError("扫描本机素材至少需要一个目录");
    return requestJson(this.baseUrl, `${projectPath(projectId)}/media-binding`, { method: "POST", body: JSON.stringify({ action: replace ? "replace_and_scan" : "scan", roots: normalized }) });
  }
  saveSourceRoots(projectId: string, roots: string[], replace: boolean): Promise<MediaBindingPayload> {
    return requestJson(this.baseUrl, `${projectPath(projectId)}/media-binding`, {
      method: "POST", body: JSON.stringify({ action: replace ? "replace_source_roots" : "add_source_roots", roots }),
    });
  }
  previewDirectoryRelink(projectId: string, scanRoot: string, maxFiles = 20000): Promise<MediaRelinkPreviewPayload> {
    const scan_root = scanRoot.trim();
    if (!scan_root) throw new HostConnectionError("预览目录重连需要指定目录路径");
    return requestJson(this.baseUrl, `${projectPath(projectId)}/media-relink-preview`, {
      method: "POST",
      body: JSON.stringify({ scan_root, max_files: maxFiles }),
    });
  }
  sourceTimecode(projectId: string, clipId: string): Promise<ReviewSourceTiming> {
    return requestJson(this.baseUrl, `${projectPath(projectId)}/clips/${encodeURIComponent(clipId)}/source-timecode`, {
      method: "POST", body: JSON.stringify({}),
    });
  }
  detectClapperboard(projectId: string, clipId: string): Promise<ClapperboardOcrProposal> {
    const value = clipId.trim();
    if (!value) throw new HostConnectionError("打板识别需要 clip_id");
    return requestJson(this.baseUrl, `${projectPath(projectId)}/clips/${encodeURIComponent(value)}/clapperboard-ocr`, {
      method: "POST",
      body: JSON.stringify({}),
    });
  }
  attachScript(projectId: string, script: string): Promise<{ script: string; task: ProjectTask }> {
    return requestJson(this.baseUrl, `${projectPath(projectId)}/script`, {
      method: "POST", body: JSON.stringify({ script, only_if_missing: true }),
    });
  }
  confirmProvisionalMediaBinding(projectId: string, mediaId: string, candidatePath: string): Promise<MediaBindingPayload> {
    const media_id = mediaId.trim();
    const candidate_path = candidatePath.trim();
    if (!media_id.startsWith("MP_")) throw new HostConnectionError("只有 provisional media identity 需要确认");
    if (!candidate_path) throw new HostConnectionError("确认本机素材需要候选路径");
    return requestJson(this.baseUrl, `${projectPath(projectId)}/media-binding`, {
      method: "POST",
      body: JSON.stringify({ action: "confirm_provisional", media_id, candidate_path }),
    });
  }
  async preflightProject(payload: ProjectCreatePayload): Promise<ProjectPreflight> {
    const response = await requestJson<{ contract: string; preflight: ProjectPreflight }>(this.baseUrl, "/api/v1/projects/preflight", { method: "POST", body: JSON.stringify(payload) });
    return response.preflight;
  }
  createProject(payload: ProjectCreatePayload): Promise<ProjectSummary> { return requestJson(this.baseUrl, "/api/v1/projects", { method: "POST", body: JSON.stringify(payload) }); }
  deleteProject(projectId: string): Promise<ProjectDeleteResult> {
    const value = projectId.trim();
    if (!value) throw new HostConnectionError("删除项目需要 project_id");
    return requestJson(this.baseUrl, `${projectPath(value)}/delete`, { method: "POST", body: JSON.stringify({ confirm_project_id: value }) });
  }
  projectTasks(projectId: string): Promise<ProjectTaskStatus[]> {
    return requestJson<{ tasks: ProjectTaskStatus[] }>(this.baseUrl, `${projectPath(projectId)}/tasks`).then((payload) => payload.tasks);
  }
  multicamSync(projectId: string): Promise<ProjectTask> {
    const value = projectId.trim();
    if (!value) throw new HostConnectionError("多机位同步需要 project_id");
    return requestJson(this.baseUrl, `${projectPath(value)}/tasks`, {
      method: "POST",
      body: JSON.stringify({
        type: "multicam_sync",
        targets: {},
        actor: "desktop-v2",
        idempotency_key: `desktop-v2:multicam_sync:${value}:${Date.now()}`,
      }),
    });
  }
  prepareProject(projectId: string): Promise<ProjectTask> {
    return requestJson(this.baseUrl, `${projectPath(projectId)}/tasks`, { method: "POST", body: JSON.stringify({ type: "prepare_project", targets: {}, actor: "desktop-v2", idempotency_key: `desktop-v2:prepare:${projectId}` }) });
  }
  /** Lightweight read: the backend never starts inference on this GET. */
  slateCandidates(projectId: string): Promise<SlateCandidateState> {
    return requestJson(this.baseUrl, `${projectPath(projectId)}/slate-candidates`);
  }
  /** Pick a local directory via host native dialog (local-only). */
  pickDirectory(): Promise<{ path: string }> {
    return requestJson(this.baseUrl, "/api/v1/path-picker", {
      method: "POST",
      body: JSON.stringify({ kind: "directory" }),
    });
  }
  /** Attach a local photo folder, photo batch, or PDF to a project and start durable slate_ocr. */
  attachSlateSource(
    projectId: string,
    payload: {
      source_dir?: string;
      images?: Array<{ name: string; data_url: string }>;
      pdf_base64?: string;
      filename?: string;
      auto_start?: boolean;
    },
  ): Promise<{
    contract: string;
    project_id: string;
    kind: string;
    slate_attached: boolean;
    slate_name: string;
    pages_total: number;
    task?: ProjectTask;
  }> {
    const value = projectId.trim();
    if (!value) throw new HostConnectionError("附带场记需要 project_id");
    return requestJson(this.baseUrl, `${projectPath(value)}/slate-source`, {
      method: "POST",
      body: JSON.stringify({
        ...payload,
        auto_start: payload.auto_start ?? true,
        actor: "desktop-v2",
      }),
    });
  }
  /** Submit the durable, cancellable project-level slate recognition task. */
  submitSlateOcr(projectId: string): Promise<ProjectTask> {
    const value = projectId.trim();
    if (!value) throw new HostConnectionError("识别场记需要 project_id");
    return requestJson(this.baseUrl, `${projectPath(value)}/tasks`, {
      method: "POST",
      body: JSON.stringify({
        type: "slate_ocr",
        targets: {},
        actor: "desktop-v2",
        idempotency_key: `desktop-v2:slate-ocr:${value}:${Date.now()}`,
      }),
    });
  }
}

export interface ReviewSourceTiming {
  clip_id: string;
  media_id: string;
  filename: string;
  start_timecode: string;
  frame_rate: { numerator: number; denominator: number } | null;
}
