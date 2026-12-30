import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type SharePreferences } from "./api";
import { queryKeys } from "./queries-keys";

// ===== 运维、监控、工具管理与通知中心查询钩子 =====

export function useAdminStatus() {
  return useQuery({
    queryKey: queryKeys.adminStatus,
    queryFn: api.getAdminStatus,
    // 运维状态页非关键路径，30s 新鲜度可接受；无 WS 推送覆盖此域
    refetchInterval: 30000,
  });
}

export function useForceTick() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: api.forceTick,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.world });
      qc.invalidateQueries({ queryKey: queryKeys.adminStatus });
    },
  });
}

export function useWorldEventsRange(params: {
  start_tick?: number;
  end_tick?: number;
  event_type?: string;
  limit?: number;
}) {
  return useQuery({
    queryKey: queryKeys.worldEvents(params),
    queryFn: () => api.getWorldEventsRange(params),
  });
}

export function useOnebotMessages(limit = 50) {
  return useQuery({
    queryKey: queryKeys.onebotMessages(limit),
    queryFn: () => api.getOnebotMessages(limit),
    // 监控页消息流非即时操作路径，30s 新鲜度可接受；qq-monitor 文案同步此节奏
    refetchInterval: 30000,
  });
}

export function useModules() {
  return useQuery({
    queryKey: queryKeys.modules,
    queryFn: () => api.getModules(),
  });
}

export function useMcpServers() {
  return useQuery({
    queryKey: queryKeys.mcpServers,
    queryFn: () => api.getMcpServers(),
  });
}

export function useMcpTools() {
  return useQuery({
    queryKey: queryKeys.mcpTools,
    queryFn: () => api.getMcpTools(),
  });
}

export function useMcpServersHealth(refetchInterval: number | false = false) {
  return useQuery({
    queryKey: queryKeys.mcpServersHealth,
    queryFn: () => api.getMcpServersHealth(),
    // 本地工具为进程内直调，无需每 10s 无意义轮询静态在线列表
    refetchInterval,
  });
}

export function useInvokeMcpTool() {
  return useMutation({
    mutationFn: ({
      toolName,
      serverName,
      args,
    }: {
      toolName: string;
      serverName: string;
      args: Record<string, unknown>;
    }) => api.invokeMcpTool(toolName, serverName, args),
  });
}

export function useToggleMcpServer() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ serverName, enabled }: { serverName: string; enabled: boolean }) =>
      api.toggleMcpServer(serverName, enabled),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.mcpServers });
      qc.invalidateQueries({ queryKey: queryKeys.mcpTools });
    },
  });
}

export function useImportCharacter() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (yaml: string) => api.importCharacter(yaml),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.charactersAll });
      qc.invalidateQueries({ queryKey: queryKeys.townMap });
      qc.invalidateQueries({ queryKey: queryKeys.scenes });
      qc.invalidateQueries({ queryKey: queryKeys.townDigestAll });
      qc.invalidateQueries({ queryKey: queryKeys.recommendedCharactersAll });
    },
  });
}

export function useImportCharacterBatch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (yaml: string) => api.importCharacterBatch(yaml),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.charactersAll });
      qc.invalidateQueries({ queryKey: queryKeys.townMap });
      qc.invalidateQueries({ queryKey: queryKeys.scenes });
      qc.invalidateQueries({ queryKey: queryKeys.townDigestAll });
      qc.invalidateQueries({ queryKey: queryKeys.recommendedCharactersAll });
    },
  });
}

export function useDeleteCharacter() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (characterId: string) => api.deleteCharacter(characterId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.charactersAll });
      qc.invalidateQueries({ queryKey: queryKeys.townMap });
      qc.invalidateQueries({ queryKey: queryKeys.scenes });
      qc.invalidateQueries({ queryKey: queryKeys.townDigestAll });
      qc.invalidateQueries({ queryKey: queryKeys.recommendedCharactersAll });
      qc.invalidateQueries({ queryKey: queryKeys.conversations });
    },
  });
}

export function useVectorSearch() {
  return useMutation({
    mutationFn: ({
      characterId,
      query,
      topK,
    }: {
      characterId: string | null;
      query: string;
      topK?: number;
    }) => api.vectorSearch(characterId, query, topK),
  });
}

export function useLogs(lines = 100, level?: string, refetchInterval = 15000) {
  return useQuery({
    queryKey: queryKeys.logs(lines, level),
    queryFn: () => api.getLogs(lines, level),
    // 日志页承担 live-tail 观感，保持比其他 ops 页更紧的节奏，但不再 5s 打后端
    refetchInterval,
  });
}

export function useDetailedMetrics(refetchInterval = 15000) {
  return useQuery({
    queryKey: queryKeys.detailedMetrics,
    queryFn: () => api.getDetailedMetrics(),
    // 指标曲线粒度 15s 足够；Prometheus 抓取周期本身为秒级聚合
    refetchInterval,
  });
}

export function useConfig() {
  return useQuery({
    queryKey: queryKeys.config,
    queryFn: () => api.getConfig(),
  });
}

export function useUpdateConfig() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (updates: Record<string, unknown>) => api.updateConfig(updates),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.config });
    },
  });
}

export function useResetConfig() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (key: string) => api.resetConfig(key),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.config });
    },
  });
}

// ===== 通知中心与主动分享防打扰偏好 =====

export function useNotifications(limit = 50) {
  return useQuery({
    queryKey: queryKeys.notifications(limit),
    queryFn: () => api.getNotifications(limit),
    // 不设 refetchInterval：未读数变化由 /ws/dashboard 推送触发
    // useDashboardSocket invalidate（见 hooks/useDashboardSocket.ts），轮询纯冗余
  });
}

export function useCreateNotification() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ type, title, content }: { type: string; title: string; content: string }) =>
      api.createNotification(type, title, content),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.notificationsAll });
    },
  });
}

export function useMarkNotificationRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.markNotificationRead(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.notificationsAll });
    },
  });
}

export function useMarkAllNotificationsRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.markAllNotificationsRead(),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.notificationsAll });
    },
  });
}

export function useDeleteNotification() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.deleteNotification(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.notificationsAll });
    },
  });
}

export function useClearAllNotifications() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.clearAllNotifications(),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.notificationsAll });
    },
  });
}

export function useSharePreferences() {
  return useQuery({
    queryKey: queryKeys.sharePreferences,
    queryFn: api.getSharePreferences,
  });
}

export function useUpdateSharePreferences() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (prefs: SharePreferences) => api.updateSharePreferences(prefs),
    onSuccess: (saved) => {
      qc.setQueryData(queryKeys.sharePreferences, saved);
    },
  });
}
