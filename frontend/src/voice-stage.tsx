import type { CSSProperties, ReactNode } from "react";
import { Icon } from "./components";

export type VoiceState = "ready" | "listening" | "routing" | "thinking" | "preparing-audio" | "speaking" | "review";

const labels: Record<VoiceState, string> = {
  ready: "Ready to listen",
  listening: "Listening to your answer",
  routing: "Checking your message",
  thinking: "Preparing a reply",
  "preparing-audio": "Preparing audio",
  speaking: "BriefReady is speaking",
  review: "Review your answer",
};

const shape = [0.22, 0.42, 0.34, 0.66, 0.44, 0.84, 0.52, 0.96, 0.62, 1, 0.74, 0.92,
  0.56, 0.88, 0.68, 0.95, 0.52, 0.78, 0.44, 0.64, 0.36, 0.48, 0.28];

export function VoiceStage({
  state,
  level,
  supported,
  disabled,
  toggle,
  stop,
  typeInstead,
  typingMode = false,
  liveFinal = "",
  liveInterim = "",
  children,
}: {
  state: VoiceState;
  level: number;
  supported: boolean;
  disabled?: boolean;
  toggle: () => void;
  stop?: () => void;
  typeInstead: () => void;
  typingMode?: boolean;
  liveFinal?: string;
  liveInterim?: string;
  children?: ReactNode;
}) {
  const recording = state === "listening";
  const speaking = state === "speaking" || state === "preparing-audio";
  const micLabel = recording ? "Finish speaking" : speaking ? "Interrupt and speak" : "Start speaking";
  const showLiveBox = recording || (!typingMode && Boolean(liveFinal.trim() || liveInterim.trim()));

  return <section className="voice-stage stack" data-state={state} aria-label="Answer input">
    {!typingMode && <div className="voice-stage-center stack compact">
      <button className="voice-mic" type="button" aria-label={micLabel} aria-pressed={recording}
        disabled={disabled || !supported} onClick={toggle}>
        {recording ? <span className="voice-stop-glyph" aria-hidden="true"/> : <Icon name="mic" size={24}/>}
      </button>
      <p className="voice-status" role="status">
        {supported || speaking || state === "thinking" || state === "routing"
          ? labels[state] : "Microphone unavailable"}
      </p>
      <div className="voice-wave" aria-hidden="true">
        {shape.map((height, index) => <span key={index} style={{
          "--bar-height": height,
          "--bar-delay": `${index * -47}ms`,
          "--bar-scale": recording ? 0.16 + level * 0.84 : 0.14,
        } as CSSProperties}/>)}
      </div>
    </div>}

    {showLiveBox && <div className="voice-live-box" aria-live="polite">
      <p className="voice-live-text preserve">
        <span>{liveFinal}</span>
        {liveInterim && <span className="voice-interim">{liveFinal ? ` ${liveInterim}` : liveInterim}</span>}
        {!liveFinal && !liveInterim && <span className="voice-interim">Listening… start speaking whenever you are ready.</span>}
      </p>
      {recording && <p className="voice-live-caption">Live transcription</p>}
    </div>}

    {children}

    <div className="voice-stage-actions">
      {speaking && stop && <button type="button" className="quiet" onClick={stop}>Stop playback</button>}
      {supported && <button type="button" className="quiet" disabled={disabled} onClick={typeInstead}>
        {typingMode ? "Use voice instead" : "Type instead"}
      </button>}
    </div>
  </section>;
}
