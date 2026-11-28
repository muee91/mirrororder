import { useCallback, useEffect, useMemo, useState, type ChangeEvent } from "react";
import { errorMessage } from "../../api/host";
import { ProductionClient, type CastAlbumRole, type IdentityRow } from "../../api/production";

export async function resizeImageFileToJpegBase64(file: File, maxDim = 640): Promise<string> {
  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });

  if (typeof document === "undefined" || typeof Image === "undefined") {
    return dataUrl;
  }

  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("解码图片失败"));
      el.src = dataUrl;
    });
    const w = img.naturalWidth || img.width;
    const h = img.naturalHeight || img.height;
    if (!w || !h) return dataUrl;
    const scale = Math.min(1, maxDim / Math.max(w, h));
    const targetW = Math.max(1, Math.round(w * scale));
    const targetH = Math.max(1, Math.round(h * scale));
    const canvas = document.createElement("canvas");
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext("2d");
    if (!ctx) return dataUrl;
    ctx.drawImage(img, 0, 0, targetW, targetH);
    return canvas.toDataURL("image/jpeg", 0.86);
  } catch {
    return dataUrl;
  }
}

export interface CastAlbumController {
  roles: CastAlbumRole[];
  scriptCharacters: string[];
  totalPhotos: number;
  busy: boolean;
  status: string;
  brokenPhotoIds: Set<string>;
  markPhotoBroken: (photoId: string) => void;
  photoUrl: (photoId: string) => string;
  reload: () => Promise<void>;
  addRole: (roleName: string, actorName?: string) => Promise<boolean>;
  uploadPhoto: (roleName: string, actorName: string, file: File) => Promise<void>;
  deletePhoto: (photoId: string) => Promise<void>;
  deleteRole: (roleId: string) => Promise<boolean>;
  matchAlbum: () => Promise<string>;
  recropPortraits: () => Promise<string>;
  importScriptRoles: (names: string[]) => Promise<void>;
}

export function useCastAlbum({
  baseUrl,
  projectId,
  refreshSignal = 0,
  onMatched,
  onRecropped,
  onNotice,
}: {
  baseUrl: string;
  projectId: string;
  refreshSignal?: number;
  onMatched?: () => void;
  onRecropped?: () => void;
  onNotice?: (message: string) => void;
}): CastAlbumController {
  const client = useMemo(() => new ProductionClient(baseUrl), [baseUrl]);
  const [roles, setRoles] = useState<CastAlbumRole[]>([]);
  const [scriptCharacters, setScriptCharacters] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [brokenPhotoIds, setBrokenPhotoIds] = useState<Set<string>>(() => new Set());

  const report = useCallback((next: string) => {
    setStatus(next);
    onNotice?.(next);
  }, [onNotice]);

  const reload = useCallback(async () => {
    try {
      const payload = await client.castAlbum(projectId);
      setRoles(payload.roles);
      setScriptCharacters(payload.script_characters ?? []);
      setBrokenPhotoIds(new Set());
    } catch {
      // Keep UI usable even if cast-album endpoint is unavailable in older mocks
    }
  }, [client, projectId]);

  useEffect(() => {
    void reload();
  }, [reload, refreshSignal]);

  const totalPhotos = useMemo(
    () => roles.reduce((sum, role) => sum + role.photos.length, 0),
    [roles],
  );

  const markPhotoBroken = useCallback((photoId: string) => {
    setBrokenPhotoIds((prev) => {
      if (prev.has(photoId)) return prev;
      const next = new Set(prev);
      next.add(photoId);
      return next;
    });
  }, []);

  const photoUrl = useCallback(
    (photoId: string) => client.castAlbumPhotoUrl(projectId, photoId),
    [client, projectId],
  );

  const addRole = useCallback(async (roleName: string, actorName = ""): Promise<boolean> => {
    const cleanRole = roleName.trim();
    if (!cleanRole || busy) return false;
    setBusy(true);
    report(`正在添加角色「${cleanRole}」…`);
    try {
      await client.upsertCastAlbumRole(projectId, {
        roleName: cleanRole,
        actorName: actorName.trim(),
      });
      await reload();
      report(`已添加角色「${cleanRole}」`);
      return true;
    } catch (error) {
      report(errorMessage(error));
      return false;
    } finally {
      setBusy(false);
    }
  }, [busy, client, projectId, reload, report]);

  const uploadPhoto = useCallback(async (roleName: string, actorName: string, file: File): Promise<void> => {
    if (!file || busy) return;
    setBusy(true);
    report(`正在导入 ${roleName} 参考照…`);
    try {
      const imageBase64 = await resizeImageFileToJpegBase64(file);
      const updated = await client.addCastAlbumPhoto(projectId, {
        roleName,
        actorName,
        imageBase64,
      });
      const latest = updated.photos[0];
      report(
        latest?.embedding_status === "ready"
          ? `已导入 ${roleName} 参考照并提取人脸特征`
          : `已保存 ${roleName} 参考照（${latest?.embedding_status === "no_face_detected" ? "未检出清晰正脸" : "待提取特征"}）`,
      );
      await reload();
    } catch (error) {
      report(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }, [busy, client, projectId, reload, report]);

  const deletePhoto = useCallback(async (photoId: string): Promise<void> => {
    if (busy) return;
    setBusy(true);
    try {
      await client.deleteCastAlbumPhoto(projectId, photoId);
      await reload();
      report("已删除参考照");
    } catch (error) {
      report(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }, [busy, client, projectId, reload, report]);

  const deleteRole = useCallback(async (roleId: string): Promise<boolean> => {
    if (busy) return false;
    setBusy(true);
    try {
      await client.deleteCastAlbumRole(projectId, roleId);
      await reload();
      report("已删除角色档案");
      return true;
    } catch (error) {
      report(errorMessage(error));
      return false;
    } finally {
      setBusy(false);
    }
  }, [busy, client, projectId, reload, report]);

  const matchAlbum = useCallback(async (): Promise<string> => {
    if (busy) return "";
    setBusy(true);
    report("正在按演员相册匹配镜头人脸…");
    try {
      const result = await client.matchCastAlbum(projectId);
      const summary = `匹配完成：${result.suggestions.length} 组人脸命中相册角色`;
      report(summary);
      onMatched?.();
      return summary;
    } catch (error) {
      const err = errorMessage(error);
      report(err);
      return err;
    } finally {
      setBusy(false);
    }
  }, [busy, client, onMatched, projectId, report]);

  const recropPortraits = useCallback(async (): Promise<string> => {
    if (busy) return "";
    setBusy(true);
    report("正在按正脸清晰度优化头像…");
    try {
      const res = await client.recropIdentityPortraits(projectId);
      const extras: string[] = [];
      if (res.monochrome_identities) extras.push(`发现 ${res.monochrome_identities} 组疑似黑白照片`);
      if (res.blurry_identities) extras.push(`${res.blurry_identities} 组较模糊`);
      const summary = `已优化 ${res.updated_identities} 位人物正脸头像（${res.updated_crops} 张）`
        + (extras.length ? ` · ${extras.join("、")}` : "");
      report(summary);
      onRecropped?.();
      return summary;
    } catch (error) {
      const err = errorMessage(error);
      report(err);
      return err;
    } finally {
      setBusy(false);
    }
  }, [busy, client, onRecropped, projectId, report]);

  const importScriptRoles = useCallback(async (names: string[]): Promise<void> => {
    if (busy || !names.length) return;
    setBusy(true);
    report(names.length === 1 ? `正在添加剧本角色「${names[0]}」…` : `正在导入 ${names.length} 个剧本角色…`);
    try {
      for (const name of names) {
        await client.upsertCastAlbumRole(projectId, { roleName: name });
      }
      await reload();
      report(names.length === 1 ? `已添加剧本角色「${names[0]}」` : `已导入 ${names.length} 个剧本角色`);
    } catch (error) {
      report(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }, [busy, client, projectId, reload, report]);

  return {
    roles,
    scriptCharacters,
    totalPhotos,
    busy,
    status,
    brokenPhotoIds,
    markPhotoBroken,
    photoUrl,
    reload,
    addRole,
    uploadPhoto,
    deletePhoto,
    deleteRole,
    matchAlbum,
    recropPortraits,
    importScriptRoles,
  };
}

export type StatusQueueKey = "pending" | "confirmed" | "extra" | "blurry" | "ignored" | "all";

export interface UnifiedCastRoleEntry {
  roleName: string;
  actorName: string;
  albumRole: CastAlbumRole | null;
  linkedIdentities: IdentityRow[];
  takeCount: number;
  fallbackFaceIdentityId: string | null;
}

export function CastRoleSidebar({
  album,
  baseUrl,
  projectId,
  portraitBust,
  statusTab,
  selectedRoleName,
  statusCounts,
  unifiedRoles,
  onSelectQueue,
  onSelectRole,
}: {
  album: CastAlbumController;
  baseUrl: string;
  projectId: string;
  portraitBust: number;
  statusTab: StatusQueueKey;
  selectedRoleName: string | null;
  statusCounts: Record<StatusQueueKey, number>;
  unifiedRoles: UnifiedCastRoleEntry[];
  onSelectQueue: (queue: StatusQueueKey) => void;
  onSelectRole: (roleName: string) => void;
}) {
  const client = useMemo(() => new ProductionClient(baseUrl), [baseUrl]);
  const [adding, setAdding] = useState(false);
  const [newRoleName, setNewRoleName] = useState("");
  const [newActorName, setNewActorName] = useState("");

  const existingLower = useMemo(
    () => new Set(unifiedRoles.map((entry) => entry.roleName.toLowerCase())),
    [unifiedRoles],
  );
  const unaddedScriptChars = useMemo(
    () => album.scriptCharacters.filter((name) => !existingLower.has(name.toLowerCase())),
    [album.scriptCharacters, existingLower],
  );

  const queues: Array<{ key: StatusQueueKey; label: string; count: number; show: boolean }> = [
    { key: "pending", label: "待整理", count: statusCounts.pending, show: true },
    { key: "confirmed", label: "已确认主角", count: statusCounts.confirmed, show: true },
    { key: "blurry", label: "低质/零星", count: statusCounts.blurry, show: statusCounts.blurry > 0 || (selectedRoleName === null && statusTab === "blurry") },
    { key: "extra", label: "群演", count: statusCounts.extra, show: true },
    { key: "ignored", label: "已忽略", count: statusCounts.ignored, show: true },
    { key: "all", label: "全部有效", count: statusCounts.all, show: true },
  ];

  async function submitNewRole(): Promise<void> {
    const clean = newRoleName.trim();
    if (!clean) return;
    const ok = await album.addRole(clean, newActorName);
    if (ok) {
      setNewRoleName("");
      setNewActorName("");
      setAdding(false);
      onSelectRole(clean);
    }
  }

  return (
    <aside className="identity-cast-sidebar" aria-label="分拣队列与剧组角色">
      <div className="identity-sidebar-section">
        <div className="identity-sidebar-heading">
          <span>分拣队列</span>
        </div>
        <nav className="identity-queue-list" aria-label="整理状态筛选">
          {queues.filter((q) => q.show).map((q) => {
            const active = selectedRoleName === null && statusTab === q.key;
            return (
              <button
                key={q.key}
                type="button"
                className={`identity-queue-item${active ? " is-active" : ""}`}
                aria-current={active ? "page" : undefined}
                onClick={() => onSelectQueue(q.key)}
              >
                <span>{q.label}</span>
                <small>{q.count}</small>
              </button>
            );
          })}
        </nav>
      </div>

      <div className="identity-sidebar-section identity-cast-section" aria-label="演员相册">
        <div className="identity-sidebar-heading">
          <span>剧组角色</span>
          <button
            type="button"
            className="identity-sidebar-add"
            onClick={() => setAdding((v) => !v)}
          >
            {adding ? "取消" : "+ 添加"}
          </button>
        </div>

        {adding ? (
          <form
            className="cast-sidebar-add-form"
            onSubmit={(event) => {
              event.preventDefault();
              void submitNewRole();
            }}
          >
            <input
              type="text"
              value={newRoleName}
              onChange={(event) => setNewRoleName(event.target.value)}
              placeholder="剧本角色名（如：许长安）"
              aria-label="剧本角色名"
              autoFocus
            />
            <input
              type="text"
              value={newActorName}
              onChange={(event) => setNewActorName(event.target.value)}
              placeholder="演员姓名（选填）"
              aria-label="演员姓名"
            />
            <button type="submit" disabled={album.busy || !newRoleName.trim()}>保存角色</button>
          </form>
        ) : null}

        {unifiedRoles.length > 0 ? (
          <div className="identity-role-list" role="list">
            {unifiedRoles.map((entry) => {
              const active = selectedRoleName?.toLowerCase() === entry.roleName.toLowerCase();
              const coverPhoto = entry.albumRole?.photos.find((p) => !album.brokenPhotoIds.has(p.photo_id));
              const photoCount = entry.albumRole?.photos.length ?? 0;
              const bust = portraitBust > 0 ? `?t=${portraitBust}` : "";
              const avatarSrc = coverPhoto
                ? album.photoUrl(coverPhoto.photo_id)
                : entry.fallbackFaceIdentityId
                  ? `${client.identityPortraitUrl(projectId, entry.fallbackFaceIdentityId)}${bust}`
                  : null;
              const subCopy = entry.actorName
                ? `${entry.actorName}${photoCount > 0 ? ` · ${photoCount} 照` : ""}`
                : photoCount > 0
                  ? `${photoCount} 张定妆照`
                  : "待传定妆照";
              return (
                <button
                  key={entry.roleName}
                  type="button"
                  role="listitem"
                  className={`identity-role-item${active ? " is-active" : ""}`}
                  aria-current={active ? "page" : undefined}
                  onClick={() => onSelectRole(entry.roleName)}
                >
                  <span className="identity-role-avatar">
                    {avatarSrc ? (
                      <img
                        src={avatarSrc}
                        alt={entry.roleName}
                        loading="lazy"
                        onError={() => {
                          if (coverPhoto) album.markPhotoBroken(coverPhoto.photo_id);
                        }}
                      />
                    ) : (
                      <span>{entry.roleName.slice(0, 1)}</span>
                    )}
                  </span>
                  <span className="identity-role-copy">
                    <strong>{entry.roleName}</strong>
                    <small>{subCopy}</small>
                  </span>
                  <span className="identity-role-count" title={`已关联 ${entry.takeCount} 个 Take`}>
                    {entry.takeCount > 0 ? `${entry.takeCount}` : "—"}
                  </span>
                </button>
              );
            })}
          </div>
        ) : (
          <p className="identity-sidebar-empty">暂无剧组角色，点右上角「+ 添加」或从下方剧本导入。</p>
        )}
      </div>

      {unaddedScriptChars.length > 0 ? (
        <div className="identity-sidebar-section" aria-label="剧本角色快速建档">
          <div className="identity-sidebar-heading">
            <span>剧本未建档</span>
            {unaddedScriptChars.length > 1 ? (
              <button
                type="button"
                className="identity-sidebar-add"
                disabled={album.busy}
                onClick={() => void album.importScriptRoles(unaddedScriptChars.slice(0, 12))}
              >
                全部导入 ({Math.min(12, unaddedScriptChars.length)})
              </button>
            ) : null}
          </div>
          <div className="cast-sidebar-script-chips">
            {unaddedScriptChars.slice(0, 12).map((name) => (
              <button
                key={name}
                type="button"
                className="secondary"
                disabled={album.busy}
                onClick={() => void album.importScriptRoles([name])}
              >
                + {name}
              </button>
            ))}
          </div>
        </div>
      ) : null}
    </aside>
  );
}

export function CastRoleHeader({
  entry,
  album,
  onRoleDeleted,
}: {
  entry: UnifiedCastRoleEntry;
  album: CastAlbumController;
  onRoleDeleted: () => void;
}) {
  const photos = entry.albumRole?.photos ?? [];

  function handleFileChange(event: ChangeEvent<HTMLInputElement>): void {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    void album.uploadPhoto(entry.roleName, entry.actorName, file);
  }

  return (
    <section className="cast-role-banner" aria-label={`${entry.roleName} 演员档案`}>
      <div className="cast-role-banner-top">
        <div className="cast-role-banner-copy">
          <h3>{entry.roleName}</h3>
          {entry.actorName ? <span className="cast-role-banner-actor">{entry.actorName}</span> : null}
          <small>{photos.length} 张参考照 · 已关联 {entry.linkedIdentities.length} 组线索 · {entry.takeCount} 个 Take</small>
        </div>
        <div className="cast-role-banner-actions">
          <button
            type="button"
            className="secondary"
            disabled={album.busy || album.totalPhotos === 0}
            onClick={() => void album.matchAlbum()}
          >
            按相册匹配镜头
          </button>
          {entry.albumRole ? (
            <button
              type="button"
              className="secondary cast-role-delete-btn"
              disabled={album.busy}
              onClick={() => {
                void album.deleteRole(entry.albumRole!.role_id).then((deleted) => {
                  if (deleted) onRoleDeleted();
                });
              }}
            >
              删除档案
            </button>
          ) : null}
        </div>
      </div>

      <div className="cast-album-photos">
        {photos.slice(0, 8).map((photo) => (
          <div key={photo.photo_id} className="cast-album-photo-item">
            {album.brokenPhotoIds.has(photo.photo_id) ? (
              <span className="cast-album-photo-missing" title="旧参考照文件已失效，点右上角 × 删除后重新导入">失效</span>
            ) : (
              <img
                src={album.photoUrl(photo.photo_id)}
                alt={`${entry.roleName} 参考照`}
                loading="lazy"
                onError={() => album.markPhotoBroken(photo.photo_id)}
              />
            )}
            <span
              className={`cast-album-embed-dot is-${photo.embedding_status === "ready" ? "ready" : "pending"}`}
              title={photo.embedding_status === "ready" ? "已建人脸特征" : "仅参考"}
            />
            <button
              type="button"
              className="cast-album-photo-del"
              disabled={album.busy}
              onClick={() => void album.deletePhoto(photo.photo_id)}
              aria-label="删除参考照"
            >
              ×
            </button>
          </div>
        ))}
        <label className="cast-album-upload-btn" title="导入定妆照或剧照">
          <input
            type="file"
            accept="image/jpeg,image/png,image/webp"
            disabled={album.busy}
            onChange={handleFileChange}
          />
          <span>+ 定妆照</span>
        </label>
      </div>
    </section>
  );
}
