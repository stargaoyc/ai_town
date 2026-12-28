import { request } from "./api-client";
import type {
  AdminStatus,
  DetailedMetrics,
  LogEntry,
  McpServerEntry,
  McpToolEntry,
  ModuleEntry,
  OnebotMessageEntry,
  VectorSearchResult,
} from "./api-types";

/** 导演与系统运维域 API（由 lib/api.ts 统一汇聚导出）。 */
export const adminApi = {
  forceTick: () => request("/admin/tick", { method: "POST" }),
  getAdminStatus: () => request<AdminStatus>("/admin/status"),

  importCharacter: (yaml: string) =>
    request("/admin/characters/import", {
      method: "POST",
      body: JSON.stringify({ yaml }),
    }),
  importCharacterBatch: (yaml: string) =>
    request("/admin/characters/import-batch", {
      method: "POST",
      body: JSON.stringify({ yaml }),
    }),
  deleteCharacter: (characterId: string) =>
    request<{ success: boolean; message: string; character_id: string }>(
      `/admin/characters/${characterId}`,
      { method: "DELETE" },
    ),

  getOnebotMessages: (limit = 50) =>
    request<{ data: OnebotMessageEntry[]; total: number }>(`/admin/onebot/messages?limit=${limit}`),

  vectorSearch: (characterId: string | null, query: string, topK = 10) => {
    const scopeParam = characterId ? `character_id=${encodeURIComponent(characterId)}&` : "";
    return request<{ data: VectorSearchResult[]; total: number; query: string }>(
      `/admin/vector-search?${scopeParam}query=${encodeURIComponent(query)}&top_k=${topK}`,
      { method: "POST" },
    );
  },

  getModules: () => request<{ data: ModuleEntry[]; total: number }>("/modules"),

  getMcpServers: () => request<{ data: McpServerEntry[] }>("/tools/servers"),
  getMcpTools: () => request<{ data: McpToolEntry[] }>("/tools/tools"),
  getMcpServersHealth: () =>
    request<{
      data: Array<{
        name: string;
        endpoint: string;
        status: "online" | "offline";
        latency_ms: number;
        http_status: number | null;
      }>;
      total: number;
      online: number;
      offline: number;
    }>("/tools/servers/health"),
  invokeMcpTool: (toolName: string, serverName: string, args: Record<string, unknown>) =>
    request<{
      success: boolean;
      status_code?: number;
      result?: unknown;
      error?: string;
      endpoint: string;
    }>(
      `/tools/tools/${encodeURIComponent(toolName)}/invoke?server_name=${encodeURIComponent(serverName)}`,
      {
        method: "POST",
        body: JSON.stringify(args),
      },
    ),
  toggleMcpServer: (serverName: string, enabled: boolean) =>
    request<{
      success: boolean;
      server: string;
      enabled: boolean;
    }>(`/tools/servers/${encodeURIComponent(serverName)}/enabled`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),

  getLogs: (lines = 100, level?: string) => {
    const qs = new URLSearchParams({
      lines: String(lines),
      ...(level ? { level } : {}),
    }).toString();
    return request<{ data: LogEntry[]; total: number; source: string }>(`/admin/logs?${qs}`);
  },

  getDetailedMetrics: () => request<{ data: DetailedMetrics }>("/admin/metrics-detail"),

  getConfig: () =>
    request<{
      data: Array<{
        key: string;
        label: string;
        type: string;
        default: unknown;
        current: unknown;
        overridden: boolean;
      }>;
      total: number;
    }>("/admin/config"),
  updateConfig: (updates: Record<string, unknown>) =>
    request<{ success: boolean; updated: number; data: unknown[] }>("/admin/config", {
      method: "PUT",
      body: JSON.stringify(updates),
    }),
  resetConfig: (key: string) =>
    request<{ success: boolean; key: string; reset_to: unknown }>(
      `/admin/config/${encodeURIComponent(key)}`,
      {
        method: "DELETE",
      },
    ),
};
