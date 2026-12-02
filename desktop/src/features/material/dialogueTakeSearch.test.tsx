// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ReviewTakeGroup } from "../../api/host";
import { DesktopClient } from "../../api/desktop";
import { SemanticSearchClient } from "../../api/semantic";
import { ProjectTaskClient } from "../../api/tasks";
import { SyncTaskWorkspace } from "../editor/MulticamSyncTimeline";
import { SemanticSearchPalette } from "../search/SemanticSearchPalette";
import { matchedDialogueExcerpt, matchesTakeQuery } from "./MaterialTakeView";

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function makeTake(transcriptText: string): ReviewTakeGroup {
  return {
    group_id: "G_1",
    kind: "multicam",
    take_index: 3,
    start: 0,
    end: 10,
    duration: 10,
    cameras: ["A", "B"],
    angles: [{
      clip_id: "C_1",
      media_id: "M_1",
      camera: "B",
      name: "B001.MP4",
      duration: 10,
      timeline_start: 0,
      timeline_end: 10,
      source_start: 0,
      source_end: 10,
      playback: { available: true, state: "verified", url: "/media/C_1" },
    }],
    transcript: { text: transcriptText, source: "asr_cache" },
    candidates: [],
    context: { episode_ids: [], script_segment_ids: [] },
    automatic_state: { status: "unassigned" },
    editorial_state: { excluded: false },
    effective_mapping: { source: "none", episode_ids: [], script_segment_ids: [] },
    issues: [],
  } as unknown as ReviewTakeGroup;
}

it("matches punctuation-varied and multi-keyword Chinese dialogue queries on Takes", () => {
  const take = makeTake("雪中送炭你不在，锦上添花你别来！不要，走。");
  expect(matchesTakeQuery(take, undefined, "不要走")).toBe(true);
  expect(matchesTakeQuery(take, undefined, "雪中送炭 别来")).toBe(true);
  expect(matchesTakeQuery(take, undefined, "不相关的词")).toBe(false);
  expect(matchedDialogueExcerpt(take.transcript.text, "不要走")).toContain("不要，走");
});

it("groups dialogue hits by Take in Cmd+K search, filters Takes, and starts background transcription", async () => {
  vi.spyOn(ProjectTaskClient.prototype, "list").mockResolvedValue([]);
  const submit = vi.spyOn(ProjectTaskClient.prototype, "submit").mockResolvedValue({
    task_id: "task-asr-1",
    type: "transcribe",
    status: "queued",
    stage: "queued",
    message: "已排队",
  });
  vi.spyOn(SemanticSearchClient.prototype, "search").mockResolvedValue({
    contract: "semantic_search.v1",
    query: "不要走",
    mode: "keyword",
    results: [
      {
        document_id: "d1",
        group_id: "G_1",
        clip_id: "C_1",
        media_id: "M_1",
        source: "speech",
        source_label: "对白",
        score: 0.9,
        vector_similarity: null,
        keyword_rank: 1,
        vector_rank: null,
        start: 2.5,
        end: 4.1,
        snippet: "不要，走！我还没说完。",
        metadata: { file_name: "B001.MP4", take_index: 1, cameras: ["A", "B"] },
      },
      {
        document_id: "d2",
        group_id: "G_1",
        clip_id: "C_1",
        media_id: "M_1",
        source: "speech",
        source_label: "对白",
        score: 0.8,
        vector_similarity: null,
        keyword_rank: 2,
        vector_rank: null,
        start: 6.0,
        end: 7.4,
        snippet: "真的不要走好不好。",
        metadata: { file_name: "B001.MP4", take_index: 1, cameras: ["A", "B"] },
      },
      {
        document_id: "d3",
        group_id: "G_2",
        clip_id: "C_2",
        media_id: "M_2",
        source: "speech",
        source_label: "对白",
        score: 0.7,
        vector_similarity: null,
        keyword_rank: 3,
        vector_rank: null,
        start: 1.2,
        end: 2.8,
        snippet: "你不要走。",
        metadata: { file_name: "B002.MP4", take_index: 2, cameras: ["B"] },
      },
    ],
    summary: {
      returned: 3,
      matched_takes: 2,
      documents: 3,
      vectors: 0,
      sources: { speech: 3 },
      speech_groups: 2,
      total_groups: 10,
      fts: true,
      vector_available: false,
    },
    semantics: { read_only: true },
  });

  const onOpenEvidence = vi.fn();
  const onFocusTake = vi.fn();
  const onFilterTakes = vi.fn();

  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(
      <SemanticSearchPalette
        baseUrl="http://127.0.0.1:8765"
        projectId="proj-1"
        onOpenEvidence={onOpenEvidence}
        onFocusTake={onFocusTake}
        onFilterTakes={onFilterTakes}
      />,
    ));

    // Open palette
    await act(async () => host.querySelector<HTMLButtonElement>(".project-search-trigger")!.click());
    const input = host.querySelector<HTMLInputElement>(".semantic-search-form input")!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(input, "不要走");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      host.querySelector<HTMLFormElement>(".semantic-search-form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });

    // Grouped by Take: 3 speech hits collapse into 2 Take rows, first showing "2 处命中".
    const rows = host.querySelectorAll(".semantic-search-result");
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("2 处命中");
    expect(host.querySelector(".semantic-search-message")?.textContent).toContain("涉及 2 个 Take");

    // Trigger background project_takes transcription directly from the palette.
    const transcribeBtn = [...host.querySelectorAll("button")].find((btn) => btn.textContent?.includes("后台转写对白"))!;
    await act(async () => transcribeBtn.click());
    expect(submit).toHaveBeenCalledWith("proj-1", expect.objectContaining({
      type: "transcribe",
      targets: { scope: "project_takes" },
    }));

    // Filter Takes in MaterialTakeView with the searched dialogue.
    const filterTakesBtn = [...host.querySelectorAll("button")].find((btn) => btn.textContent?.includes("在 Take 列表筛选这 2 个 Take"))!;
    await act(async () => filterTakesBtn.click());
    expect(onFilterTakes).toHaveBeenCalledWith("不要走");
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

it("exposes unified post-sync auto-transcribe switch and immediate transcribe action on SyncTaskWorkspace", async () => {
  vi.spyOn(DesktopClient.prototype, "mediaBinding").mockResolvedValue({
    contract: "media_binding.v1",
    project_id: "proj-sync",
    summary: { roots: [], unavailable_roots: [], items: [], verified_count: 0, missing_count: 0, total_count: 0 },
  } as never);
  const runtimeState = {
    contract: "local_runtime.v1",
    auto_transcribe_after_sync: false,
    local_vision_enabled: false,
    local_vision_model: "qwen",
    face_identity_enabled: false,
    speaker_identity_enabled: false,
    vision: { available: true, preparing: false, status: "disabled", cache_dir: "", cache_bytes: 0 },
    identity: {
      face: { available: false, preparing: false, status: "disabled", cache_dir: "", cache_bytes: 0 },
      speaker: { available: false, preparing: false, status: "disabled", cache_dir: "", cache_bytes: 0 },
      root: "",
    },
    mlx_cache_bytes: 0,
    model_root: "",
    environment: {} as never,
  };
  vi.spyOn(DesktopClient.prototype, "localRuntime").mockResolvedValue(runtimeState);
  const updateRuntime = vi.spyOn(DesktopClient.prototype, "updateLocalRuntime").mockResolvedValue({
    ...runtimeState,
    auto_transcribe_after_sync: true,
  });
  vi.spyOn(ProjectTaskClient.prototype, "list").mockResolvedValue([]);
  const submit = vi.spyOn(ProjectTaskClient.prototype, "submit").mockResolvedValue({
    task_id: "task-asr-now",
    type: "transcribe",
    status: "queued",
    stage: "queued",
    message: "已排队",
  });

  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(
      <SyncTaskWorkspace
        baseUrl="http://127.0.0.1:8765"
        syncTimeline={{
          contract_version: "multicam_sync_timeline.v1",
          project_id: "proj-sync",
          phase: "completed",
          ready: true,
          message: "多机位同步已完成",
          task: null,
          cameras: ["A", "B"],
          clip_count: 20,
          duration_seconds: 120,
          tracks: [],
        }}
      />,
    ));

    const checkbox = host.querySelector<HTMLInputElement>('.sync-post-option input[type="checkbox"]')!;
    expect(checkbox.checked).toBe(false);
    await act(async () => { checkbox.click(); });
    expect(updateRuntime).toHaveBeenCalledWith({ action: "set", auto_transcribe_after_sync: true });

    const nowBtn = [...host.querySelectorAll("button")].find((btn) => btn.textContent?.includes("立即后台转写对白"))!;
    await act(async () => { nowBtn.click(); });
    expect(submit).toHaveBeenCalledWith("proj-sync", expect.objectContaining({
      type: "transcribe",
      targets: { scope: "project_takes" },
    }));
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});
