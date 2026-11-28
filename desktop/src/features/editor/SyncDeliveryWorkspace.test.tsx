// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { SyncTimelineClient, type SyncDeliveryArtifacts, type MulticamSyncTimeline } from "../../api/syncTimeline";
import { SyncDeliveryWorkspace } from "./SyncDeliveryWorkspace";

const timeline: MulticamSyncTimeline = {
  contract_version: "multicam_sync_timeline.v1",
  project_id: "p1",
  phase: "completed",
  ready: true,
  message: "ready",
  task: { task_id: "sync_1", status: "completed", stage: "completed", message: "done" },
  cameras: ["A", "B"],
  tracks: [],
  clip_count: 2,
  duration_seconds: 10,
  timebase: { status: "confirmed", source: "test", numerator: 25, denominator: 1 },
  offset_revision: 2,
};

const staleManifest: SyncDeliveryArtifacts = {
  contract: "sync_delivery_artifacts.v1",
  project_id: "p1",
  ready: true,
  paths_scope: "localhost_response_only",
  validation: "generated_files_only_nle_round_trip_not_verified",
  sync_version: "0123456789abcdef0123456789abcdef",
  offset_revision: 2,
  recording_alignment_revision: 1,
  delivery_state: "stale",
  stale_reasons: ["manual_offset_r2"],
  artifacts: [
    {
      target: "davinci",
      label: "DaVinci Resolve",
      format: "DRP",
      filename: "master.drp",
      available: false,
      local_path: "",
      preflight_checks: [{ code: "davinci_multicam", level: "warn", label: "Resolve 转换", message: "需转换多机位" }],
    },
    {
      target: "premiere",
      label: "Premiere Pro",
      format: "FCP7 XML",
      filename: "synchronized_premiere.xml",
      available: true,
      stale: true,
      stale_reason: "manual_offset_r2",
      local_path: "/tmp/old.xml",
      preflight_checks: [{ code: "offset_sync", level: "warn", label: "版本一致性", message: "存在未重生成的偏移修正" }],
    },
  ],
};

it("shows preflight checks, stale rebuild action, and triggers unified rebuild", async () => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.spyOn(SyncTimelineClient.prototype, "readArtifacts").mockResolvedValue(staleManifest);
  const rebuild = vi.spyOn(SyncTimelineClient.prototype, "rebuildStandardDelivery").mockResolvedValue({
    contract: "sync_delivery_rebuild.v1",
    project_id: "p1",
    task: { task_id: "t_rebuild", status: "queued", stage: "queued", message: "queued" },
  });

  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  try {
    await act(async () => {
      root.render(<SyncDeliveryWorkspace baseUrl="http://127.0.0.1:8765" syncTimeline={timeline} onSyncTask={() => {}} />);
    });
    expect(host.textContent).toContain("一键按当前修正版重生成全部标准工程（PR / FCP / 剪映）");

    const prBtn = [...host.querySelectorAll("button")].find(b => b.textContent?.includes("Premiere Pro"));
    await act(async () => { prBtn?.click(); });
    expect(host.textContent).toContain("存在未重生成的偏移修正");
    expect(host.textContent).toContain("按当前修正版重新生成 Premiere Pro");
    expect(host.textContent).toContain("显示旧版文件");

    const allBtn = [...host.querySelectorAll("button")].find(b => b.textContent?.includes("一键按当前修正版重生成全部标准工程"));
    await act(async () => { allBtn?.click(); });
    expect(rebuild).toHaveBeenCalledWith("p1", undefined);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  }
});
