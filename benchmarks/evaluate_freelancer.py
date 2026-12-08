"""Evaluate freelancer discovery on synthetic, independently labeled project cases."""

import argparse
import json
from collections import Counter
from pathlib import Path
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from briefready.capabilities import derive_capabilities
from briefready.dependency_graph import GraphDecision, coverage_answer_value
from briefready.errors import ModelOutputError, ModelUnavailableError
from briefready.freelancer_v3 import simulate_v3
from briefready.models import RequirementRecord
from briefready.prompt_data import data_json
from briefready.secondary import SecondaryProgress, next_secondary_questions
from briefready.simulation import ConfirmedFeature, Finding, SimulationEvidence, SimulationProposal, SimulationResult, simulate_freelancer


class MeteredProvider:
    def __init__(self, provider):
        self.provider = provider
        self.calls = 0
        self.successes = 0
        self.token_samples = 0
        self.tokens = 0
        self.unavailable = False

    def generate(self, *args, **kwargs):
        if self.unavailable:
            raise ModelUnavailableError("Provider failed earlier in this run")
        self.calls += 1
        try:
            result = self.provider.generate(*args, **kwargs)
        except ModelUnavailableError:
            self.unavailable = True
            raise
        else:
            self.successes += 1
            return result
        finally:
            tokens = self.provider.last_token_usage
            if isinstance(tokens, int):
                self.tokens += tokens
                self.token_samples += 1


def run_configuration(mode, features, decisions, provider):
    inputs = dict(resolved_decisions=set(decisions), primary_decisions=set(), decisions=decisions)
    if mode in {"b", "c"}:
        return simulate_freelancer(features, **inputs, provider=provider if mode == "c" else None)
    if mode in {"d", "e", "v3-graph"}:
        return simulate_v3(features, **inputs, provider=provider, task_review=mode == "e")
    proposal = provider.generate(
        "Act as a freelance website analyst. Directly infer capabilities, provisional modules and important "
        "unanswered business decisions from the supplied fictional confirmed scope. Use snake_case for "
        "capabilities and decisions. Ask only relevant client or joint questions with a valid requirement ID.\n"
        + data_json([{"requirement_id": str(feature.requirement_id), "text": feature.text} for feature in features]),
        SimulationProposal, reasoning=True,
    )
    ids = {feature.requirement_id for feature in features}
    findings = [
        Finding(**item.model_dump(exclude={"trigger_capability"}), capability=item.trigger_capability,
                rationale="Direct baseline proposal") for item in proposal.findings
        if item.triggering_requirement_id in ids and item.owner in {"client", "joint"}
    ]
    capabilities = {key: sorted({item.capability for item in findings if item.triggering_requirement_id == key}) for key in ids}
    return SimulationResult(modules=proposal.modules, findings=findings, model_used=True, capabilities=capabilities)


def evaluate(cases, mode, provider=None, details=False):
    totals = Counter()
    observations = []
    for case in cases:
        features = []
        for index, statement in enumerate(case["confirmed"]):
            caps = derive_capabilities([RequirementRecord(status="confirmed", text=statement)])
            key = f"{case['id']}/{index}"
            features.append(ConfirmedFeature(requirement_id=uuid5(NAMESPACE_URL, key), text=statement, capabilities=caps,
                                             evidence=[SimulationEvidence(id=uuid5(NAMESPACE_URL, key + "/evidence"), quote=statement)]))
        decisions = {
            key: GraphDecision(state="answered", value=coverage_answer_value(
                key, case["confirmed"]) or ("online" if key == "payment_method" and "online payment" in case["brief"] else None))
            for key in case["resolved"]
        }
        start = perf_counter()
        try:
            result = run_configuration(mode, features, decisions, provider)
        except (ModelUnavailableError, ModelOutputError) as exc:
            totals["cases_without_result"] += 1
            observations.append({"case": case["id"], "error": type(exc).__name__})
            continue
        totals["latency_ms"] += (perf_counter() - start) * 1000
        if mode in {"b", "c"}:
            detected = set().union(*(feature.capabilities for feature in features)) - {"whatsapp_only", "no_ordering"}
        else:
            detected = {value for values in result.capabilities.values() for value in values}
        gaps = {finding.decision_id for finding in result.findings if not finding.blocked_by}
        progress = SecondaryProgress(rounds_used=0, questions_asked=0)
        first = next_secondary_questions(result.findings, progress)
        progress.rounds_used = 1
        progress.questions_asked = len(first)
        progress.resolved = {finding.decision_id for finding in first}
        selected = progress.resolved | {
            finding.decision_id for finding in next_secondary_questions(result.findings, progress)
        }
        relevant = set(case["missing"])
        critical = set(case["critical"])
        expected_caps = set(case["capabilities"])
        totals.update({
            "cases": 1, "capabilities": len(detected), "expected_capabilities": len(expected_caps),
            "correct_capabilities": len(detected & expected_caps), "gaps": len(gaps),
            "expected_gaps": len(relevant), "correct_gaps": len(gaps & relevant),
            "critical_gaps": len(critical), "critical_found": len(gaps & critical),
            "selected": len(selected), "correct_selected": len(selected & relevant),
            "critical_selected": len(selected & critical), "excluded_selected": len(selected & set(case["irrelevant"])),
            "resolved_selected": len(selected & set(case["resolved"])),
            "model_assisted_cases": int(result.model_used),
            "model_failed_cases": int(bool(result.diagnostics.get("model_failures"))),
            "high_priority_selected": len(selected & set(case["high_priority"])),
            "high_priority_expected": len(case["high_priority"]),
        })
        if details:
            observations.append({
                "case": case["id"], "capabilities": sorted(detected), "gap_ids": sorted(gaps),
                "questions": [item.question for item in result.findings if item.decision_id in selected],
                "missed_critical_ids": sorted(critical - selected), "diagnostics": result.diagnostics,
            })
    metrics = {}
    for label, numerator, denominator in [
        ("capability_precision", "correct_capabilities", "capabilities"),
        ("capability_recall", "correct_capabilities", "expected_capabilities"),
        ("gap_label_precision", "correct_gaps", "gaps"),
        ("gap_label_recall", "correct_gaps", "expected_gaps"),
        ("critical_recall", "critical_found", "critical_gaps"),
        ("precision_at_6", "correct_selected", "selected"),
        ("critical_coverage_at_6", "critical_selected", "critical_gaps"),
        ("known_redundant_rate", "resolved_selected", "selected"),
        ("mean_latency_ms", "latency_ms", "cases"),
    ]:
        metrics[label] = round(totals[numerator] / totals[denominator], 4) if totals[denominator] else None
    return {"configuration": mode, "totals": dict(totals), "metrics": metrics,
            "model_calls": provider.calls if provider else 0,
            "model_successes": provider.successes if provider else 0,
            "token_usage": provider.tokens if provider and provider.token_samples else None,
            "token_samples": provider.token_samples if provider else 0,
            **({"observations": observations} if observations else {})}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=["development", "held_out", "all"], default="development")
    parser.add_argument("--configuration", choices=["a", "b", "c", "d", "e", "v3-graph"], default="b")
    parser.add_argument("--case", help="Evaluate a single synthetic case from the split")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    cases = json.loads(Path(__file__).with_name("freelancer-v3.json").read_text(encoding="utf-8"))
    chosen = [case for case in cases if args.split in {"all", case["split"]} and args.case in {None, case["id"]}]
    if not chosen:
        parser.error("No cases matched")
    provider = None
    if args.configuration in {"a", "c", "d", "e"}:
        from briefready.model_provider import model_provider_from_env

        provider = MeteredProvider(model_provider_from_env())
    print(json.dumps(evaluate(chosen, args.configuration, provider, args.details), indent=2))
