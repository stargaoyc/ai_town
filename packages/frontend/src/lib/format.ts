const CQ_CODE_PATTERN = /\[CQ:[^\]]+\]/g;

// 清理 QQ/OneBot CQ 码（如图片、表情、@ 片段），供聊天页、档案页、导出与监控页统一复用
export function cleanCQCodes(text: string): string {
  if (!text) return "";
  return text.replace(CQ_CODE_PATTERN, "").trim();
}

// 相对时间文案的唯一实现：notifications / qq-monitor 等页面共用
export function formatRelativeTime(dateStr?: string | null): string {
  if (!dateStr) return "—";
  const date = new Date(dateStr);
  if (Number.isNaN(date.getTime())) return "—";
  const diff = Date.now() - date.getTime();
  const seconds = Math.floor(diff / 1000);
  if (seconds < 60) return "刚刚";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days} 天前`;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}
