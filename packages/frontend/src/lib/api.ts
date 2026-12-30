import { adminApi } from "./api-admin";
import {
  BASE_URL,
  buildAuthHeaders,
  formatErrorDetail,
  handleUnauthorized,
  request,
} from "./api-client";
import type {
  Action,
  ActionEntry,
  AppNotification,
  Character,
  CharacterCommitmentEntry,
  CharacterState,
  DiaryEntry,
  GiftDropResult,
  Memory,
  Message,
  NearbyCharacterEntry,
  PersonMemoryEntry,
  PersonMemoryFactEntry,
  PlanEntry,
  RecommendedCharacterEntry,
  ReflectionEntry,
  RelationEntry,
  Scene,
  SharePreferences,
  StateHistoryEntry,
  TownBulletinEntry,
  TownDigestData,
  TownMapData,
  TownReplayData,
  VoiceStatus,
  WorldEventEntry,
  WorldState,
} from "./api-types";

export { request } from "./api-client";

export const api = {
  ...adminApi,
  getAuthMe: () => request<{ user_id: string; role: string; auth_method: string }>("/auth/me"),

  getHealth: async (): Promise<{
    status: string;
    world_tick: number;
    redis: string;
    degraded_reasons?: string[];
    demo_guest_enabled?: boolean;
  }> => {
    const res = await fetch("/health");
    if (!res.ok) {
      const error = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatErrorDetail(error?.detail, `Health check failed (HTTP ${res.status})`));
    }
    return res.json();
  },

  getCharacters: (params?: { limit?: number; active_only?: boolean }) => {
    const search = new URLSearchParams();
    if (params?.limit !== undefined) search.set("limit", String(params.limit));
    if (params?.active_only !== undefined) search.set("active_only", String(params.active_only));
    const qs = search.toString() ? `?${search.toString()}` : "";
    return request<{ data: Character[]; total: number }>(`/characters${qs}`);
  },
  getCharacter: (id: string) =>
    request<{ character: Character; state: Partial<CharacterState> }>(`/characters/${id}`).then(
      (res): Character => ({ ...res.character, state: res.state }),
    ),

  getWorld: () => request<WorldState>("/world"),
  getWorldEvents: (tickId: number) =>
    request<{ tick_id: number; events: unknown[] }>(`/world/events/${tickId}`),

  getActions: () => request<{ data: Action[] }>("/actions"),
  getMemories: (characterId: string, limit = 20) =>
    request<{ data: Memory[] }>(`/memories/${characterId}?limit=${limit}`),

  sendMessage: (characterId: string, userId: string, content: string, incognito = false) =>
    request<{
      data: {
        conversation_id: string | null;
        message_id: string | null;
        content: string;
        tokens: number | null;
        cost: number | null;
        error: string | null;
        memory_cues?: string[] | null;
        incognito?: boolean;
      };
    }>("/messages/send", {
      method: "POST",
      body: JSON.stringify({
        character_id: characterId,
        user_id: userId,
        content,
        incognito,
      }),
    }),
  getHistory: (characterId: string, limit = 20) =>
    request<{ data: Message[] }>(`/characters/${characterId}/messages?limit=${limit}`),
  getConversations: (limit = 100) =>
    request<{
      data: Array<{
        id: string;
        character_id: string;
        user_id: string;
        platform: string;
        last_message_at?: string | null;
        created_at: string;
      }>;
      total: number;
    }>(`/conversations?limit=${limit}`),

  getScenes: () => request<{ data: Scene[] }>("/town/scenes"),
  getScene: (id: string) => request<Scene>(`/town/scenes/${id}`),
  getTownMap: () => request<TownMapData>("/town/map"),
  getTownReplay: (hours = 24, bucketMinutes = 15) =>
    request<TownReplayData>(`/town/replay?hours=${hours}&bucket_minutes=${bucketMinutes}`),
  getTownBulletin: (limit = 10) =>
    request<{ data: TownBulletinEntry[]; total: number }>(`/town/bulletin?limit=${limit}`),
  postTownBulletin: (title: string, content: string) =>
    request<{ data: TownBulletinEntry }>("/town/bulletin", {
      method: "POST",
      body: JSON.stringify({ title, content }),
    }),
  dropGiftToCharacter: (characterId: string, itemId: string, note = "") =>
    request<GiftDropResult>("/town/gift-drop", {
      method: "POST",
      body: JSON.stringify({ character_id: characterId, item_id: itemId, note }),
    }),
  moveCharacter: (characterId: string, toScene: string) =>
    request<{
      success: boolean;
      from: string;
      to: string;
      duration_minutes: number;
      path: string[];
    }>(`/characters/${characterId}/move?to_scene=${encodeURIComponent(toScene)}`, {
      method: "POST",
    }),

  // ===== 角色成长档案与事件查询 =====

  // 角色状态历史
  getCharacterStateHistory: (id: string, limit = 50) =>
    request<{ data: StateHistoryEntry[]; total: number }>(
      `/characters/${id}/state-history?limit=${limit}`,
    ),

  // 世界事件范围查询
  getWorldEventsRange: (params: {
    start_tick?: number;
    end_tick?: number;
    event_type?: string;
    limit?: number;
  }) => {
    const qs = new URLSearchParams(
      Object.entries(params).reduce(
        (acc, [k, v]) => {
          if (v !== undefined && v !== null) acc[k] = String(v);
          return acc;
        },
        {} as Record<string, string>,
      ),
    ).toString();
    return request<{ data: WorldEventEntry[]; total: number }>(`/world/events?${qs}`);
  },

  // 反思
  getReflections: (characterId: string) =>
    request<{ data: ReflectionEntry[] }>(`/characters/${characterId}/reflections`),

  // 规划
  getPlans: (characterId: string) =>
    request<{ data: PlanEntry[] }>(`/characters/${characterId}/plans`),

  // 角色行为日志
  getCharacterActions: (characterId: string, limit = 50) =>
    request<{ data: ActionEntry[]; total: number }>(
      `/characters/${characterId}/actions?limit=${limit}`,
    ),

  // 角色关系
  getRelations: (characterId: string) =>
    request<{ data: RelationEntry[] }>(`/characters/${characterId}/relations`),

  // 同场景其他角色（多智能体交互可见性）
  getNearbyCharacters: (characterId: string) =>
    request<{ data: NearbyCharacterEntry[]; total: number; location: string | null }>(
      `/characters/${characterId}/nearby`,
    ),

  // 通知中心
  getNotifications: (limit = 50, unreadOnly = false) => {
    const qs = new URLSearchParams({
      limit: String(limit),
      unread_only: String(unreadOnly),
    }).toString();
    return request<{
      data: AppNotification[];
      total: number;
      unread: number;
    }>(`/notifications?${qs}`);
  },
  createNotification: (type: string, title: string, content: string) =>
    request<{ data: AppNotification }>("/notifications", {
      method: "POST",
      body: JSON.stringify({ type, title, content }),
    }),
  markNotificationRead: (id: string) =>
    request<{ success: boolean; id: string }>(`/notifications/${id}/read`, {
      method: "PUT",
    }),
  markAllNotificationsRead: () =>
    request<{ success: boolean; updated: number }>("/notifications/read-all", {
      method: "PUT",
    }),
  deleteNotification: (id: string) =>
    request<{ success: boolean; id: string }>(`/notifications/${id}`, {
      method: "DELETE",
    }),
  clearAllNotifications: () =>
    request<{ success: boolean }>("/notifications", { method: "DELETE" }),
  getSharePreferences: () => request<SharePreferences>("/notifications/preferences"),
  updateSharePreferences: (prefs: SharePreferences) =>
    request<SharePreferences>("/notifications/preferences", {
      method: "PUT",
      body: JSON.stringify(prefs),
    }),

  // ===== 日记系统 =====
  getDiaries: (characterId: string, params?: { period?: string; limit?: number }) => {
    const qs = new URLSearchParams(
      Object.entries(params || {}).reduce(
        (acc, [k, v]) => {
          if (v !== undefined && v !== null) acc[k] = String(v);
          return acc;
        },
        {} as Record<string, string>,
      ),
    ).toString();
    return request<{ data: DiaryEntry[]; total: number }>(
      `/characters/${characterId}/diaries${qs ? "?" + qs : ""}`,
    );
  },

  // ===== 角色对用户的记忆 =====
  getPersonMemory: (characterId: string, userId: string) =>
    request<{ data: PersonMemoryEntry | null; exists: boolean }>(
      `/characters/${characterId}/person-memory?user_id=${encodeURIComponent(userId)}`,
    ),
  listPersonMemories: (characterId: string, limit = 50) =>
    request<{ data: PersonMemoryEntry[]; total: number }>(
      `/characters/${characterId}/person-memory/list?limit=${limit}`,
    ),
  getPersonMemoryEntries: (characterId: string, userId?: string, limit = 50) => {
    const search = new URLSearchParams({ limit: String(limit) });
    if (userId) search.set("user_id", userId);
    return request<{
      data: PersonMemoryFactEntry[];
      total: number;
      compact_threshold?: number;
      compaction_eligible_count?: number;
    }>(`/characters/${characterId}/person-memory/entries?${search.toString()}`);
  },
  getCharacterCommitments: (characterId: string, userId?: string, limit = 20) => {
    const search = new URLSearchParams({ limit: String(limit) });
    if (userId) search.set("user_id", userId);
    return request<{ data: CharacterCommitmentEntry[]; total: number }>(
      `/characters/${characterId}/commitments?${search.toString()}`,
    );
  },
  forgetPersonMemoryEntry: (characterId: string, entryId: string, userId?: string) => {
    const qs = userId ? `?user_id=${encodeURIComponent(userId)}` : "";
    return request<{ success: boolean; entry_id: string }>(
      `/characters/${characterId}/person-memory/entries/${entryId}${qs}`,
      { method: "DELETE" },
    );
  },
  resetPersonMemory: (characterId: string, userId?: string) => {
    const qs = userId ? `?user_id=${encodeURIComponent(userId)}` : "";
    return request<{
      success: boolean;
      character_id: string;
      user_id: string;
      entries_invalidated: number;
      profiles_cleared: number;
      summaries_cleared: number;
    }>(`/characters/${characterId}/person-memory${qs}`, { method: "DELETE" });
  },
  confirmPersonMemoryEntry: (characterId: string, entryId: string, userId?: string) => {
    const qs = userId ? `?user_id=${encodeURIComponent(userId)}` : "";
    return request<{ success: boolean; entry_id: string; trust_level: string }>(
      `/characters/${characterId}/person-memory/entries/${entryId}/confirm${qs}`,
      { method: "POST" },
    );
  },
  correctPersonMemoryEntry: (
    characterId: string,
    entryId: string,
    content: string,
    userId?: string,
  ) => {
    const qs = userId ? `?user_id=${encodeURIComponent(userId)}` : "";
    return request<{
      success: boolean;
      superseded_entry_id: string;
      entry: PersonMemoryFactEntry;
    }>(`/characters/${characterId}/person-memory/entries/${entryId}${qs}`, {
      method: "PUT",
      body: JSON.stringify({ content }),
    });
  },
  exportCharacterKeepsakeMarkdown: async (
    characterId: string,
    userId?: string,
  ): Promise<string> => {
    const headers = buildAuthHeaders();
    const search = new URLSearchParams({ format: "markdown" });
    if (userId) search.set("user_id", userId);
    const res = await fetch(`${BASE_URL}/characters/${characterId}/keepsake?${search.toString()}`, {
      headers,
    });
    if (!res.ok) {
      if (res.status === 401) {
        handleUnauthorized();
      }
      const error = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatErrorDetail(error?.detail, `HTTP ${res.status}`));
    }
    return res.text();
  },

  // ===== 今日小镇速报与初见推荐 =====
  getTownDigest: (hours = 24) => request<TownDigestData>(`/town/digest?hours=${hours}`),
  getRecommendedCharacters: (limit = 4) =>
    request<{ data: RecommendedCharacterEntry[]; total: number }>(
      `/town/recommended-characters?limit=${limit}`,
    ),

  // ===== 语音合成（可插拔 TTS）=====
  getVoiceStatus: () => request<VoiceStatus>("/voice/status"),
  speakCharacter: async (characterId: string, text: string, format = "mp3"): Promise<Blob> => {
    const headers = buildAuthHeaders({ "Content-Type": "application/json" });
    const res = await fetch(`${BASE_URL}/characters/${characterId}/speak`, {
      method: "POST",
      headers,
      body: JSON.stringify({ text, format }),
    });
    if (!res.ok) {
      if (res.status === 401) {
        handleUnauthorized();
      }
      const error = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(formatErrorDetail(error?.detail, `HTTP ${res.status}`));
    }
    return res.blob();
  },
};

// 契约类型拆分至 api-types.ts，统一 re-export 保持 `from "@/lib/api"` 兼容
export type {
  SchemaPath,
  Character,
  CharacterState,
  WorldState,
  Action,
  Memory,
  Message,
  Conversation,
  AdminStatus,
  Scene,
  TownMapData,
  TownReplayData,
  StateHistoryEntry,
  WorldEventEntry,
  ReflectionEntry,
  PlanEntry,
  ActionEntry,
  RelationEntry,
  NearbyCharacterEntry,
  OnebotMessageEntry,
  ShareEntry,
  VectorSearchResult,
  VoiceStatus,
  SnapshotEntry,
  MessageStats,
  ModuleEntry,
  McpServerEntry,
  McpToolEntry,
  LogEntry,
  AppNotification,
  DetailedMetrics,
  DiaryEntry,
  PersonMemoryEntry,
  PersonMemoryFactEntry,
  CharacterCommitmentEntry,
  SharePreferences,
  TownBulletinEntry,
  TownDigestData,
  RecommendedCharacterEntry,
  GiftDropResult,
} from "./api-types";
