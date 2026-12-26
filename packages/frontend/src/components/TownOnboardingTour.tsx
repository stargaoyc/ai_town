import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { Compass, Map as MapIcon, MessageCircle, Sparkles, Users, X } from "lucide-react";
import { GlassCard } from "@/components/ui";
import { useRecommendedCharacters } from "@/lib/queries";

const STORAGE_KEY = "ai_town_onboarding_v1_done";

function readDismissed(): boolean {
  if (typeof window === "undefined") return false;
  return window.localStorage.getItem(STORAGE_KEY) === "1";
}

/**
 * 首页「一键带我逛小镇」30 秒 3 步新手导览：
 * 帮助初次到访者在 30 秒内完成「看 2D 小镇实况 → 认识一位推荐居民 → 发送首句消息」心流闭环。
 */
export function TownOnboardingTour() {
  const [dismissed, setDismissed] = useState<boolean>(readDismissed);
  const [step, setStep] = useState<0 | 1 | 2>(0);
  // 与首页推荐卡片共用 limit=4 缓存键，收起导览后不发额外请求
  const { data: recData } = useRecommendedCharacters(4, !dismissed);
  const firstCandidate = recData?.data?.[0];

  const markDone = () => {
    setDismissed(true);
    if (typeof window !== "undefined") {
      window.localStorage.setItem(STORAGE_KEY, "1");
    }
  };

  const reopen = () => {
    setStep(0);
    setDismissed(false);
  };

  if (dismissed) {
    return (
      <div className="flex justify-end">
        <button
          type="button"
          onClick={reopen}
          className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-medium bg-white/70 border border-sakura-200/70 text-sakura-600 hover:bg-sakura-50 transition-colors"
        >
          <Compass className="w-3.5 h-3.5" />
          一键带我逛小镇（30 秒导览）
        </button>
      </div>
    );
  }

  const steps = [
    {
      icon: MapIcon,
      badge: "第 1 步 / 共 3 步",
      title: "先看看此刻正在呼吸的 2D 小镇",
      desc: "12 处场景随昼夜与天气变化，居民会自主逛街、打工、偶遇闲聊并在场景上方冒出「活故事气泡」；你还可以拖动时间轴回看你离开时发生的事。",
      action: (
        <Link
          to="/map"
          onClick={markDone}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-gradient-to-r from-sakura-400 to-sakura-500 text-white text-xs font-semibold shadow-sm hover:opacity-95 transition-opacity"
        >
          <MapIcon className="w-3.5 h-3.5" />
          去逛 2D 小镇地图
        </Link>
      ),
    },
    {
      icon: Users,
      badge: "第 2 步 / 共 3 步",
      title: "从 24 位居民中结识第一位朋友",
      desc: "无需一次性记住所有人——下方「今日初见推荐」会按性格互补与熟人引荐挑选 3–4 位此刻在小镇活跃的居民，点开卡片即可打招呼。",
      action: (
        <Link
          to="/characters"
          onClick={markDone}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-gradient-to-r from-sky-soft-400 to-sky-soft-500 text-white text-xs font-semibold shadow-sm hover:opacity-95 transition-opacity"
        >
          <Users className="w-3.5 h-3.5" />
          浏览全部居民
        </Link>
      ),
    },
    {
      icon: MessageCircle,
      badge: "第 3 步 / 共 3 步",
      title: firstCandidate
        ? `现在就和「${firstCandidate.name}」聊第一句吧`
        : "发出你的第一句消息，开启专属记忆",
      desc: "小镇日常对所有访客共享，但 TA 对你的私人记忆、偏好和聊天约定完全按账号专属隔离；聊天页还准备了 3 条动态破冰话题。",
      action: firstCandidate ? (
        <Link
          to="/chat/$characterId"
          params={{ characterId: firstCandidate.id }}
          onClick={markDone}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-gradient-to-r from-sakura-400 to-twilight-400 text-white text-xs font-semibold shadow-sm hover:opacity-95 transition-opacity"
        >
          <MessageCircle className="w-3.5 h-3.5" />
          立即和 {firstCandidate.name} 打招呼
        </Link>
      ) : (
        <Link
          to="/characters"
          onClick={markDone}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-gradient-to-r from-sakura-400 to-twilight-400 text-white text-xs font-semibold shadow-sm"
        >
          <MessageCircle className="w-3.5 h-3.5" />
          挑选一位居民开聊
        </Link>
      ),
    },
  ] as const;

  const current = steps[step];
  const Icon = current.icon;

  return (
    <GlassCard
      hover={false}
      className="border-sakura-300/70 bg-gradient-to-r from-white/85 via-sakura-50/50 to-sky-soft-50/50 space-y-3"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex items-start gap-3">
          <div className="w-10 h-10 rounded-2xl bg-gradient-to-br from-sakura-400 to-twilight-400 text-white flex items-center justify-center shrink-0 shadow-sm">
            <Icon className="w-5 h-5" />
          </div>
          <div className="space-y-1">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-sakura-100 text-sakura-700">
                <Sparkles className="w-3 h-3" />
                一键带我逛小镇 · {current.badge}
              </span>
            </div>
            <h3 className="text-sm font-bold text-twilight-700">{current.title}</h3>
            <p className="text-xs text-twilight-500 leading-relaxed">{current.desc}</p>
          </div>
        </div>
        <button
          type="button"
          onClick={markDone}
          aria-label="收起新手导览"
          className="p-1.5 rounded-xl text-twilight-400 hover:bg-white/70 hover:text-sakura-600 transition-colors shrink-0"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      <div className="flex items-center justify-between flex-wrap gap-2 pt-1">
        <div className="flex items-center gap-1.5">
          {([0, 1, 2] as const).map((idx) => (
            <button
              key={idx}
              type="button"
              onClick={() => setStep(idx)}
              className={`h-1.5 rounded-full transition-all ${
                step === idx ? "w-6 bg-sakura-400" : "w-2 bg-twilight-200 hover:bg-sakura-200"
              }`}
              aria-label={`切换到第 ${idx + 1} 步`}
            />
          ))}
        </div>
        <div className="flex items-center gap-2">
          {step > 0 && (
            <button
              type="button"
              onClick={() => setStep((s) => (s > 0 ? ((s - 1) as 0 | 1 | 2) : 0))}
              className="px-2.5 py-1.5 rounded-xl text-xs font-medium text-twilight-500 hover:bg-white/70 transition-colors"
            >
              上一步
            </button>
          )}
          {step < 2 ? (
            <button
              type="button"
              onClick={() => setStep((s) => (s < 2 ? ((s + 1) as 0 | 1 | 2) : 2))}
              className="px-3 py-1.5 rounded-xl text-xs font-semibold bg-white/85 border border-sakura-200 text-sakura-600 hover:bg-sakura-50 transition-colors"
            >
              下一步 →
            </button>
          ) : (
            <button
              type="button"
              onClick={markDone}
              className="px-2.5 py-1.5 rounded-xl text-xs font-medium text-twilight-500 hover:bg-white/70 transition-colors"
            >
              我知道了
            </button>
          )}
          {current.action}
        </div>
      </div>
    </GlassCard>
  );
}
