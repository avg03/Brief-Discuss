import { useEffect, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";

type SpeechResult = ArrayLike<{ transcript: string }>;
type Speech = {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((event: { resultIndex: number; results: ArrayLike<SpeechResult> }) => void) | null;
  onerror: (() => void) | null;
  onend: (() => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
};
const speechWindow = window as Window & {
  SpeechRecognition?: new () => Speech;
  webkitSpeechRecognition?: new () => Speech;
};

export function useDictation(setText: Dispatch<SetStateAction<string>>, maxLength: number) {
  const [message, setMessage] = useState("");
  const [listening, setListening] = useState(false);
  const current = useRef<Speech | null>(null);
  const Recognition = speechWindow.SpeechRecognition ?? speechWindow.webkitSpeechRecognition;

  useEffect(() => () => {
    const recognizer = current.current;
    if (recognizer) {
      recognizer.onresult = recognizer.onerror = recognizer.onend = null;
      current.current = null;
      recognizer.abort();
    }
  }, []);

  function toggle() {
    if (current.current) {
      current.current.stop();
      return;
    }
    if (!Recognition) {
      setMessage("This browser does not support dictation. You can continue by typing.");
      return;
    }
    try {
      const recognizer = new Recognition();
      current.current = recognizer;
      recognizer.lang = navigator.language || "en";
      recognizer.continuous = true;
      recognizer.interimResults = false;
      recognizer.onresult = event => {
        if (current.current !== recognizer) return;
        const transcript = Array.from(event.results).slice(event.resultIndex ?? 0)
          .map(result => result[0]?.transcript ?? "").join(" ").trim();
        if (transcript) setText(text => [text.trimEnd(), transcript].filter(Boolean).join(" ").slice(0, maxLength));
      };
      recognizer.onend = () => {
        if (current.current !== recognizer) return;
        current.current = null;
        setListening(false);
      };
      recognizer.onerror = () => {
        if (current.current !== recognizer) return;
        current.current = null;
        setListening(false);
        setMessage("Voice input is unavailable. You can continue by typing.");
      };
      setMessage("");
      setListening(true);
      recognizer.start();
    } catch {
      current.current = null;
      setListening(false);
      setMessage("Voice input could not start. You can continue by typing.");
    }
  }

  return { listening, message, supported: Boolean(Recognition), toggle };
}
