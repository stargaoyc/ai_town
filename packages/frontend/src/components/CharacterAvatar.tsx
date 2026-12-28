import { useState } from "react";

const THEME_GRADIENTS: Record<string, string> = {
  sakura_pink: "from-pink-400 via-rose-400 to-fuchsia-400",
  sunset_orange: "from-orange-400 via-amber-400 to-rose-400",
  sky_blue: "from-sky-400 via-cyan-400 to-blue-400",
  forest_green: "from-emerald-500 via-teal-500 to-green-600",
  lavender: "from-purple-400 via-violet-400 to-indigo-400",
  midnight_blue: "from-indigo-500 via-blue-600 to-slate-700",
  amber_gold: "from-amber-400 via-yellow-500 to-orange-500",
  mint_green: "from-teal-300 via-emerald-400 to-cyan-500",
  crimson: "from-rose-500 via-red-500 to-pink-600",
  warm_brown: "from-amber-600 via-orange-700 to-stone-600",
};

const FALLBACK_PALETTE = [
  "from-pink-400 to-purple-400",
  "from-sky-400 to-indigo-400",
  "from-emerald-400 to-teal-500",
  "from-amber-400 to-orange-500",
  "from-rose-400 to-pink-500",
  "from-violet-400 to-fuchsia-500",
] as const;

const OCCUPATION_EMOJI: Array<[RegExp, string]> = [
  [/咖啡|甜品|烘焙|厨师|拉面|茶/, "☕"],
  [/学生|高中|大学|教师|老师/, "🎓"],
  [/书店|图书|作家|记者|编辑/, "📚"],
  [/木匠|花店|陶艺|手作|画|摄影|音乐|乐手/, "🎨"],
  [/医|诊所|护士|药/, "🩺"],
  [/神社|巫女|僧/, "⛩️"],
  [/店|便利|商|邮/, "🛍️"],
];

export function occupationIcon(occupation?: string | null): string {
  if (!occupation) return "✨";
  for (const [pattern, icon] of OCCUPATION_EMOJI) {
    if (pattern.test(occupation)) return icon;
  }
  return "🌸";
}

function resolveGradient(name: string, themeColor?: string | null): string {
  if (themeColor) {
    const normalized = themeColor
      .trim()
      .toLowerCase()
      .replace(/[\s-]+/g, "_");
    const exact = THEME_GRADIENTS[normalized];
    if (exact) return exact;
    for (const [key, grad] of Object.entries(THEME_GRADIENTS)) {
      if (normalized.includes(key.split("_")[0] ?? "")) return grad;
    }
  }
  let hash = 0;
  for (let i = 0; i < name.length; i += 1) {
    hash = (hash * 31 + name.charCodeAt(i)) >>> 0;
  }
  return FALLBACK_PALETTE[hash % FALLBACK_PALETTE.length] ?? FALLBACK_PALETTE[0];
}

interface CharacterAvatarProps {
  name: string;
  avatarUrl?: string | null | undefined;
  themeColor?: string | null | undefined;
  occupation?: string | null | undefined;
  moodEmoji?: string | null | undefined;
  size?: "sm" | "md" | "lg" | undefined;
  className?: string | undefined;
}

const SIZE_CLASSES: Record<"sm" | "md" | "lg", { box: string; text: string; badge: string }> = {
  sm: {
    box: "w-9 h-9 rounded-xl",
    text: "text-sm",
    badge: "w-4 h-4 text-[10px] -bottom-1 -right-1",
  },
  md: {
    box: "w-14 h-14 rounded-2xl",
    text: "text-xl",
    badge: "w-6 h-6 text-xs -bottom-1 -right-1",
  },
  lg: {
    box: "w-20 h-20 rounded-2xl",
    text: "text-3xl",
    badge: "w-7 h-7 text-sm -bottom-1.5 -right-1.5",
  },
};

function canRenderAvatarUrl(avatarUrl?: string | null): boolean {
  if (!avatarUrl || avatarUrl.includes("cdn.example.com")) return false;
  return avatarUrl.startsWith("http") || avatarUrl.startsWith("/");
}

export function CharacterAvatar({
  name,
  avatarUrl,
  themeColor,
  occupation,
  moodEmoji,
  size = "md",
  className = "",
}: CharacterAvatarProps) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const sz = SIZE_CLASSES[size];
  const gradient = resolveGradient(name, themeColor);
  const imgFailed = Boolean(avatarUrl && failedUrl === avatarUrl);
  const showImage = !imgFailed && canRenderAvatarUrl(avatarUrl);
  const badgeIcon = moodEmoji || (occupation ? occupationIcon(occupation) : null);

  return (
    <div className={`relative shrink-0 ${sz.box} ${className}`}>
      {showImage ? (
        <img
          src={avatarUrl ?? ""}
          alt={name}
          onError={() => setFailedUrl(avatarUrl ?? null)}
          className={`w-full h-full object-cover shadow-md ${sz.box}`}
        />
      ) : (
        <div
          className={`w-full h-full bg-gradient-to-br ${gradient} flex items-center justify-center text-white font-bold shadow-md ${sz.box} ${sz.text}`}
        >
          {name.slice(0, 1) || "?"}
        </div>
      )}
      {badgeIcon && (
        <span
          title={occupation ?? "小镇居民"}
          className={`absolute rounded-full bg-white shadow-sm border border-white/80 flex items-center justify-center leading-none ${sz.badge}`}
        >
          {badgeIcon}
        </span>
      )}
    </div>
  );
}
