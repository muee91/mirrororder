import { useEffect, useMemo, useState } from "react";
import { DesktopClient, type DesktopStorageSummaryPayload } from "../../api/desktop";
import { errorMessage } from "../../api/host";
import { StudioIcon } from "../../components/StudioIcons";

interface Props { baseUrl: string }

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "0 MB";
  if (value >= 1024 * 1024 * 1024) {
    return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }
  if (value >= 1024 * 1024) {
    return `${(value / (1024 * 1024)).toFixed(1)} MB`;
  }
  return `${Math.max(1, Math.round(value / 1024))} KB`;
}

export function StorageCachePanel({ baseUrl }: Props) {
  const client = useMemo(() => new DesktopClient(baseUrl), [baseUrl]);
  const [summary, setSummary] = useState<DesktopStorageSummaryPayload | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [busyProjectId, setBusyProjectId] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  async function reload(interactive = false): Promise<void> {
    if (interactive && (refreshing || Boolean(busyProjectId))) return;
    if (interactive) setRefreshing(true);
    setError("");
    try {
      setSummary(await client.storageSummary());
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      if (interactive) setRefreshing(false);
    }
  }

  useEffect(() => {
    void reload();
    const onGlobalRefresh = () => { void reload(true); };
    globalThis.addEventListener("mirrororder:settings-refresh", onGlobalRefresh);
    return () => globalThis.removeEventListener("mirrororder:settings-refresh", onGlobalRefresh);
  }, [client]);

  async function purgeProject(projectId: string, projectName: string): Promise<void> {
    if (busyProjectId || refreshing) return;
    setBusyProjectId(projectId);
    setError("");
    setNotice("");
    try {
      const result = await client.purgeProjectCache(projectId);
      setNotice(`已释放「${projectName}」${formatBytes(result.reclaimed_bytes)} 同步音频缓存，已同步母版与时间线已保留。`);
      setSummary(await client.storageSummary());
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusyProjectId("");
    }
  }

  const sharedModelBytes = summary
    ? summary.device_assets.models_bytes + summary.device_assets.speech_bytes + summary.device_assets.runtime_bytes
    : 0;
  const deviceCacheBytes = summary
    ? summary.device_assets.frames_bytes + summary.device_assets.identity_frames_bytes + summary.device_assets.resolve_deliveries_bytes
    : 0;

  return (
    <div className="storage-cache-panel">
      <div className="production-panel status-card storage-cache-overview">
        <div className="parse-heading">
          <div>
            <h3>本机存储与可重建缓存</h3>
            <p className="production-note">清理同步音频缓存仅移除可重建的 `.f32` / `.npz` 音频提取缓存，保留已同步母版、时间线与剪辑工程。</p>
          </div>
          <button
            type="button"
            className={`secondary settings-refresh-button ${refreshing ? "is-refreshing" : ""}`}
            disabled={refreshing || Boolean(busyProjectId)}
            aria-busy={refreshing}
            onClick={() => void reload(true)}
          >
            <span className="settings-refresh-icon" aria-hidden="true"><StudioIcon name="refresh" size={13} /></span>
            <span>刷新统计</span>
          </button>
        </div>

        {error ? <p className="production-state is-error" role="alert">{error}</p> : null}
        {notice ? <p className="settings-diagnostic-result" role="status">{notice}</p> : null}

        <div className="storage-cache-cards">
          <div className="storage-cache-stat">
            <span>共享模型与运行时</span>
            <strong>{summary ? formatBytes(sharedModelBytes) : "读取中…"}</strong>
            <small>跨项目复用（models / speech / runtime）</small>
          </div>
          <div className="storage-cache-stat">
            <span>本机抽帧与交付缓存</span>
            <strong>{summary ? formatBytes(deviceCacheBytes) : "读取中…"}</strong>
            <small>frames / identity-frames / resolve-deliveries</small>
          </div>
          <div className="storage-cache-stat is-reclaimable">
            <span>可释放同步音频缓存</span>
            <strong>{summary ? formatBytes(summary.reclaimable_sync_cache_bytes) : "读取中…"}</strong>
            <small>同步交付后可安全释放，重跑同步自动重建</small>
          </div>
        </div>
      </div>

      <div className="production-panel status-card storage-cache-projects">
        <div className="parse-heading">
          <div>
            <h3>各项目占用明细</h3>
            <p className="production-note">权威事实（几十 MB 级）可随 `.mirrorproj` 跨电脑迁移；同步音频缓存留在本机，可按剧清理。</p>
          </div>
        </div>
        {summary && summary.projects.length > 0 ? (
          <div className="storage-cache-project-list">
            {summary.projects.map((item) => {
              const purging = busyProjectId === item.project_id;
              return (
                <div className="storage-cache-project-row" key={item.project_id}>
                  <div className="storage-cache-project-info">
                    <strong>{item.name}</strong>
                    <small>
                      权威事实 {formatBytes(item.authoritative_bytes)} · 同步音频缓存 {formatBytes(item.sync_audio_cache_bytes)} · 转写缓存 {formatBytes(item.transcript_cache_bytes)}
                    </small>
                  </div>
                  <button
                    type="button"
                    className="secondary"
                    disabled={item.sync_audio_cache_bytes <= 0 || item.has_active_task || Boolean(busyProjectId) || refreshing}
                    onClick={() => void purgeProject(item.project_id, item.name)}
                  >
                    {purging ? "清理中…" : item.has_active_task ? "任务运行中" : "清理同步缓存"}
                  </button>
                </div>
              );
            })}
          </div>
        ) : (
          <p className="empty-copy">{summary ? "当前工作区暂无项目。" : "正在统计项目存储占用…"}</p>
        )}
      </div>
    </div>
  );
}
