/**
 * 陪伴视角（companion）自然状态语映射：
 * 将底层仿真数值（体力/饱腹/社交能量/手机电量/情绪效价与唤醒度/关系强度）
 * 转译为温暖自然的生活化描述，弱化监控后台感；导演视角（director）仍可查看原始数值。
 */

export interface NaturalStatusBadge {
  label: string;
  tone: "good" | "calm" | "low";
}

const MOOD_CN_LABELS: Record<string, string> = {
  happy: "心情愉快",
  excited: "雀跃兴奋",
  calm: "平静舒缓",
  relaxed: "轻松惬意",
  sad: "有些低落",
  angry: "有点烦躁",
  tired: "略显疲惫",
  bored: "有些无聊",
  surprised: "颇感惊喜",
  proud: "满怀成就感",
  anxious: "微微忐忑",
  lonely: "有些孤单",
};

const RELATION_TYPE_CN_LABELS: Record<string, string> = {
  best_friend: "挚友",
  close_friend: "很要好的朋友",
  friend: "熟络的朋友",
  acquaintance: "点头之交",
  stranger: "初识街坊",
  rival: "微妙的对手",
};

export function describeStamina(value?: number | null): NaturalStatusBadge {
  const v = typeof value === "number" ? value : 70;
  if (v >= 80) return { label: "神采奕奕", tone: "good" };
  if (v >= 55) return { label: "精力不错", tone: "calm" };
  if (v >= 30) return { label: "略显疲惫", tone: "low" };
  return { label: "有些犯困", tone: "low" };
}

export function describeSatiety(value?: number | null): NaturalStatusBadge {
  const v = typeof value === "number" ? value : 60;
  if (v >= 80) return { label: "刚吃饱很满足", tone: "good" };
  if (v >= 50) return { label: "刚刚好", tone: "calm" };
  if (v >= 25) return { label: "有点小饿", tone: "low" };
  return { label: "肚子饿啦", tone: "low" };
}

export function describeSocialEnergy(value?: number | null): NaturalStatusBadge {
  const v = typeof value === "number" ? value : 60;
  if (v >= 75) return { label: "很想找人聊聊", tone: "good" };
  if (v >= 45) return { label: "乐于轻松交流", tone: "calm" };
  if (v >= 20) return { label: "偏爱安静独处", tone: "calm" };
  return { label: "想先独自充会儿电", tone: "low" };
}

export function describePhoneBattery(value?: number | null): NaturalStatusBadge {
  const v = typeof value === "number" ? value : 75;
  if (v >= 70) return { label: "电量充足", tone: "good" };
  if (v >= 30) return { label: "电量正常", tone: "calm" };
  return { label: "快要没电了", tone: "low" };
}

const WEATHER_CN_LABELS: Record<string, string> = {
  sunny: "晴朗",
  cloudy: "多云",
  rainy: "细雨",
  snowy: "飘雪",
  stormy: "雷雨",
  foggy: "薄雾",
};

// 与 configs/scenes.yaml 中 12 处场景名保持 100% 逐字对齐，杜绝跨页文案漂移
const SCENE_CN_LABELS: Record<string, string> = {
  home: "家",
  school: "学校",
  cafe: "咖啡店",
  bookstore: "书店",
  library: "图书馆",
  park: "公园",
  shrine: "神社",
  coast: "海岸",
  forest: "森林",
  plaza: "中央广场",
  shopping_street: "商业街",
  convenience_store: "便利店",
};

export function describeWeather(weather?: string | null): string {
  if (!weather) return "晴朗";
  return WEATHER_CN_LABELS[weather.toLowerCase()] ?? weather;
}

export function describeScene(sceneId?: string | null, fallback = "小镇某处"): string {
  if (!sceneId) return fallback;
  const trimmed = sceneId.trim();
  if (!trimmed) return fallback;
  return SCENE_CN_LABELS[trimmed.toLowerCase()] ?? trimmed;
}

export function describeMood(mood?: string | null): string {
  if (!mood) return "平静舒缓";
  return MOOD_CN_LABELS[mood.toLowerCase()] ?? mood;
}

export function describeEmotionAtmosphere(
  valence?: number | null,
  arousal?: number | null,
): string | null {
  if (valence == null || arousal == null) return null;
  if (valence >= 0.35) {
    return arousal >= 0.6 ? "兴致勃勃、眉眼带笑" : "松弛愉悦、心境明朗";
  }
  if (valence <= -0.35) {
    return arousal >= 0.6 ? "情绪紧绷、有些烦心" : "兴致不高、略显沉闷";
  }
  return arousal >= 0.6 ? "专注投入、状态活跃" : "心境平和、节奏舒缓";
}

export function describeRelationCloseness(
  relationshipType?: string | null,
  strength?: number | null,
): string {
  if (relationshipType) {
    const mapped = RELATION_TYPE_CN_LABELS[relationshipType.toLowerCase()];
    if (mapped) return mapped;
  }
  // 与后端 RelationGraph.UPGRADE_THRESHOLDS (90/70/40/20) 严格对齐
  const s = typeof strength === "number" ? strength : 20;
  if (s >= 90) return "挚友";
  if (s >= 70) return "很要好的朋友";
  if (s >= 40) return "熟络的朋友";
  if (s >= 20) return "点头之交";
  return "初识街坊";
}
