"""Score externally authored reliability fixtures against recorded pipeline observations."""

import argparse
import json
from pathlib import Path
import re


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+|₹|\$|€|£", text.casefold()))


def ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def score(fixture: dict, observed: dict) -> dict:
    expected_facts = fixture["expected_atomic_facts"]
    actual_facts = observed["facts"]
    actual_text = {normalized(item["text"]) for item in actual_facts}
    expected_text = {normalized(item["text"]) for item in expected_facts}
    matched = len(expected_text & actual_text)
    requirement_states = {normalized(item["text"]): item["state"] for item in actual_facts}
    expected_states = {normalized(item["text"]): item["state"] for item in expected_facts if "state" in item}
    expected_decisions = fixture["expected_decisions"]
    actual_decisions = observed["decisions"]
    actual_open = set(observed["outstanding_decision_ids"])
    expected_open = set(fixture["expected_outstanding_decision_ids"])
    brief = f" {normalized(observed['brief_text'])} "

    def present(value: str) -> bool:
        return f" {normalized(value)} " in brief

    critical = fixture["critical_brief_facts"]
    prohibited = fixture["prohibited_claims"]
    prohibited_questions = set(fixture.get("prohibited_questions", []))
    asked_questions = observed.get("asked_questions")
    expected_placements = fixture.get("expected_section_placements", [])
    actual_sections = observed.get("brief_sections")
    expected_future = fixture.get("expected_future_facts", [])
    actual_future = observed.get("future_section_text")

    placement_accuracy = None
    if expected_placements and isinstance(actual_sections, dict):
        matched_sections = sum(
            normalized(item["phrase"]) in normalized(actual_sections.get(item["section"], ""))
            for item in expected_placements
        )
        placement_accuracy = ratio(matched_sections, len(expected_placements))

    future_accuracy = None
    if expected_future and actual_future is not None:
        norm_future = normalized(actual_future)
        future_accuracy = ratio(sum(normalized(phrase) in norm_future for phrase in expected_future), len(expected_future))

    unsupported_question_count = (
        len(set(asked_questions) & prohibited_questions) if asked_questions is not None and prohibited_questions else None
    )
    redundant_question_count = observed.get("redundant_question_count")
    duplicate_brief_bullet_count = observed.get("duplicate_brief_bullet_count")

    return {
        "case_id": fixture["id"],
        "deterministic": {
            "fact_precision": ratio(matched, len(actual_text)),
            "fact_recall": ratio(matched, len(expected_text)),
            "critical_fact_recall": ratio(sum(map(present, critical)), len(critical)),
            "prohibited_claim_matches": sum(map(present, prohibited)),
            "requirement_state_accuracy": ratio(sum(requirement_states.get(key) == value
                                                    for key, value in expected_states.items()), len(expected_states)),
            "decision_accuracy": ratio(sum(actual_decisions.get(key) == value
                                           for key, value in expected_decisions.items()), len(expected_decisions)),
            "false_unresolved_count": len(actual_open - expected_open),
            "missing_unresolved_count": len(expected_open - actual_open),
            "duplicate_fact_text_count": len(actual_facts) - len(actual_text),
            "unsupported_question_count": unsupported_question_count,
            "redundant_question_count": redundant_question_count,
            "section_placement_accuracy": placement_accuracy,
            "future_phase_classification_accuracy": future_accuracy,
            "duplicate_brief_bullet_count": duplicate_brief_bullet_count,
            "validation_outcome_match": observed["validation_status"] == fixture["expected_validation_status"],
            "validation_failure_detected": (observed["validation_status"] == fixture["expected_validation_status"]
                                            if fixture["expected_validation_status"] != "validated" else None),
            **{key: observed.get(key) for key in ("primary_questions", "freelancer_questions", "question_count",
                                                 "model_calls", "transport_attempts", "tokens", "latency_ms")},
        },
        "semantic": {
            "unsupported_claim_count": observed.get("semantic_assessment", {}).get("unsupported_claim_count"),
            "duplication_count": observed.get("semantic_assessment", {}).get("duplication_count"),
            "method": observed.get("semantic_assessment", {}).get("method"),
        },
    }


def evaluate(fixtures: list[dict], observations: list[dict]) -> dict:
    by_id = {row["id"]: row for row in observations}
    if len(by_id) != len(observations) or len({row["id"] for row in fixtures}) != len(fixtures):
        raise ValueError("Case IDs must be unique")
    if set(by_id) != {row["id"] for row in fixtures}:
        raise ValueError("Supply exactly one observation for each fixture")
    cases = [score(fixture, by_id[fixture["id"]]) for fixture in fixtures]
    aggregates = {}
    for group in ("deterministic", "semantic"):
        keys = {key for case in cases for key in case[group] if key != "method"}
        aggregates[group] = {}
        for key in sorted(keys):
            measured = [case[group][key] for case in cases if case[group][key] is not None]
            aggregates[group][key] = {"mean": ratio(sum(measured), len(measured)), "measured_cases": len(measured)}
    return {"cases": cases, "aggregate": aggregates}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path, help="Externally supplied JSON array of cases")
    parser.add_argument("observations", type=Path, help="JSON array recorded from the pipeline for those cases")
    args = parser.parse_args()
    fixtures = json.loads(args.fixtures.read_text(encoding="utf-8"))
    observations = json.loads(args.observations.read_text(encoding="utf-8"))
    print(json.dumps(evaluate(fixtures, observations), indent=2))


if __name__ == "__main__":
    main()
