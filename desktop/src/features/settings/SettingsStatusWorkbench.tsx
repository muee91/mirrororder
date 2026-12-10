import { getVersion } from "@tauri-apps/api/app";
import { version as frontendVersion } from "../../../package.json";
import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useMemo, useState } from "react";
import { DesktopClient, type DesktopStatusPayload, type FrontendSettings } from "../../api/desktop";
import { HostConnection, type HostProcessStatus, errorMessage } from "../../api/host";
import { PlatformClient, type PlatformInfo } from "../../api/platform";
import { AssistantModelsPanel } from "../assistant/AssistantModelsPanel";
import { CurrentOperatorControl } from "../../components/CurrentOperatorControl";
import { StudioIcon, type StudioIconName } from "../../components/StudioIcons";
import { useShowRoughCutPreference } from "../../app/desktopPreferences";
import { CollaborationPanel } from "./CollaborationPanel";
import { DesktopAppearanceControl } from "./DesktopAppearanceControl";
import { LocalRuntimePanel } from "./LocalRuntimePanel";
import { StorageCachePanel } from "./StorageCachePanel";
import "./settings-preferences.css";

declare const __MIRRORORDER_FRONTEND_REVISION__: string;

export const SETTINGS_REFRESH_EVENT = "mirrororder:settings-refresh";

interface Props { baseUrl: string; projectId?: string }
type EpisodeMode = "first" | "all" | "number";
type SettingsCategory = "general" | "assistant" | "local" | "storage" | "team" | "diagnostics";

const SETTINGS_CATEGORIES: Array<{
  id: SettingsCategory;
  label: string;
  description: string;
  icon: StudioIconName;
}> = [
  { id: "general", label: "通用", description: "外观主题、本机操作者署名与界面偏好，仅影响当前设备。", icon: "tools" },
  { id: "assistant", label: "小镜 AI 能力", description: "查看与配置对话、画面理解、语义检索模型及外部 MCP 接入。", icon: "sparkle" },
  { id: "local", label: "本地 AI 与身份识别", description: "管理本机多模态模型、人脸与声纹识别引擎及本地缓存占用。", icon: "identity" },
  { id: "storage", label: "存储与缓存", description: "查看各项目权威事实与可重建缓存占用，安全释放 GB 级同步音频缓存。", icon: "folder" },
  { id: "team", label: "团队审阅", description: "控制局域网网页审阅端的默认外观、刷新频率与协作成员权限。", icon: "team" },
  { id: "diagnostics", label: "高级诊断", description: "查看本机工作区路径、Python/媒体环境与运行诊断摘要。", icon: "activity" },
];

function availabilityLabel(value: boolean): string { return value ? "可用" : "缺失"; }
function pollInterval(value: string): FrontendSettings["poll_interval_ms"] {
  const parsed = Number(value);
  return parsed === 1000 || parsed === 5000 || parsed === 10000 ? parsed : 2500;
}
function sameSettings(left: FrontendSettings | null, right: FrontendSettings | null): boolean {
  return Boolean(left && right && JSON.stringify(left) === JSON.stringify(right));
}
function episodeMode(value: FrontendSettings["default_episode"]): EpisodeMode {
  return typeof value === "number" ? "number" : value;
}
function validEpisodeNumber(value: string): number | null {
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed >= 1 && parsed <= 9999 ? parsed : null;
}

export function SettingsStatusWorkbench({ baseUrl, projectId }: Props) {
  const desktop = useMemo(() => new DesktopClient(baseUrl), [baseUrl]);
  const host = useMemo(() => new HostConnection(baseUrl), [baseUrl]);
  const platform = useMemo(() => new PlatformClient(), []);
  const [status, setStatus] = useState<DesktopStatusPayload | null>(null);
  const [settings, setSettings] = useState<FrontendSettings | null>(null);
  const [savedSettings, setSavedSettings] = useState<FrontendSettings | null>(null);
  const [episodeInput, setEpisodeInput] = useState("1");
  const [platformInfo, setPlatformInfo] = useState<PlatformInfo | null>(null);
  const [hostProcess, setHostProcess] = useState<HostProcessStatus | null>(null);
  const [error, setError] = useState("");
  const [diagnosticMessage, setDiagnosticMessage] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [showRoughCut, setShowRoughCut] = useShowRoughCutPreference();
  const [activeCategory, setActiveCategory] = useState<SettingsCategory>("general");

  function patchSettings(patch: Partial<FrontendSettings>): void {
    if (saving) return;
    setSettings((current) => current ? { ...current, ...patch } : current);
  }

  function syncEpisodeInput(next: FrontendSettings): void {
    if (typeof next.default_episode === "number") setEpisodeInput(String(next.default_episode));
  }

  function changeEpisodeMode(mode: EpisodeMode): void {
    if (!settings || saving) return;
    if (mode === "number") {
      const nextEpisode = validEpisodeNumber(episodeInput) ?? (typeof settings.default_episode === "number" ? settings.default_episode : 1);
      setEpisodeInput(String(nextEpisode));
      patchSettings({ default_episode: nextEpisode });
      return;
    }
    patchSettings({ default_episode: mode });
  }

  function changeEpisodeNumber(value: string): void {
    setEpisodeInput(value);
    const nextEpisode = validEpisodeNumber(value);
    if (nextEpisode !== null) patchSettings({ default_episode: nextEpisode });
  }

  function restoreEpisodeNumber(): void {
    if (settings && typeof settings.default_episode === "number" && validEpisodeNumber(episodeInput) === null) {
      setEpisodeInput(String(settings.default_episode));
    }
  }

  async function readDeviceStatus(): Promise<void> {
    const next = await desktop.status();
    setStatus(next);
    if (isTauri()) {
      const [nextPlatform, nextHost] = await Promise.all([platform.info(), host.managedStatus().catch(() => null)]);
      setPlatformInfo(nextPlatform);
      setHostProcess(nextHost);
    }
  }

  async function loadInitial(): Promise<void> {
    setRefreshing(true);
    setError("");
    try {
      const [, nextSettings] = await Promise.all([readDeviceStatus(), desktop.frontendSettings()]);
      setSettings(nextSettings);
      setSavedSettings(nextSettings);
      syncEpisodeInput(nextSettings);
    } catch (nextError) {
      setError(errorMessage(nextError));
    } finally {
      setRefreshing(false);
    }
  }

  async function refreshStatus(): Promise<void> {
    if (refreshing || saving) return;
    setRefreshing(true);
    setError("");
    globalThis.dispatchEvent(new Event(SETTINGS_REFRESH_EVENT));
    try {
      await readDeviceStatus();
    } catch (nextError) {
      setError(errorMessage(nextError));
    } finally {
      setRefreshing(false);
    }
  }

  useEffect(() => { void loadInitial(); }, [desktop, host, platform]);

  async function saveSettings(): Promise<void> {
    if (!settings || saving || sameSettings(settings, savedSettings)) return;
    setSaving(true);
    setError("");
    try {
      const saved = await desktop.saveFrontendSettings(settings);
      setSettings(saved);
      setSavedSettings(saved);
      syncEpisodeInput(saved);
    } catch (nextError) {
      setError(errorMessage(nextError));
    } finally {
      setSaving(false);
    }
  }

  async function copyDiagnostics() {
    const app = isTauri() ? await getVersion().catch(() => "读取失败") : "浏览器";
    const tasks = projectId ? await desktop.projectTasks(projectId).catch(() => null) : null;
    const current = tasks?.find((task) => ["queued", "running"].includes(task.status))
      ?? tasks?.find((task) => ["failed", "interrupted"].includes(task.status));
    const revision = typeof __MIRRORORDER_FRONTEND_REVISION__ === "string" ? __MIRRORORDER_FRONTEND_REVISION__ : "";
    const lines = [
      `采集时间 ${new Date().toISOString()}`,
      `App ${app}`,
      `前端 ${frontendVersion} · ${revision || "无构建标识"}`,
      `Host ${status?.environment.host_contract_version || "无版本标识"} · ${status?.environment.platform || "未读取"}`,
      `Core ${status?.environment.core_version || "未读取"} · ${status?.environment.core_build_revision || "无构建标识"}`,
      `工作区 ${status?.workspace.name || "未读取"} · ${status?.workspace.workspace_id || ""}`,
      projectId ? `项目 ${projectId}` : "当前未选项目",
      current ? `任务 ${current.task_id} · ${current.type} · ${current.stage} · ${current.status}` : tasks ? "没有进行中或失败的任务" : "任务状态未读取",
      current?.completed_at && `任务结束时间 ${current.completed_at}`,
    ].filter(Boolean);
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      setDiagnosticMessage("已复制诊断摘要。");
    } catch {
      setDiagnosticMessage(lines.join("\n"));
    }
  }

  const settingsDirty = Boolean(settings && savedSettings && !sameSettings(settings, savedSettings));
  const requiredModules = status?.environment.python_modules.filter((item) => item.required) ?? [];
  const optionalModules = status?.environment.python_modules.filter((item) => !item.required) ?? [];
  const activeMeta = SETTINGS_CATEGORIES.find((item) => item.id === activeCategory) ?? SETTINGS_CATEGORIES[0];

  return (
    <section className="phase3-workbench settings-status-workbench">
      <div className="settings-split-layout">
        <aside className="settings-category-sidebar" aria-label="设置分类">
          <header className="settings-sidebar-heading">
            <h2>设备设置</h2>
            <span>仅当前设备</span>
          </header>
          <nav className="settings-category-nav" role="tablist" aria-orientation="vertical">
            {SETTINGS_CATEGORIES.map((item) => {
              const selected = activeCategory === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  role="tab"
                  aria-selected={selected}
                  className={`settings-category-item${selected ? " is-active" : ""}`}
                  onClick={() => setActiveCategory(item.id)}
                >
                  <StudioIcon name={item.icon} size={15} />
                  <span>{item.label}</span>
                </button>
              );
            })}
          </nav>
          <div className="settings-sidebar-footer">
            <button
              type="button"
              className={`secondary settings-refresh-button ${refreshing ? "is-refreshing" : ""}`}
              disabled={refreshing || saving}
              aria-busy={refreshing}
              onClick={() => void refreshStatus()}
            >
              <span className="settings-refresh-icon" aria-hidden="true"><StudioIcon name="refresh" size={13} /></span>
              <span>刷新状态</span>
            </button>
          </div>
        </aside>

        <div className="settings-detail-stage" role="tabpanel" aria-label={activeMeta.label}>
          <div className="settings-preference-stack">
            <header className="production-heading settings-heading settings-detail-heading">
              <div className="settings-detail-heading-copy">
                <h3>{activeMeta.label}</h3>
                <p>{activeMeta.description}</p>
              </div>
              {error ? <span className="production-state is-error" role="alert">{error}</span> : null}
            </header>

            {activeCategory === "general" ? (
              <section className="settings-preference-section" aria-labelledby="settings-general-title">
                <span id="settings-general-title" className="settings-sr-only">通用设置</span>
                <div className="settings-preference-surface settings-general-card">
                  <DesktopAppearanceControl />
                  <div className="settings-preference-row">
                    <div className="settings-preference-copy">
                      <strong>本机操作者</strong>
                      <span>用于场记、审阅结论和机位修改的署名</span>
                    </div>
                    <CurrentOperatorControl />
                  </div>
                  <label className="settings-optional-toggle">
                    <input type="checkbox" checked={showRoughCut} onChange={(event) => setShowRoughCut(event.target.checked)} />
                    <span className="settings-optional-toggle-copy">
                      <strong>显示内置粗剪顺片</strong>
                      <small>在审阅顶栏显示「粗剪组接」（偏实验性偏好，默认隐藏）。</small>
                    </span>
                  </label>
                </div>
              </section>
            ) : null}

            {activeCategory === "assistant" ? (
              <section className="settings-preference-section" aria-labelledby="settings-assistant-title">
                <span id="settings-assistant-title" className="settings-sr-only">小镜 AI 能力</span>
                <AssistantModelsPanel baseUrl={baseUrl} />
              </section>
            ) : null}

            {activeCategory === "local" ? (
              <div className="settings-local-section" aria-label="本地 AI 与身份识别">
                <LocalRuntimePanel baseUrl={baseUrl} />
              </div>
            ) : null}

            {activeCategory === "storage" ? (
              <section className="settings-preference-section" aria-labelledby="settings-storage-title">
                <span id="settings-storage-title" className="settings-sr-only">存储与缓存</span>
                <StorageCachePanel baseUrl={baseUrl} />
              </section>
            ) : null}

            {activeCategory === "team" ? (
              <section className="settings-preference-section settings-team-section" aria-labelledby="settings-team-title">
                <span id="settings-team-title" className="settings-sr-only">团队审阅</span>
                <div className="settings-team-grid">
                  <div className="production-panel status-card frontend-settings-card">
                    <div className="parse-heading">
                      <div>
                        <h3>审阅界面</h3>
                        <p className="production-note">这些选项仅控制局域网网页审阅端，不改变本机场记画布与工程数据。</p>
                      </div>
                      <button type="button" disabled={saving || !settings || !settingsDirty} onClick={() => void saveSettings()}>{saving ? "保存中…" : "保存"}</button>
                    </div>
                    {settings ? (
                      <>
                        <div className="settings-form-grid">
                          <label className="production-field"><span>Web 外观</span><select value={settings.theme} disabled={saving} onChange={(event) => patchSettings({ theme: event.target.value as FrontendSettings["theme"] })}><option value="system">跟随系统</option><option value="light">浅色</option><option value="dark">深色</option></select></label>
                          <label className="production-field"><span>界面密度</span><select value={settings.density} disabled={saving} onChange={(event) => patchSettings({ density: event.target.value as FrontendSettings["density"] })}><option value="comfortable">舒适</option><option value="compact">紧凑</option></select></label>
                          <label className="production-field"><span>默认视图</span><select value={settings.default_mode} disabled={saving} onChange={(event) => patchSettings({ default_mode: event.target.value as FrontendSettings["default_mode"] })}><option value="script">剧本</option><option value="unassigned">待归集</option></select></label>
                          <label className="production-field"><span>默认集数</span><select value={episodeMode(settings.default_episode)} disabled={saving} onChange={(event) => changeEpisodeMode(event.target.value as EpisodeMode)}><option value="first">首集</option><option value="all">全部</option><option value="number">指定集数</option></select></label>
                          {typeof settings.default_episode === "number" ? <label className="production-field"><span>指定集数</span><input type="number" min={1} max={9999} inputMode="numeric" value={episodeInput} disabled={saving} onChange={(event) => changeEpisodeNumber(event.target.value)} onBlur={restoreEpisodeNumber} /></label> : null}
                          <label className="settings-check"><input type="checkbox" checked={settings.update_sound} disabled={saving} onChange={(event) => patchSettings({ update_sound: event.target.checked })} /><span>更新提示音</span></label>
                          <label className="settings-check"><input type="checkbox" checked={settings.show_unknown_count} disabled={saving} onChange={(event) => patchSettings({ show_unknown_count: event.target.checked })} /><span>显示未归类数量</span></label>
                        </div>
                        <details className="team-web-advanced">
                          <summary>高级</summary>
                          <label className="production-field"><span>自动刷新频率</span><select value={settings.poll_interval_ms} disabled={saving} onChange={(event) => patchSettings({ poll_interval_ms: pollInterval(event.target.value) })}><option value={1000}>1 秒</option><option value={2500}>2.5 秒</option><option value={5000}>5 秒</option><option value={10000}>10 秒</option></select></label>
                        </details>
                      </>
                    ) : <p className="empty-copy">尚未读取团队审阅偏好。</p>}
                  </div>
                  <CollaborationPanel baseUrl={baseUrl} />
                </div>
              </section>
            ) : null}

            {activeCategory === "diagnostics" ? (
              <details className="settings-advanced-diagnostics" open>
                <summary>
                  <div>
                    <strong>运行环境与诊断摘要</strong>
                    <span>{status ? `${status.environment.platform} · Python ${status.environment.python.version}` : "尚未读取"}</span>
                  </div>
                </summary>
                <div className="settings-diagnostics-toolbar">
                  <p className="production-note settings-diagnostics-note">后台任务、下载进度与失败恢复统一在“状态中心”查看。</p>
                  <button type="button" className="secondary" onClick={() => void copyDiagnostics()}>复制运行诊断</button>
                </div>
                {diagnosticMessage ? <p className="settings-diagnostic-result" role="status">{diagnosticMessage}</p> : null}
                <div className="settings-diagnostics-grid">
                  <div className="production-panel status-card">
                    <p className="eyebrow">工作区 / Python</p><h3>{status?.workspace.name || "工作区"}</h3>
                    <dl className="status-facts"><div><dt>路径</dt><dd>{status?.workspace.path || "-"}</dd></div><div><dt>项目</dt><dd>{status?.workspace.projects ?? "-"}</dd></div><div><dt>Python</dt><dd>{status ? `${status.environment.python.version} · ${status.environment.python.executable}` : "-"}</dd></div><div><dt>Host</dt><dd>{status ? `${status.environment.host} · ${status.environment.platform}` : "-"}</dd></div><div><dt>可写</dt><dd>{availabilityLabel(Boolean(status?.environment.workspaces[0]?.writable))}</dd></div></dl>
                  </div>

                  <div className="production-panel status-card">
                    <p className="eyebrow">媒体 / 分析环境</p>
                    <div className="status-capabilities">{(status?.environment.commands ?? []).map((item) => <span className={item.available ? "is-ready" : "is-missing"} key={item.name}>{item.name} · {availabilityLabel(item.available)}</span>)}<span className={status?.environment.media_directory_sync_ready ? "is-ready" : "is-missing"}>媒体同步 · {availabilityLabel(Boolean(status?.environment.media_directory_sync_ready))}</span><span className={status?.environment.identity_runtime.face ? "is-ready" : "is-missing"}>人脸 · {availabilityLabel(Boolean(status?.environment.identity_runtime.face))}</span><span className={status?.environment.identity_runtime.speaker ? "is-ready" : "is-missing"}>声纹 · {availabilityLabel(Boolean(status?.environment.identity_runtime.speaker))}</span></div>
                    <p className="production-note">必需 Python 模块：{requiredModules.map((item) => `${item.name}:${availabilityLabel(item.available)}`).join(" · ") || "-"}</p><p className="production-note">可选模块：{optionalModules.map((item) => `${item.name}:${availabilityLabel(item.available)}`).join(" · ") || "-"}</p>
                  </div>

                  <div className="production-panel status-card">
                    <p className="eyebrow">平台适配</p>
                    {isTauri() && platformInfo ? <div className="status-capabilities"><span className="is-ready">{platformInfo.os}</span><span className={platformInfo.native_dialog ? "is-ready" : "is-missing"}>文件选择</span><span className={platformInfo.reveal_path ? "is-ready" : "is-missing"}>文件定位</span><span className={platformInfo.open_path ? "is-ready" : "is-missing"}>打开路径</span><span className={platformInfo.open_url ? "is-ready" : "is-missing"}>打开链接</span><span className={platformInfo.fcp_adapter ? "is-ready" : "is-missing"}>Final Cut</span><span className={platformInfo.security_scoped_media ? "is-ready" : "is-pending"}>安全媒体访问</span><span className={platformInfo.resolve_adapter ? "is-ready" : "is-pending"}>Resolve</span><span className={platformInfo.premiere_adapter ? "is-ready" : "is-pending"}>Premiere</span></div> : <p className="empty-copy">浏览器预览不加载原生平台适配。</p>}
                    <p className="production-note">本机 Host：{hostProcess ? `${hostProcess.running ? "运行中" : "已停止"} · pid ${hostProcess.pid ?? "-"}` : "浏览器预览 / 未托管"}</p>
                  </div>

                  <div className="production-panel status-card">
                    <p className="eyebrow">当前设备</p><dl className="status-facts"><div><dt>设备</dt><dd>{status?.device_media.device_name || "-"}</dd></div><div><dt>媒体绑定</dt><dd>{status?.device_media.state_path || "-"}</dd></div><div><dt>多机位引擎</dt><dd>{availabilityLabel(Boolean(status?.environment.multicam_engine.available))}</dd></div><div><dt>引擎来源</dt><dd>{String(status?.environment.multicam_engine.origin ?? "-")}</dd></div></dl><p className="production-note">模型连接密钥保存在设备 secret store；此页面不读取或回显密钥。</p>
                  </div>
                </div>
              </details>
            ) : null}
          </div>
        </div>
      </div>
    </section>
  );
}
