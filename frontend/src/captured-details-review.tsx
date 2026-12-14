import { useState } from "react";
import { capturedDetails } from "./captured-details";

const inr = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });

function DetailInput({ label, value, currency, pattern, index }: {
  label: string; value: string; currency?: string; pattern?: string; index: number;
}) {
  const [input, setInput] = useState(value);
  const amount = Number(input.replaceAll(",", ""));
  const validAmount = currency && input.trim() && pattern && new RegExp(`^(?:${pattern})$`).test(input);
  return <div className="stack compact">
    <label>{label}{currency ? ` (${currency})` : ""}
      <input name={`captured-detail-${index}`} type={label === "Email address" ? "email" : "text"}
        inputMode={pattern ? "decimal" : label === "Phone number" ? "tel" : undefined}
        required pattern={pattern ?? String.raw`.*\S.*`} maxLength={300}
        value={input} onChange={event => setInput(event.target.value)}/>
    </label>
    {validAmount && <p className="muted small" aria-live="polite">Confirmed amount would be {currency}{inr.format(amount)}.</p>}
  </div>;
}

export function CapturedDetailsReview({ text, prompt = "", disabled, readOnly = false }: {
  text: string; prompt?: string; disabled?: boolean; readOnly?: boolean;
}) {
  const details = capturedDetails(text, prompt);
  if (!details.length) return null;
  return <fieldset className="voice-clarification captured-details" disabled={disabled}>
    <legend className="sr-only">Review captured answer</legend>
    <h3>Review captured answer</h3>
    <p className="muted small">{readOnly ? "Verify these details or choose a different answer."
      : "Verify these details before saving. Edits here are applied to the answer you send."}</p>
    {readOnly ? <dl>{details.map(detail => <div key={detail.start}>
      <dt>{detail.label}</dt><dd>{detail.currency}{detail.value}</dd>
    </div>)}</dl> :
      details.map((detail, index) => <DetailInput key={`${detail.label}:${index}:${detail.value}`} {...detail} index={index}/>)}
  </fieldset>;
}
