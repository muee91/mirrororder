import { HostConnectionError } from "./host";
import { fetchWithTimeout } from "./requestWithTimeout";

export interface SemanticSearchResult {
  document_id: string;
  group_id: string;
  clip_id: string;
  media_id: string;
  source: "visual" | "speech" | "slate" | string;
  source_label: string;
  score: number;
  vector_similarity: number | null;
  keyword_rank: number | null;
  vector_rank: number | null;
  start: number;
  end: number;
  snippet: string;
  metadata: Record<string, unknown>;
}

export interface SemanticSearchPayload {
  contract: "semantic_search.v1" | string;
  query: string;
  mode: string;
  results: SemanticSearchResult[];
  summary: {
    returned?: number;
    matched_takes?: number;
    documents?: number;
    vectors?: number;
    sources?: Record<string, number>;
    speech_groups?: number;
    total_groups?: number;
    fts?: boolean;
    vector_available?: boolean;
    [key: string]: unknown;
  };
  semantics: Record<string, boolean>;
}

interface SearchOptions {
  limit?: number;
  sources?: string[];
  groupIds?: string[];
  signal?: AbortSignal;
}

export class SemanticSearchClient {
  readonly baseUrl: string;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl.trim().replace(/\/+$/, "");
    if (!/^https?:\/\//i.test(this.baseUrl)) throw new HostConnectionError("项目搜索 Host 地址无效");
  }

  async search(projectId: string, query: string, options?: SearchOptions): Promise<SemanticSearchPayload> {
    const project = projectId.trim();
    const text = query.trim();
    if (!project) throw new HostConnectionError("项目搜索需要 project_id");
    if (!text) throw new HostConnectionError("输入要搜索的画面、对白或场记内容");
    const params = new URLSearchParams({ q: text, limit: String(Math.max(1, Math.min(60, options?.limit ?? 16))) });
    if (options?.sources?.length) params.set("sources", options.sources.join(","));
    const response = await fetchWithTimeout(`${this.baseUrl}/api/v1/projects/${encodeURIComponent(project)}/semantic-search?${params.toString()}`, {
      method: "GET",
      signal: options?.signal,
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      let message = `${response.status} ${response.statusText}`.trim();
      try {
        const payload = await response.json() as { error?: string };
        message = payload.error || message;
      } catch {
        // Keep HTTP fallback.
      }
      throw new HostConnectionError(message, { status: response.status });
    }
    return await response.json() as SemanticSearchPayload;
  }

  /** 显式计算面：POST 允许查询向量编码（本地模型或已配置的远程模型）。 */
  searchCompute(projectId: string, query: string, options?: SearchOptions): Promise<SemanticSearchPayload> {
    return this.compute(projectId, query, "", options);
  }

  async searchLocal(projectId: string, query: string, options?: SearchOptions): Promise<SemanticSearchPayload> {
    try {
      return await this.compute(projectId, query, "/local", options);
    } catch (error) {
      if (!(error instanceof HostConnectionError) || (error.status !== 404 && error.status !== 405)) throw error;
      return this.search(projectId, query, options);
    }
  }

  private async compute(projectId: string, query: string, suffix: "" | "/local", options?: SearchOptions): Promise<SemanticSearchPayload> {
    const project = projectId.trim();
    const text = query.trim();
    if (!project) throw new HostConnectionError("项目搜索需要 project_id");
    if (!text) throw new HostConnectionError("输入要搜索的画面、对白或场记内容");
    const response = await fetchWithTimeout(`${this.baseUrl}/api/v1/projects/${encodeURIComponent(project)}/semantic-search${suffix}`, {
      method: "POST",
      signal: options?.signal,
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({
        q: text,
        limit: Math.max(1, Math.min(60, options?.limit ?? 16)),
        ...(options?.sources?.length ? { sources: options.sources } : {}),
        ...(options?.groupIds ? { group_ids: options.groupIds } : {}),
      }),
    });
    if (!response.ok) {
      let message = `${response.status} ${response.statusText}`.trim();
      try {
        const payload = await response.json() as { error?: string };
        message = payload.error || message;
      } catch {
        // Keep HTTP fallback.
      }
      throw new HostConnectionError(message, { status: response.status });
    }
    return await response.json() as SemanticSearchPayload;
  }
}
