import { useEffect, useState } from "react";
import { Gift, Megaphone, Send } from "lucide-react";
import { AnimeButton, GlassCard } from "@/components/ui";
import type { MapCharacter } from "@/lib/api-types";
import { describeScene } from "@/lib/companionStatus";
import { useDropGift, usePostTownBulletin, useTownBulletin } from "@/lib/queries";
import { toast } from "@/stores/toast";

interface TownInterventionPanelProps {
  characters: MapCharacter[];
  defaultCharacterId?: string | null;
  disabled?: boolean;
}

const GIFT_PRESETS: ReadonlyArray<{ id: string; label: string; emoji: string }> = [
  { id: "cake", label: "草莓蛋糕", emoji: "🍰" },
  { id: "flower", label: "向日葵花束", emoji: "💐" },
  { id: "coffee", label: "手冲咖啡", emoji: "☕" },
  { id: "novel", label: "精装小说", emoji: "📖" },
  { id: "gift_box", label: "惊喜礼物盒", emoji: "🎁" },
  { id: "umbrella", label: "晴雨伞", emoji: "☂️" },
];

/**
 * 2D 地图页「远方笔友」互动面板：向角色邮寄礼物，或在广场公告板张贴话题引发群体讨论。
 */
export function TownInterventionPanel({
  characters,
  defaultCharacterId,
  disabled = false,
}: TownInterventionPanelProps) {
  const [tab, setTab] = useState<"gift" | "bulletin">("gift");
  const [targetCharId, setTargetCharId] = useState<string>(defaultCharacterId ?? "");
  const [itemId, setItemId] = useState<string>("cake");
  const [note, setNote] = useState("");
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");

  const dropGift = useDropGift();
  const bulletinQuery = useTownBulletin(5);
  const postBulletin = usePostTownBulletin();

  useEffect(() => {
    if (defaultCharacterId) {
      setTargetCharId(defaultCharacterId);
    }
  }, [defaultCharacterId]);

  const effectiveCharId =
    (targetCharId && characters.some((c) => c.id === targetCharId) ? targetCharId : "") ||
    (defaultCharacterId && characters.some((c) => c.id === defaultCharacterId)
      ? defaultCharacterId
      : "") ||
    characters[0]?.id ||
    "";

  const handleSendGift = () => {
    if (!effectiveCharId || disabled) return;
    dropGift.mutate(
      { characterId: effectiveCharId, itemId, note: note.trim() },
      {
        onSuccess: (res) => {
          toast.success(`已将「${res.item_name}」寄给 ${res.character_name}`);
          setNote("");
        },
        onError: (err) => toast.error(err instanceof Error ? err.message : "寄送礼物失败"),
      },
    );
  };

  const handlePostBulletin = () => {
    if (!title.trim() || !content.trim() || disabled) return;
    postBulletin.mutate(
      { title: title.trim(), content: content.trim() },
      {
        onSuccess: () => {
          toast.success("已张贴到中央广场公告板");
          setTitle("");
          setContent("");
        },
        onError: (err) => toast.error(err instanceof Error ? err.message : "发布公告失败"),
      },
    );
  };

  const bulletins = bulletinQuery.data?.data ?? [];

  return (
    <GlassCard hover={false} className="space-y-3 border-twilight-200/60">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold text-twilight-600">远方笔友邮筒</span>
        <div className="inline-flex rounded-xl bg-white/70 border border-white/60 p-0.5 text-[11px]">
          <button
            type="button"
            onClick={() => setTab("gift")}
            className={`px-2.5 py-1 rounded-lg inline-flex items-center gap-1 transition-all ${
              tab === "gift"
                ? "bg-sakura-400 text-white shadow-sm"
                : "text-twilight-500 hover:text-sakura-600"
            }`}
          >
            <Gift className="w-3 h-3" />
            寄礼物
          </button>
          <button
            type="button"
            onClick={() => setTab("bulletin")}
            className={`px-2.5 py-1 rounded-lg inline-flex items-center gap-1 transition-all ${
              tab === "bulletin"
                ? "bg-twilight-400 text-white shadow-sm"
                : "text-twilight-500 hover:text-twilight-600"
            }`}
          >
            <Megaphone className="w-3 h-3" />
            广场公告
          </button>
        </div>
      </div>

      {tab === "gift" ? (
        <div className="space-y-2.5 text-xs">
          <select
            value={effectiveCharId}
            onChange={(e) => setTargetCharId(e.target.value)}
            disabled={disabled || characters.length === 0}
            className="w-full px-3 py-2 rounded-xl bg-white/75 border border-white/60 text-twilight-600 focus:outline-none focus:border-sakura-300"
          >
            {characters.map((c) => (
              <option key={c.id} value={c.id}>
                收件人：{c.name}（{describeScene(c.location, c.location)}）
              </option>
            ))}
          </select>

          <div className="grid grid-cols-3 gap-1.5">
            {GIFT_PRESETS.map((g) => (
              <button
                key={g.id}
                type="button"
                onClick={() => setItemId(g.id)}
                className={`px-2 py-1.5 rounded-xl border text-left transition-all ${
                  itemId === g.id
                    ? "bg-sakura-100/90 border-sakura-300 text-sakura-700 font-medium"
                    : "bg-white/60 border-white/60 text-twilight-500 hover:bg-white/80"
                }`}
              >
                <span className="mr-1">{g.emoji}</span>
                {g.label}
              </button>
            ))}
          </div>

          <input
            value={note}
            onChange={(e) => setNote(e.target.value)}
            maxLength={120}
            placeholder="附一张手写卡片（可选）..."
            className="w-full px-3 py-2 rounded-xl bg-white/75 border border-white/60 text-twilight-600 placeholder-twilight-300 focus:outline-none focus:border-sakura-300"
          />

          <AnimeButton
            onClick={handleSendGift}
            disabled={disabled || !effectiveCharId || dropGift.isPending}
            className="w-full !py-2 !text-xs flex items-center justify-center gap-1.5"
          >
            <Send className="w-3.5 h-3.5" />
            {dropGift.isPending ? "投递中..." : "寄出远方礼物"}
          </AnimeButton>
        </div>
      ) : (
        <div className="space-y-2.5 text-xs">
          <input
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            maxLength={50}
            placeholder="公告标题（如：周末咖啡店甜品品鉴）"
            className="w-full px-3 py-2 rounded-xl bg-white/75 border border-white/60 text-twilight-600 placeholder-twilight-300 focus:outline-none focus:border-twilight-300"
          />
          <textarea
            value={content}
            onChange={(e) => setContent(e.target.value)}
            maxLength={200}
            rows={2}
            placeholder="写下想让小镇居民讨论的话题..."
            className="w-full px-3 py-2 rounded-xl bg-white/75 border border-white/60 text-twilight-600 placeholder-twilight-300 resize-none focus:outline-none focus:border-twilight-300"
          />
          <AnimeButton
            onClick={handlePostBulletin}
            disabled={disabled || !title.trim() || !content.trim() || postBulletin.isPending}
            className="w-full !py-2 !text-xs flex items-center justify-center gap-1.5"
          >
            <Megaphone className="w-3.5 h-3.5" />
            {postBulletin.isPending ? "张贴中..." : "张贴到广场公告板"}
          </AnimeButton>

          {bulletins.length > 0 && (
            <div className="space-y-1.5 pt-1 border-t border-white/50 max-h-32 overflow-y-auto">
              {bulletins.map((b) => (
                <div
                  key={b.id}
                  className="rounded-lg bg-white/60 px-2.5 py-1.5 text-[11px] text-twilight-500"
                >
                  <div className="font-medium text-twilight-700 truncate">{b.title}</div>
                  <div className="line-clamp-2 text-twilight-400">{b.content}</div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </GlassCard>
  );
}
