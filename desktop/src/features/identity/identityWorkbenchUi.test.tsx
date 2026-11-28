import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

function read(relative: string): string {
  return readFileSync(fileURLToPath(new URL(relative, import.meta.url)), "utf8");
}

describe("IdentityWorkbench uniform card & cascade contract", () => {
  it("enforces uniform flex cards, top-aligned grid, and explicit button/select heights", () => {
    const css = read("./identity-workbench.css");
    expect(css).toContain("align-items: start;");
    expect(css).toContain("flex-direction: column;");
    expect(css).toContain(".identity-workbench .identity-triage-accept");
    expect(css).toContain("white-space: nowrap;");
    expect(css).toContain("overflow: hidden;");
    expect(css).toContain("text-overflow: ellipsis;");
    expect(css).toContain("height: 28px;");
    expect(css).toContain("height: 22px;");
    expect(css).not.toContain("identity-portrait");
  });

  it("uses one fixed-height role slot and collapses merge suggestions behind a toolbar toggle", () => {
    const tsx = read("./IdentityWorkbench.tsx");
    expect(tsx).toContain("identity-triage-role-slot");
    expect(tsx).toContain("identity-triage-ghost-row");
    expect(tsx).toContain("showMergeDrawer");
    expect(tsx).toContain("重复建议");
    expect(tsx).not.toContain("identity-triage-actions");

    const redesignCss = read("../../app/mirrororder-workspaces-redesign.css");
    expect(redesignCss).toContain("grid-template-columns: 68px minmax(0, 1fr);");
  });

  it("separates blurry, monochrome, low-res and 1-take stray clusters into a dedicated 低质/零星 queue with 1-click ignore", () => {
    const tsx = read("./IdentityWorkbench.tsx");
    const sidebar = read("./CastAlbumPanel.tsx");
    expect(tsx).toContain("isBlurryUnconfirmed");
    expect(tsx).toContain("is_low_res");
    expect(tsx).toContain("Number(row.take_count || 0) <= 1");
    expect(sidebar).toContain("低质/零星");
    expect(tsx).toContain("identity-blurry-banner");
    expect(tsx).toContain("一键全部忽略");

    const css = read("./identity-workbench.css");
    expect(css).toContain(".identity-workbench .identity-blurry-banner");
    expect(css).toContain("appearance: none;");
  });

  it("uses a three-pane layout with left cast sidebar, full-height triage canvas, tools menu and collapsible inspector", () => {
    const tsx = read("./IdentityWorkbench.tsx");
    const sidebar = read("./CastAlbumPanel.tsx");
    const css = read("./identity-workbench.css");

    expect(tsx).toContain("<CastRoleSidebar");
    expect(tsx).toContain("<CastRoleHeader");
    expect(tsx).toContain("identity-tools-menu");
    expect(tsx).toContain("整理工具");
    expect(tsx).toContain("inspectorOpen");
    expect(sidebar).toContain("分拣队列");
    expect(sidebar).toContain("剧组角色");
    expect(css).toContain("grid-template-columns: 232px minmax(0, 1fr) 348px;");
    expect(css).toContain(".identity-workbench .identity-grid.without-inspector");
  });
});
