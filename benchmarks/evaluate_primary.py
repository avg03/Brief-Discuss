"""Score baseline, fixed and adaptive primary runs against external annotations."""

import argparse
import json
from math import ceil
from pathlib import Path

from evaluate_reliability import normalized, ratio

STRATEGIES = {"baseline", "fixed", "adaptive"}


def matching(expected, observed):
    expected, observed = set(expected), set(observed)
    matched = len(expected & observed)
    return {"precision": ratio(matched, len(observed)), "recall": ratio(matched, len(expected)),
            "f1": ratio(2 * matched, len(expected) + len(observed))}


def percentile(values, percent):
    if values:
        return sorted(values)[ceil(len(values) * percent) - 1]
    return None


def evaluate(annotations, observations):
    gold = {row["id"]: row for row in annotations}
    indexed = {(row["id"], row["strategy"]): row for row in observations}
    if (not gold or len(gold) != len(annotations) or len(indexed) != len(observations)
            or set(indexed) != {(case_id, strategy) for case_id in gold for strategy in STRATEGIES}):
        raise ValueError("Supply unique annotations and one observation per case for each strategy")
    results = {}
    for strategy in sorted(STRATEGIES):
        cases = []
        latencies = []
        calls = []
        for case_id, expected in gold.items():
            actual = indexed[case_id, strategy]
            expected_turns = expected.get("turns", {})
            turns = actual.get("turns", [])
            overlap = [turn for turn in turns if turn["id"] in expected_turns]
            if len({turn["id"] for turn in turns}) != len(turns):
                raise ValueError(f"Duplicate turn IDs for {case_id} / {strategy}")
            def labels(field, rows):
                return {(turn_id, normalized(value)) for turn_id, row in rows for value in row.get(field, [])}

            gold_turns = [(turn["id"], expected_turns[turn["id"]]) for turn in overlap]
            actual_turns = [(turn["id"], turn) for turn in overlap]
            essential = set(expected.get("essential_slots", []))
            covered = set(actual.get("covered_slots_before_simulation", []))
            slot_states = expected.get("slot_states", {})
            actual_states = actual.get("slot_states", {})
            facts = {normalized(text) for text in expected.get("material_facts", [])}
            before = {normalized(text) for text in actual.get("facts_before_compilation", [])}
            compiled = {normalized(text) for text in actual.get("compiled_facts", [])}
            final = {normalized(text) for text in actual.get("final_facts", [])}
            question_count = actual.get("question_count", len(turns))
            redundant = actual.get("redundant_question_count")
            latencies.extend(turn["processing_ms"] for turn in turns if turn.get("processing_ms") is not None)
            calls.extend(turn["model_calls"] for turn in turns if turn.get("model_calls") is not None)
            cases.append({"id": case_id, "annotated_turns_observed": len(overlap),
                "intents": matching(labels("intents", gold_turns), labels("intents", actual_turns)),
                "slots": matching(labels("slot_facts", gold_turns), labels("slot_facts", actual_turns)),
                "slot_coverage_accuracy": ratio(sum(actual_states.get(key) == value for key, value in slot_states.items()), len(slot_states)),
                "essential_coverage": ratio(len(essential & covered), len(essential)),
                "fact_recovery": ratio(len((facts - before) & compiled), len(facts - before)) if "compiled_facts" in actual else None,
                "final_fact_coverage": ratio(len(facts & final), len(facts)),
                "material_facts_per_question": ratio(len(facts & (before - {normalized(text) for text in actual.get("intake_facts", [])})), question_count),
                "redundant_question_rate": ratio(redundant, question_count) if redundant is not None else None,
                "primary_processing_ms": actual.get("primary_processing_ms"),
                "end_to_end_processing_ms": actual.get("end_to_end_processing_ms"), "tokens": actual.get("tokens")})
        results[strategy] = {"cases": cases, "answer_p50_ms": percentile(latencies, .50),
                             "answer_p95_ms": percentile(latencies, .95), "measured_answers": len(latencies),
                             "mean_model_calls_per_answer": ratio(sum(calls), len(calls))}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("annotations", type=Path)
    parser.add_argument("observations", type=Path)
    args = parser.parse_args()
    print(json.dumps(evaluate(json.loads(args.annotations.read_text(encoding="utf-8")),
                              json.loads(args.observations.read_text(encoding="utf-8"))), indent=2))
