import { useEffect, useState } from "react";
import { HostConnection, type ProjectSummary } from "../../api/host";
import { isOwnedSlateHost } from "./ownedSlateHost";
import type { ComponentProps } from "react";
import type { EvidenceReference } from "../production/evidenceLocation";
import type { ProductionSelectionContext, ProductionWorkspace } from "../production/productionNavigation";
import type { AssistantSelection } from "../../api/production";
import { IdentityWorkbench } from "../identity/IdentityWorkbench";
import { MediaBindingWorkbench } from "../media/MediaBindingWorkbench";
import { MediaLibraryWorkbench } from "../media/MediaLibraryWorkbench";
import { GoldenSlateWorkbench } from "../slate/GoldenSlateWorkbench";
import type { SlateDraftSession } from "../slate/slateDraftSession";
import { SlatePlaybackShortcuts } from "../slate/SlatePlaybackShortcuts";
import { MaterialTakeView } from "./MaterialTakeView";
import "./material-workspace.css";

export type MaterialView = "slate" | "library" | "takes" | "people" | "repair";

interface Props {
  baseUrl: string;
  project: ProjectSummary;
  slateDraftSession?: SlateDraftSession;
  view: MaterialView;
  showViewNavigation?: boolean;
  active?: boolean;
  keepSlate?: boolean;
  canOpenTakes?: boolean;
  slateFocus?: ProductionSelectionContext | null;
  onOpenEvidence?: (reference: EvidenceReference) => void;
  onSlateSelection?: (selection: ProductionSelectionContext) => void;
  onOpenSlateTake?: (destination: ProductionWorkspace, selection: ProductionSelectionContext) => void;
  onReturnFromRepair?: () => void;
  repairReturnLabel?: string;
  initialGroupId?: string | null;
  initialClipId?: string | null;
  initialTakeQuery?: { text: string; key: number } | null;
  playbackFocus?: ProductionSelectionContext;
  onSelectionChange?: (groupId: string | null, clipId: string | null) => void;
  onInspectSelection?: (selection: AssistantSelection) => void;
  onViewChange: (view: MaterialView, groupId?: string) => void;
  onOpenScript?: (groupId: string, clipId?: string | null) => void;
  onOpenReview?: (groupId?: string, clipId?: string | null) => void;
  onOpenTimeline?: (groupId: string, clipId?: string | null) => void;
}

const MATERIAL_VIEWS: Array<{ view: Exclude<MaterialView, "repair">; label: string; hint: string }> = [
  { view: "slate", label: "场记", hint: "拍摄事实" },
  { view: "library", label: "素材库", hint: "文件与机位" },
  { view: "takes", label: "Take", hint: "多机位镜次" },
  { view: "people", label: "人物", hint: "人物与角色" },
];

export function MaterialWorkspace({
  baseUrl,
  project,
  slateDraftSession,
  view,
  showViewNavigation = true,
  active = true,
  keepSlate = false,
  canOpenTakes = true,
  slateFocus,
  onOpenEvidence,
  onSlateSelection,
  onOpenSlateTake,
  onReturnFromRepair,
  repairReturnLabel,
  initialGroupId = null,
  initialClipId = null,
  initialTakeQuery = null,
  playbackFocus,
  onSelectionChange,
  onInspectSelection,
  onViewChange,
  onOpenScript,
  onOpenReview,
  onOpenTimeline,
}: Props) {
  const activeView = view === "repair" ? "library" : view;

  return (
    <section className="material-workspace" hidden={!active} data-material-view={view} data-project-navigation={!showViewNavigation || undefined}>
      {showViewNavigation && active && <header className="material-domain-bar">
        <nav className="material-view-nav" aria-label="素材视图">
          {MATERIAL_VIEWS.map((item) => (
            <button
              type="button"
              className={activeView === item.view ? "is-active" : ""}
              aria-current={activeView === item.view ? "page" : undefined}
              key={item.view}
              onClick={() => onViewChange(item.view)}
            >
              <strong>{item.label}</strong>
              <span>{item.hint}</span>
            </button>
          ))}
        </nav>
        {view === "repair" ? <div className="material-domain-context"><span>素材库工具</span></div> : null}
      </header>}

      <div className="material-view-canvas">
        {(active && view === "slate") || keepSlate ? (
          <div className="material-slate-slot" hidden={!active || view !== "slate"}>
            <OwnedSlateWorkbench
              key={JSON.stringify([baseUrl, project.project_id])}
              baseUrl={baseUrl}
              projectId={project.project_id}
              projectName={project.name}
              draftSession={slateDraftSession}
              active={active && view === "slate"}
              focus={slateFocus}
              onSelection={onSlateSelection}
              onInspectSelection={onInspectSelection}
              onOpenTake={onOpenSlateTake}
              onRepair={() => onViewChange("repair")}
            />
            {active && view === "slate" && <SlatePlaybackShortcuts />}
          </div>
        ) : null}

        {active && view === "library" ? (
          <MediaLibraryWorkbench
            baseUrl={baseUrl}
            projectId={project.project_id}
            onOpenMediaBinding={() => onViewChange("repair")}
            onOpenTakes={canOpenTakes ? () => onViewChange("takes") : undefined}
            onOpenPeople={() => onViewChange("people")}
          />
        ) : null}

        {active && view === "takes" ? (
          <MaterialTakeView
            baseUrl={baseUrl}
            project={project}
            initialGroupId={initialGroupId}
            initialClipId={initialClipId}
            initialQuery={initialTakeQuery}
            playbackFocus={playbackFocus}
            onSelectionChange={onSelectionChange}
            onOpenScript={onOpenScript}
            onOpenReview={(groupId, clipId) => onOpenReview?.(groupId, clipId)}
            onOpenTimeline={onOpenTimeline}
            onOpenRepair={() => onViewChange("repair")}
          />
        ) : null}

        {active && view === "people" ? (
          <IdentityWorkbench
            baseUrl={baseUrl}
            projectId={project.project_id}
            onOpenOccurrence={(occurrence) => onOpenEvidence?.({
              clip_id: occurrence.clip_id, group_id: occurrence.group_id, media_id: occurrence.media_id,
              start: occurrence.source_time, metadata: { time_basis: "source" },
            })}
          />
        ) : null}

        {active && view === "repair" ? (
          <section className="material-repair-view" aria-label="素材恢复工具">
            <div className="material-repair-banner">
              <div>
                <strong>本机素材恢复</strong>
                <span>这里只修复当前设备的素材绑定与扫描，不改变共享拍摄事实。</span>
              </div>
              <button type="button" className="secondary" onClick={onReturnFromRepair ?? (() => onViewChange("library"))}>{repairReturnLabel ?? "返回素材库"}</button>
            </div>
            <MediaBindingWorkbench baseUrl={baseUrl} projectId={project.project_id} />
          </section>
        ) : null}
      </div>
    </section>
  );
}

function OwnedSlateWorkbench(props: ComponentProps<typeof GoldenSlateWorkbench>) {
  const [owned, setOwned] = useState<boolean | null>(null);
  useEffect(() => {
    let alive = true;
    const readStatus = async () => {
      try {
        return isOwnedSlateHost(props.baseUrl, await new HostConnection(props.baseUrl).managedStatus());
      } catch {
        return false;
      }
    };
    void readStatus().then((result) => { if (alive) setOwned(result); });
    return () => { alive = false; };
  }, [props.baseUrl]);
  if (owned === null) return <p role="status">正在打开场记…</p>;
  return <GoldenSlateWorkbench {...props} enableNativeIntervalLedger={owned} />;
}
