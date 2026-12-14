import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { SpeechAccess } from "./speech-mode";

export class AutoplayBlockedError extends Error {
  constructor(message = "Browser autoplay blocked playback") {
    super(message);
    this.name = "AutoplayBlockedError";
  }
}

let sharedAudioContext: AudioContext | undefined;

export function unlockPlaybackSession(): void {
  try {
    const AudioCtx = window.AudioContext;
    if (AudioCtx) {
      sharedAudioContext ??= new AudioCtx();
      if (sharedAudioContext.state === "suspended") {
        void sharedAudioContext.resume().catch(() => {});
      }
    }
    if ("speechSynthesis" in window) {
      window.speechSynthesis.getVoices();
    }
  } catch { /* Audio priming is optional. */ }
}

let activeStop: (() => void) | undefined;
let activePlayback = false;
let muted = false;
try { muted = window.localStorage.getItem("briefready.speech-muted") === "true"; } catch { /* Storage is optional. */ }
const muteListeners = new Set<() => void>();

export function isAudioPlaying(): boolean { return activePlayback && Boolean(activeStop); }
export function isMicCapturing(): boolean { return !activePlayback && Boolean(activeStop); }

function subscribeMute(listener: () => void) {
  muteListeners.add(listener);
  return () => { muteListeners.delete(listener); };
}

export function useSpeechMute() {
  return useSyncExternalStore(subscribeMute, () => muted);
}

export function setSpeechMuted(value: boolean) {
  muted = value;
  try { window.localStorage.setItem("briefready.speech-muted", String(value)); } catch { /* Storage is optional. */ }
  if (muted && activePlayback) stopAudio();
  muteListeners.forEach(listener => listener());
}

export function stopAudio() { activeStop?.(); }

export function ownAudio(stop: () => void, playback = false) {
  stopAudio();
  activeStop = stop;
  activePlayback = playback;
  return () => { if (activeStop === stop) activeStop = undefined; };
}

export function meterMicrophone(stream: MediaStream, update: (level: number) => void) {
  if (!window.AudioContext) return () => {};
  const context = new AudioContext();
  const source = context.createMediaStreamSource(stream);
  const analyser = context.createAnalyser();
  analyser.fftSize = 256;
  source.connect(analyser);
  const samples = new Float32Array(analyser.fftSize);
  let frame = 0;
  let level = 0;
  let lastUpdate = 0;
  function sample(now: number) {
    if (now - lastUpdate >= 40) {
      analyser.getFloatTimeDomainData(samples);
      const rms = Math.sqrt(samples.reduce((sum, value) => sum + value * value, 0) / samples.length);
      level = 0.55 * level + 0.45 * Math.min(1, rms * 7);
      update(level);
      lastUpdate = now;
    }
    frame = requestAnimationFrame(sample);
  }
  void context.resume().catch(() => {});
  frame = requestAnimationFrame(sample);
  return () => {
    cancelAnimationFrame(frame);
    source.disconnect();
    void context.close().catch(() => {});
  };
}

export function useSpeech() {
  const access = useContext(SpeechAccess);
  const latestAccess = useRef(access);
  useLayoutEffect(() => { latestAccess.current = access; }, [access]);
  const [speaking, setSpeaking] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [message, setMessage] = useState("");
  const stopCurrent = useRef<(() => void) | undefined>(undefined);
  const stop = useCallback(() => stopCurrent.current?.(), []);
  const browserSupported = "speechSynthesis" in window && "SpeechSynthesisUtterance" in window;
  const supported = Boolean(access) || browserSupported;
  useEffect(() => () => stopCurrent.current?.(), []);

  function speak(text: string, onEnded?: () => void, onStarted?: () => void) {
    if (muted) return;
    const access = latestAccess.current;
    if (access) {
      let started = false;
      const controller = new AbortController();
      const release = ownAudio(cancel, true);
      function finish() {
        if (stopCurrent.current !== cancel) return;
        stopCurrent.current = undefined;
        release();
        setSpeaking(false); setPlaying(false);
      }
      function cancel() { controller.abort(); finish(); }
      stopCurrent.current = cancel;
      setMessage(""); setSpeaking(true);
      void import("./managed-speech").then(({ playManagedSpeech }) => playManagedSpeech(access, text, controller.signal,
        () => {
          if (controller.signal.aborted) return;
          started = true;
          setPlaying(true);
          onStarted?.();
        }))
        .then(() => {
          if (controller.signal.aborted) return;
          finish();
          onEnded?.();
        }, () => {
          if (controller.signal.aborted) return;
          finish();
          if (!started && browserSupported) playInBrowser(text, onEnded, true, onStarted);
          else setMessage("Azure Speech playback is unavailable. The text is still visible.");
        });
      return;
    }
    playInBrowser(text, onEnded, false, onStarted);
  }

  function playInBrowser(text: string, onEnded?: () => void, fallback = false, onStarted?: () => void) {
    if (!browserSupported) return;
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = navigator.language || "en";
    const release = ownAudio(stop, true);
    function finish() {
      utterance.onstart = utterance.onend = utterance.onerror = null;
      stopCurrent.current = undefined;
      release();
      setSpeaking(false); setPlaying(false);
    }
    function stop() { finish(); window.speechSynthesis.cancel(); }
    stopCurrent.current = stop;
    utterance.onstart = () => { setPlaying(true); onStarted?.(); };
    utterance.onend = () => { finish(); onEnded?.(); };
    utterance.onerror = () => { finish(); setMessage("Playback didn’t start. Use Read question aloud to try again."); };
    setMessage(fallback ? "Azure Speech is unavailable. Using browser playback." : ""); setSpeaking(true);
    try { window.speechSynthesis.speak(utterance); }
    catch { finish(); setMessage("Playback is unavailable. The text is still visible."); }
  }

  return { speaking, playing, message, supported, speak, stop };
}

const sessions = new Map<string, string>();

export function voiceSessionId(projectId: string) {
  const existing = sessions.get(projectId);
  if (existing) return existing;
  const key = `briefready.voice.${projectId}`;
  let id = crypto.randomUUID();
  try {
    const saved = sessionStorage.getItem(key);
    if (saved && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(saved)) id = saved as typeof id;
    else sessionStorage.setItem(key, id);
  } catch { /* Session remains usable in memory. */ }
  sessions.set(projectId, id);
  return id;
}
