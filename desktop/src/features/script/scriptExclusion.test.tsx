// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { HostConnection, type ProjectSummary, type ReviewModelPayload } from "../../api/host";
import { ProductionClient } from "../../api/production";
import { ProjectTaskClient } from "../../api/tasks";
import { ScriptWorkspace } from "./ScriptWorkspace";

const project = {
  project_id: "p1",
  name: "测试剧",
  input_kind: "media-directory",
} as ProjectSummary;

function makeModel(): ReviewModelPayload {
  return {
    project_id: "p1",
    name: "测试剧",
    revisions: { analysis: "a1", review: 5, editorial: 1 },
    episodes: [
      {
        episode: 1,
        scenes: [
          {
            scene_id: "1-1",
            heading: "1-1 日/外/村口",
            take_group_ids: [],
            script_blocks: [
              {
                segment_id: "seg_1",
                episode: 1,
                scene_id: "1-1",
                type: "dialogue",
                speaker: "许长安",
                text: "我回来了。",
                raw_text: "许长安：我回来了。",
                order: 1,
                issues: [],
              },
            ],
          },
        ],
      },
    ],
    take_groups: [
      {
        group_id: "g_pending_1",
        take_index: 1,
        duration: 4.8,
        angles: [{ clip_id: "c1", media_id: "M_" + "a".repeat(24), camera: "A", name: "A001.MOV", duration: 4.8, playback: { state: "verified", available: true, url: "http://synthetic.test/c1.mov", source_start: 0 } }],
        transcript: { text: "无可靠对白", source: "test" },
        candidates: [],
        context: { script_segment_ids: [] },
        effective_mapping: { episode_ids: [], script_segment_ids: [], source: "none", confidence: 0, reason: "" },
        editorial_state: { excluded: false },
        issues: [],
      },
      {
        group_id: "g_pending_2",
        take_index: 2,
        duration: 12.5,
        angles: [{ clip_id: "c2", media_id: "M_" + "b".repeat(24), camera: "A", name: "A002.MOV", duration: 12.5, playback: { state: "verified", available: true, url: "http://synthetic.test/c2.mov", source_start: 0 } }],
        transcript: { text: "许长安：我回来了。", source: "test" },
        candidates: [],
        context: { script_segment_ids: [] },
        effective_mapping: { episode_ids: [], script_segment_ids: [], source: "none", confidence: 0, reason: "" },
        editorial_state: { excluded: false },
        issues: [],
      },
      {
        group_id: "g_excluded",
        take_index: 3,
        duration: 3.2,
        angles: [{ clip_id: "c3", media_id: "M_" + "c".repeat(24), camera: "A", name: "A003.MOV", duration: 3.2, playback: { state: "verified", available: true, url: "http://synthetic.test/c3.mov", source_start: 0 } }],
        transcript: { text: "废镜头", source: "test" },
        candidates: [],
        context: { script_segment_ids: [] },
        effective_mapping: { episode_ids: [], script_segment_ids: [], source: "none", confidence: 0, reason: "" },
        editorial_state: { excluded: true },
        issues: [],
      },
    ],
  } as unknown as ReviewModelPayload;
}

describe("ScriptWorkspace exclusion, dock preview, batch & keyboard triage", () => {
  it("excludes, undoes, restores, and keeps the list mounted when selecting a row", async () => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.localStorage?.setItem("mirrororder.current_operator", "测试员");
    vi.spyOn(HostConnection.prototype, "reviewModel").mockResolvedValue(makeModel());
    vi.spyOn(ProductionClient.prototype, "scriptSupervisor").mockResolvedValue({ contract: "script_supervisor.v2", revision: 1, records: {} } as never);
    const setExclusion = vi.spyOn(HostConnection.prototype, "setGroupExclusion").mockResolvedValue({ revision: 6 } as never);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    const onOpenIdentity = vi.fn();
    try {
      await act(async () => {
        root.render(<ScriptWorkspace baseUrl="http://127.0.0.1:8765" project={project} onOpenIdentity={onOpenIdentity} />);
      });
      expect(host.textContent).toContain("A001");
      expect(host.textContent).toContain("A002");
      expect(host.textContent).not.toContain("A003");

      // Clicking a row updates the top preview dock without unmounting the list
      const row2 = [...host.querySelectorAll<HTMLElement>(".script-pool-card")].find((el) => el.textContent?.includes("A002"));
      expect(row2).toBeTruthy();
      await act(async () => { row2?.click(); });
      expect(host.querySelectorAll(".script-pool-card").length).toBe(2);
      expect(host.querySelector(".script-preview-dock")?.textContent).toContain("许长安：我回来了。");

      // Exclude from compact row
      const excludeBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-pool-actions button")].find((b) => b.textContent === "排除");
      expect(excludeBtn).toBeTruthy();
      await act(async () => { excludeBtn?.click(); });
      expect(setExclusion).toHaveBeenCalledWith("p1", expect.objectContaining({
        groupId: "g_pending_1",
        excluded: true,
        expectedRevision: 5,
        sourceSurface: "desktop-script-pool",
      }));

      // Undo from floating toast
      const undoBtn = host.querySelector<HTMLButtonElement>(".script-toast-undo");
      expect(undoBtn).toBeTruthy();
      await act(async () => { undoBtn?.click(); });
      expect(setExclusion).toHaveBeenCalledWith("p1", expect.objectContaining({
        groupId: "g_pending_1",
        excluded: false,
      }));

      // Switch to 已排除 and restore
      const excludedTab = [...host.querySelectorAll<HTMLButtonElement>(".script-alignment-tabs button")].find((b) => b.textContent?.includes("已排除"));
      await act(async () => { excludedTab?.click(); });
      expect(host.textContent).toContain("A003");

      const restoreBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-pool-actions button")].find((b) => b.textContent === "恢复");
      await act(async () => { restoreBtn?.click(); });
      expect(setExclusion).toHaveBeenCalledWith("p1", expect.objectContaining({
        groupId: "g_excluded",
        excluded: false,
        sourceSurface: "desktop-script-pool",
      }));
    } finally {
      await act(async () => root.unmount());
      host.remove();
      vi.restoreAllMocks();
    }
  });

  it("supports quick filters, Shift+Click multi-select batch exclusion, and keyboard triage", async () => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.localStorage?.setItem("mirrororder.current_operator", "测试员");
    vi.spyOn(HostConnection.prototype, "reviewModel").mockResolvedValue(makeModel());
    vi.spyOn(ProductionClient.prototype, "scriptSupervisor").mockResolvedValue({ contract: "script_supervisor.v2", revision: 1, records: {} } as never);
    const setExclusion = vi.spyOn(HostConnection.prototype, "setGroupExclusion")
      .mockResolvedValueOnce({ revision: 6 } as never)
      .mockResolvedValueOnce({ revision: 7 } as never)
      .mockResolvedValue({ revision: 8 } as never);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    const onOpenIdentity = vi.fn();
    try {
      await act(async () => {
        root.render(<ScriptWorkspace baseUrl="http://127.0.0.1:8765" project={project} onOpenIdentity={onOpenIdentity} />);
      });

      // Quick filter: 无对白
      const noDialogueBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-pool-filters button")].find((b) => b.textContent?.includes("无对白"));
      expect(noDialogueBtn).toBeTruthy();
      await act(async () => { noDialogueBtn?.click(); });
      expect(host.querySelectorAll(".script-pool-card").length).toBe(1);
      expect(host.textContent).toContain("A001");
      await act(async () => { noDialogueBtn?.click(); });
      expect(host.querySelectorAll(".script-pool-card").length).toBe(2);

      // Multi-select with Shift+Click
      const checkboxes = [...host.querySelectorAll<HTMLInputElement>(".script-pool-check input")];
      expect(checkboxes.length).toBe(2);
      await act(async () => { checkboxes[0].click(); });
      await act(async () => {
        checkboxes[1].dispatchEvent(new MouseEvent("click", { bubbles: true, shiftKey: true }));
      });
      const batchExcludeBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-batch-selection-bar button")].find((b) => b.textContent?.includes("批量排除 (2)"));
      expect(batchExcludeBtn).toBeTruthy();
      await act(async () => { batchExcludeBtn?.click(); });
      expect(setExclusion).toHaveBeenNthCalledWith(1, "p1", expect.objectContaining({ groupId: "g_pending_1", excluded: true, expectedRevision: 5 }));
      expect(setExclusion).toHaveBeenNthCalledWith(2, "p1", expect.objectContaining({ groupId: "g_pending_2", excluded: true, expectedRevision: 6 }));

      // Keyboard triage: ArrowDown + x on a fresh render
      await act(async () => root.unmount());
      const root2 = createRoot(host);
      await act(async () => {
        root2.render(<ScriptWorkspace baseUrl="http://127.0.0.1:8765" project={project} />);
      });
      await act(async () => {
        globalThis.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
      });
      await act(async () => {
        globalThis.dispatchEvent(new KeyboardEvent("keydown", { key: "x", bubbles: true }));
      });
      expect(setExclusion).toHaveBeenLastCalledWith("p1", expect.objectContaining({ groupId: "g_pending_2", excluded: true }));
      await act(async () => root2.unmount());
    } finally {
      host.remove();
      vi.restoreAllMocks();
    }
  });

  it("renders synchronized multicam grid with single active audio and adapts to portrait 9:16 aspect", async () => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.localStorage?.setItem("mirrororder.current_operator", "测试员");
    const multicamModel = makeModel();
    multicamModel.take_groups = [
      {
        group_id: "g_multi",
        take_index: 1,
        start: 0,
        end: 10,
        duration: 10,
        cameras: ["A", "B"],
        angles: [
          {
            clip_id: "c_a",
            media_id: "M_" + "1".repeat(24),
            camera: "A",
            name: "A001.MOV",
            timeline_start: 0,
            timeline_end: 10,
            duration: 10,
            source_start: 0,
            playback: { state: "verified", available: true, url: "http://synthetic.test/a.mov", source_start: 0 },
          },
          {
            clip_id: "c_b",
            media_id: "M_" + "2".repeat(24),
            camera: "B",
            name: "B001.MOV",
            timeline_start: 0,
            timeline_end: 10,
            duration: 10,
            source_start: 0,
            playback: { state: "verified", available: true, url: "http://synthetic.test/b.mov", source_start: 0 },
          },
        ],
        transcript: { text: "两机位对白", source: "test" },
        candidates: [],
        context: { script_segment_ids: [] },
        effective_mapping: { episode_ids: [], script_segment_ids: [], source: "none", confidence: 0, reason: "" },
        editorial_state: { excluded: false },
        issues: [],
      } as never,
    ];
    vi.spyOn(HostConnection.prototype, "reviewModel").mockResolvedValue(multicamModel);
    vi.spyOn(ProductionClient.prototype, "scriptSupervisor").mockResolvedValue({ contract: "script_supervisor.v2", revision: 1, records: {} } as never);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    const onOpenIdentity = vi.fn();
    try {
      await act(async () => {
        root.render(<ScriptWorkspace baseUrl="http://127.0.0.1:8765" project={project} onOpenIdentity={onOpenIdentity} />);
      });

      const grid = host.querySelector(".script-dock-multicam-grid");
      expect(grid).not.toBeNull();
      const videos = [...host.querySelectorAll<HTMLVideoElement>(".script-dock-tile-video")];
      expect(videos.length).toBe(2);
      expect(videos[0].muted).toBe(false);
      expect(videos[1].muted).toBe(true);
      expect(host.querySelector(".script-dock-transport")).not.toBeNull();

      // Simulate portrait 1080x1920 metadata
      Object.defineProperty(videos[0], "videoWidth", { configurable: true, value: 1080 });
      Object.defineProperty(videos[0], "videoHeight", { configurable: true, value: 1920 });
      await act(async () => {
        videos[0].dispatchEvent(new Event("loadedmetadata", { bubbles: true }));
      });
      expect(host.querySelector(".script-dock-multicam-grid")?.getAttribute("data-orientation")).toBe("portrait");

      // Click tile B to switch audio
      const tiles = [...host.querySelectorAll<HTMLElement>(".script-dock-tile")];
      await act(async () => { tiles[1].click(); });
      const videosAfter = [...host.querySelectorAll<HTMLVideoElement>(".script-dock-tile-video")];
      expect(videosAfter[0].muted).toBe(true);
      expect(videosAfter[1].muted).toBe(false);

      // Toggle to 单机 and verify portrait single layout
      const modeBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-dock-toggles button")].find((b) => b.textContent === "同播");
      expect(modeBtn).toBeTruthy();
      await act(async () => { modeBtn?.click(); });
      expect(host.querySelector(".script-dock-multicam-grid")).toBeNull();
      expect(host.querySelector(".script-dock-single.is-portrait")).not.toBeNull();
    } finally {
      await act(async () => root.unmount());
      host.remove();
      vi.restoreAllMocks();
    }
  });

  it("merges non-overlapping same-camera clips into one slot and supports character role tagging, filtering, and identity indexing", async () => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.localStorage?.setItem("mirrororder.current_operator", "测试员");
    const roleModel = makeModel();
    roleModel.take_groups = [
      {
        group_id: "g_c_split",
        take_index: 5,
        start: 0,
        end: 22.1,
        duration: 22.1,
        cameras: ["A", "B", "C"],
        angles: [
          {
            clip_id: "c_a",
            media_id: "M_" + "a".repeat(24),
            camera: "A",
            name: "A001C005.MOV",
            timeline_start: 0,
            timeline_end: 22.1,
            duration: 22.1,
            source_start: 0,
            playback: { state: "verified", available: true, url: "http://synthetic.test/a.mov", source_start: 0 },
          },
          {
            clip_id: "c_b",
            media_id: "M_" + "b".repeat(24),
            camera: "B",
            name: "B001C005.MOV",
            timeline_start: 0,
            timeline_end: 13.9,
            duration: 13.9,
            source_start: 0,
            playback: { state: "verified", available: true, url: "http://synthetic.test/b.mov", source_start: 0 },
          },
          {
            clip_id: "c_c1",
            media_id: "M_" + "c".repeat(24),
            camera: "C",
            name: "C001C004.MOV",
            timeline_start: 0,
            timeline_end: 2.4,
            duration: 2.4,
            source_start: 0,
            playback: { state: "verified", available: true, url: "http://synthetic.test/c1.mov", source_start: 0 },
          },
          {
            clip_id: "c_c2",
            media_id: "M_" + "d".repeat(24),
            camera: "C",
            name: "C001C005.MOV",
            timeline_start: 5.3,
            timeline_end: 22.1,
            duration: 16.8,
            source_start: 0,
            playback: { state: "verified", available: true, url: "http://synthetic.test/c2.mov", source_start: 0 },
          },
        ],
        transcript: { text: "", source: "none" },
        people: {
          faces: [
            { identity_id: "id_1", clip_id: "c_a", label: "许长安", role_name: "许长安", confidence: 0.92, start: 0, end: 5, confirmed: true },
            { identity_id: "id_2", clip_id: "c_b", label: "人物 2", role_name: "", confidence: 0.78, start: 1, end: 4, confirmed: false },
          ],
          speakers: [],
        },
        candidates: [],
        context: { script_segment_ids: [] },
        effective_mapping: { episode_ids: [], script_segment_ids: [], source: "none", confidence: 0, reason: "" },
        editorial_state: { excluded: false },
        issues: [],
      } as never,
    ];
    vi.spyOn(HostConnection.prototype, "reviewModel").mockResolvedValue(roleModel);
    vi.spyOn(ProductionClient.prototype, "scriptSupervisor").mockResolvedValue({ contract: "script_supervisor.v2", revision: 1, records: {} } as never);
    vi.spyOn(ProductionClient.prototype, "castAlbum").mockResolvedValue({
      contract: "cast_album.v1",
      project_id: "p1",
      roles: [
        {
          role_id: "role_1",
          role_name: "许长安",
          actor_name: "张三",
          notes: "",
          created_at: "",
          updated_at: "",
          photos: [{ photo_id: "photo_1", source_kind: "upload", embedding_status: "ready", created_at: "" }],
        },
      ],
    });
    const addAlbumSpy = vi.spyOn(ProductionClient.prototype, "addCastAlbumPhoto").mockResolvedValue({} as never);
    const confirmSpy = vi.spyOn(ProductionClient.prototype, "confirmIdentity").mockResolvedValue({
      identity_id: "id_2",
      kind: "face",
      label: "人物 2",
      role_name: "许长安",
      confirmed: true,
    } as never);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    const onOpenIdentity = vi.fn();
    try {
      await act(async () => {
        root.render(<ScriptWorkspace baseUrl="http://127.0.0.1:8765" project={project} onOpenIdentity={onOpenIdentity} />);
      });

      // 4 angles (A, B, C1, C2) should merge into 3 tiles (A, B, C)
      const tiles = [...host.querySelectorAll<HTMLElement>(".script-dock-tile")];
      expect(tiles.length).toBe(3);
      expect(host.querySelector(".script-dock-cameras")?.textContent).toContain("2段");
      expect(tiles[0].textContent).toContain("许长安");

      // Pool row shows role pills and filter chip 含「许长安」 (1)
      expect(host.querySelector(".script-pool-roles")?.textContent).toContain("许长安");
      const roleFilterBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-pool-filters button")].find((b) => b.textContent?.includes("含「许长安」"));
      expect(roleFilterBtn).toBeTruthy();

      // Clicking candidate role pill opens face-to-face editor with face portrait + cast album card
      const candidateChip = [...host.querySelectorAll<HTMLButtonElement>(".script-role-chip")].find((b) => b.textContent?.includes("人物 2"));
      expect(candidateChip).toBeTruthy();
      expect(candidateChip?.querySelector("img.script-role-avatar")).not.toBeNull();
      await act(async () => { candidateChip?.click(); });
      expect(host.querySelector("img.script-role-editor-face")).not.toBeNull();
      const albumCard = [...host.querySelectorAll<HTMLButtonElement>(".script-dock-album-picks button")].find((b) => b.textContent?.includes("许长安"));
      expect(albumCard).toBeTruthy();
      await act(async () => { albumCard?.click(); });
      expect(confirmSpy).toHaveBeenCalledWith("p1", {
        identityId: "id_2",
        label: "人物 2",
        roleName: "许长安",
        disposition: "active",
        mergeSameRole: true,
      });
      expect(addAlbumSpy).toHaveBeenCalledWith("p1", {
        roleName: "许长安",
        actorName: "人物 2",
        sourceIdentityId: "id_2",
      });

      const albumJumpBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-dock-album-link")][0];
      expect(albumJumpBtn).toBeTruthy();
      await act(async () => { albumJumpBtn?.click(); });
      expect(onOpenIdentity).toHaveBeenCalledTimes(1);

      // Test inline 忽略废人脸
      await act(async () => { candidateChip?.click(); });
      const ignoreFaceBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-role-editor-info-actions button")].find((b) => b.textContent === "忽略废人脸");
      expect(ignoreFaceBtn).toBeTruthy();
      await act(async () => { ignoreFaceBtn?.click(); });
      expect(confirmSpy).toHaveBeenLastCalledWith("p1", expect.objectContaining({
        identityId: "id_2",
        disposition: "ignored",
        mergeSameRole: false,
      }));

      // When no identities exist, 识别镜头角色 submits identity_index task
      await act(async () => root.unmount());
      const emptyRoleModel = makeModel();
      vi.spyOn(HostConnection.prototype, "reviewModel").mockResolvedValue(emptyRoleModel);
      const submitSpy = vi.spyOn(ProjectTaskClient.prototype, "submit").mockResolvedValue({
        task_id: "task-id-1", status: "queued", type: "identity_index", stage: "queued",
      });
      const root2 = createRoot(host);
      await act(async () => {
        root2.render(<ScriptWorkspace baseUrl="http://127.0.0.1:8765" project={project} />);
      });
      const recognizeBtn = [...host.querySelectorAll<HTMLButtonElement>(".script-dock-roles-empty button")].find((b) => b.textContent === "识别镜头角色");
      expect(recognizeBtn).toBeTruthy();
      await act(async () => { recognizeBtn?.click(); });
      expect(submitSpy).toHaveBeenCalledWith("p1", expect.objectContaining({
        type: "identity_index",
        targets: { kind: "both" },
      }));
      await act(async () => root2.unmount());
    } finally {
      host.remove();
      vi.restoreAllMocks();
    }
  });
});
