// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { SyncTimelineClient, type MulticamSyncTimeline } from "../../api/syncTimeline";
import { SyncDeliveryWorkspace } from "./SyncDeliveryWorkspace";
import { SyncInspectionWorkbench } from "./SyncInspectionWorkbench";

const timeline: MulticamSyncTimeline = {
  contract_version: "multicam_sync_timeline.v1",
  project_id: "workflow-test",
  phase: "completed",
  ready: true,
  message: "同步已完成",
  task: null,
  cameras: ["A", "B"],
  clip_count: 2,
  duration_seconds: 12,
  timebase: { status: "confirmed", source: "test", numerator: 25, denominator: 1 },
  tracks: ["A", "B"].map((camera) => ({
    track_id: `video:${camera}`,
    kind: "video" as const,
    camera,
    label: `${camera} 机位`,
    clip_count: 1,
    clips: [{
      clip_id: `clip-${camera}`,
      media_clip_id: `media-${camera}`,
      day: "day1",
      camera,
      name: `${camera}.MOV`,
      timeline_start: 0,
      duration: 12,
      timecode: "00:00:00:00",
      clip_number: "1",
    }],
  })),
};

it("keeps advanced delivery collapsed and exposes the linear sync actions", () => {
  const delivery = renderToStaticMarkup(createElement(SyncDeliveryWorkspace, {
    baseUrl: "http://127.0.0.1:8765",
    syncTimeline: timeline,
    onSyncTask: () => {},
  }));
  const deliveryHost = document.createElement("div");
  deliveryHost.innerHTML = delivery;
  const enriched = deliveryHost.querySelector<HTMLDetailsElement>(".sync-enriched-pack-details");
  expect(enriched).not.toBeNull();
  expect(enriched?.hasAttribute("open")).toBe(false);
  expect(enriched?.querySelector("summary")?.textContent).toContain("进阶：增强交付包");

  const inspection = renderToStaticMarkup(createElement(SyncInspectionWorkbench, {
    baseUrl: "http://127.0.0.1:8765",
    syncTimeline: timeline,
    showDelivery: true,
    onOpenDelivery: () => {},
    onOpenSyncTask: () => {},
    onAlignRecordings: () => {},
  }));
  const inspectionHost = document.createElement("div");
  inspectionHost.innerHTML = inspection;
  expect(inspectionHost.textContent).toContain("导出到剪辑软件…");
  expect(inspectionHost.textContent).not.toContain("⋯");
  expect(inspectionHost.querySelector(".multicam-sync-inspection-meta > .sync-inspector-toggle")?.textContent).toBe("音轨与偏移");
  expect(inspectionHost.querySelector(".multicam-sync-inspection-meta > .sync-manage-toggle")?.textContent).toBe("同步与整理");
  expect(inspectionHost.textContent).not.toContain("双机对照");
  expect(inspectionHost.textContent).not.toContain("竖屏 9:16");
  expect(inspectionHost.textContent).not.toContain("安全区");
  expect(inspectionHost.querySelector(".sync-debug-telemetry")?.hasAttribute("open") ?? false).toBe(false);
});

it("keeps the saved revision and undo available when moving a clip past the playhead", async () => {
  const source = {
    ...timeline,
    tracks: timeline.tracks.map(track => ({
      ...track, clips: track.clips.map(clip => ({ ...clip, media_clip_id: undefined })),
    })),
  };
  const revised = {
    ...source, offset_revision: 1,
    tracks: source.tracks.map((track, i) => i === 0
      ? { ...track, clips: track.clips.map(clip => ({ ...clip, timeline_start: 1 / 25 })) } : track),
  };
  const save = vi.spyOn(SyncTimelineClient.prototype, "applyOffset").mockResolvedValue(revised);
  const undo = vi.spyOn(SyncTimelineClient.prototype, "undoOffset").mockResolvedValue(source);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.createElement("div");
  const root = createRoot(host);
  const render = (data: MulticamSyncTimeline) => act(async () => root.render(
    <SyncInspectionWorkbench syncTimeline={data} baseUrl="http://localhost" showDelivery={false} />,
  ));
  const click = async (label: string) => {
    const button = [...host.querySelectorAll("button")].find(item => item.textContent === label);
    expect(button?.disabled, label).toBe(false);
    await act(async () => button!.click());
  };
  try {
    await render(source);
    await click("音轨与偏移");
    await click("+1f");
    await click("保存为 r1");
    expect(save).toHaveBeenCalledWith(source.project_id, expect.objectContaining({ clip_id: "clip-A", delta_frames: 1 }));
    await render(revised);
    expect(host.querySelector(".sync-clip-summary")).toBeNull();
    expect(host.querySelector(".sync-offset-status")?.textContent).toContain("已保存修正版 r1");
    await click("撤销上一版");
    expect(undo).toHaveBeenCalledWith(source.project_id, 1);
    await render(source);
    expect(host.querySelector(".sync-clip-summary")?.textContent).toContain("A.MOV");
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("plays continuously across empty camera gaps via global Space and switches camera from track header", async () => {
  const gapped: MulticamSyncTimeline = {
    ...timeline,
    project_id: "gap-playback-test",
    duration_seconds: 10,
    tracks: [
      {
        track_id: "video:A",
        kind: "video",
        camera: "A",
        label: "A 机位",
        clip_count: 1,
        clips: [{
          clip_id: "clip-A-late",
          media_clip_id: "media-A-late",
          day: "day1",
          camera: "A",
          name: "A_late.MOV",
          timeline_start: 4,
          duration: 4,
          timecode: "00:00:04:00",
          clip_number: "1",
        }],
      },
      {
        track_id: "video:B",
        kind: "video",
        camera: "B",
        label: "B 机位",
        clip_count: 1,
        clips: [{
          clip_id: "clip-B-full",
          media_clip_id: "media-B-full",
          day: "day1",
          camera: "B",
          name: "B_full.MOV",
          timeline_start: 0,
          duration: 10,
          timecode: "00:00:00:00",
          clip_number: "1",
        }],
      },
    ],
  };

  let rafCallback: FrameRequestCallback | null = null;
  let nowMs = 1000;
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(performance, "now").mockImplementation(() => nowMs);
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    rafCallback = cb;
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", () => {
    rafCallback = null;
  });

  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(
      <SyncInspectionWorkbench syncTimeline={gapped} baseUrl="http://localhost" showDelivery={false} />,
    ));

    // Seek to frame 0 (empty gap on listening track A, active clip on track B).
    const timecodeInput = host.querySelector<HTMLInputElement>("#sync-timecode")!;
    const form = timecodeInput.closest("form")!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setter.call(timecodeInput, "00:00:00:00");
      timecodeInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(Number(timecodeInput.dataset.frame)).toBe(0);

    // Play button must still be enabled inside an empty gap on the listening camera.
    const playBtn = host.querySelector<HTMLButtonElement>("button.sync-play")!;
    expect(playBtn.disabled).toBe(false);

    // Global Space toggles playback on from anywhere outside inputs.
    await act(async () => {
      document.body.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector<HTMLElement>(".sync-working-surface")?.dataset.playing).toBe("true");

    // Advance master rAF clock by 400ms (= 10 frames at 25 fps) across the gap.
    await act(async () => {
      nowMs += 400;
      rafCallback?.(nowMs);
    });
    expect(Number(host.querySelector<HTMLInputElement>("#sync-timecode")?.dataset.frame)).toBe(10);

    // Clicking track B header switches listening track without moving the playhead.
    const trackBHeader = host.querySelector<HTMLElement>('[data-track-id="video:B"] .multicam-sync-track-label')!;
    await act(async () => {
      trackBHeader.click();
    });
    expect(host.querySelector(".sync-monitor-listening")?.textContent).toContain("B 机位");
    expect(Number(host.querySelector<HTMLInputElement>("#sync-timecode")?.dataset.frame)).toBe(10);

    // Global Space pauses playback cleanly.
    await act(async () => {
      document.body.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector<HTMLElement>(".sync-working-surface")?.dataset.playing).toBe("false");
  } finally {
    await act(async () => root.unmount());
    host.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("unifies inspector tabs and exposes direct independent recording re-alignment", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const onAlignRecordings = vi.fn();
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  try {
    await act(async () => {
      root.render(
        <SyncInspectionWorkbench
          syncTimeline={timeline}
          baseUrl="http://localhost"
          showDelivery={false}
          onAlignRecordings={onAlignRecordings}
        />,
      );
    });
    const manageBtn = host.querySelector<HTMLButtonElement>(".sync-manage-toggle");
    expect(manageBtn?.textContent).toBe("同步与整理");
    await act(async () => { manageBtn!.click(); });

    const tabs = [...host.querySelectorAll<HTMLButtonElement>('.sync-inspector-tabs [role="tab"]')].map((b) => b.textContent);
    expect(tabs).toEqual(["片段偏移", "同期录音", "同步整理"]);

    const realignBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === "重新对轨");
    expect(realignBtn).toBeDefined();
    await act(async () => { realignBtn!.click(); });
    expect(onAlignRecordings).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount());
    host.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});
