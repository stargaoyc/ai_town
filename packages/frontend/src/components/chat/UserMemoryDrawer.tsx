import { useEffect, useState } from "react";
import {
  BookHeart,
  Brain,
  CalendarCheck2,
  Check,
  CheckCircle2,
  Eraser,
  Pencil,
  RotateCcw,
  Sparkles,
  X,
} from "lucide-react";
import { ConfirmDialog, EmptyState, GlassCard, LoadingSpinner } from "@/components/ui";
import { api } from "@/lib/api";
import { describeUserCloseness } from "@/lib/companionStatus";
import {
  useCharacterCommitments,
  useConfirmPersonMemoryEntry,
  useCorrectPersonMemoryEntry,
  useForgetPersonMemoryEntry,
  usePersonMemory,
  usePersonMemoryEntries,
  useResetPersonMemory,
} from "@/lib/queries";
import { toast } from "@/stores/toast";

interface UserMemoryDrawerProps {
  open: boolean;
  characterId: string;
  userId: string;
  onClose: () => void;
}

/**
 * 聊天页「TA 对我的记忆」可编辑抽屉：
 * - 查看归档主档与逐条双时态事实（区分「已确认 / 近期推测」置信度）
 * - 一键确认待确认事实或让角色遗忘错误记忆
 * - 一键导出 Markdown「回忆纪念册」离线珍藏
 */
export function UserMemoryDrawer({ open, characterId, userId, onClose }: UserMemoryDrawerProps) {
  const { data: profileData } = usePersonMemory(characterId, userId, open);
  const { data: entriesData, isLoading } = usePersonMemoryEntries(characterId, userId, open);
  const { data: commitmentsData } = useCharacterCommitments(characterId, userId, open);
  const forgetMutation = useForgetPersonMemoryEntry();
  const confirmMutation = useConfirmPersonMemoryEntry();
  const correctMutation = useCorrectPersonMemoryEntry();
  const resetMutation = useResetPersonMemory();
  const [exporting, setExporting] = useState(false);
  const [editingEntryId, setEditingEntryId] = useState<string | null>(null);
  const [editingText, setEditingText] = useState("");
  const [confirmResetOpen, setConfirmResetOpen] = useState(false);

  // 切换角色或收起抽屉时清理编辑/确认弹窗态，防止跨角色残留旧编辑草稿
  useEffect(() => {
    setEditingEntryId(null);
    setEditingText("");
    setConfirmResetOpen(false);
  }, [characterId, open]);

  if (!open) return null;

  const entries = entriesData?.data ?? [];
  const commitments = commitmentsData?.data ?? [];
  const profileContent = profileData?.data?.content?.trim() ?? "";
  const closeness = describeUserCloseness(profileData?.data?.heat);
  const compactThreshold = Math.max(1, entriesData?.compact_threshold ?? 20);
  const eligibleCount =
    entriesData?.compaction_eligible_count ??
    entries.filter((e) => e.trust_level !== "user_tentative").length;
  const windowPct = Math.min(100, Math.round((eligibleCount / compactThreshold) * 100));
  const hasAnyMemory = entries.length > 0 || Boolean(profileContent);

  const handleConfirmReset = () => {
    setConfirmResetOpen(false);
    resetMutation.mutate(
      { characterId, userId },
      {
        onSuccess: () => {
          setEditingEntryId(null);
          setEditingText("");
          toast.success("已清空 TA 对你的长期记忆，可以像初见一样重新认识啦");
        },
        onError: (err) => toast.error(err instanceof Error ? err.message : "重置记忆失败"),
      },
    );
  };

  const handleForget = (entryId: string) => {
    forgetMutation.mutate(
      { characterId, entryId, userId },
      {
        onSuccess: () => toast.success("已让对方忘掉这条记忆"),
        onError: (err) => toast.error(err instanceof Error ? err.message : "遗忘失败"),
      },
    );
  };

  const handleConfirm = (entryId: string) => {
    confirmMutation.mutate(
      { characterId, entryId, userId },
      {
        onSuccess: () => toast.success("已确认为长期记忆"),
        onError: (err) => toast.error(err instanceof Error ? err.message : "确认失败"),
      },
    );
  };

  const handleStartEdit = (entryId: string, currentContent: string) => {
    setEditingEntryId(entryId);
    setEditingText(currentContent);
  };

  const handleSaveEdit = (entryId: string) => {
    const trimmed = editingText.trim();
    if (!trimmed) {
      toast.error("记忆内容不能为空");
      return;
    }
    correctMutation.mutate(
      { characterId, entryId, content: trimmed, userId },
      {
        onSuccess: () => {
          toast.success("已纠正并标记为高可信长期记忆");
          setEditingEntryId(null);
          setEditingText("");
        },
        onError: (err) => toast.error(err instanceof Error ? err.message : "纠正失败"),
      },
    );
  };

  const handleExportKeepsake = async () => {
    setExporting(true);
    try {
      const md = await api.exportCharacterKeepsakeMarkdown(characterId, userId);
      const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `ai-town-keepsake-${characterId.slice(0, 8)}.md`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast.success("回忆纪念册已导出");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "导出纪念册失败");
    } finally {
      setExporting(false);
    }
  };

  return (
    <GlassCard hover={false} className="mb-4 p-4 border-sakura-200/70 bg-white/80 space-y-3">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div className="flex items-center gap-2 text-sm font-semibold text-sakura-600">
          <Brain className="w-4 h-4" />
          <span>TA 对你的记忆（双时态事实账本）</span>
          <span className="text-xs font-normal text-twilight-400">
            共 {entries.length} 条有效记忆
          </span>
        </div>
        <div className="flex items-center gap-1.5">
          {hasAnyMemory && (
            <button
              type="button"
              disabled={resetMutation.isPending}
              onClick={() => setConfirmResetOpen(true)}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-medium bg-rose-50 text-rose-600 border border-rose-200/70 hover:bg-rose-100 transition-colors disabled:opacity-50"
              title="一键清空 TA 对你的长期印象、全部记忆条目与会话摘要（保留聊天记录）"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              {resetMutation.isPending ? "清空中..." : "重新认识"}
            </button>
          )}
          <button
            type="button"
            disabled={exporting}
            onClick={handleExportKeepsake}
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-medium bg-sakura-50 text-sakura-600 border border-sakura-200/70 hover:bg-sakura-100 transition-colors disabled:opacity-50"
            title="导出与该角色的 Markdown 回忆纪念册"
          >
            <BookHeart className="w-3.5 h-3.5" />
            {exporting ? "导出中..." : "导出纪念册"}
          </button>
          <button
            type="button"
            onClick={onClose}
            title="收起记忆面板"
            className="p-1.5 rounded-lg text-twilight-400 hover:bg-sakura-100/60 hover:text-sakura-600 transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
      </div>

      <div className="rounded-xl bg-white/65 border border-sakura-100/80 px-3 py-1.5 text-[11px] text-twilight-500 leading-relaxed">
        🔒 <strong className="text-twilight-600">隐私与世界观边界：</strong>
        小镇日常由所有访客共享，但 TA
        记住的关于你的私人事实、偏好与对话约定完全按账号专属隔离，你可以随时确认、遗忘或导出珍藏。
      </div>

      {/* 循序渐进关系养成阶段 + 记忆窗口透明仪表（消除「何时会遗忘」的黑盒焦虑） */}
      <div className="grid sm:grid-cols-2 gap-2.5">
        <div className="rounded-xl bg-white/75 border border-sakura-100/90 px-3 py-2 text-xs space-y-1">
          <div className="flex items-center justify-between gap-2">
            <span className="text-twilight-400">当前关系阶段</span>
            <span className="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-sakura-50 text-sakura-600 border border-sakura-200/70">
              {closeness.stage}
            </span>
          </div>
          <p className="text-[11px] text-twilight-400 leading-relaxed">{closeness.hint}</p>
        </div>
        <div className="rounded-xl bg-white/75 border border-sky-soft-100/90 px-3 py-2 text-xs space-y-1.5">
          <div className="flex items-center justify-between gap-2">
            <span className="text-twilight-400">记忆窗口进度</span>
            <span className="font-semibold text-sky-soft-600">
              {eligibleCount} / {compactThreshold}
            </span>
          </div>
          <div
            className="w-full h-1.5 rounded-full bg-sky-soft-100/80 overflow-hidden"
            role="progressbar"
            aria-label="记忆窗口压缩进度"
            aria-valuenow={eligibleCount}
            aria-valuemin={0}
            aria-valuemax={compactThreshold}
          >
            <div
              className="h-full rounded-full bg-gradient-to-r from-sky-soft-400 to-sakura-400 transition-all"
              style={{ width: `${windowPct}%` }}
            />
          </div>
          <p className="text-[11px] text-twilight-400 leading-relaxed">
            满 {compactThreshold} 条稳定事实后将自动提炼融进「长期印象主档」，不会凭空遗忘
          </p>
        </div>
      </div>

      {profileContent && (
        <div className="rounded-xl bg-sakura-50/70 border border-sakura-200/50 px-3 py-2 text-xs text-twilight-600">
          <div className="font-medium text-sakura-600 flex items-center gap-1 mb-1">
            <Sparkles className="w-3 h-3" />
            长期印象主档
          </div>
          <p className="leading-relaxed">{profileContent}</p>
        </div>
      )}

      {commitments.length > 0 && (
        <div className="rounded-xl bg-sky-soft-50/70 border border-sky-soft-200/60 px-3 py-2 text-xs space-y-1.5">
          <div className="font-medium text-sky-soft-700 flex items-center justify-between">
            <span className="inline-flex items-center gap-1">
              <CalendarCheck2 className="w-3.5 h-3.5" />
              我们的约定
            </span>
            <span className="text-[10px] text-twilight-400">{commitments.length} 条</span>
          </div>
          <div className="space-y-1 max-h-28 overflow-y-auto pr-1">
            {commitments.map((c) => {
              const done = c.status === "completed";
              const expired = c.status === "expired";
              const abandoned = c.status === "abandoned";
              const muted = done || expired || abandoned;
              const statusLabel = done
                ? "已兑现"
                : expired
                  ? "已过期"
                  : abandoned
                    ? "已取消"
                    : `进行中 ${c.progress}%`;
              const statusClass = done
                ? "bg-emerald-50 text-emerald-600 border-emerald-200/70"
                : expired || abandoned
                  ? "bg-twilight-50 text-twilight-400 border-twilight-200/70"
                  : "bg-amber-50 text-amber-700 border-amber-200/70";
              return (
                <div
                  key={c.id}
                  className="flex items-center justify-between gap-2 rounded-lg bg-white/75 px-2.5 py-1.5 border border-white/70"
                >
                  <span
                    className={`truncate ${muted ? "line-through text-twilight-400" : "text-twilight-600 font-medium"}`}
                  >
                    {c.title}
                  </span>
                  <span
                    className={`shrink-0 px-1.5 py-0.5 rounded text-[10px] border ${statusClass}`}
                  >
                    {statusLabel}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {isLoading ? (
        <LoadingSpinner text="读取记忆账本..." />
      ) : entries.length === 0 ? (
        <EmptyState
          icon="🫧"
          title="还没有记下具体事实"
          subtitle="多聊几句后，对方会慢慢记住你的偏好与约定"
        />
      ) : (
        <div className="space-y-2 max-h-48 overflow-y-auto pr-1">
          {entries.map((entry) => {
            const isConfirmed = entry.trust_level === "user_confirmed";
            const isTentative = entry.trust_level === "user_tentative";
            const isEditing = editingEntryId === entry.id;
            return (
              <div
                key={entry.id}
                className="flex items-start justify-between gap-3 rounded-xl bg-white/75 border border-white/60 px-3 py-2 text-xs"
              >
                <div className="space-y-1 min-w-0 flex-1">
                  {isEditing ? (
                    <div className="flex items-center gap-1.5">
                      <input
                        type="text"
                        value={editingText}
                        onChange={(e) => setEditingText(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" && !e.nativeEvent.isComposing)
                            handleSaveEdit(entry.id);
                          if (e.key === "Escape") setEditingEntryId(null);
                        }}
                        maxLength={240}
                        className="flex-1 px-2.5 py-1 rounded-lg bg-white border border-sakura-300 text-xs text-twilight-700 focus:outline-none focus:border-sakura-400"
                        placeholder="输入纠正后的准确事实..."
                      />
                      <button
                        type="button"
                        disabled={correctMutation.isPending}
                        onClick={() => handleSaveEdit(entry.id)}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-sakura-500 text-white hover:bg-sakura-600 transition-colors disabled:opacity-50"
                      >
                        <Check className="w-3 h-3" />
                        保存
                      </button>
                      <button
                        type="button"
                        onClick={() => setEditingEntryId(null)}
                        className="px-2 py-1 rounded-lg bg-twilight-50 text-twilight-500 hover:bg-twilight-100 transition-colors"
                      >
                        取消
                      </button>
                    </div>
                  ) : (
                    <>
                      <p className="text-twilight-600 leading-relaxed">{entry.content}</p>
                      {entry.source_quote && (
                        <p
                          className="text-[11px] text-twilight-400 bg-sakura-50/50 border-l-2 border-sakura-200 pl-2 py-0.5 rounded-r-md line-clamp-2"
                          title={entry.source_quote}
                        >
                          原话：「{entry.source_quote}」
                        </p>
                      )}
                    </>
                  )}
                  <div className="flex items-center gap-1.5 text-[10px] text-twilight-300 flex-wrap">
                    <span>来源：{entry.platform}</span>
                    {entry.created_at && <span>· {entry.created_at.slice(0, 10)}</span>}
                    {isConfirmed && (
                      <span className="px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-600 border border-emerald-200/70">
                        已确认
                      </span>
                    )}
                    {isTentative && (
                      <span className="px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200/70">
                        近期推测
                      </span>
                    )}
                  </div>
                </div>
                {!isEditing && (
                  <div className="shrink-0 flex items-center gap-1.5">
                    {!isConfirmed && (
                      <button
                        type="button"
                        disabled={confirmMutation.isPending}
                        onClick={() => handleConfirm(entry.id)}
                        title="确认为准确长期事实"
                        className="inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-emerald-50 text-emerald-600 border border-emerald-200/60 hover:bg-emerald-100 transition-colors disabled:opacity-50"
                      >
                        <CheckCircle2 className="w-3 h-3" />
                        确认
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={correctMutation.isPending}
                      onClick={() => handleStartEdit(entry.id, entry.content)}
                      title="原位纠正这条记忆，旧记录将自动双时态失效"
                      className="inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-sky-soft-50 text-sky-soft-600 border border-sky-soft-200/60 hover:bg-sky-soft-100 transition-colors disabled:opacity-50"
                    >
                      <Pencil className="w-3 h-3" />
                      纠正
                    </button>
                    <button
                      type="button"
                      disabled={forgetMutation.isPending}
                      onClick={() => handleForget(entry.id)}
                      title="标记该事实已失效，后续对话不再召回"
                      className="inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-rose-50 text-rose-500 border border-rose-200/60 hover:bg-rose-100 transition-colors disabled:opacity-50"
                    >
                      <Eraser className="w-3 h-3" />
                      忘掉
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
      <ConfirmDialog
        open={confirmResetOpen}
        danger
        title="清空 TA 对你的全部记忆？"
        description="将清空长期印象主档、全部已记住的事实条目与历史对话摘要，让你们像初次见面一样重新认识；原有聊天记录本身不会被删除。"
        confirmText="确认重新认识"
        onConfirm={handleConfirmReset}
        onCancel={() => setConfirmResetOpen(false)}
      />
    </GlassCard>
  );
}
