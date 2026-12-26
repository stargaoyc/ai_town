import { useCallback, useEffect, useRef, useState } from "react";

interface SpeechRecognitionResultLike {
  readonly isFinal: boolean;
  readonly 0: { readonly transcript: string };
}

interface SpeechRecognitionEventLike {
  readonly resultIndex: number;
  readonly results: ArrayLike<SpeechRecognitionResultLike>;
}

interface SpeechRecognitionInstance {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: (() => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
}

type SpeechRecognitionCtor = new () => SpeechRecognitionInstance;

function resolveSpeechRecognitionCtor(): SpeechRecognitionCtor | null {
  if (typeof window === "undefined") return null;
  const win = window as unknown as {
    SpeechRecognition?: SpeechRecognitionCtor;
    webkitSpeechRecognition?: SpeechRecognitionCtor;
  };
  return win.SpeechRecognition ?? win.webkitSpeechRecognition ?? null;
}

/**
 * 浏览器原生 Web Speech API 语音输入 Hook（不支持时自动静默降级）。
 */
export function useVoiceInput(onTranscript: (text: string) => void, lang = "zh-CN") {
  const [supported] = useState(() => resolveSpeechRecognitionCtor() !== null);
  const [listening, setListening] = useState(false);
  const recognitionRef = useRef<SpeechRecognitionInstance | null>(null);
  const onTranscriptRef = useRef(onTranscript);
  onTranscriptRef.current = onTranscript;

  const stopListening = useCallback(() => {
    const inst = recognitionRef.current;
    if (inst) {
      // 先解绑异步事件回调，避免组件卸载后浏览器延迟触发 onend/onresult
      inst.onresult = null;
      inst.onerror = null;
      inst.onend = null;
      try {
        inst.stop();
      } catch {
        // 已停止时忽略
      }
      recognitionRef.current = null;
    }
    setListening(false);
  }, []);

  useEffect(() => stopListening, [stopListening]);

  const toggleListening = useCallback(() => {
    if (listening) {
      stopListening();
      return;
    }
    const Ctor = resolveSpeechRecognitionCtor();
    if (!Ctor) return;

    const instance = new Ctor();
    instance.lang = lang;
    instance.continuous = false;
    instance.interimResults = false;
    instance.onresult = (event) => {
      const parts: string[] = [];
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        const res = event.results[i];
        if (res?.isFinal && res[0]?.transcript) {
          parts.push(res[0].transcript);
        }
      }
      const text = parts.join("").trim();
      if (text) onTranscriptRef.current(text);
    };
    instance.onerror = () => {
      recognitionRef.current = null;
      setListening(false);
    };
    instance.onend = () => {
      recognitionRef.current = null;
      setListening(false);
    };
    recognitionRef.current = instance;
    setListening(true);
    try {
      instance.start();
    } catch {
      recognitionRef.current = null;
      setListening(false);
    }
  }, [lang, listening, stopListening]);

  return { supported, listening, toggleListening, stopListening };
}
