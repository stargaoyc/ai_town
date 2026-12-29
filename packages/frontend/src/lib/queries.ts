import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { queryKeys } from "./queries-keys";

export { queryKeys } from "./queries-keys";
export * from "./queries-admin";

export function useHealth() {
  return useQuery({
    queryKey: queryKeys.health,
    queryFn: api.getHealth,
    refetchInterval: 30000, // /ws/dashboard 推送会主动 invalidate，此为断连兜底
  });
}
export function useCharacters(params?: { active_only?: boolean }) {
  return useQuery({
    queryKey: queryKeys.characters(params),
    queryFn: () => api.getCharacters(params),
  });
}
export function useCharacter(id: string) {
  return useQuery({
    queryKey: queryKeys.character(id),
    queryFn: () => api.getCharacter(id),
    enabled: !!id,
  });
}
export function useWorld() {
  return useQuery({
    queryKey: queryKeys.world,
    queryFn: api.getWorld,
    refetchInterval: 30000, // /ws/dashboard 推送会主动 invalidate，此为断连兜底
  });
}
export function useActions() {
  return useQuery({ queryKey: queryKeys.actions, queryFn: api.getActions });
}
export function useMemories(characterId: string, limit = 20, enabled = true) {
  return useQuery({
    queryKey: [...queryKeys.memories(characterId), limit] as const,
    queryFn: () => api.getMemories(characterId, limit),
    enabled: !!characterId && enabled,
  });
}
export function useMessages(characterId: string, limit = 20) {
  return useQuery({
    // 将 limit 纳入缓存键避免详情页(5条)与聊天页(30条)互相污染；前缀 ["messages", characterId] 仍被 WS invalidateQueries 命中
    queryKey: [...queryKeys.messages(characterId), limit] as const,
    queryFn: () => api.getHistory(characterId, limit),
    enabled: !!characterId,
    // 仅在同一角色加载更早历史（limit 增大）时保留旧帧，切换不同角色时立即清空避免串屏闪现上个角色的聊天记录
    placeholderData: (prev, prevQuery) =>
      prevQuery?.queryKey[1] === characterId ? prev : undefined,
  });
}
export function useScenes() {
  return useQuery({ queryKey: queryKeys.scenes, queryFn: api.getScenes });
}
export function useTownMap() {
  return useQuery({
    queryKey: queryKeys.townMap,
    queryFn: api.getTownMap,
    refetchInterval: 30000, // /ws/dashboard 推送变化时自动 invalidate，此处为断连兜底
  });
}
export function useTownReplay(hours: number, enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.townReplay(hours),
    queryFn: () => api.getTownReplay(hours),
    enabled,
  });
}
export function useTownDigest(hours = 24) {
  return useQuery({
    queryKey: queryKeys.townDigest(hours),
    queryFn: () => api.getTownDigest(hours),
    refetchInterval: 60000, // 首页今日速报低频刷新，零 LLM 成本
  });
}
export function useRecommendedCharacters(limit = 4, enabled = true) {
  return useQuery({
    queryKey: queryKeys.recommendedCharacters(limit),
    queryFn: () => api.getRecommendedCharacters(limit),
    enabled,
  });
}
export function useConversations(limit = 100) {
  return useQuery({
    // 将 limit 纳入缓存键避免首页(20条)与居民列表(100条)互相覆盖；前缀 queryKeys.conversations 仍命中全量失效
    queryKey: [...queryKeys.conversations, limit] as const,
    queryFn: () => api.getConversations(limit),
  });
}
export function useMoveCharacter() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ characterId, toScene }: { characterId: string; toScene: string }) =>
      api.moveCharacter(characterId, toScene),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.townMap });
      qc.invalidateQueries({ queryKey: queryKeys.scenes });
      qc.invalidateQueries({ queryKey: queryKeys.character(vars.characterId) });
    },
  });
}
export function useSendMessage() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      characterId,
      userId,
      content,
      incognito = false,
    }: {
      characterId: string;
      userId: string;
      content: string;
      incognito?: boolean;
    }) => api.sendMessage(characterId, userId, content, incognito),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.messages(vars.characterId) });
      qc.invalidateQueries({ queryKey: queryKeys.conversations });
      qc.invalidateQueries({
        queryKey: queryKeys.characterCommitments(vars.characterId, vars.userId),
      });
    },
  });
}

// ===== 扩展查询钩子 =====

export function useReflections(characterId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.reflections(characterId),
    queryFn: () => api.getReflections(characterId),
    enabled: !!characterId && enabled,
  });
}

export function usePlans(characterId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.plans(characterId),
    queryFn: () => api.getPlans(characterId),
    enabled: !!characterId && enabled,
  });
}

export function useCharacterActions(characterId: string, limit = 50) {
  return useQuery({
    queryKey: queryKeys.characterActions(characterId, limit),
    queryFn: () => api.getCharacterActions(characterId, limit),
    enabled: !!characterId,
  });
}

export function useRelations(characterId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.relations(characterId),
    queryFn: () => api.getRelations(characterId),
    enabled: !!characterId && enabled,
  });
}

export function useNearbyCharacters(characterId: string) {
  return useQuery({
    queryKey: queryKeys.nearbyCharacters(characterId),
    queryFn: () => api.getNearbyCharacters(characterId),
    enabled: !!characterId,
    // 场景位置变化由 Tick 驱动（秒级周期），30s 轮询足够感知；10s 过于激进
    refetchInterval: 30000,
  });
}

export function useStateHistory(characterId: string, limit = 50, enabled = true) {
  return useQuery({
    queryKey: queryKeys.stateHistory(characterId, limit),
    queryFn: () => api.getCharacterStateHistory(characterId, limit),
    enabled: !!characterId && enabled,
  });
}

// ===== 日记系统 =====

export function useDiaries(
  characterId: string,
  params?: { period?: string; limit?: number },
  enabled = true,
) {
  return useQuery({
    queryKey: queryKeys.diaries(characterId, params),
    queryFn: () => api.getDiaries(characterId, params),
    enabled: !!characterId && enabled,
  });
}

// ===== 角色对用户的记忆 =====

export function usePersonMemory(characterId: string, userId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.personMemory(characterId, userId),
    queryFn: () => api.getPersonMemory(characterId, userId),
    enabled: !!characterId && !!userId && enabled,
  });
}

export function usePersonMemoriesList(characterId: string, limit = 50) {
  return useQuery({
    queryKey: queryKeys.personMemoriesList(characterId, limit),
    queryFn: () => api.listPersonMemories(characterId, limit),
    enabled: !!characterId,
  });
}

// ===== 语音合成状态 =====

export function useVoiceStatus() {
  return useQuery({
    queryKey: queryKeys.voiceStatus,
    queryFn: api.getVoiceStatus,
    staleTime: 60_000,
    retry: false,
  });
}

// ===== 用户可控双时态记忆（遗忘与条目管理）=====

export function usePersonMemoryEntries(characterId: string, userId?: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.personMemoryEntries(characterId, userId),
    queryFn: () => api.getPersonMemoryEntries(characterId, userId),
    enabled: !!characterId && enabled,
  });
}

export function useCharacterCommitments(characterId: string, userId?: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.characterCommitments(characterId, userId),
    queryFn: () => api.getCharacterCommitments(characterId, userId),
    enabled: !!characterId && enabled,
  });
}

export function useForgetPersonMemoryEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      characterId,
      entryId,
      userId,
    }: {
      characterId: string;
      entryId: string;
      userId?: string;
    }) => api.forgetPersonMemoryEntry(characterId, entryId, userId),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({
        queryKey: queryKeys.personMemoryEntries(vars.characterId, vars.userId),
      });
      if (vars.userId) {
        qc.invalidateQueries({ queryKey: queryKeys.personMemory(vars.characterId, vars.userId) });
      }
    },
  });
}

export function useConfirmPersonMemoryEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      characterId,
      entryId,
      userId,
    }: {
      characterId: string;
      entryId: string;
      userId?: string;
    }) => api.confirmPersonMemoryEntry(characterId, entryId, userId),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({
        queryKey: queryKeys.personMemoryEntries(vars.characterId, vars.userId),
      });
    },
  });
}

export function useCorrectPersonMemoryEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      characterId,
      entryId,
      content,
      userId,
    }: {
      characterId: string;
      entryId: string;
      content: string;
      userId?: string;
    }) => api.correctPersonMemoryEntry(characterId, entryId, content, userId),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({
        queryKey: queryKeys.personMemoryEntries(vars.characterId, vars.userId),
      });
      if (vars.userId) {
        qc.invalidateQueries({ queryKey: queryKeys.personMemory(vars.characterId, vars.userId) });
      }
    },
  });
}

export function useResetPersonMemory() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ characterId, userId }: { characterId: string; userId?: string }) =>
      api.resetPersonMemory(characterId, userId),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({
        queryKey: queryKeys.personMemoryEntries(vars.characterId, vars.userId),
      });
      if (vars.userId) {
        qc.invalidateQueries({ queryKey: queryKeys.personMemory(vars.characterId, vars.userId) });
      }
    },
  });
}

// ===== 人类远方笔友介入（广场公告板 + 远方礼物）=====

export function useTownBulletin(limit = 10) {
  return useQuery({
    queryKey: queryKeys.townBulletin,
    queryFn: () => api.getTownBulletin(limit),
    refetchInterval: 30000,
  });
}

export function usePostTownBulletin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ title, content }: { title: string; content: string }) =>
      api.postTownBulletin(title, content),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.townBulletin });
    },
  });
}

export function useDropGift() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      characterId,
      itemId,
      note,
    }: {
      characterId: string;
      itemId: string;
      note?: string;
    }) => api.dropGiftToCharacter(characterId, itemId, note),
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({ queryKey: queryKeys.townMap });
      qc.invalidateQueries({ queryKey: queryKeys.character(vars.characterId) });
      qc.invalidateQueries({ queryKey: queryKeys.memories(vars.characterId) });
    },
  });
}
