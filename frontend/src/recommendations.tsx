import { useEffect, useState } from "react";
import type { Recommendation, RecommendationChoice } from "./api";
import { Icon } from "./components";
import { useSpeechController } from "./speech-controller";

const ACTIONS: { value: RecommendationChoice["action"]; label: string }[] = [
  { value: "accept", label: "Include as written" },
  { value: "edit", label: "Edit & include" },
  { value: "reject", label: "Leave out" },
  { value: "defer", label: "Decide later" },
];

export function Recommendations({
  offers,
  version,
  busy,
  save,
}: {
  offers: Recommendation[];
  version?: number;
  busy: boolean;
  save: (choices: RecommendationChoice[]) => void;
}) {
  const [choices, setChoices] = useState<Record<string, RecommendationChoice>>({});
  const speech = useSpeechController();
  const batch = Object.values(choices);
  const activeCount = batch.filter(item => item.action === "accept" || item.action === "edit").length;

  useEffect(() => {
    if (!offers.length || !speech.supported) return;
    const summaryId = `recs:${offers.map(o => o.decision_id).join(",")}`;
    const summaryText = `We have ${offers.length} suggested improvement${offers.length > 1 ? "s" : ""} for your brief. `
      + offers.map(o => `${o.label}: ${o.wording}`).join(" ");
    speech.reportDisplayed(summaryId, version ?? 0, "recommendation_approval", summaryText);
    speech.speak({
      id: summaryId,
      revision: version ?? 0,
      origin: "recommendation_approval",
      text: summaryText,
      auto: true,
    });
  }, [offers, version, speech]);

  return <form className="card recommendations-shell stack" onSubmit={event => {
    event.preventDefault();
    speech.stop();
    save(batch);
  }}>
    <header className="actions spread">
      <div className="stack compact">
        <span className="rec-eyebrow"><Icon name="spark" size={14}/> Suggested improvements</span>
        <h2>Suggested improvements</h2>
        <p className="muted">Choose which helpful defaults you want added to your brief before generating the draft.</p>
      </div>
      {speech.supported && <button type="button" className="quiet speech-indicator"
        onClick={() => speech.speaking ? speech.stop() : speech.speak({
          id: `recs:${offers.map(o => o.decision_id).join(",")}`,
          revision: version ?? 0,
          origin: "recommendation_approval",
          text: offers.map(o => `${o.label}. ${o.wording} ${o.rationale}`).join(" "),
        })}>
        <Icon name="volume" size={16}/>{speech.speaking ? "Stop reading" : "Read suggestions aloud"}
      </button>}
    </header>

    <div className="recommendations-list stack">
      {offers.map(offer => {
        const choice = choices[offer.decision_id];
        const currentAction: RecommendationChoice["action"] = choice?.action ?? "defer";
        const selectAction = (action: RecommendationChoice["action"]) => setChoices(previous => ({
          ...previous,
          [offer.decision_id]: {
            decision_id: offer.decision_id,
            action,
            ...(action === "edit" ? { wording: choice?.wording ?? offer.wording } : {}),
          },
        }));

        return <article className={`recommendation-card stack compact${currentAction === "accept" || currentAction === "edit" ? " selected" : currentAction === "reject" ? " excluded" : ""}`} key={offer.decision_id}>
          <div className="actions spread">
            <strong>{offer.label}</strong>
            <span className="rec-pill-tag">{currentAction === "accept" ? "Included" : currentAction === "edit" ? "Custom wording" : currentAction === "reject" ? "Excluded" : "Optional"}</span>
          </div>
          <p className="rec-wording">{offer.wording}</p>
          <p className="muted small">{offer.rationale}</p>

          <div className="rec-action-bar" role="group" aria-label={`${offer.label} decision`}>
            {ACTIONS.map(option => <button key={option.value} type="button"
              className={`rec-choice-btn${currentAction === option.value ? " active" : ""}`}
              aria-pressed={currentAction === option.value}
              disabled={busy}
              onClick={() => selectAction(option.value)}>
              {option.value === "accept" && <Icon name="check" size={14}/>}
              {option.label}
            </button>)}
          </div>

          <select className="sr-only" aria-label="Your choice" value={currentAction} disabled={busy}
            onChange={event => selectAction(event.target.value as RecommendationChoice["action"])}>
            <option value="defer">Decide later</option>
            <option value="accept">Include as written</option>
            <option value="edit">Edit and include</option>
            <option value="reject">Leave out</option>
          </select>

          {currentAction === "edit" && <label>Wording to include
            <textarea rows={2} value={choice?.wording ?? ""} maxLength={1000} required disabled={busy}
              onChange={event => setChoices(previous => ({
                ...previous,
                [offer.decision_id]: { ...previous[offer.decision_id], decision_id: offer.decision_id, action: "edit", wording: event.target.value },
              }))}/>
          </label>}
        </article>;
      })}
    </div>

    <div className="actions spread divided">
      <button className="primary" disabled={busy || !batch.length || batch.some(item => item.action === "edit" && !item.wording?.trim())}>
        Save choices{activeCount > 0 ? ` (${activeCount} included)` : ""}
      </button>
      <button type="button" className="quiet" disabled={busy} onClick={() => { speech.stop(); save([]); }}>Skip suggestions</button>
    </div>
  </form>;
}
