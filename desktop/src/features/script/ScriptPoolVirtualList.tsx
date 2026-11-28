import { useEffect, useRef, useState, type DragEvent, type MouseEvent } from "react";
import type { ReviewTakeGroup } from "../../api/host";
import type { SlateRecord } from "../../api/production";
import { cameraPresentation } from "../media/cameraPresentation";
import { virtualRange } from "../material-script/model";
import type { TakeRoleTag } from "./scriptRoles";

export const POOL_ROW_HEIGHT = 80;

interface ScriptPoolVirtualListProps {
  takes: ReviewTakeGroup[];
  selectedGroupId: string | null;
  checkedGroupIds: Set<string>;
  isExcludedView: boolean;
  canPlaceOnSelectedBlock: boolean;
  saving: boolean;
  labelForTake: (take: ReviewTakeGroup) => string;
  rolesForTake?: (take: ReviewTakeGroup) => TakeRoleTag[];
  slateRecordForTake: (take: ReviewTakeGroup) => SlateRecord | null;
  slateSummaryForRecord: (record: SlateRecord) => string;
  onSelect: (take: ReviewTakeGroup) => void;
  onToggleCheck: (groupId: string, index: number, shiftKey: boolean) => void;
  onPlace: (take: ReviewTakeGroup) => void;
  onExclude: (take: ReviewTakeGroup) => void;
  onRestore: (take: ReviewTakeGroup) => void;
  onDragBegin: (event: DragEvent<HTMLElement>, groupId: string) => void;
  onDragFinish: () => void;
}

export function ScriptPoolVirtualList({
  takes,
  selectedGroupId,
  checkedGroupIds,
  isExcludedView,
  canPlaceOnSelectedBlock,
  saving,
  labelForTake,
  rolesForTake,
  slateRecordForTake,
  slateSummaryForRecord,
  onSelect,
  onToggleCheck,
  onPlace,
  onExclude,
  onRestore,
  onDragBegin,
  onDragFinish,
}: ScriptPoolVirtualListProps) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(420);

  useEffect(() => {
    const node = viewportRef.current;
    if (!node) return;
    const update = () => setViewportHeight(Math.max(420, node.clientHeight || 420));
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const node = viewportRef.current;
    if (!node || !selectedGroupId) return;
    const index = takes.findIndex((take) => take.group_id === selectedGroupId);
    if (index < 0) return;
    const top = index * POOL_ROW_HEIGHT;
    const viewHeight = node.clientHeight || viewportHeight;
    if (top < node.scrollTop || top + POOL_ROW_HEIGHT > node.scrollTop + viewHeight) {
      node.scrollTop = Math.max(0, top - POOL_ROW_HEIGHT);
      setScrollTop(node.scrollTop);
    }
  }, [selectedGroupId, takes, viewportHeight]);

  if (!takes.length) {
    return (
      <div className="script-alignment-empty">
        {isExcludedView ? "当前没有已排除的 Take。" : "没有匹配的待归集 Take。"}
      </div>
    );
  }

  const range = virtualRange(takes.length, scrollTop, viewportHeight, POOL_ROW_HEIGHT);
  const visible = takes.slice(range.start, range.end);

  return (
    <div
      ref={viewportRef}
      className="script-pool-virtual-scroll"
      onScroll={(event) => setScrollTop(event.currentTarget.scrollTop)}
    >
      <div className="script-pool-virtual-canvas" style={{ height: takes.length * POOL_ROW_HEIGHT }}>
        {visible.map((take, offset) => {
          const index = range.start + offset;
          const isSelected = take.group_id === selectedGroupId;
          const isChecked = checkedGroupIds.has(take.group_id);
          const displayLabel = labelForTake(take);
          const record = slateRecordForTake(take);
          const primaryClipName = take.angles[0]?.name || "";
          const showPrimaryClipHint = primaryClipName && !displayLabel.includes(primaryClipName.replace(/\.[^.]+$/, ""));
          const transcriptText = take.transcript.text?.trim();
          const hasTranscript = Boolean(transcriptText && transcriptText !== "无可靠对白");
          const roles = rolesForTake ? rolesForTake(take) : [];

          return (
            <div
              key={take.group_id}
              className="script-pool-virtual-row"
              style={{ height: POOL_ROW_HEIGHT, transform: `translateY(${index * POOL_ROW_HEIGHT}px)` }}
            >
              <article
                className={`script-pool-card is-compact-row${isSelected ? " is-selected" : ""}${isChecked ? " is-checked" : ""}`}
                draggable={!isExcludedView}
                onDragStart={!isExcludedView ? (event) => onDragBegin(event, take.group_id) : undefined}
                onDragEnd={!isExcludedView ? onDragFinish : undefined}
                onClick={() => onSelect(take)}
                aria-label={`${displayLabel} · ${isExcludedView ? "已排除" : "待归集"}`}
              >
                <label className="script-pool-check" onClick={(event) => event.stopPropagation()}>
                  <input
                    type="checkbox"
                    checked={isChecked}
                    aria-label={`选择 ${displayLabel}`}
                    onChange={() => {}}
                    onClick={(event: MouseEvent<HTMLInputElement>) => {
                      event.stopPropagation();
                      onToggleCheck(take.group_id, index, event.shiftKey);
                    }}
                  />
                </label>

                <div className="script-pool-row-body">
                  <div className="script-pool-row-top">
                    <strong title={primaryClipName ? `${displayLabel} (${primaryClipName})` : displayLabel}>
                      {displayLabel}
                      {showPrimaryClipHint ? <small className="script-pool-clip-hint"> · {primaryClipName}</small> : null}
                    </strong>
                    <div className="script-pool-cam-badges">
                      {take.angles.map((angle) => {
                        const cam = cameraPresentation(angle.camera);
                        return (
                          <span
                            key={angle.clip_id}
                            className="script-pool-cam-badge"
                            data-camera-tone={cam.tone}
                            title={`${angle.name || cam.label} · ${(angle.duration ?? take.duration).toFixed(1)}s`}
                          >
                            {cam.label}
                          </span>
                        );
                      })}
                    </div>
                    <span className="script-pool-duration">{take.duration.toFixed(1)}s</span>
                  </div>

                  <div className="script-pool-row-bottom">
                    {roles.length > 0 ? (
                      <div className="script-pool-roles" aria-label="涉及角色">
                        {roles.slice(0, 2).map((role) => (
                          <span
                            key={role.key}
                            className={`script-pool-role-chip${role.confirmed ? " is-confirmed" : " is-candidate"}`}
                            title={`${role.displayName}${role.confirmed ? "（已确认）" : "（待标记）"}`}
                          >
                            {role.displayName}
                          </span>
                        ))}
                        {roles.length > 2 ? <span className="script-pool-role-more">+{roles.length - 2}</span> : null}
                      </div>
                    ) : null}
                    <p className={`script-pool-transcript${hasTranscript ? "" : " is-empty"}`}>
                      {hasTranscript ? transcriptText : "无可靠对白"}
                    </p>
                    {record ? (
                      <span className="script-pool-slate-inline" title={slateSummaryForRecord(record)}>
                        {slateSummaryForRecord(record)}
                      </span>
                    ) : null}
                  </div>
                </div>

                <div className="script-pool-actions" onClick={(event) => event.stopPropagation()}>
                  {isExcludedView ? (
                    <button type="button" disabled={saving} onClick={() => onRestore(take)}>
                      恢复
                    </button>
                  ) : (
                    <>
                      <button
                        type="button"
                        disabled={!canPlaceOnSelectedBlock || saving}
                        onClick={() => onPlace(take)}
                        title="挂到当前段"
                      >
                        挂段
                      </button>
                      <button
                        type="button"
                        className="secondary is-danger-subtle"
                        disabled={saving}
                        onClick={() => onExclude(take)}
                        title="排除"
                      >
                        排除
                      </button>
                    </>
                  )}
                </div>
              </article>
            </div>
          );
        })}
      </div>
    </div>
  );
}
