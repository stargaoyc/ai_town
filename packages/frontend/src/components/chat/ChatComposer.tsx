import type { KeyboardEvent, RefObject } from "react";
import { EyeOff, Mic, MicOff, Send, Square } from "lucide-react";

interface ChatComposerProps {
  input: string;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  incognitoMode: boolean;
  voiceSupported: boolean;
  voiceListening: boolean;
  isStreamingOrPending: boolean;
  canSend: boolean;
  onChangeInput: (value: string) => void;
  onKeyDown: (e: KeyboardEvent) => void;
  onToggleIncognito: () => void;
  onCloseIncognito: () => void;
  onToggleVoice: () => void;
  onCancel: () => void;
  onSend: () => void;
}

export function ChatComposer({
  input,
  textareaRef,
  incognitoMode,
  voiceSupported,
  voiceListening,
  isStreamingOrPending,
  canSend,
  onChangeInput,
  onKeyDown,
  onToggleIncognito,
  onCloseIncognito,
  onToggleVoice,
  onCancel,
  onSend,
}: ChatComposerProps) {
  return (
    <>
      {incognitoMode && (
        <div className="mb-2 px-3.5 py-1.5 rounded-xl bg-twilight-50/90 border border-twilight-200/70 text-[11px] text-twilight-600 flex items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5">
            <EyeOff className="w-3.5 h-3.5 text-twilight-500 shrink-0" />
            无痕对话已开启：本轮倾诉不会记入 TA 的长期记忆、对话摘要或回忆纪念册
          </span>
          <button
            type="button"
            onClick={onCloseIncognito}
            className="text-twilight-400 hover:text-twilight-600 underline shrink-0"
          >
            关闭
          </button>
        </div>
      )}

      <div className="flex gap-3 items-end">
        <button
          type="button"
          onClick={onToggleIncognito}
          aria-pressed={incognitoMode}
          aria-label={incognitoMode ? "关闭无痕对话" : "开启本轮无痕对话"}
          title={
            incognitoMode
              ? "无痕模式已开启（点击恢复正常记忆）"
              : "开启本轮无痕对话（不记入 TA 的长期记忆）"
          }
          className={`p-3 rounded-2xl border transition-all shrink-0 ${
            incognitoMode
              ? "bg-twilight-500 text-white border-twilight-500 shadow-sm"
              : "bg-white/70 text-twilight-400 border-white/50 hover:text-twilight-600"
          }`}
        >
          <EyeOff className="w-5 h-5" />
        </button>
        <textarea
          ref={textareaRef}
          value={input}
          onChange={(e) => onChangeInput(e.target.value)}
          onKeyDown={onKeyDown}
          placeholder={
            voiceListening
              ? "正在聆听语音输入..."
              : incognitoMode
                ? "无痕输入中（本轮不写入长期记忆）..."
                : "输入消息..."
          }
          rows={1}
          className="flex-1 px-4 py-3 rounded-2xl bg-white/70 border border-white/40 text-sm text-twilight-600 placeholder-twilight-300 resize-none max-h-32 overflow-y-auto focus:outline-none focus:border-sakura-300/50 transition-colors"
        />
        {voiceSupported && (
          <button
            type="button"
            onClick={onToggleVoice}
            title={voiceListening ? "停止语音输入" : "语音输入"}
            className={`p-3 rounded-2xl border transition-all ${
              voiceListening
                ? "bg-rose-500 text-white border-rose-500 animate-pulse"
                : "bg-white/70 text-twilight-500 border-white/50 hover:text-sakura-600"
            }`}
          >
            {voiceListening ? <MicOff className="w-5 h-5" /> : <Mic className="w-5 h-5" />}
          </button>
        )}
        {isStreamingOrPending ? (
          <button
            type="button"
            onClick={onCancel}
            title="停止生成"
            aria-label="停止生成"
            className="inline-flex items-center gap-1.5 px-3.5 py-3 rounded-2xl bg-gradient-to-r from-rose-400 to-rose-500 text-white text-xs font-semibold hover:shadow-lg hover:shadow-rose-400/30 transition-all shrink-0"
          >
            <Square className="w-4 h-4 fill-current" />
            <span>停止生成</span>
          </button>
        ) : (
          <button
            type="button"
            onClick={onSend}
            disabled={!canSend}
            className="p-3 rounded-2xl bg-gradient-to-r from-sakura-400 to-sakura-500 text-white disabled:opacity-40 disabled:cursor-not-allowed hover:shadow-lg hover:shadow-sakura-400/30 transition-all"
          >
            <Send className="w-5 h-5" />
          </button>
        )}
      </div>
    </>
  );
}
