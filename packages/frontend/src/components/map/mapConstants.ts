export interface SceneLayoutItem {
  x: number;
  y: number;
  emoji: string;
  accent: string;
}

// 12 个小镇场景在 1000×640 2D 画布上的空间坐标与视觉主题
export const SCENE_LAYOUT: Record<string, SceneLayoutItem> = {
  shrine: { x: 150, y: 110, emoji: "⛩️", accent: "#f43f5e" },
  forest: { x: 380, y: 95, emoji: "🌲", accent: "#10b981" },
  school: { x: 645, y: 115, emoji: "🏫", accent: "#6366f1" },
  home: { x: 865, y: 155, emoji: "🏠", accent: "#ec4899" },
  library: { x: 545, y: 265, emoji: "📚", accent: "#8b5cf6" },
  bookstore: { x: 350, y: 285, emoji: "📖", accent: "#d97706" },
  plaza: { x: 525, y: 410, emoji: "⛲", accent: "#ec4899" },
  cafe: { x: 705, y: 365, emoji: "☕", accent: "#f59e0b" },
  shopping_street: { x: 845, y: 425, emoji: "🛍️", accent: "#db2777" },
  convenience_store: { x: 895, y: 540, emoji: "🏪", accent: "#0ea5e9" },
  park: { x: 265, y: 440, emoji: "🌸", accent: "#22c55e" },
  coast: { x: 145, y: 555, emoji: "🌊", accent: "#0284c7" },
};

export const MOOD_EMOJI: Record<string, string> = {
  happy: "😊",
  excited: "✨",
  proud: "🌟",
  surprised: "😮",
  calm: "😌",
  relaxed: "🍵",
  bored: "😑",
  sad: "😔",
  tired: "😪",
  anxious: "😟",
  angry: "😠",
  lonely: "🌙",
  curious: "🤔",
};

export interface WeatherMeta {
  emoji: string;
  label: string;
}

export const DEFAULT_WEATHER_META: WeatherMeta = { emoji: "☀️", label: "晴朗" };

export const WEATHER_LABELS: Record<string, WeatherMeta> = {
  sunny: DEFAULT_WEATHER_META,
  cloudy: { emoji: "⛅", label: "多云" },
  rainy: { emoji: "🌧️", label: "小雨" },
  stormy: { emoji: "⛈️", label: "雷雨" },
  snowy: { emoji: "❄️", label: "飘雪" },
  foggy: { emoji: "🌫️", label: "薄雾" },
};

export function describeDayPhase(dayPhase?: string | null): string {
  switch (dayPhase) {
    case "morning":
      return "清晨时光";
    case "afternoon":
      return "午后时光";
    case "evening":
      return "傍晚黄昏";
    case "night":
      return "静谧夜晚";
    default:
      return "小镇日常";
  }
}

const AVATAR_PALETTE: readonly string[] = [
  "#ff6b9d",
  "#6366f1",
  "#0ea5e9",
  "#10b981",
  "#f59e0b",
  "#a855f7",
  "#ec4899",
  "#14b8a6",
];

export function avatarColor(id: string): string {
  let hash = 0;
  for (let i = 0; i < id.length; i++) {
    hash = (hash * 31 + id.charCodeAt(i)) | 0;
  }
  return AVATAR_PALETTE[Math.abs(hash) % AVATAR_PALETTE.length] ?? "#ff6b9d";
}

export function phaseCanvasBg(dayPhase?: string | null): string {
  switch (dayPhase) {
    case "night":
      return "from-[#171936] via-[#22254d] to-[#1e2f56]";
    case "evening":
      return "from-[#fce1d4] via-[#f7c8d6] to-[#c9c3e8]";
    case "afternoon":
      return "from-[#fff6ec] via-[#f3f8ff] to-[#e2f2ff]";
    default:
      return "from-[#fff5f9] via-[#f4f8ff] to-[#e9f7f2]";
  }
}

export function getCrowdednessColor(c: number): string {
  if (c <= 0.3) return "bg-emerald-100/85 text-emerald-700 border-emerald-200/70";
  if (c <= 0.7) return "bg-amber-100/85 text-amber-700 border-amber-200/70";
  return "bg-red-100/85 text-red-600 border-red-200/70";
}
