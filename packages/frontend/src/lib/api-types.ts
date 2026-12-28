import type { components, paths } from "@/types/api-generated";

// API 契约类型集中地（从 api.ts 拆出）。
// api.ts 统一 re-export 本文件全部类型，既有 `from "@/lib/api"` 导入路径不变。
// 手写 interface 为临时边界：后端补齐 components.schemas 后应替换为生成引用。

export type SchemaPath<P extends keyof paths> = paths[P];

export interface Character {
  id: string;
  name: string;
  age?: number;
  occupation?: string;
  is_active: boolean;
  traits?: Record<string, unknown>;
  backstory?: string;
  avatar_url?: string;
  location?: string | null;
  mood?: string | null;
  state?: Partial<CharacterState>;
}

export type CharacterState = components["schemas"]["CharacterStateOut"];

export type WorldState = components["schemas"]["WorldStateOut"];

export interface Action {
  id: string;
  name: string;
  description?: string;
  category: string;
}

export interface Memory {
  id: string;
  character_id: string;
  content: string;
  importance: number;
  timestamp: string;
  is_reflected: boolean;
  source_type: string;
}

export type Message = components["schemas"]["MessageOut"] & {
  memory_cues?: string[] | null;
  incognito?: boolean;
};

export type Conversation = components["schemas"]["ConversationOut"];

export interface AdminStatus {
  redis: string;
  world_engine: {
    running: boolean;
    tick_id: number;
    is_leader: boolean;
    current_world_time?: string | null;
  };
  character_engine: { available: boolean; tick_interval: number };
  action_registry: { initialized: boolean; action_count: number };
  llm: { initialized: boolean; model: string };
}

export type Scene = components["schemas"]["SceneOut"];

export interface MapCharacter {
  id: string;
  name: string;
  occupation?: string | null;
  location: string;
  mood?: string | null;
  mood_valence?: number | null;
  mood_arousal?: number | null;
  stamina: number;
  satiety: number;
  current_action_id?: string | null;
  current_action_name?: string | null;
}

export interface MapScene {
  id: string;
  name: string;
  description?: string | null;
  type: string;
  open_hours: number[];
  capacity: number;
  activities: string[];
  workday_only: boolean;
  is_open: boolean;
  crowdedness: number;
  characters: MapCharacter[];
  recent_story?: string | null;
}

export interface MapEdge {
  source: string;
  target: string;
  minutes: number;
}

export interface TownMapData {
  scenes: MapScene[];
  edges: MapEdge[];
  world: {
    tick_id: number;
    world_time: string;
    weather: string;
    temperature?: number | null;
    day_phase?: string | null;
  };
  total_characters: number;
}

export interface ReplayCharacter {
  id: string;
  name: string;
  occupation?: string | null;
  location: string;
  mood?: string | null;
  stamina: number;
  satiety: number;
  action_id?: string | null;
}

export interface ReplayFrame {
  timestamp: string;
  label: string;
  weather: string;
  events: string[];
  characters: ReplayCharacter[];
}

export interface TownReplayData {
  frames: ReplayFrame[];
  total_frames: number;
  hours: number;
  bucket_minutes: number;
}

export type StateHistoryEntry = components["schemas"]["StateHistoryPointOut"];

export type WorldEventEntry = components["schemas"]["WorldEventEntryOut"];

export type ReflectionEntry = components["schemas"]["ReflectionOut"];

export type PlanEntry = components["schemas"]["PlanOut"];

export type ActionEntry = components["schemas"]["ActionRecordOut"];

export type RelationEntry = components["schemas"]["RelationOut"];

export type NearbyCharacterEntry = components["schemas"]["NearbyCharacterOut"];

export type OnebotMessageEntry = components["schemas"]["OnebotMessageEntryOut"];

export type ShareEntry = components["schemas"]["ShareEntryOut"];

export type VectorSearchResult = components["schemas"]["_VectorSearchItemOut"];

export type SnapshotEntry = components["schemas"]["SnapshotEntryOut"];

export type MessageStats = components["schemas"]["MessageStatsOut"];

export type ModuleEntry = components["schemas"]["ModuleEntryOut"];

export interface McpServerEntry {
  name: string;
  type: string;
  description?: string;
  status?: string;
  enabled?: boolean;
}

export interface McpToolEntry {
  name: string;
  server: string;
  server_type: string;
}

export interface LogEntry {
  timestamp?: string;
  level?: string;
  event?: string;
  [key: string]: unknown;
}

export type AppNotification = components["schemas"]["AppNotificationOut"] & {
  character_id?: string | null;
  character_name?: string | null;
};

export interface DetailedMetrics {
  world: {
    tick_total?: number;
    errors_total?: number;
    current_tick_id?: number;
    duration_sum?: number;
    duration_count?: number;
  };
  characters: {
    tick_total?: number;
    by_character?: Record<string, number>;
    errors_by_character?: Record<string, number>;
    decision_paths?: Record<string, number>;
  };
  actions: {
    by_action?: Record<string, { success: number; failed: number }>;
  };
  llm: {
    cost_total_usd?: number;
    tokens_total?: number;
    calls_total?: number;
    calls?: Record<string, { success: number; failed: number }>;
    tokens?: Record<string, { prompt: number; completion: number }>;
    prompt_cache?: { cached: number; uncached: number };
    circuit_breakers?: Record<string, number>;
  };
  messages: {
    by_platform?: Record<string, { success: number; failed: number }>;
  };
  system: {
    active_characters?: number;
    redis_connected?: number;
  };
  http: {
    requests?: Record<string, { total: number; by_status: Record<string, number> }>;
  };
  emergence?: {
    action_shannon_entropy?: number;
    action_normalized_entropy?: number;
    dominant_action?: string | null;
    dominant_action_share?: number;
    scene_crowd_gini?: number;
    relation_mean_strength?: number;
    relation_std_strength?: number;
    relation_tier_entropy?: number;
    relation_best_friend_ratio?: number;
    relation_total_edges?: number;
    commitments_total?: number;
    commitments_completed?: number;
    commitment_fulfillment_rate?: number;
  };
}

export type DiaryEntry = components["schemas"]["DiaryOut"];

export type PersonMemoryEntry = components["schemas"]["PersonMemoryRecordOut"];

export interface VoiceStatus {
  enabled: boolean;
  provider: string;
  model: string | null;
  default_voice: string;
}

export interface PersonMemoryFactEntry {
  id: string;
  content: string;
  platform: string;
  trust_level: string;
  valid_from?: string | null;
  created_at?: string | null;
  source_message_id?: string | null;
  source_quote?: string | null;
}

export interface SharePreferences {
  quiet_hours_enabled: boolean;
  quiet_start_hour: number;
  quiet_end_hour: number;
  muted_characters: string[];
  adaptive_backoff_enabled: boolean;
}

export interface TownBulletinEntry {
  id: string;
  author: string;
  title: string;
  content: string;
  created_at: string;
}

export interface GiftDropResult {
  success: boolean;
  character_id: string;
  character_name: string;
  item_id: string;
  item_name: string;
  new_mood: string;
  memory_recorded: boolean;
}

export interface TownDigestActiveEvent {
  id: string;
  name: string;
  description: string;
  scene?: string | null;
  source: string;
}

export interface TownDigestHighlight {
  kind: string;
  title: string;
  summary: string;
  character_id?: string | null;
  character_name?: string | null;
  scene?: string | null;
  timestamp?: string | null;
}

export interface TownDigestData {
  generated_at: string;
  hours: number;
  world_time: string;
  weather: string;
  day_phase?: string | null;
  active_events: TownDigestActiveEvent[];
  highlights: TownDigestHighlight[];
  bulletins_count: number;
  recent_interactions_count: number;
}

export interface RecommendedCharacterEntry {
  id: string;
  name: string;
  age?: number | null;
  occupation?: string | null;
  location: string;
  location_name: string;
  mood: string;
  personality: string[];
  theme_color: string;
  avatar_url?: string | null;
  reason: string;
  referred_by?: string | null;
  has_chatted: boolean;
}

export interface CharacterCommitmentEntry {
  id: string;
  title: string;
  description?: string | null;
  status: string;
  progress: number;
  deadline?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}
