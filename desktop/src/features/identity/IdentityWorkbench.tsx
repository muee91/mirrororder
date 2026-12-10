import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { HostConnection, errorMessage } from "../../api/host";
import { ProductionClient, type IdentityMergeSuggestion, type IdentityOccurrence, type IdentityRow } from "../../api/production";
import { ProjectTaskClient } from "../../api/tasks";
import { closeDetailsMenu, handleDetailsMenuBlur, handleDetailsMenuToggle } from "../../components/detailsMenuDismiss";
import { StudioIcon } from "../../components/StudioIcons";
import { MirrorOrderMediaCard, type MirrorOrderMediaCardModel } from "../media/MirrorOrderMediaCard";
import { confidenceLabel, IdentityCandidateRow, IdentityPortrait, identityTitle, PersonRow, suggestionSourceLabel } from "./IdentityRows";
import { CastRoleHeader, CastRoleSidebar, useCastAlbum, type StatusQueueKey, type UnifiedCastRoleEntry } from "./CastAlbumPanel";
import "./identity-workbench.css";

interface Props {
  baseUrl: string;
  projectId: string;
  onOpenOccurrence?: (occurrence: VisualIdentityOccurrence) => void;
}

type VisualIdentityOccurrence = IdentityOccurrence & {
  media_id?: string;
  name?: string;
  duration?: number;
  shot_type?: string;
};

function sourceTimeLabel(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "时间未知";
  const whole = Math.floor(seconds);
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

function evidenceCard(host: HostConnection, projectId: string, occurrence: VisualIdentityOccurrence): MirrorOrderMediaCardModel {
  const observedDuration = Math.max(0, Number(occurrence.end || 0) - Number(occurrence.start || 0));
  return {
    id: `${occurrence.group_id}:${occurrence.clip_id}`,
    mediaId: occurrence.media_id || occurrence.clip_id,
    camera: occurrence.camera || "—",
    name: occurrence.name || occurrence.clip_id || occurrence.group_id,
    duration: typeof occurrence.duration === "number" && occurrence.duration > 0 ? occurrence.duration : observedDuration,
    shotType: occurrence.shot_type || "unknown",
    playbackUrl: occurrence.clip_id ? host.mediaUrl(projectId, occurrence.clip_id) : undefined,
    sourceStart: occurrence.source_time,
  };
}

function qualityTags(row: IdentityRow): Array<{ label: string; tone: "warn" | "muted" }> {
  if (row.kind !== "face") return [];
  const tags: Array<{ label: string; tone: "warn" | "muted" }> = [];
  if (row.example?.is_static_prop === true) tags.push({ label: "疑似画作/道具", tone: "warn" });
  if (row.example?.is_monochrome === true) tags.push({ label: "疑似照片", tone: "warn" });
  if (row.example?.is_blurry === true) tags.push({ label: "较模糊", tone: "warn" });
  if (row.example?.is_low_res === true) tags.push({ label: "画质过小", tone: "warn" });
  const frontal = row.example?.frontal_score;
  if (row.example?.is_profile_only === true || (typeof frontal === "number" && frontal < 0.48)) {
    tags.push({ label: "侧脸/低头", tone: "muted" });
  } else if (row.example?.is_eyes_closed === true) {
    tags.push({ label: "闭眼/低头", tone: "muted" });
  }
  return tags;
}

const CUSTOM_ROLE_OPTION = "__custom__";

export function IdentityWorkbench({ baseUrl, projectId, onOpenOccurrence }: Props) {
  const client = useMemo(() => new ProductionClient(baseUrl), [baseUrl]);
  const host = useMemo(() => new HostConnection(baseUrl), [baseUrl]);
  const [kind, setKind] = useState<"" | "face" | "speaker">("");
  const [statusTab, setStatusTab] = useState<StatusQueueKey>("pending");
  const [selectedRoleName, setSelectedRoleName] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<"grid" | "list">("grid");
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [rows, setRows] = useState<IdentityRow[]>([]);
  const [checkedIds, setCheckedIds] = useState<Set<string>>(() => new Set());
  const lastCheckedIdxRef = useRef<number | null>(null);
  const [batchRoleName, setBatchRoleName] = useState("");
  const [batchCustomRole, setBatchCustomRole] = useState("");
  const [customRoleCardId, setCustomRoleCardId] = useState<string | null>(null);
  const [customRoleInput, setCustomRoleInput] = useState("");
  const [autoAddToAlbum, setAutoAddToAlbum] = useState(true);
  const [portraitBust, setPortraitBust] = useState(0);
  const [selectedId, setSelectedId] = useState("");
  const [label, setLabel] = useState("");
  const [roleName, setRoleName] = useState("");
  const [message, setMessage] = useState("正在更新人物识别…");
  const [busy, setBusy] = useState(false);
  const [suggestionsError, setSuggestionsError] = useState("");
  const [suggestions, setSuggestions] = useState<IdentityMergeSuggestion[]>([]);
  const [showMergeDrawer, setShowMergeDrawer] = useState(false);
  const [merging, setMerging] = useState("");
  const [albumRefreshSignal, setAlbumRefreshSignal] = useState(0);

  const reloadSuggestions = useCallback(async (): Promise<void> => {
    try {
      const payload = await client.mergeSuggestions(projectId);
      setSuggestions(payload.suggestions);
      setSuggestionsError("");
    } catch (error) {
      setSuggestionsError(errorMessage(error));
    }
  }, [client, projectId]);

  const reload = useCallback(async (): Promise<void> => {
    setMessage("正在更新人物识别…");
    try {
      const payload = await client.identities(projectId, "");
      setRows(payload.identities);
      setSelectedId((current) => payload.identities.some((row) => row.identity_id === current)
        ? current
        : payload.identities[0]?.identity_id ?? "");
      setMessage(`已找到 ${payload.identities.length} 组人物线索`);
    } catch (error) {
      setMessage(errorMessage(error));
    }
    await reloadSuggestions();
  }, [client, projectId, reloadSuggestions]);

  const handleAlbumMatched = useCallback(() => {
    void reload();
  }, [reload]);

  const handleAlbumRecropped = useCallback(() => {
    setPortraitBust((n) => n + 1);
    void reload();
  }, [reload]);

  const album = useCastAlbum({
    baseUrl,
    projectId,
    refreshSignal: albumRefreshSignal,
    onMatched: handleAlbumMatched,
    onRecropped: handleAlbumRecropped,
    onNotice: setMessage,
  });

  useEffect(() => {
    void reload();
  }, [reload]);

  async function applyMerge(suggestion: IdentityMergeSuggestion): Promise<void> {
    setMerging(suggestion.source_identity_id);
    setMessage("正在合并重复身份…");
    try {
      await client.mergeIdentities(projectId, {
        targetId: suggestion.target_identity_id,
        sourceIds: [suggestion.source_identity_id],
      });
      setMessage(`已把 ${suggestion.source_label || "来源身份"} 合并进 ${suggestion.target_label || "目标身份"}`);
      await Promise.all([reload(), reloadSuggestions()]);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setMerging("");
    }
  }

  const dispositionOf = (row: IdentityRow) => String(row.disposition || "active");
  const isBlurryUnconfirmed = (row: IdentityRow) => {
    if (row.kind !== "face" || row.confirmed || dispositionOf(row) !== "active") return false;
    const ex = row.example;
    if (
      ex?.is_static_prop === true ||
      ex?.is_blurry === true ||
      ex?.is_monochrome === true ||
      ex?.is_low_res === true ||
      ex?.is_eyes_closed === true
    ) {
      return true;
    }
    const albumMatched =
      row.suggested_role_source === "cast_album" &&
      Number(row.suggested_role_confidence || 0) >= 0.55;
    if (!albumMatched && Number(row.take_count || 0) <= 1) return true;
    if (!albumMatched && Number(row.take_count || 0) <= 2 && ex?.is_profile_only === true) return true;
    return false;
  };

  const kindFiltered = useMemo(
    () => (kind ? rows.filter((row) => row.kind === kind) : rows),
    [kind, rows],
  );

  const statusCounts = useMemo<Record<StatusQueueKey, number>>(() => {
    let pending = 0;
    let confirmed = 0;
    let extra = 0;
    let blurry = 0;
    let ignored = 0;
    let all = 0;
    for (const row of kindFiltered) {
      const disp = dispositionOf(row);
      if (disp === "ignored") {
        ignored += 1;
        continue;
      }
      all += 1;
      if (disp === "extra") extra += 1;
      else if (row.confirmed) confirmed += 1;
      else if (isBlurryUnconfirmed(row)) blurry += 1;
      else pending += 1;
    }
    return { pending, confirmed, extra, blurry, ignored, all };
  }, [kindFiltered]);

  const confirmedLeads = useMemo(
    () => rows.filter((row) => dispositionOf(row) === "active" && row.confirmed && (row.role_name || row.label)),
    [rows],
  );

  const unifiedRoles = useMemo<UnifiedCastRoleEntry[]>(() => {
    const map = new Map<string, UnifiedCastRoleEntry>();
    for (const albumRole of album.roles) {
      const clean = albumRole.role_name.trim();
      if (!clean) continue;
      map.set(clean.toLowerCase(), {
        roleName: clean,
        actorName: albumRole.actor_name?.trim() || "",
        albumRole,
        linkedIdentities: [],
        takeCount: 0,
        fallbackFaceIdentityId: null,
      });
    }
    for (const row of rows) {
      if (dispositionOf(row) !== "active") continue;
      const cleanRole = (row.role_name || "").trim();
      if (!cleanRole) continue;
      const key = cleanRole.toLowerCase();
      let entry = map.get(key);
      if (!entry) {
        if (!row.confirmed) continue;
        entry = {
          roleName: cleanRole,
          actorName: row.label?.trim() || "",
          albumRole: null,
          linkedIdentities: [],
          takeCount: 0,
          fallbackFaceIdentityId: null,
        };
        map.set(key, entry);
      }
      entry.linkedIdentities.push(row);
      entry.takeCount += Number(row.take_count || 0);
      if (!entry.fallbackFaceIdentityId && row.kind === "face" && row.example?.portrait_available === true) {
        entry.fallbackFaceIdentityId = row.identity_id;
      }
    }
    return [...map.values()];
  }, [album.roles, rows]);

  const activeRoleEntry = useMemo(
    () => selectedRoleName
      ? unifiedRoles.find((entry) => entry.roleName.toLowerCase() === selectedRoleName.toLowerCase()) ?? null
      : null,
    [selectedRoleName, unifiedRoles],
  );

  const visibleRows = useMemo(() => {
    if (selectedRoleName) {
      const target = selectedRoleName.toLowerCase();
      return kindFiltered.filter(
        (row) => dispositionOf(row) === "active" && (row.role_name || "").trim().toLowerCase() === target,
      );
    }
    return kindFiltered.filter((row) => {
      const disp = dispositionOf(row);
      if (statusTab === "ignored") return disp === "ignored";
      if (disp === "ignored") return false;
      if (statusTab === "extra") return disp === "extra";
      if (statusTab === "confirmed") return disp === "active" && row.confirmed;
      if (statusTab === "blurry") return isBlurryUnconfirmed(row);
      if (statusTab === "pending") return disp === "active" && !row.confirmed && !isBlurryUnconfirmed(row);
      return true;
    });
  }, [kindFiltered, selectedRoleName, statusTab]);

  const allRoleNames = useMemo(() => {
    const seen = new Set<string>();
    const list: string[] = [];
    for (const name of [
      ...album.roles.map((r) => r.role_name),
      ...confirmedLeads.map((l) => l.role_name),
      ...album.scriptCharacters,
    ]) {
      const clean = (name || "").trim();
      if (!clean || seen.has(clean)) continue;
      seen.add(clean);
      list.push(clean);
    }
    return list;
  }, [album.roles, album.scriptCharacters, confirmedLeads]);

  const faceCount = useMemo(() => rows.filter((row) => row.kind === "face").length, [rows]);
  const speakerCount = useMemo(() => rows.filter((row) => row.kind === "speaker").length, [rows]);

  useEffect(() => {
    if (visibleRows.some((row) => row.identity_id === selectedId)) return;
    setSelectedId(visibleRows[0]?.identity_id ?? "");
  }, [selectedId, visibleRows]);

  const selected = rows.find((row) => row.identity_id === selectedId) ?? null;
  const selectedIndex = selected ? Math.max(0, rows.findIndex((row) => row.identity_id === selected.identity_id)) : 0;

  useEffect(() => {
    setLabel(selected?.label ?? "");
    setRoleName(selected?.role_name ?? "");
  }, [selected?.identity_id, selected?.label, selected?.role_name]);

  const anyBusy = busy || album.busy;

  async function confirm(
    nextRoleName = roleName,
    nextDisposition?: "active" | "extra" | "ignored",
  ): Promise<void> {
    if (!selected) return;
    setBusy(true);
    setMessage(selected.confirmed ? "正在保存身份修改…" : "正在确认身份…");
    try {
      const saved = await client.confirmIdentity(projectId, {
        identityId: selected.identity_id,
        label,
        roleName: nextRoleName,
        disposition: nextDisposition,
        mergeSameRole: !nextDisposition || nextDisposition === "active",
      });
      const resolvedRole = (saved.role_name || nextRoleName || "").trim();
      if (
        autoAddToAlbum
        && saved.kind === "face"
        && resolvedRole
        && (!nextDisposition || nextDisposition === "active")
      ) {
        await client.addCastAlbumPhoto(projectId, {
          roleName: resolvedRole,
          actorName: (saved.label || label).trim(),
          sourceIdentityId: saved.identity_id,
        }).catch(() => {});
        setAlbumRefreshSignal((n) => n + 1);
      }
      await reload();
      setSelectedId(saved.identity_id);
      setRoleName(saved.role_name);
      setLabel(saved.label);
      setMessage(
        nextDisposition === "ignored"
          ? "已忽略此废人脸（不会再出现在剧本中）"
          : nextDisposition === "extra"
            ? "已标为群演"
            : `已确认 ${saved.role_name || saved.label || "这个身份"}`,
      );
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function runBatchDisposition(
    ids: string[],
    disposition: "active" | "extra" | "ignored",
    role = "",
    confirmed?: boolean,
  ): Promise<void> {
    if (!ids.length || anyBusy) return;
    setBusy(true);
    setMessage(confirmed === false ? "正在退回「待整理」…" : "正在批量更新人物分类…");
    try {
      await client.batchIdentityDisposition(projectId, {
        identityIds: ids,
        disposition,
        roleName: role,
        ...(typeof confirmed === "boolean" ? { confirmed } : {}),
      });
      setCheckedIds(new Set());
      await reload();
      setMessage(
        confirmed === false
          ? `已退回「待整理」(${ids.length})`
          : disposition === "ignored"
            ? `已批量忽略 ${ids.length} 条废人脸`
            : disposition === "extra"
              ? `已批量标为群演 (${ids.length})`
              : `已批量恢复 ${ids.length} 条人物`,
      );
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function quickAssignRole(identityIds: string[], targetRole: string): Promise<void> {
    const cleanRole = targetRole.trim();
    if (!identityIds.length || !cleanRole || anyBusy) return;
    setBusy(true);
    setMessage(`正在归入「${cleanRole}」…`);
    try {
      let finalId = identityIds[0];
      let finalKind = rows.find((r) => r.identity_id === finalId)?.kind ?? "face";
      for (const iid of identityIds) {
        const saved = await client.confirmIdentity(projectId, {
          identityId: iid,
          label: "",
          roleName: cleanRole,
          disposition: "active",
          mergeSameRole: true,
        });
        finalId = saved.identity_id;
        finalKind = saved.kind;
      }
      if (autoAddToAlbum && finalKind === "face") {
        await client.addCastAlbumPhoto(projectId, {
          roleName: cleanRole,
          sourceIdentityId: finalId,
        }).catch(() => {});
        setAlbumRefreshSignal((n) => n + 1);
      }
      setCheckedIds(new Set());
      setBatchRoleName("");
      setBatchCustomRole("");
      setCustomRoleCardId(null);
      setCustomRoleInput("");
      await reload();
      setSelectedId(finalId);
      setMessage(`已归入「${cleanRole}」${identityIds.length > 1 ? `并合并 ${identityIds.length} 组` : ""}`);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  function toggleChecked(identityId: string, index: number, shiftKey: boolean): void {
    setCheckedIds((prev) => {
      const next = new Set(prev);
      if (shiftKey && lastCheckedIdxRef.current !== null && lastCheckedIdxRef.current !== index) {
        const start = Math.min(lastCheckedIdxRef.current, index);
        const end = Math.max(lastCheckedIdxRef.current, index);
        const shouldCheck = !prev.has(identityId);
        for (let i = start; i <= end; i += 1) {
          const item = visibleRows[i];
          if (!item) continue;
          if (shouldCheck) next.add(item.identity_id);
          else next.delete(item.identity_id);
        }
      } else {
        if (next.has(identityId)) next.delete(identityId);
        else next.add(identityId);
      }
      lastCheckedIdxRef.current = index;
      return next;
    });
  }

  const suspectIds = useMemo(
    () => visibleRows
      .filter((row) => row.kind === "face" && !row.confirmed && (row.example?.is_static_prop === true || row.example?.is_monochrome === true || row.example?.is_blurry === true))
      .map((row) => row.identity_id),
    [visibleRows],
  );

  async function mergeCheckedIdentities(): Promise<void> {
    if (checkedIds.size < 2 || anyBusy) return;
    const picked = rows.filter((row) => checkedIds.has(row.identity_id));
    if (picked.length < 2) return;
    const firstKind = picked[0].kind;
    if (picked.some((row) => row.kind !== firstKind)) {
      setMessage("只能合并同类型（同为人脸或同为声纹）的人物线索");
      return;
    }
    const ordered = [...picked].sort((a, b) => {
      if (a.confirmed !== b.confirmed) return a.confirmed ? -1 : 1;
      return Number(b.take_count || 0) - Number(a.take_count || 0);
    });
    const target = ordered[0];
    const sources = ordered.slice(1).map((row) => row.identity_id);
    setBusy(true);
    setMessage(`正在合并 ${picked.length} 组为同一人…`);
    try {
      const merged = await client.mergeIdentities(projectId, {
        targetId: target.identity_id,
        sourceIds: sources,
      });
      setCheckedIds(new Set());
      await reload();
      setSelectedId(merged.identity_id);
      setMessage(`已将 ${picked.length} 组合并为「${merged.role_name || merged.label || "同一人"}」`);
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function detachTakeFromSelected(groupId: string): Promise<void> {
    if (!selected || !groupId || anyBusy) return;
    setBusy(true);
    setMessage("正在把该 Take 拆出为独立候选…");
    try {
      await client.detachIdentityTake(projectId, {
        identityId: selected.identity_id,
        groupId,
      });
      await reload();
      setMessage("已将该 Take 拆出为新的未命名候选，可在「待整理」中单独归类");
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function reclusterFacesNow(): Promise<void> {
    if (anyBusy) return;
    setBusy(true);
    setMessage("正在按已确认人物重新归类未命名人脸…");
    try {
      const res = await client.reclusterFaceIdentities(projectId);
      await reload();
      setMessage(
        res.changed > 0
          ? `已完成重新归类（更新 ${res.changed} 条轨迹，参考 ${res.confirmed_anchors} 位已确认人物）`
          : `已按 ${res.confirmed_anchors} 位已确认人物复核，当前分组已是最新`,
      );
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function triggerFaceReindex(): Promise<void> {
    if (anyBusy) return;
    setBusy(true);
    setMessage("正在提交视频轨迹人脸识别任务…");
    try {
      await new ProjectTaskClient(baseUrl).submit(projectId, {
        type: "identity_index",
        targets: { kind: "face" },
        actor: "desktop-v2",
        idempotencyKey: `identity-face-reindex:${projectId}:${Date.now()}`,
      });
      globalThis.dispatchEvent?.(new Event("mirrororder:status-tasks-changed"));
      setMessage("已提交视频轨迹人脸识别任务，可在状态中心查看进度");
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  const suggestion = selected?.suggested_role_name
    ? (selected.role_candidates?.find((c) => c.role_name === selected.suggested_role_name) ?? selected.role_candidates?.[0] ?? null)
    : null;
  const canConfirm = Boolean(label.trim() || roleName.trim());
  const isIgnoredView = selectedRoleName === null && statusTab === "ignored";
  const isExtraView = selectedRoleName === null && statusTab === "extra";
  const isBlurryView = selectedRoleName === null && statusTab === "blurry";

  return (
    <section className="phase3-workbench identity-workbench">
      <div className="identity-toolbar">
        <div className="identity-toolbar-left">
          <div className="identity-filter" aria-label="人物类型筛选">
            <button type="button" className={kind === "" ? "is-active" : ""} onClick={() => setKind("")}>
              全部 <small>{rows.length}</small>
            </button>
            <button type="button" className={kind === "face" ? "is-active" : ""} onClick={() => setKind("face")}>
              人脸 <small>{faceCount}</small>
            </button>
            <button type="button" className={kind === "speaker" ? "is-active" : ""} onClick={() => setKind("speaker")}>
              声纹 <small>{speakerCount}</small>
            </button>
          </div>
          <span className="identity-toolbar-status" role="status">{message}</span>
        </div>

        <div className="identity-toolbar-right">
          <div className="identity-filter" aria-label="视图切换">
            <button type="button" className={viewMode === "grid" ? "is-active" : ""} onClick={() => setViewMode("grid")}>宫格</button>
            <button type="button" className={viewMode === "list" ? "is-active" : ""} onClick={() => setViewMode("list")}>列表</button>
          </div>

          {suggestions.length > 0 ? (
            <button
              type="button"
              className={`secondary identity-toolbar-action${showMergeDrawer ? " is-active" : ""}`}
              onClick={() => setShowMergeDrawer((v) => !v)}
              title="查看并合并高度重合的重复人脸簇"
            >
              重复建议 {suggestions.length}
            </button>
          ) : null}

          <details
            className="identity-tools-menu"
            onToggle={handleDetailsMenuToggle}
            onBlur={handleDetailsMenuBlur}
            onKeyDown={(event) => {
              if (event.key === "Escape" && event.currentTarget.open) {
                event.stopPropagation();
                event.currentTarget.open = false;
                event.currentTarget.querySelector("summary")?.focus();
              }
            }}
          >
            <summary className="identity-tools-trigger">
              <span>整理工具</span>
              <StudioIcon name="chevron-down" size={11.5} />
            </summary>
            <div className="identity-tools-popover" role="menu">
              <button
                type="button"
                role="menuitem"
                disabled={anyBusy || album.totalPhotos === 0}
                onClick={(event) => {
                  closeDetailsMenu(event.currentTarget);
                  void album.matchAlbum();
                }}
              >
                <strong>按相册匹配镜头</strong>
                <small>{album.totalPhotos > 0 ? `用已导入的 ${album.totalPhotos} 张定妆照匹配未命名人脸` : "请先为角色导入至少一张定妆照"}</small>
              </button>
              <button
                type="button"
                role="menuitem"
                disabled={anyBusy}
                onClick={(event) => {
                  closeDetailsMenu(event.currentTarget);
                  void album.recropPortraits();
                }}
              >
                <strong>优化正脸头像</strong>
                <small>按正脸清晰度重选最佳样本，并标记疑似照片与模糊帧</small>
              </button>
              {suspectIds.length > 0 && !isIgnoredView && !isBlurryView ? (
                <button
                  type="button"
                  role="menuitem"
                  onClick={(event) => {
                    closeDetailsMenu(event.currentTarget);
                    setCheckedIds(new Set(suspectIds));
                  }}
                >
                  <strong>选中疑似照片 ({suspectIds.length})</strong>
                  <small>勾选当前视图里的黑白照片与低质人脸，核对后批量忽略</small>
                </button>
              ) : null}
              <button
                type="button"
                role="menuitem"
                disabled={anyBusy}
                onClick={(event) => {
                  closeDetailsMenu(event.currentTarget);
                  void reclusterFacesNow();
                }}
              >
                <strong>按已确认人物重新归类</strong>
                <small>无需重解码视频，以已确认主角为锚点瞬间收拢侧脸碎片</small>
              </button>
              <button
                type="button"
                role="menuitem"
                disabled={anyBusy}
                onClick={(event) => {
                  closeDetailsMenu(event.currentTarget);
                  void triggerFaceReindex();
                }}
              >
                <strong>重新识别人脸</strong>
                <small>使用视频轨迹重新聚类全片人脸，进度进入状态中心</small>
              </button>
            </div>
          </details>

          <button
            type="button"
            className={`secondary identity-toolbar-action${inspectorOpen ? " is-active" : ""}`}
            aria-expanded={inspectorOpen}
            title={inspectorOpen ? "收起右侧详情栏" : "展开右侧详情栏"}
            onClick={() => setInspectorOpen((v) => !v)}
          >
            <StudioIcon name="inspector" size={13.5} />
            <span>{inspectorOpen ? "收起详情" : "详情"}</span>
          </button>
        </div>
      </div>

      {suggestionsError && (
        <p className="identity-error-banner" role="alert">
          读取身份合并建议失败。 {suggestionsError}{" "}
          <button type="button" className="secondary" onClick={() => void reloadSuggestions()}>重新读取</button>
        </p>
      )}

      {showMergeDrawer && suggestions.length > 0 ? (
        <div className="identity-merge-suggestions" data-testid="identity-merge-suggestions">
          <div className="identity-merge-head">
            <span>
              可能的重复身份 <strong>{suggestions.length}</strong>
              <small>同一人的两簇线索高度重合；合并后识别证据会归到一起</small>
            </span>
            <button type="button" className="secondary" onClick={() => setShowMergeDrawer(false)}>收起</button>
          </div>
          <div className="identity-merge-list">
            {suggestions.map((item) => (
              <div className="identity-merge-row" key={item.source_identity_id}>
                <span className="identity-merge-kind">{item.kind === "speaker" ? "声纹" : "人脸"}</span>
                <span className="identity-merge-copy">
                  <strong>{item.source_label || "未命名候选"}</strong>
                  <small>{item.source_groups} 个 Take</small>
                  <span aria-hidden="true">→</span>
                  <strong>{item.target_label || "未命名候选"}</strong>
                  <small>{item.target_groups} 个 Take · 重合 {item.shared_groups} 个</small>
                </span>
                <button
                  type="button"
                  className="secondary"
                  disabled={anyBusy || merging === item.source_identity_id}
                  onClick={() => void applyMerge(item)}
                >
                  {merging === item.source_identity_id ? "合并中…" : "合并"}
                </button>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      <div className={`production-grid identity-grid${inspectorOpen ? "" : " without-inspector"}`}>
        <CastRoleSidebar
          album={album}
          baseUrl={baseUrl}
          projectId={projectId}
          portraitBust={portraitBust}
          statusTab={statusTab}
          selectedRoleName={selectedRoleName}
          statusCounts={statusCounts}
          unifiedRoles={unifiedRoles}
          onSelectQueue={(queue) => {
            setSelectedRoleName(null);
            setStatusTab(queue);
            setCheckedIds(new Set());
          }}
          onSelectRole={(role) => {
            setSelectedRoleName(role);
            setCheckedIds(new Set());
          }}
        />

        <div className="identity-list production-panel" aria-label="人物线索">
          {activeRoleEntry ? (
            <CastRoleHeader
              entry={activeRoleEntry}
              album={album}
              onRoleDeleted={() => setSelectedRoleName(null)}
            />
          ) : null}

          {isBlurryView && visibleRows.length > 0 ? (
            <div className="identity-blurry-banner" role="region" aria-label="低质与零星人脸清理">
              <span>以下 {visibleRows.length} 组为模糊帧、疑似照片/墙画、低头侧脸或仅出现 1 次的零星碎片，已自动从「待整理」移出。</span>
              <button
                type="button"
                disabled={anyBusy}
                onClick={() => void runBatchDisposition(visibleRows.map((r) => r.identity_id), "ignored")}
              >
                一键全部忽略 ({visibleRows.length})
              </button>
            </div>
          ) : null}

          {visibleRows.length ? (
            viewMode === "grid" ? (
              <div className={`identity-triage-grid${checkedIds.size > 0 ? " has-checked" : ""}`}>
                {visibleRows.map((row, idx) => {
                  const rowIndex = Math.max(0, rows.findIndex((item) => item.identity_id === row.identity_id));
                  const title = identityTitle(row, rowIndex);
                  const isSelected = row.identity_id === selectedId;
                  const isChecked = checkedIds.has(row.identity_id);
                  const hasPortrait = row.kind === "face" && row.example?.portrait_available === true;
                  const bust = portraitBust > 0 ? `?t=${portraitBust}` : "";
                  return (
                    <article
                      key={row.identity_id}
                      className={`identity-triage-card${isSelected ? " is-selected" : ""}${isChecked ? " is-checked" : ""}`}
                      onClick={() => setSelectedId(row.identity_id)}
                    >
                      <div className="identity-triage-thumb">
                        <label className="identity-triage-check" onClick={(e) => e.stopPropagation()}>
                          <input
                            type="checkbox"
                            checked={isChecked}
                            aria-label={`选择 ${title}`}
                            onChange={() => {}}
                            onClick={(e: MouseEvent<HTMLInputElement>) => {
                              e.stopPropagation();
                              toggleChecked(row.identity_id, idx, e.shiftKey);
                            }}
                          />
                        </label>
                        {hasPortrait ? (
                          <img src={`${client.identityPortraitUrl(projectId, row.identity_id)}${bust}`} alt={title} loading="lazy" />
                        ) : (
                          <span>{row.kind === "speaker" ? "声纹" : "无图"}</span>
                        )}
                        {(() => {
                          const tags = qualityTags(row);
                          return tags.length > 0 ? (
                            <span className="identity-quality-badges">
                              {tags.map((t) => (
                                <span key={t.label} className={`identity-quality-badge is-${t.tone}`}>{t.label}</span>
                              ))}
                            </span>
                          ) : null;
                        })()}
                        <span className="identity-thumb-takes">{row.take_count} Take</span>
                      </div>
                      <strong className="identity-triage-title" title={title}>{title}</strong>
                      <div className="identity-triage-role-slot" onClick={(e) => e.stopPropagation()}>
                        {isIgnoredView ? (
                          <button type="button" className="secondary identity-triage-restore" disabled={anyBusy} onClick={() => void runBatchDisposition([row.identity_id], "active")}>
                            恢复显示
                          </button>
                        ) : customRoleCardId === row.identity_id ? (
                          <form
                            className="identity-triage-custom-form"
                            onSubmit={(e) => {
                              e.preventDefault();
                              if (customRoleInput.trim()) void quickAssignRole([row.identity_id], customRoleInput);
                            }}
                          >
                            <input
                              type="text"
                              value={customRoleInput}
                              placeholder="输入角色名…"
                              aria-label="输入自定义角色名"
                              disabled={anyBusy}
                              autoFocus
                              onChange={(e) => setCustomRoleInput(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Escape") {
                                  e.stopPropagation();
                                  setCustomRoleCardId(null);
                                  setCustomRoleInput("");
                                }
                              }}
                            />
                            <button type="submit" disabled={anyBusy || !customRoleInput.trim()}>确定</button>
                          </form>
                        ) : row.suggested_role_name && !row.confirmed ? (
                          <>
                            <button
                              type="button"
                              className={`identity-triage-accept${row.suggested_role_source === "cast_album" || row.suggested_role_source === "visual_match" ? "" : " is-tentative"}`}
                              title={`${suggestionSourceLabel(row.suggested_role_source)}：${row.suggested_role_name}（点击确认）`}
                              disabled={anyBusy}
                              onClick={() => void quickAssignRole([row.identity_id], row.suggested_role_name!)}
                            >
                              {row.suggested_role_source === "cast_album" || row.suggested_role_source === "visual_match"
                                ? `✓ ${row.suggested_role_name}`
                                : `推测：${row.suggested_role_name}`}
                            </button>
                            <span className="identity-triage-alt-wrap" title="改归其他或自定义角色">
                              <select
                                className="identity-triage-role-alt"
                                value=""
                                disabled={anyBusy}
                                aria-label="改归其他剧本角色"
                                onChange={(e) => {
                                  if (e.target.value === CUSTOM_ROLE_OPTION) {
                                    setCustomRoleCardId(row.identity_id);
                                    setCustomRoleInput("");
                                  } else if (e.target.value) {
                                    void quickAssignRole([row.identity_id], e.target.value);
                                  }
                                }}
                              >
                                <option value="">改归其他角色…</option>
                                {allRoleNames.map((name) => (
                                  <option key={name} value={name}>{name}</option>
                                ))}
                                <option value={CUSTOM_ROLE_OPTION}>+ 自定义角色…</option>
                              </select>
                              <StudioIcon name="chevron-down" size={12} className="identity-triage-alt-caret" />
                            </span>
                          </>
                        ) : allRoleNames.length > 0 ? (
                          <select
                            className="identity-triage-role-select"
                            value=""
                            disabled={anyBusy}
                            aria-label="归类到剧本角色"
                            onChange={(e) => {
                              if (e.target.value === CUSTOM_ROLE_OPTION) {
                                setCustomRoleCardId(row.identity_id);
                                setCustomRoleInput("");
                              } else if (e.target.value) {
                                void quickAssignRole([row.identity_id], e.target.value);
                              }
                            }}
                          >
                            <option value="">{row.confirmed ? "改归角色…" : "归到角色…"}</option>
                            {allRoleNames.map((name) => (
                              <option key={name} value={name}>{name}</option>
                            ))}
                            <option value={CUSTOM_ROLE_OPTION}>+ 自定义角色…</option>
                          </select>
                        ) : (
                          <button
                            type="button"
                            className="secondary identity-triage-restore"
                            onClick={() => {
                              setCustomRoleCardId(row.identity_id);
                              setCustomRoleInput(row.role_name || "");
                            }}
                          >
                            + 自定义角色
                          </button>
                        )}
                      </div>
                      {!isIgnoredView ? (
                        <div className="identity-triage-ghost-row" onClick={(e) => e.stopPropagation()}>
                          {row.confirmed && dispositionOf(row) === "active" ? (
                            <button
                              type="button"
                              className="identity-triage-ghost"
                              disabled={anyBusy}
                              title="撤销角色标签，重新放回「待整理」"
                              onClick={() => void runBatchDisposition([row.identity_id], "active", "", false)}
                            >
                              退回待整理
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="identity-triage-ghost"
                              disabled={anyBusy}
                              onClick={() => void runBatchDisposition([row.identity_id], isExtraView ? "active" : "extra", isExtraView ? "" : "群演", isExtraView ? false : undefined)}
                            >
                              {isExtraView ? "退回待整理" : "群演"}
                            </button>
                          )}
                          <span className="identity-triage-ghost-sep" aria-hidden="true" />
                          <button
                            type="button"
                            className="identity-triage-ghost is-ignore"
                            disabled={anyBusy}
                            onClick={() => void runBatchDisposition([row.identity_id], "ignored")}
                          >
                            忽略
                          </button>
                        </div>
                      ) : (
                        <div className="identity-triage-ghost-row" onClick={(e) => e.stopPropagation()}>
                          <button
                            type="button"
                            className="identity-triage-ghost"
                            disabled={anyBusy}
                            title="撤销忽略，重新放回「待整理」"
                            onClick={() => void runBatchDisposition([row.identity_id], "active", "", false)}
                          >
                            退回待整理
                          </button>
                        </div>
                      )}
                    </article>
                  );
                })}
              </div>
            ) : (
              <div className="identity-rows-list">
                {visibleRows.map((row) => {
                  const rowIndex = Math.max(0, rows.findIndex((item) => item.identity_id === row.identity_id));
                  const rowProps = {
                    baseUrl,
                    projectId,
                    row,
                    index: rowIndex,
                    selected: row.identity_id === selectedId,
                    onSelect: () => setSelectedId(row.identity_id),
                  };
                  return row.confirmed
                    ? <PersonRow key={row.identity_id} {...rowProps} />
                    : <IdentityCandidateRow key={row.identity_id} {...rowProps} />;
                })}
              </div>
            )
          ) : (
            <div className="identity-list-empty">
              <p className="empty-copy">
                {activeRoleEntry
                  ? `「${activeRoleEntry.roleName}」还没有已关联的镜头人脸。可先在上方导入定妆照后点「按相册匹配镜头」，或在左侧「待整理」中一键归入。`
                  : "当前筛选下还没有人物线索。"}
              </p>
            </div>
          )}

          {checkedIds.size > 0 ? (
            <div className="identity-batch-bar" role="region" aria-label="批量整理人脸">
              <span>已选 <strong>{checkedIds.size}</strong></span>
              {!isIgnoredView ? (
                <>
                  <select value={batchRoleName} onChange={(e) => setBatchRoleName(e.target.value)} aria-label="归类到角色">
                    <option value="">归类到角色…</option>
                    {allRoleNames.map((name) => (
                      <option key={name} value={name}>{name}</option>
                    ))}
                    <option value={CUSTOM_ROLE_OPTION}>+ 自定义角色…</option>
                  </select>
                  {batchRoleName === CUSTOM_ROLE_OPTION ? (
                    <input
                      type="text"
                      className="identity-batch-custom-input"
                      value={batchCustomRole}
                      placeholder="输入角色名…"
                      aria-label="批量自定义角色名"
                      autoFocus
                      onChange={(e) => setBatchCustomRole(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && batchCustomRole.trim()) {
                          e.preventDefault();
                          void quickAssignRole([...checkedIds], batchCustomRole);
                        }
                      }}
                    />
                  ) : null}
                  <button
                    type="button"
                    disabled={anyBusy || !(batchRoleName === CUSTOM_ROLE_OPTION ? batchCustomRole.trim() : batchRoleName)}
                    onClick={() => void quickAssignRole(
                      [...checkedIds],
                      batchRoleName === CUSTOM_ROLE_OPTION ? batchCustomRole : batchRoleName,
                    )}
                  >
                    归类并合并 ({checkedIds.size})
                  </button>
                  {checkedIds.size >= 2 ? (
                    <button
                      type="button"
                      className="secondary"
                      disabled={anyBusy}
                      title="直接把勾选的卡片合并为同一人（保留 Take 数最多或已确认项）"
                      onClick={() => void mergeCheckedIdentities()}
                    >
                      合并为同一人 ({checkedIds.size})
                    </button>
                  ) : null}
                </>
              ) : null}
              {isIgnoredView ? (
                <button type="button" disabled={anyBusy} onClick={() => void runBatchDisposition([...checkedIds], "active")}>
                  批量恢复 ({checkedIds.size})
                </button>
              ) : (
                <>
                  <button type="button" className="secondary" disabled={anyBusy} onClick={() => void runBatchDisposition([...checkedIds], "extra", "群演")}>
                    批量群演 ({checkedIds.size})
                  </button>
                  <button type="button" className="secondary" disabled={anyBusy} onClick={() => void runBatchDisposition([...checkedIds], "ignored")}>
                    批量忽略 ({checkedIds.size})
                  </button>
                </>
              )}
              <button type="button" className="secondary" onClick={() => setCheckedIds(new Set())}>取消</button>
            </div>
          ) : null}
        </div>

        {inspectorOpen ? (
          <aside className="production-panel identity-inspector" aria-label="人物确认">
            {selected ? (
              <>
                <div className="identity-inspector-body">
                  <header className="identity-person-header">
                    <IdentityPortrait
                      baseUrl={baseUrl}
                      projectId={projectId}
                      row={selected}
                      title={identityTitle(selected, selectedIndex)}
                      large
                      eager
                      cacheBust={portraitBust}
                    />
                    <span className="identity-person-copy">
                      <span className="identity-person-state">{selected.confirmed ? "已确认" : "待确认"}</span>
                      <strong>{identityTitle(selected, selectedIndex)}</strong>
                      <small>{selected.take_count} 个 Take · 平均匹配 {confidenceLabel(selected.average_confidence)}</small>
                    </span>
                  </header>

                  {selected.kind === "face" && Number(selected.example?.portrait_sample_count ?? 0) > 1 ? (
                    <div className="identity-sample-strip" aria-label="同簇多角度人脸样本">
                      {Array.from({ length: Math.min(6, Number(selected.example?.portrait_sample_count ?? 0)) }, (_, idx) => (
                        <button
                          key={`${selected.identity_id}-sample-${idx}`}
                          type="button"
                          className={`identity-sample-btn${idx === 0 ? " is-cover" : ""}`}
                          disabled={anyBusy}
                          title={idx === 0 ? "当前封面头像" : "点击设为封面头像"}
                          onClick={() => {
                            if (idx === 0 || anyBusy) return;
                            setBusy(true);
                            void client.setIdentityCover(projectId, selected.identity_id, idx)
                              .then(() => {
                                setPortraitBust((n) => n + 1);
                                setMessage("已将所选样本设为封面头像");
                                return reload();
                              })
                              .catch((err) => setMessage(errorMessage(err)))
                              .finally(() => setBusy(false));
                          }}
                        >
                          <img
                            src={`${client.identityPortraitUrl(projectId, selected.identity_id, idx)}${portraitBust > 0 ? `&t=${portraitBust}` : ""}`}
                            alt={`${identityTitle(selected, selectedIndex)} 样本 ${idx + 1}`}
                            loading="lazy"
                          />
                        </button>
                      ))}
                    </div>
                  ) : null}

                  {suggestion && !selected.confirmed ? (
                    <section className="identity-suggestion" aria-label="系统角色建议">
                      <div>
                        <span>
                          {suggestion.source === "cast_album"
                            ? "演员相册匹配"
                            : suggestion.source === "visual_match"
                              ? "与已确认人脸高度相似"
                              : suggestion.source === "scene_cast_elimination"
                                ? "同场演员排除推测（请核对画面）"
                                : "台词共现推测（请核对画面）"}
                        </span>
                        <strong>{suggestion.role_name}</strong>
                        <small>
                          基于 {suggestion.supporting_takes} 个 Take · 匹配 {confidenceLabel(suggestion.confidence)}
                          {selected.co_actors && selected.co_actors.length > 0
                            ? ` · 常同场：${selected.co_actors.slice(0, 3).map((a) => `${a.role_name}(${a.takes})`).join("、")}`
                            : ""}
                        </small>
                      </div>
                      <button type="button" disabled={anyBusy} onClick={() => void quickAssignRole([selected.identity_id], suggestion.role_name)}>
                        确认是“{suggestion.role_name}”
                      </button>
                    </section>
                  ) : !selected.confirmed && ((selected.role_candidates?.length ?? 0) > 0 || (selected.co_actors?.length ?? 0) > 0) ? (
                    <section className="identity-suggestion is-ambiguous" aria-label="同场演员与台词参考角色">
                      <div>
                        <span>
                          {(selected.role_candidates?.length ?? 0) > 0
                            ? "同场演员与台词参考（请核对画面）"
                            : "同场已确认演员线索（可用于对照剧本场次）"}
                        </span>
                        {selected.co_actors && selected.co_actors.length > 0 ? (
                          <small>
                            常同场：{selected.co_actors.slice(0, 4).map((a) => `${a.role_name} (${a.takes} Take)`).join(" · ")}
                          </small>
                        ) : null}
                        {(selected.role_candidates?.length ?? 0) > 0 ? (
                          <div className="identity-inspector-quick-roles">
                            {selected.role_candidates!.slice(0, 3).map((cand) => (
                              <button
                                key={`${cand.role_name}-${cand.source}`}
                                type="button"
                                className="secondary"
                                disabled={anyBusy}
                                title={`基于 ${cand.supporting_takes} 个 Take · 匹配 ${confidenceLabel(cand.confidence)}`}
                                onClick={() => void quickAssignRole([selected.identity_id], cand.role_name)}
                              >
                                {cand.role_name} {confidenceLabel(cand.confidence)}
                              </button>
                            ))}
                          </div>
                        ) : null}
                      </div>
                    </section>
                  ) : null}

                  <section className="identity-edit-section">
                    <div className="identity-section-heading">
                      <strong>身份信息</strong>
                      <span>用于场记、剧本与审阅显示</span>
                    </div>
                    <div className="identity-edit-grid">
                      <label className="production-field">
                        <span>姓名或备注</span>
                        <input value={label} onChange={(event) => setLabel(event.target.value)} placeholder="例如：演员姓名" />
                      </label>
                      <label className="production-field">
                        <span>角色</span>
                        <input value={roleName} onChange={(event) => setRoleName(event.target.value)} placeholder="例如：林夏" />
                      </label>
                    </div>
                    {allRoleNames.length > 0 ? (
                      <div className="identity-inspector-quick-roles">
                        <span>快速归入：</span>
                        {allRoleNames.map((name) => (
                          <button
                            key={name}
                            type="button"
                            className="secondary"
                            disabled={anyBusy}
                            onClick={() => void quickAssignRole([selected.identity_id], name)}
                          >
                            {name}
                          </button>
                        ))}
                      </div>
                    ) : null}
                    {selected.kind === "face" ? (
                      <label className="identity-auto-album-toggle">
                        <input
                          type="checkbox"
                          checked={autoAddToAlbum}
                          onChange={(event) => setAutoAddToAlbum(event.target.checked)}
                        />
                        <span>归类后自动收入演员相册</span>
                      </label>
                    ) : null}
                  </section>

                  <section className="identity-evidence-section">
                    <div className="identity-section-heading">
                      <strong>识别依据</strong>
                      <span>{selected.occurrences.length} 处匹配 · 点击跳转对应 Take</span>
                    </div>
                    <div className="identity-evidence-cards">
                      {selected.occurrences.slice(0, 12).map((rawOccurrence) => {
                        const occurrence = rawOccurrence as VisualIdentityOccurrence;
                        const model = evidenceCard(host, projectId, occurrence);
                        return (
                          <div className="identity-evidence-card" key={`${occurrence.group_id}-${occurrence.clip_id}`}>
                            <MirrorOrderMediaCard
                              model={model}
                              compact
                              onSelect={onOpenOccurrence && occurrence.clip_id ? () => onOpenOccurrence(occurrence) : undefined}
                            />
                            <div className="identity-evidence-meta">
                              <strong>匹配 {confidenceLabel(occurrence.confidence)}</strong>
                              <span>{sourceTimeLabel(occurrence.source_time)}</span>
                              {selected.take_count > 1 ? (
                                <button
                                  type="button"
                                  className="identity-evidence-detach"
                                  disabled={anyBusy}
                                  title="把这一条 Take 从当前人物中拆出为独立候选"
                                  onClick={() => void detachTakeFromSelected(occurrence.group_id)}
                                >
                                  移出
                                </button>
                              ) : null}
                            </div>
                            {occurrence.transcript_text ? <p>{occurrence.transcript_text}</p> : null}
                          </div>
                        );
                      })}
                      {!selected.occurrences.length ? <p className="empty-copy">暂时没有可回看的匹配位置。</p> : null}
                    </div>
                  </section>

                  <details className="identity-technical">
                    <summary>技术信息</summary>
                    <dl>
                      <div><dt>身份 ID</dt><dd>{selected.identity_id}</dd></div>
                      <div><dt>识别类型</dt><dd>{selected.kind === "speaker" ? "speaker / 声纹" : "face / 人脸"}</dd></div>
                      <div><dt>观察数</dt><dd>{selected.observation_count}</dd></div>
                      <div><dt>示例 Take</dt><dd>{selected.example_group_id || "—"}</dd></div>
                    </dl>
                  </details>
                </div>

                <footer className="identity-confirm-bar">
                  <div className="identity-confirm-secondary">
                    {dispositionOf(selected) === "ignored" ? (
                      <button type="button" className="secondary" disabled={anyBusy} onClick={() => void runBatchDisposition([selected.identity_id], "active", "", false)}>
                        退回待整理
                      </button>
                    ) : (
                      <>
                        {selected.confirmed || dispositionOf(selected) !== "active" ? (
                          <button
                            type="button"
                            className="secondary"
                            disabled={anyBusy}
                            title="撤销已归类的角色或群演标签，重新放回「待整理」"
                            onClick={() => void runBatchDisposition([selected.identity_id], "active", "", false)}
                          >
                            退回待整理
                          </button>
                        ) : null}
                        <button type="button" className="secondary" disabled={anyBusy} onClick={() => void confirm(roleName || "群演", "extra")}>
                          群演
                        </button>
                        <button type="button" className="secondary" disabled={anyBusy} onClick={() => void confirm(roleName, "ignored")}>
                          忽略
                        </button>
                      </>
                    )}
                    {selected.kind === "face" && (roleName.trim() || selected.role_name) ? (
                      <button
                        type="button"
                        className="secondary"
                        disabled={anyBusy}
                        title="把当前人脸封面收进该角色的演员相册"
                        onClick={() => {
                          const targetRole = (roleName.trim() || selected.role_name).trim();
                          setBusy(true);
                          void client.addCastAlbumPhoto(projectId, {
                            roleName: targetRole,
                            actorName: label.trim(),
                            sourceIdentityId: selected.identity_id,
                          })
                            .then(() => {
                              setAlbumRefreshSignal((n) => n + 1);
                              setMessage(`已将此人脸收进「${targetRole}」演员相册`);
                            })
                            .catch((err) => setMessage(errorMessage(err)))
                            .finally(() => setBusy(false));
                        }}
                      >
                        入相册
                      </button>
                    ) : null}
                  </div>
                  <button type="button" className="identity-confirm-primary" disabled={anyBusy || !canConfirm} onClick={() => void confirm()}>
                    {anyBusy ? "保存中…" : selected.confirmed ? "保存修改" : "确认身份"}
                  </button>
                </footer>
              </>
            ) : <p className="empty-copy identity-empty-inspector">从中间选择一组人物线索，查看依据并确认身份。</p>}
          </aside>
        ) : null}
      </div>
    </section>
  );
}
