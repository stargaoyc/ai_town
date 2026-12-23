// queryKeys 是 TanStack Query 缓存失效的契约：所有 queryKey / invalidateQueries
// 必须从这里取值，禁止内联字面量数组。key 值与迁移前完全一致（含 undefined 占位），
// 前缀匹配语义依赖数组元素顺序，不得增删元素。
//
// *All / *ByCharacter 后缀是「前缀失效锚点」：比参数化 key 少一层元素，用于
// 失效该域的全部变体。不能用参数化 key 传 undefined 代替——
// ["characters", undefined] 无法前缀匹配 ["characters", { active_only: true }]。
export const queryKeys = {
  // ===== 全局 =====
  health: ["health"] as const,
  world: ["world"] as const,
  scenes: ["scenes"] as const,
  townMap: ["townMap"] as const,
  townReplay: (hours: number) => ["townReplay", hours] as const,
  townDigest: (hours: number) => ["townDigest", hours] as const,
  recommendedCharacters: (limit: number) => ["recommendedCharacters", limit] as const,
  townBulletin: ["townBulletin"] as const,
  voiceStatus: ["voiceStatus"] as const,
  adminStatus: ["adminStatus"] as const,
  config: ["config"] as const,
  modules: ["modules"] as const,
  detailedMetrics: ["detailedMetrics"] as const,

  // ===== 角色域 =====
  characters: (params?: { active_only?: boolean }) => ["characters", params] as const,
  charactersAll: ["characters"] as const,
  character: (id: string) => ["character", id] as const,
  memories: (id: string) => ["memories", id] as const,
  messages: (characterId: string) => ["messages", characterId] as const,
  exportHistory: (characterId: string) => ["exportHistory", characterId] as const,
  actions: ["actions"] as const,
  characterActions: (characterId: string, limit: number) =>
    ["characterActions", characterId, limit] as const,
  stateHistory: (characterId: string, limit: number) =>
    ["stateHistory", characterId, limit] as const,
  nearbyCharacters: (characterId: string) => ["nearbyCharacters", characterId] as const,
  relations: (characterId: string) => ["relations", characterId] as const,
  reflections: (characterId: string) => ["reflections", characterId] as const,
  plans: (characterId: string) => ["plans", characterId] as const,

  // ===== 日记与角色对用户的记忆 =====
  diaries: (characterId: string, params?: { period?: string; limit?: number }) =>
    ["diaries", characterId, params] as const,
  diariesByCharacter: (characterId: string) => ["diaries", characterId] as const,
  personMemory: (characterId: string, userId: string) =>
    ["personMemory", characterId, userId] as const,
  personMemoriesList: (characterId: string, limit: number) =>
    ["personMemoriesList", characterId, limit] as const,
  personMemoryEntries: (characterId: string, userId?: string) =>
    ["personMemoryEntries", characterId, userId] as const,
  characterCommitments: (characterId: string, userId?: string) =>
    ["characterCommitments", characterId, userId] as const,

  // ===== 会话与消息统计 =====
  conversations: ["conversations"] as const,
  messageStats: (params?: { character_id?: string; start_date?: string; end_date?: string }) =>
    ["messageStats", params] as const,

  // ===== 世界 =====
  worldEvents: (params: {
    start_tick?: number;
    end_tick?: number;
    event_type?: string;
    limit?: number;
  }) => ["worldEvents", params] as const,
  worldSnapshots: (limit: number) => ["worldSnapshots", limit] as const,

  // ===== 运维与平台集成 =====
  logs: (lines: number, level?: string) => ["logs", lines, level] as const,
  onebotMessages: (limit: number) => ["onebotMessages", limit] as const,
  proactiveShares: (limit: number) => ["proactiveShares", limit] as const,
  mcpServers: ["mcpServers"] as const,
  mcpTools: ["mcpTools"] as const,
  mcpServersHealth: ["mcpServersHealth"] as const,

  // ===== 通知 =====
  notifications: (limit: number) => ["notifications", limit] as const,
  notificationsAll: ["notifications"] as const,
  sharePreferences: ["sharePreferences"] as const,
};
