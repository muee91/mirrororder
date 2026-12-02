import { HostConnectionError } from "./host";
import { fetchWithTimeout } from "./requestWithTimeout";

export type SlateStatus = "unmarked" | "usable" | "partial" | "ng";

export interface SlateUsableRange {
  start: number;
  end: number;
}

export interface SlateAngleNote {
  shot_type: string;
  note?: string;
}

export interface SlateAttachment {
  clip_id: string;
  media_id: string;
  camera: string;
  display_name: string;
  shot_type: string;
  source_role: string;
  note: string;
}

export interface SlateEntry {
  group_id: string;
  script_scene_id: string;
  episode: number | null;
  scene: string;
  shot: string;
  take_number: number | null;
  status: SlateStatus;
  note: string;
  usable_range?: SlateUsableRange;
  preferred_clip_id: string;
  angles: Record<string, SlateAngleNote>;
  actor: string;
  updated_at: string;
}

export interface SlateRecord {
  record_id: string;
  source_group_id: string;
  script_scene_id: string;
  episode: number | null;
  scene: string;
  shot: string;
  take_number: number | null;
  status: SlateStatus;
  note: string;
  usable_range?: SlateUsableRange;
  preferred_clip_id: string;
  attachments: SlateAttachment[];
  actor: string;
  updated_at: string;
}

export interface SlatePaperFieldReading {
  state: "suggested";
  value: string;
}

export interface SlatePaperSuggestion {
  state: "paper_suggestion";
  fields: Partial<Record<"scene" | "shot" | "take", SlatePaperFieldReading>>;
  source: {
    pdf_sha256: string;
    pdf_page: number;
    row_index: number;
    paper_row_id: string;
    row_digest: string;
  };
  human_confirmed: false;
  source_interval_verified: false;
}

export interface SlatePaperSuggestions {
  contract: "mirrororder.paper_field_suggestions.v1";
  editorial_authority: false;
  paper_revision: number;
  groups: Record<string, SlatePaperSuggestion>;
}

export interface SlateBoard {
  version: number;
  contract: "script_supervisor.v2" | string;
  revision: number;
  updated_at: string;
  records: Record<string, SlateRecord>;
  entries: Record<string, SlateEntry>;
  semantics: Record<string, boolean>;
  paper_suggestions?: SlatePaperSuggestions | null;
}

export interface SlateParseResult {
  episode: number | null;
  scene: string;
  shot: string;
  take_number: number | null;
  status: SlateStatus;
  note: string;
  angle_shots: Record<string, string>;
  range_hint: string;
  inherit_previous: boolean;
  parser: string;
  generic_shot?: string;
}

export interface SlateParsePayload {
  contract: string;
  input: string;
  result: SlateParseResult;
}

export interface IdentityRoleCandidate {
  role_name: string;
  confidence: number;
  score: number;
  share: number;
  supporting_takes: number;
  unambiguous_takes: number;
  human_placement_takes: number;
  source: string;
  requires_confirmation: boolean;
}

export interface IdentityOccurrence {
  group_id: string;
  clip_id: string;
  camera: string;
  start: number;
  end: number;
  source_time: number;
  confidence: number;
  transcript_text: string;
}

export interface IdentityMergeSuggestion {
  kind: string;
  target_identity_id: string;
  target_label: string;
  target_groups: number;
  source_identity_id: string;
  source_label: string;
  source_groups: number;
  shared_groups: number;
  containment: number;
}

export interface IdentityMergeSuggestions {
  contract: string;
  project_id: string;
  suggestions: IdentityMergeSuggestion[];
}

export interface IdentityRow {
  identity_id: string;
  kind: "face" | "speaker" | string;
  label: string;
  role_name: string;
  observation_count: number;
  take_count: number;
  average_confidence: number;
  example_group_id: string;
  confirmed: boolean;
  disposition?: "active" | "extra" | "ignored" | string;
  created_at: string;
  updated_at: string;
  example?: Record<string, unknown> | null;
  occurrences: IdentityOccurrence[];
  role_candidates?: IdentityRoleCandidate[];
  co_actors?: Array<{ role_name: string; takes: number }>;
  suggested_role_name?: string;
  suggested_role_confidence?: number;
  suggested_role_source?: string;
}

export interface CastAlbumPhoto {
  photo_id: string;
  source_kind: string;
  embedding_status: string;
  created_at: string;
}

export interface CastAlbumRole {
  role_id: string;
  role_name: string;
  actor_name: string;
  notes: string;
  created_at: string;
  updated_at: string;
  photos: CastAlbumPhoto[];
}

export interface CastAlbumPayload {
  contract: string;
  project_id: string;
  roles: CastAlbumRole[];
  script_characters?: string[];
}

export interface CastAlbumMatchSuggestion {
  identity_id: string;
  role_name: string;
  actor_name: string;
  confidence: number;
  photo_id: string;
  confirmed: boolean;
}

export interface CastAlbumMatchPayload {
  contract: string;
  project_id: string;
  album_roles_with_embeddings: number;
  total_face_identities: number;
  suggestions: CastAlbumMatchSuggestion[];
}

export interface IdentityListPayload {
  contract: string;
  project_id: string;
  kind: string;
  identities: IdentityRow[];
  semantics: Record<string, boolean>;
}

export interface AssistantItem {
  item_id?: string;
  kind?: string;
  priority?: number;
  title?: string;
  summary?: string;
  status?: string;
  [key: string]: unknown;
}

export interface AssistantEvidenceItem {
  document_id?: string;
  group_id?: string;
  clip_id?: string;
  media_id?: string;
  source?: string;
  source_label?: string;
  start?: number;
  end?: number;
  snippet?: string;
  metadata?: {
    file_name?: string;
    record_id?: string;
    time_basis?: string;
    camera?: string;
    shot_type?: string;
    shot_type_label?: string;
    take_label?: string;
    slate_status?: string;
    segment_id?: string;
    [key: string]: unknown;
  };
}

export interface AssistantSuggestedAction {
  action: "submit_task" | "open_settings" | "open_status" | string;
  task_type?: string;
  targets?: { group_ids?: string[]; [key: string]: unknown };
  label: string;
  description?: string;
}

export interface AssistantDiagnosis {
  summary: string;
  destination: "sync-task" | "media-binding" | "sync-delivery";
}

export interface AssistantModelInfo {
  enabled?: boolean;
  model?: string;
  local?: boolean;
  source?: string;
  fallback_reason?: string;
  [key: string]: unknown;
}

export interface AssistantStatus {
  version: number;
  contract: string;
  revision: number;
  updated_at: string;
  summary: string;
  items: AssistantItem[];
  messages?: Array<{
    role: string;
    text: string;
    context?: AssistantAnswer["context"];
    created_at?: string;
    evidence?: AssistantEvidenceItem[];
    diagnosis?: AssistantDiagnosis;
    answer_mode?: string;
    suggested_actions?: AssistantSuggestedAction[];
  }>;
  [key: string]: unknown;
}

export interface AssistantSelection {
  group_id?: string;
  clip_id?: string;
  media_id?: string;
  script_segment_id?: string;
  sync_clip_id?: string;
  sync_task_id?: string;
  camera?: string;
  playhead_frame?: number;
}

export interface AssistantQuestionContext extends AssistantSelection {
  project_id: string;
  page: string;
}

export interface AssistantAnswer {
  message?: string;
  answer?: string;
  text?: string;
  context?: { label: string; selection: AssistantSelection };
  diagnosis?: AssistantDiagnosis;
  retrieval?: { results?: AssistantEvidenceItem[]; [key: string]: unknown };
  answer_mode?: string;
  model_info?: AssistantModelInfo;
  suggested_actions?: AssistantSuggestedAction[];
  suggested_scope_switch?: boolean;
  [key: string]: unknown;
}

export interface RoughCutAngle {
  group_id: string;
  clip_id: string;
  camera: string;
  name: string;
  shot_type: string;
  shot_source: string;
  coverage_role: string;
  supervisor_note: string;
}

export interface RoughCutCandidate {
  group_id: string;
  group_start: number;
  group_end: number;
  duration: number;
  delivery_state: string;
  decision_source: string;
  creative_authority: boolean;
  angles: RoughCutAngle[];
  continuity_risk: string;
  audit_mapping_current: boolean;
  script_supervisor: Record<string, unknown>;
  supervisor_blocked: boolean;
  supervisor_partial: boolean;
}

export interface RoughCutSegmentPlan {
  script: {
    segment_id: string;
    order: number;
    type: string;
    speaker: string;
    text: string;
  };
  selection_status: string;
  primary_group_id: string;
  candidates: RoughCutCandidate[];
  role_pools: Record<string, RoughCutAngle[]>;
  summary: Record<string, number>;
  issues: Array<Record<string, unknown>>;
}

export interface RoughCutScenePlan {
  scene_id: string;
  episode: number;
  heading: string;
  readiness: string;
  summary: Record<string, number>;
  segments: RoughCutSegmentPlan[];
}

export interface RoughCutTimebase {
  status: "confirmed" | "unknown" | string;
  source: string;
  numerator?: number;
  denominator?: number;
  frame_duration?: string;
  format_id?: string;
  reason?: string;
}

export interface RoughCutPlan {
  contract: "rough_cut_plan.v1" | string;
  revision: string;
  project_id: string;
  coverage_revision: string;
  filters: Record<string, unknown>;
  readiness: string;
  summary: Record<string, unknown>;
  scenes: RoughCutScenePlan[];
  semantics: Record<string, boolean>;
  timebase?: RoughCutTimebase;
}

export interface AssemblyAngleCandidate {
  clip_id: string;
  camera: string;
  shot_type: string;
  coverage_role: string;
}

export interface AssemblyAngleChoice extends AssemblyAngleCandidate {
  status: "manual_preferred" | "single_angle" | "pending" | "missing" | string;
  candidates: AssemblyAngleCandidate[];
}

export interface AssemblyUsableRange {
  status: "manual" | "full_take" | "pending" | "invalid" | string;
  start: number;
  end: number;
  duration: number;
  issues: Array<Record<string, unknown>>;
}

export interface AssemblyBlock {
  block_id: string;
  kind: "source" | "unresolved" | string;
  script_segment_ids: string[];
  selection_status: string;
  decision_source: string;
  group_id: string;
  angle: Partial<AssemblyAngleChoice>;
  usable_range: Partial<AssemblyUsableRange>;
  script_supervisor?: Record<string, unknown>;
  continuity_risk?: string;
  issues: Array<Record<string, unknown>>;
  assembly_status: string;
  timeline_start: number;
  timeline_end: number;
  duration?: number;
}

export interface AssemblyScene {
  scene_id: string;
  episode: number;
  heading: string;
  readiness: string;
  duration: number;
  summary: Record<string, number>;
  blocks: AssemblyBlock[];
}

export interface AssemblyTimeline {
  contract: "assembly_timeline.v2" | string;
  revision: string;
  rough_cut_plan_revision: string;
  coverage_revision: string;
  project_id: string;
  filters: Record<string, unknown>;
  timebase?: RoughCutTimebase;
  readiness: string;
  duration: number;
  summary: Record<string, unknown>;
  scenes: AssemblyScene[];
  semantics: Record<string, boolean>;
}

export interface WaveformPayload {
  contract: "waveform.v1" | string;
  clip_id: string;
  samples: number;
  requested_samples: number;
  sample_rate: number;
  channel?: "mix" | number;
  channel_count?: number;
  duration?: number;
  decode_timeout_seconds?: number;
  peaks: number[];
  derived: boolean;
  editorial_authority: boolean;
  source_fingerprint: string;
}

export interface WaveformBuildPayload {
  contract: "waveform_build.v1" | string;
  project_id: string;
  clip_id: string;
  task: {
    task_id?: string;
    type?: string;
    status?: string;
    [key: string]: unknown;
  };
}

const REQUEST_TIMEOUT_MS = 30_000;
const ASSISTANT_READ_TIMEOUT_MS = 30_000;
const ASSISTANT_LLM_TIMEOUT_MS = 65_000;

async function decodeError(response: Response): Promise<string> {
  try {
    const payload = (await response.json()) as { error?: string };
    if (payload.error) return payload.error;
  } catch {
    // Keep stable HTTP fallback.
  }
  return `${response.status} ${response.statusText}`.trim();
}

async function requestJson<T>(baseUrl: string, path: string, init?: RequestInit, timeoutMs = REQUEST_TIMEOUT_MS): Promise<T> {
  const headers = new Headers(init?.headers);
  headers.set("Accept", "application/json");
  if (init?.body !== undefined) headers.set("Content-Type", "application/json");
  try {
    const response = await fetchWithTimeout(`${baseUrl}${path}`, {
      ...init,
      method: init?.method ?? "GET",
      headers,
    }, timeoutMs);
    if (!response.ok) {
      throw new HostConnectionError(await decodeError(response), { status: response.status });
    }
    return (await response.json()) as T;
  } catch (error) {
    if (error instanceof HostConnectionError) throw error;
    const message = error instanceof Error ? error.message : String(error);
    throw new HostConnectionError(`读取项目数据失败：${message}`, { cause: error });
  }
}

function projectPath(projectId: string): string {
  const value = projectId.trim();
  if (!value) throw new HostConnectionError("读取项目数据需要 project_id");
  return `/api/v1/projects/${encodeURIComponent(value)}`;
}

function actorValue(actor: string): string {
  const value = actor.trim();
  if (!value) throw new HostConnectionError("写入人工生产事实需要操作者昵称");
  return value.slice(0, 80);
}

function waveformSamples(samples: number): number {
  return Math.max(64, Math.min(4096, Math.round(samples || 512)));
}

function productionFilter(filter?: { episode?: number; sceneId?: string }): string {
  const query = new URLSearchParams();
  if (filter?.episode && Number.isInteger(filter.episode) && filter.episode > 0) {
    query.set("episode", String(filter.episode));
  }
  if (filter?.sceneId?.trim()) query.set("scene_id", filter.sceneId.trim());
  return query.size ? `?${query.toString()}` : "";
}

export class ProductionClient {
  readonly baseUrl: string;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl.trim().replace(/\/+$/, "");
    if (!/^https?:\/\//i.test(this.baseUrl)) {
      throw new HostConnectionError("本机服务地址无效");
    }
  }

  scriptSupervisor(projectId: string): Promise<SlateBoard> {
    return requestJson<SlateBoard>(this.baseUrl, `${projectPath(projectId)}/script-supervisor`);
  }

  parseSlate(projectId: string, text: string, previous?: Partial<SlateEntry>): Promise<SlateParsePayload> {
    const value = text.trim();
    if (!value) throw new HostConnectionError("快速场记录入不能为空");
    return requestJson<SlateParsePayload>(
      this.baseUrl,
      `${projectPath(projectId)}/script-supervisor-parse`,
      {
        method: "POST",
        body: JSON.stringify({ text: value, previous: previous ?? {}, allow_model: true }),
      },
    );
  }

  writeSlateEntry(
    projectId: string,
    write: {
      groupId: string;
      expectedRevision: number;
      actor: string;
      entry: Partial<SlateEntry>;
    },
  ): Promise<SlateBoard> {
    const groupId = write.groupId.trim();
    if (!groupId) throw new HostConnectionError("场记写入需要 group_id");
    if (!Number.isInteger(write.expectedRevision) || write.expectedRevision < 0) {
      throw new HostConnectionError("场记写入需要有效 expected_revision");
    }
    return requestJson<SlateBoard>(this.baseUrl, `${projectPath(projectId)}/script-supervisor`, {
      method: "POST",
      body: JSON.stringify({
        group_id: groupId,
        expected_revision: write.expectedRevision,
        actor: actorValue(write.actor),
        entry: write.entry,
      }),
    });
  }

  identities(projectId: string, kind: "" | "face" | "speaker" = ""): Promise<IdentityListPayload> {
    const query = kind ? `?kind=${encodeURIComponent(kind)}` : "";
    return requestJson<IdentityListPayload>(this.baseUrl, `${projectPath(projectId)}/identities${query}`);
  }

  async confirmIdentity(
    projectId: string,
    write: {
      identityId: string;
      label: string;
      roleName: string;
      disposition?: "active" | "extra" | "ignored";
      mergeSameRole?: boolean;
      confirmed?: boolean;
    },
  ): Promise<IdentityRow> {
    const identityId = write.identityId.trim();
    if (!identityId) throw new HostConnectionError("确认身份需要 identity_id");
    const response = await requestJson<{ identity: IdentityRow }>(
      this.baseUrl,
      `${projectPath(projectId)}/identities`,
      {
        method: "POST",
        body: JSON.stringify({
          identity_id: identityId,
          label: write.label.trim(),
          role_name: write.roleName.trim(),
          ...(write.disposition ? { disposition: write.disposition } : {}),
          ...(write.mergeSameRole ? { merge_same_role: true } : {}),
          ...(typeof write.confirmed === "boolean" ? { confirmed: write.confirmed } : {}),
        }),
      },
    );
    return response.identity;
  }

  async batchIdentityDisposition(
    projectId: string,
    write: { identityIds: string[]; disposition: "active" | "extra" | "ignored"; roleName?: string; confirmed?: boolean },
  ): Promise<IdentityRow[]> {
    const response = await requestJson<{ identities: IdentityRow[] }>(
      this.baseUrl,
      `${projectPath(projectId)}/identities/batch-disposition`,
      {
        method: "POST",
        body: JSON.stringify({
          identity_ids: write.identityIds,
          disposition: write.disposition,
          role_name: (write.roleName ?? "").trim(),
          ...(typeof write.confirmed === "boolean" ? { confirmed: write.confirmed } : {}),
        }),
      },
    );
    return response.identities;
  }

  async setIdentityCover(
    projectId: string,
    identityId: string,
    sampleIndex: number,
  ): Promise<IdentityRow> {
    const response = await requestJson<{ identity: IdentityRow }>(
      this.baseUrl,
      `${projectPath(projectId)}/identities/set-cover`,
      {
        method: "POST",
        body: JSON.stringify({ identity_id: identityId, sample_index: sampleIndex }),
      },
    );
    return response.identity;
  }

  recropIdentityPortraits(
    projectId: string,
  ): Promise<{
    updated_identities: number;
    updated_crops: number;
    skipped: number;
    monochrome_identities?: number;
    blurry_identities?: number;
  }> {
    return requestJson(
      this.baseUrl,
      `${projectPath(projectId)}/identities/recrop-portraits`,
      { method: "POST", body: JSON.stringify({}) },
    );
  }

  identityPortraitUrl(projectId: string, identityId: string, sample = 0): string {
    const base = this.baseUrl.replace(/\/+$/, "");
    const suffix = sample > 0 ? `?sample=${sample}` : "";
    return `${base}${projectPath(projectId)}/identities/${encodeURIComponent(identityId)}/portrait${suffix}`;
  }

  castAlbumPhotoUrl(projectId: string, photoId: string): string {
    const base = this.baseUrl.replace(/\/+$/, "");
    return `${base}${projectPath(projectId)}/cast-album/photos/${encodeURIComponent(photoId)}`;
  }

  castAlbum(projectId: string): Promise<CastAlbumPayload> {
    return requestJson<CastAlbumPayload>(this.baseUrl, `${projectPath(projectId)}/cast-album`);
  }

  async upsertCastAlbumRole(
    projectId: string,
    write: { roleName: string; actorName?: string; notes?: string },
  ): Promise<CastAlbumRole> {
    const response = await requestJson<{ role: CastAlbumRole }>(
      this.baseUrl,
      `${projectPath(projectId)}/cast-album/roles`,
      {
        method: "POST",
        body: JSON.stringify({
          role_name: write.roleName.trim(),
          actor_name: (write.actorName ?? "").trim(),
          notes: (write.notes ?? "").trim(),
        }),
      },
    );
    return response.role;
  }

  async deleteCastAlbumRole(projectId: string, roleId: string): Promise<void> {
    await requestJson(
      this.baseUrl,
      `${projectPath(projectId)}/cast-album/roles/delete`,
      {
        method: "POST",
        body: JSON.stringify({ role_id: roleId }),
      },
    );
  }

  async addCastAlbumPhoto(
    projectId: string,
    write: { roleName: string; actorName?: string; imageBase64?: string; sourceIdentityId?: string },
  ): Promise<CastAlbumRole> {
    const response = await requestJson<{ role: CastAlbumRole }>(
      this.baseUrl,
      `${projectPath(projectId)}/cast-album/photos`,
      {
        method: "POST",
        body: JSON.stringify({
          role_name: write.roleName.trim(),
          actor_name: (write.actorName ?? "").trim(),
          image_base64: write.imageBase64 ?? "",
          source_identity_id: write.sourceIdentityId ?? "",
        }),
      },
    );
    return response.role;
  }

  async deleteCastAlbumPhoto(projectId: string, photoId: string): Promise<void> {
    await requestJson(
      this.baseUrl,
      `${projectPath(projectId)}/cast-album/photos/delete`,
      {
        method: "POST",
        body: JSON.stringify({ photo_id: photoId }),
      },
    );
  }

  matchCastAlbum(projectId: string): Promise<CastAlbumMatchPayload> {
    return requestJson<CastAlbumMatchPayload>(
      this.baseUrl,
      `${projectPath(projectId)}/cast-album/match`,
      { method: "POST", body: JSON.stringify({}) },
    );
  }

  async mergeSuggestions(projectId: string): Promise<IdentityMergeSuggestions> {
    return requestJson<IdentityMergeSuggestions>(
      this.baseUrl,
      `${projectPath(projectId)}/identities/merge-suggestions`,
    );
  }

  async mergeIdentities(
    projectId: string,
    write: { targetId: string; sourceIds: string[]; label?: string; roleName?: string },
  ): Promise<IdentityRow> {
    const targetId = write.targetId.trim();
    const sourceIds = write.sourceIds.map((value) => value.trim()).filter(Boolean);
    if (!targetId || !sourceIds.length) throw new HostConnectionError("合并身份需要目标身份和至少一个来源身份");
    const response = await requestJson<{ identity: IdentityRow }>(
      this.baseUrl,
      `${projectPath(projectId)}/identities/merge`,
      {
        method: "POST",
        body: JSON.stringify({
          target_identity_id: targetId,
          source_identity_ids: sourceIds,
          ...(write.label?.trim() ? { label: write.label.trim() } : {}),
          ...(write.roleName?.trim() ? { role_name: write.roleName.trim() } : {}),
        }),
      },
    );
    return response.identity;
  }

  async detachIdentityTake(
    projectId: string,
    write: { identityId: string; groupId: string },
  ): Promise<{ source_identity: IdentityRow; detached_identity: IdentityRow }> {
    const identityId = write.identityId.trim();
    const groupId = write.groupId.trim();
    if (!identityId || !groupId) throw new HostConnectionError("拆出 Take 需要 identity_id 和 group_id");
    return requestJson<{ source_identity: IdentityRow; detached_identity: IdentityRow }>(
      this.baseUrl,
      `${projectPath(projectId)}/identities/detach-take`,
      {
        method: "POST",
        body: JSON.stringify({ identity_id: identityId, group_id: groupId }),
      },
    );
  }

  reclusterFaceIdentities(
    projectId: string,
  ): Promise<{ changed: number; confirmed_anchors: number }> {
    return requestJson<{ changed: number; confirmed_anchors: number }>(
      this.baseUrl,
      `${projectPath(projectId)}/identities/recluster-faces`,
      { method: "POST", body: JSON.stringify({}) },
    );
  }

  assistant(projectId: string): Promise<AssistantStatus> {
    return requestJson<AssistantStatus>(this.baseUrl, `${projectPath(projectId)}/assistant`, undefined, ASSISTANT_READ_TIMEOUT_MS);
  }

  clearAssistant(projectId: string): Promise<AssistantStatus> {
    return requestJson<AssistantStatus>(this.baseUrl, `${projectPath(projectId)}/assistant/clear`, { method: "POST" }, ASSISTANT_READ_TIMEOUT_MS);
  }

  cycleAssistant(projectId: string, forcePlan = false): Promise<AssistantStatus> {
    return requestJson<AssistantStatus>(this.baseUrl, `${projectPath(projectId)}/assistant/cycle`, {
      method: "POST",
      body: JSON.stringify({ force_plan: forcePlan }),
    }, ASSISTANT_LLM_TIMEOUT_MS);
  }

  messageAssistant(projectId: string, message: string, context?: AssistantQuestionContext): Promise<AssistantAnswer> {
    const value = message.trim();
    if (!value) throw new HostConnectionError("小镜消息不能为空");
    return requestJson<AssistantAnswer>(this.baseUrl, `${projectPath(projectId)}/assistant/message`, {
      method: "POST",
      body: JSON.stringify({ message: value, context }),
    }, ASSISTANT_LLM_TIMEOUT_MS);
  }

  roughCutPlan(projectId: string, filter?: { episode?: number; sceneId?: string }): Promise<RoughCutPlan> {
    return requestJson<RoughCutPlan>(
      this.baseUrl,
      `${projectPath(projectId)}/rough-cut-plan${productionFilter(filter)}`,
    );
  }

  assemblyTimeline(projectId: string, filter?: { episode?: number; sceneId?: string }): Promise<AssemblyTimeline> {
    return requestJson<AssemblyTimeline>(
      this.baseUrl,
      `${projectPath(projectId)}/assembly-timeline${productionFilter(filter)}`,
    );
  }

  waveform(projectId: string, clipId: string, samples = 512, channel?: "mix" | number): Promise<WaveformPayload> {
    const value = clipId.trim();
    if (!value) throw new HostConnectionError("waveform 需要 clip_id");
    const boundedSamples = waveformSamples(samples);
    const chQuery = channel !== undefined ? `&channel=${encodeURIComponent(String(channel))}` : "";
    return requestJson<WaveformPayload>(
      this.baseUrl,
      `${projectPath(projectId)}/waveform/${encodeURIComponent(value)}?samples=${boundedSamples}${chQuery}`,
    );
  }

  buildWaveform(projectId: string, clipId: string, samples = 512, channel?: "mix" | number): Promise<WaveformBuildPayload> {
    const value = clipId.trim();
    if (!value) throw new HostConnectionError("生成 waveform 需要 clip_id");
    const boundedSamples = waveformSamples(samples);
    const body = channel !== undefined ? { samples: boundedSamples, channel } : { samples: boundedSamples };
    return requestJson<WaveformBuildPayload>(
      this.baseUrl,
      `${projectPath(projectId)}/waveform/${encodeURIComponent(value)}`,
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    );
  }
}

export interface AssistantSelection {
  group_id?: string;
  clip_id?: string;
  media_id?: string;
  script_segment_id?: string;
  sync_clip_id?: string;
  sync_task_id?: string;
  camera?: string;
  playhead_frame?: number;
}
