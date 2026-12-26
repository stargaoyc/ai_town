import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";

/**
 * 轻量角色语音播放 Hook：复用单一 Audio 实例，播放结束、切歌或组件卸载时自动释放 ObjectURL。
 */
export function useSpeechPlayer(characterId: string, onError?: (message: string) => void) {
  const [playingId, setPlayingId] = useState<string | null>(null);
  const [loadingId, setLoadingId] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const objectUrlRef = useRef<string | null>(null);
  const requestSeqRef = useRef(0);
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;

  const stop = useCallback(() => {
    // 递增请求序号使所有在途异步 TTS 请求失效，防止快切/卸载后旧音频幽灵播放与 ObjectURL 泄漏
    requestSeqRef.current += 1;
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.onended = null;
      audioRef.current.onerror = null;
      audioRef.current.src = "";
      audioRef.current = null;
    }
    if (objectUrlRef.current) {
      URL.revokeObjectURL(objectUrlRef.current);
      objectUrlRef.current = null;
    }
    setPlayingId(null);
    setLoadingId(null);
  }, []);

  useEffect(() => stop, [stop, characterId]);

  const toggleSpeak = useCallback(
    async (messageId: string, text: string) => {
      if (playingId === messageId || loadingId === messageId) {
        stop();
        return;
      }
      const trimmed = text.trim();
      if (!trimmed) return;

      stop();
      const mySeq = requestSeqRef.current;
      setLoadingId(messageId);
      try {
        const blob = await api.speakCharacter(characterId, trimmed);
        if (mySeq !== requestSeqRef.current) {
          return;
        }
        const url = URL.createObjectURL(blob);
        objectUrlRef.current = url;
        const audio = new Audio(url);
        audioRef.current = audio;
        audio.onended = () => {
          if (mySeq === requestSeqRef.current) stop();
        };
        audio.onerror = () => {
          if (mySeq === requestSeqRef.current) {
            stop();
            onErrorRef.current?.("语音播放失败");
          }
        };
        setLoadingId(null);
        setPlayingId(messageId);
        await audio.play();
      } catch (err) {
        if (mySeq !== requestSeqRef.current) {
          return;
        }
        stop();
        onErrorRef.current?.(err instanceof Error ? err.message : "语音合成失败");
      }
    },
    [characterId, loadingId, playingId, stop],
  );

  return { playingId, loadingId, toggleSpeak, stop };
}
