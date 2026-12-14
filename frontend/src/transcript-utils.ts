export function appendUniqueTranscript(existing: string, segment: string, maxLength: number): string {
  const cleaned = segment.trim();
  if (!cleaned) return existing;
  const base = existing.trimEnd();
  if (!base) return cleaned.slice(0, maxLength);
  // Avoid duplicating trailing phrase if recognition replays an overlapping final segment.
  const baseWords = base.toLowerCase().split(/\s+/);
  const segWords = cleaned.split(/\s+/);
  let overlap = 0;
  const checkMax = Math.min(baseWords.length, segWords.length, 6);
  for (let size = checkMax; size >= 1; size--) {
    const tail = baseWords.slice(-size).join(" ");
    const head = segWords.slice(0, size).map(word => word.toLowerCase()).join(" ");
    if (tail === head) {
      overlap = size;
      break;
    }
  }
  const rest = segWords.slice(overlap).join(" ");
  if (!rest) return existing;
  return `${base} ${rest}`.slice(0, maxLength);
}

export const directHelpQuestion = (text: string): boolean => {
  const trimmed = text.trim();
  return (
    /(?:^|[.!?]\s+)(?:what|how|why|which|when|where|can you|could you|would you|should (?:i|we)|do (?:i|we) need|which is)\b[^.!?]{2,}\?/i.test(
      trimmed,
    ) ||
    /\b(?:which is (?:better|more preferable|preferable|best)|can you (?:tell|explain)|what should i (?:choose|pick|select)|do(?:n't| not) have (?:that )?much knowledge)\b/i.test(
      trimmed,
    )
  );
};
