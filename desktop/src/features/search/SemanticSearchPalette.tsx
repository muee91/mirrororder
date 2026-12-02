import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { errorMessage } from "../../api/host";
import { SemanticSearchClient, type SemanticSearchPayload, type SemanticSearchResult } from "../../api/semantic";
import { ProjectTaskClient, canCancelTask, type ProjectTaskRecord } from "../../api/tasks";
import { canOpenEvidence } from "../production/evidenceLocation";
import { StudioIcon } from "../../components/StudioIcons";
import "./semantic-search.css";

interface Props {
  baseUrl: string;
  active?: boolean;
  projectId: string;
  onOpenEvidence: (result: SemanticSearchResult) => void;
  onFocusTake?: (groupId: string, clipId?: string | null) => void;
  onFilterTakes?: (query: string) => void;
  onTaskSubmitted?: () => void;
}

type SourceFilter = "all" | "visual" | "speech" | "slate";

interface GroupedSearchHit {
  key: string;
  primary: SemanticSearchResult;
  hits: SemanticSearchResult[];
}

const SOURCE_LABELS: Record<string, string> = {
  visual: "画面",
  speech: "对白",
  slate: "场记",
  file: "文件名",
};
const SEARCH_HINT = "输入一句台词（搜涉及的 Take）、原片文件名、场记或画面关键词。";

function resultMasterTc(result: SemanticSearchResult): string {
  return typeof result.metadata?.master_tc === "string" ? result.metadata.master_tc.trim() : "";
}

function resultTitle(result: SemanticSearchResult): string {
  const fileName = typeof result.metadata?.file_name === "string" ? result.metadata.file_name.trim() : "";
  const takeIndex = typeof result.metadata?.take_index === "number" && result.metadata.take_index > 0 ? result.metadata.take_index : 0;
  const cameras = Array.isArray(result.metadata?.cameras)
    ? result.metadata.cameras.filter((c): c is string => typeof c === "string" && Boolean(c)).join("/")
    : "";
  if (result.group_id && takeIndex > 0) {
    return fileName ? `Take ${takeIndex}${cameras ? ` (${cameras})` : ""} · ${fileName}` : `Take ${takeIndex}${cameras ? ` (${cameras})` : ""}`;
  }
  if (fileName) return fileName;
  if (result.group_id) return `Take ${result.group_id}`;
  return "独立场记素材";
}

function groupResultsByTake(results: SemanticSearchResult[]): GroupedSearchHit[] {
  const groups: GroupedSearchHit[] = [];
  const byGroup = new Map<string, GroupedSearchHit>();
  for (const item of results) {
    if (!item.group_id) {
      groups.push({ key: item.document_id, primary: item, hits: [item] });
      continue;
    }
    const existing = byGroup.get(item.group_id);
    if (existing) {
      existing.hits.push(item);
    } else {
      const entry: GroupedSearchHit = { key: `group:${item.group_id}`, primary: item, hits: [item] };
      byGroup.set(item.group_id, entry);
      groups.push(entry);
    }
  }
  return groups;
}

export function SemanticSearchPalette({
  baseUrl,
  projectId,
  active = true,
  onOpenEvidence,
  onFocusTake,
  onFilterTakes,
  onTaskSubmitted,
}: Props) {
  const client = useMemo(() => new SemanticSearchClient(baseUrl), [baseUrl]);
  const taskClient = useMemo(() => new ProjectTaskClient(baseUrl), [baseUrl]);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [source, setSource] = useState<SourceFilter>("all");
  const [groupByTake, setGroupByTake] = useState(true);
  const [payload, setPayload] = useState<SemanticSearchPayload | null>(null);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [copiedId, setCopiedId] = useState("");
  const [copiedTcId, setCopiedTcId] = useState("");
  const [message, setMessage] = useState(SEARCH_HINT);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [transcribeTask, setTranscribeTask] = useState<ProjectTaskRecord | null>(null);
  const [transcribeBusy, setTranscribeBusy] = useState(false);
  const [transcribeError, setTranscribeError] = useState("");
  const pending = useRef<AbortController | null>(null);
  const submittedQuery = useRef("");

  const rawResults = payload?.results ?? [];
  const groupedResults = useMemo(() => groupResultsByTake(rawResults), [rawResults]);
  const displayEntries = useMemo<GroupedSearchHit[]>(
    () => (groupByTake ? groupedResults : rawResults.map((item) => ({ key: item.document_id, primary: item, hits: [item] }))),
    [groupByTake, groupedResults, rawResults],
  );
  const activeEntry = displayEntries[Math.min(selectedIndex, Math.max(0, displayEntries.length - 1))] ?? null;
  const activeResult = activeEntry?.primary ?? null;
  const matchedTakeCount = useMemo(
    () => new Set(rawResults.map((item) => item.group_id).filter(Boolean)).size,
    [rawResults],
  );
  const speechGroups = typeof payload?.summary?.speech_groups === "number" ? payload.summary.speech_groups : undefined;
  const totalGroups = typeof payload?.summary?.total_groups === "number" ? payload.summary.total_groups : undefined;
  const transcribeActive = Boolean(transcribeTask && canCancelTask(transcribeTask));
  const needsSpeechIndex = Boolean(
    transcribeActive
    || (speechGroups !== undefined && totalGroups !== undefined && totalGroups > 0 && speechGroups < totalGroups)
    || (source === "speech" && !rawResults.length)
    || (payload !== null && (payload.summary.sources?.speech ?? 0) === 0),
  );

  useEffect(() => {
    if (!active) return;
    function onKeyDown(event: globalThis.KeyboardEvent): void {
      if (event.isComposing) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setOpen(true);
        inputRef.current?.focus();
      }
    }
    globalThis.addEventListener("keydown", onKeyDown);
    return () => globalThis.removeEventListener("keydown", onKeyDown);
  }, [active]);

  useLayoutEffect(() => {
    if (active && open) inputRef.current?.focus();
  }, [active, open]);

  useEffect(() => {
    if (!active || !open) return;
    let cancelled = false;
    let timer: ReturnType<typeof globalThis.setTimeout> | null = null;
    const poll = () => {
      void taskClient.list(projectId).then((tasks) => {
        if (cancelled) return;
        const latest = tasks.find((task) => task.type === "transcribe") ?? null;
        setTranscribeTask(latest);
        if (latest && canCancelTask(latest)) {
          timer = globalThis.setTimeout(poll, 2500);
        }
      }).catch(() => undefined);
    };
    poll();
    return () => {
      cancelled = true;
      if (timer !== null) globalThis.clearTimeout(timer);
    };
  }, [active, open, projectId, taskClient]);

  function clearResults(): void {
    pending.current?.abort();
    pending.current = null;
    submittedQuery.current = "";
    setPayload(null);
    setBusy(false);
    setFailed(false);
    setCopiedId("");
    setMessage(SEARCH_HINT);
  }

  useEffect(() => {
    clearResults();
    setTranscribeTask(null);
    setTranscribeError("");
    return () => pending.current?.abort();
  }, [client, projectId]);

  function show(): void {
    setOpen(true);
    inputRef.current?.focus();
  }

  async function startProjectTranscribe(): Promise<void> {
    if (transcribeBusy || transcribeActive) return;
    setTranscribeBusy(true);
    setTranscribeError("");
    try {
      const created = await taskClient.submit(projectId, {
        type: "transcribe",
        targets: { scope: "project_takes" },
        idempotencyKey: `desktop:transcribe-takes:${Date.now()}`,
        actor: "desktop",
      });
      setTranscribeTask(created);
      onTaskSubmitted?.();
    } catch (error) {
      setTranscribeError(errorMessage(error));
    } finally {
      setTranscribeBusy(false);
    }
  }

  async function stopProjectTranscribe(): Promise<void> {
    if (!transcribeTask || !canCancelTask(transcribeTask) || transcribeBusy) return;
    setTranscribeBusy(true);
    setTranscribeError("");
    try {
      const updated = await taskClient.cancel(projectId, transcribeTask.task_id);
      setTranscribeTask(updated);
    } catch (error) {
      setTranscribeError(errorMessage(error));
    } finally {
      setTranscribeBusy(false);
    }
  }

  async function search(semantic = false, filter = source): Promise<void> {
    const text = query.trim();
    if (!text) return;
    pending.current?.abort();
    const request = new AbortController();
    pending.current = request;
    submittedQuery.current = text;
    setBusy(true);
    setFailed(false);
    setPayload(null);
    setMessage("正在查找项目素材…");
    try {
      const options = {
        limit: 40,
        sources: filter === "all" ? undefined : [filter],
        signal: request.signal,
      };
      const next = await (semantic ? client.searchCompute(projectId, text, options) : client.search(projectId, text, options));
      if (request.signal.aborted) return;
      setPayload(next);
      setSelectedIndex(0);
      setCopiedId("");
      const uniqueTakes = new Set(next.results.map((item) => item.group_id).filter(Boolean)).size;
      const modeTag = next.mode === "vector" || next.mode === "hybrid" ? "（语义搜索）" : "（关键词）";
      setMessage(
        next.results.length
          ? uniqueTakes > 0
            ? `找到 ${next.results.length} 条命中 · 涉及 ${uniqueTakes} 个 Take${modeTag}`
            : `找到 ${next.results.length} 条结果${modeTag}`
          : filter === "speech"
            ? (next.summary.sources?.speech ?? 0) === 0
              ? "项目尚未生成对白转写，点击下方「后台转写对白」即可按台词筛选 Take。"
              : "已转写的对白中没有找到该台词，可缩短关键词或去掉标点重试。"
            : filter !== "all"
              ? `在${SOURCE_LABELS[filter]}中没有找到结果，可切换到「全部」。`
              : next.summary.documents === 0
                ? "没有匹配结果。画面和对白尚未建立索引，点击下方「后台转写对白」或直接输入原片文件名。"
                : "没有找到匹配结果，试试更短的关键词。",
      );
    } catch (error) {
      if (request.signal.aborted) return;
      setFailed(true);
      setMessage(`搜索失败。 ${errorMessage(error)}`);
    } finally {
      if (!request.signal.aborted) {
        pending.current = null;
        setBusy(false);
      }
    }
  }

  function close(): void {
    if (pending.current) clearResults();
    setOpen(false);
    triggerRef.current?.focus();
  }

  function copyEvidence(result: SemanticSearchResult): void {
    const title = resultTitle(result);
    const tc = resultMasterTc(result);
    const time = tc ? `母版 TC ${tc}` : (result.source === "speech" || result.end > result.start) ? `${result.start.toFixed(2)}s` : "";
    const text = [title, time, result.snippet].filter(Boolean).join(" · ");
    void globalThis.navigator?.clipboard?.writeText?.(text).then(() => {
      setCopiedId(result.document_id);
      globalThis.setTimeout(() => setCopiedId((cur) => cur === result.document_id ? "" : cur), 1800);
    }).catch(() => undefined);
  }

  function copyMasterTc(result: SemanticSearchResult): void {
    const tc = resultMasterTc(result);
    if (!tc) return;
    void globalThis.navigator?.clipboard?.writeText?.(tc).then(() => {
      setCopiedTcId(result.document_id);
      globalThis.setTimeout(() => setCopiedTcId((cur) => cur === result.document_id ? "" : cur), 1600);
    }).catch(() => undefined);
  }

  function dialogKeys(event: ReactKeyboardEvent<HTMLElement>): void {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    const target = event.target as HTMLElement;
    if ((target === inputRef.current || target.closest(".semantic-search-result"))
      && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      const rows = [...event.currentTarget.querySelectorAll<HTMLButtonElement>(".semantic-search-result:not(:disabled)")];
      if (!rows.length) return;
      const current = rows.findIndex(row => row === target);
      const step = event.key === "ArrowDown" ? 1 : -1;
      const index = current < 0 ? (step > 0 ? 0 : rows.length - 1) : (current + step + rows.length) % rows.length;
      event.preventDefault();
      rows[index].focus();
      return;
    }
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "c" && activeResult) {
      const selectedText = globalThis.getSelection?.()?.toString() ?? "";
      const isInputSelected = target instanceof HTMLInputElement
        && target.selectionStart !== null
        && target.selectionEnd !== null
        && target.selectionEnd > target.selectionStart;
      if (!selectedText && !isInputSelected && resultMasterTc(activeResult)) {
        event.preventDefault();
        copyMasterTc(activeResult);
        return;
      }
    }
    if (event.key === "Enter" && target === inputRef.current && activeResult && canOpenEvidence(activeResult)) {
      event.preventDefault();
      close();
      onOpenEvidence(activeResult);
      return;
    }
    if (event.key !== "Tab") return;
    const controls = [...event.currentTarget.querySelectorAll<HTMLElement>("button:not(:disabled), input")];
    if (document.activeElement === (event.shiftKey ? controls[0] : controls.at(-1))) {
      event.preventDefault();
      (event.shiftKey ? controls.at(-1) : controls[0])?.focus();
    }
  }

  const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘K" : "Ctrl+K";
  const progressDone = typeof transcribeTask?.progress?.done === "number" ? transcribeTask.progress.done : null;
  const progressTotal = typeof transcribeTask?.progress?.total === "number" ? transcribeTask.progress.total : null;

  return (
    <>
      <button ref={triggerRef} type="button" className="project-search-trigger" onClick={show}>
        <StudioIcon name="search" size={13} />
        <span>搜索</span>
        <kbd>{shortcut}</kbd>
      </button>
      {active && open ? (
        <div className="semantic-search-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) close(); }}>
          <section className="semantic-search-palette" role="dialog" aria-modal="true" aria-label="搜索项目素材" onKeyDown={dialogKeys}>
            <form className="semantic-search-form" onSubmit={(event) => { event.preventDefault(); if (!busy) void search(); }}>
              <input
                ref={inputRef}
                value={query}
                onChange={(event) => { setQuery(event.target.value); clearResults(); }}
                aria-label="搜索画面、对白或场记"
                placeholder="搜一句台词筛 Take，或搜文件名、场记、画面"
                autoComplete="off"
              />
              <button type="submit" disabled={busy || !query.trim()}>{busy ? "搜索中" : "搜索"}</button>
              <button type="button" className="secondary" disabled={busy || !query.trim()} onClick={() => void search(true)}>语义搜索</button>
            </form>
            <div className="semantic-search-filters">
              {(["all", "speech", "visual", "slate"] as SourceFilter[]).map((value) => (
                <button type="button" className={source === value ? "is-active" : ""} aria-pressed={source === value} key={value} onClick={() => {
                  if (value === source) return;
                  setSource(value);
                  if (submittedQuery.current) void search(false, value);
                }}>{value === "all" ? "全部" : SOURCE_LABELS[value]}</button>
              ))}
              {matchedTakeCount > 0 ? (
                <button
                  type="button"
                  className={groupByTake ? "is-active semantic-filter-push" : "semantic-filter-push"}
                  aria-pressed={groupByTake}
                  onClick={() => { setGroupByTake((prev) => !prev); setSelectedIndex(0); }}
                >
                  按 Take 合并 ({matchedTakeCount})
                </button>
              ) : null}
              {onFilterTakes && matchedTakeCount > 0 && submittedQuery.current ? (
                <button
                  type="button"
                  className="secondary"
                  onClick={() => {
                    const q = submittedQuery.current;
                    close();
                    onFilterTakes(q);
                  }}
                >
                  在 Take 列表筛选这 {matchedTakeCount} 个 Take
                </button>
              ) : null}
            </div>
            <div className="semantic-search-status-row">
              <p className="semantic-search-message" role={failed ? "alert" : "status"}>{message}</p>
              {needsSpeechIndex ? (
                <div className="semantic-speech-action" role="status">
                  {transcribeActive ? (
                    <>
                      <span>
                        {progressDone !== null && progressTotal
                          ? `后台转写中 ${progressDone}/${progressTotal} Take（边转边可搜）`
                          : transcribeTask?.message || "后台转写对白中…"}
                      </span>
                      <button type="button" className="secondary" disabled={transcribeBusy} onClick={() => void stopProjectTranscribe()}>停止</button>
                    </>
                  ) : (
                    <>
                      <span>
                        {speechGroups !== undefined && totalGroups !== undefined && totalGroups > 0
                          ? `已索引对白 ${speechGroups}/${totalGroups} Take`
                          : "尚未建立全项目对白索引"}
                      </span>
                      <button type="button" className="secondary" disabled={transcribeBusy} onClick={() => void startProjectTranscribe()}>
                        {transcribeBusy ? "提交中…" : "后台转写对白"}
                      </button>
                    </>
                  )}
                  {transcribeError ? <span className="semantic-speech-error">{transcribeError}</span> : null}
                </div>
              ) : null}
            </div>
            <div className={`semantic-search-body${displayEntries.length ? " has-preview" : ""}`}>
              <div className="semantic-search-results">
                {displayEntries.map((entry, index) => {
                  const result = entry.primary;
                  return (
                    <button
                      type="button"
                      className={`semantic-search-result${index === selectedIndex ? " is-selected" : ""}`}
                      key={entry.key}
                      disabled={!canOpenEvidence(result)}
                      onMouseEnter={() => setSelectedIndex(index)}
                      onFocus={() => setSelectedIndex(index)}
                      onClick={() => { close(); onOpenEvidence(result); }}
                    >
                      <span className="semantic-result-source">{SOURCE_LABELS[result.source] || result.source_label || result.source}</span>
                      <span className="semantic-result-main">
                        <strong>
                          {resultTitle(result)}
                          {entry.hits.length > 1 ? <em className="semantic-hit-badge">{entry.hits.length} 处命中</em> : null}
                        </strong>
                        <small>{result.snippet || "没有可显示的片段"}</small>
                      </span>
                      <span className="semantic-result-time">
                        {resultMasterTc(result) || ((result.source === "speech" || result.end > result.start) ? `${result.start.toFixed(2)}s` : "")}
                      </span>
                    </button>
                  );
                })}
              </div>
              {activeEntry && activeResult ? (
                <aside className="semantic-search-preview" aria-label="命中证据预览">
                  <div className="semantic-preview-meta">
                    <span className="semantic-result-source">{SOURCE_LABELS[activeResult.source] || activeResult.source_label || activeResult.source}</span>
                    {resultMasterTc(activeResult) ? (
                      <button
                        type="button"
                        className="semantic-preview-tc-pill"
                        title="点击复制母版时间码，可直接粘贴到 DaVinci Resolve / Premiere / FCP 跳转"
                        onClick={() => copyMasterTc(activeResult)}
                      >
                        {copiedTcId === activeResult.document_id ? "已复制 TC" : `TC ${resultMasterTc(activeResult)}`}
                      </button>
                    ) : (activeResult.source === "speech" || activeResult.end > activeResult.start) ? (
                      <span className="semantic-preview-tc">{activeResult.start.toFixed(2)}s{activeResult.end > activeResult.start ? ` – ${activeResult.end.toFixed(2)}s` : ""}</span>
                    ) : null}
                  </div>
                  <strong className="semantic-preview-title">{resultTitle(activeResult)}</strong>
                  <p className="semantic-preview-snippet">{activeResult.snippet || "没有可显示的片段文本。"}</p>
                  {activeEntry.hits.length > 1 ? (
                    <div className="semantic-preview-more-hits" aria-label="本 Take 其他命中句">
                      <span>本 Take 共命中 {activeEntry.hits.length} 处：</span>
                      {activeEntry.hits.slice(1, 5).map((extra) => (
                        <button
                          key={extra.document_id}
                          type="button"
                          className="semantic-preview-hit-link"
                          onClick={() => { close(); onOpenEvidence(extra); }}
                        >
                          <span>{resultMasterTc(extra) || `${extra.start.toFixed(2)}s`}</span>
                          <small>{extra.snippet}</small>
                        </button>
                      ))}
                    </div>
                  ) : null}
                  <div className="semantic-preview-actions">
                    <button type="button" disabled={!canOpenEvidence(activeResult)} onClick={() => { close(); onOpenEvidence(activeResult); }}>
                      播放命中片段
                    </button>
                    {resultMasterTc(activeResult) ? (
                      <button type="button" className="secondary" onClick={() => copyMasterTc(activeResult)}>
                        {copiedTcId === activeResult.document_id ? "已复制母版 TC" : "复制母版 TC"}
                      </button>
                    ) : null}
                    {onFocusTake && activeResult.group_id ? (
                      <button type="button" className="secondary" onClick={() => { close(); onFocusTake(activeResult.group_id, activeResult.clip_id || null); }}>
                        查看 Take
                      </button>
                    ) : null}
                    <button type="button" className="secondary" onClick={() => copyEvidence(activeResult)}>
                      {copiedId === activeResult.document_id ? "已复制摘录" : "复制摘录与时间"}
                    </button>
                  </div>
                </aside>
              ) : null}
            </div>
            <footer className="semantic-search-footer">
              <span>{displayEntries.length ? "↑↓ 选择结果 · Enter 定位播放 · ⌘C 复制母版 TC" : "Enter 搜索"} · Esc 关闭</span>
              <button type="button" className="secondary" onClick={close}>关闭</button>
            </footer>
          </section>
        </div>
      ) : null}
    </>
  );
}
