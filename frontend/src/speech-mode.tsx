import { createContext } from "react";
import type { Access } from "./api";

export const managedSpeechEnabled = (import.meta.env.VITE_MANAGED_SPEECH_ENABLED ?? "true") === "true";

export const SpeechAccess = createContext<Access | undefined>(undefined);
