import json
from pathlib import Path

import pytest

from briefready.planner import DomainRules, PrimaryPolicy, load_domain_rules
from briefready.question_scoring import score_questions
from briefready.capabilities import derive_capabilities
from briefready.models import RequirementRecord


def rank(text="", caps=None, **kwargs):
    profiles = {rule.id for rule in load_domain_rules().decisions if rule.profile}
    return score_questions(load_domain_rules(), capabilities=caps or set(), answered=kwargs.pop("answered", set()) | profiles,
        deferred=kwargs.pop("deferred", set()), already_open=kwargs.pop("already_open", set()),
        intent_text=text, **kwargs)


def test_catalog_has_overlapping_groups_and_explicit_resolution_guidance():
    rules = load_domain_rules()
    assert len(rules.decisions) == 52 and len(rules.groups) == 8
    assert any(len(rule.groups) > 1 for rule in rules.decisions)
    assert all(rule.resolution_guidance and rule.form for rule in rules.decisions)


def test_project_intent_changes_scores_and_group_order():
    generic, before = rank()
    tailored, after = rank("We need accessibility for screen reader and keyboard users")
    assert "accessibility_needs" in {rule.id for rule in tailored}
    assert [rule.id for rule in generic] != [rule.id for rule in tailored]
    row = next(row for row in after if row.rule_id == "accessibility_needs")
    assert row.components["relevance"] > next(item for item in before if item.rule_id == "accessibility_needs").components["relevance"]


def test_eligibility_precedes_high_scores_and_uncertainty():
    selected, rows = rank("payments card checkout", {"catalog", "whatsapp_only"},
        uncertain={"payment_method"}, answered={"ordering_method"})
    assert "payment_method" not in {rule.id for rule in selected}
    assert next(row for row in rows if row.rule_id == "payment_method").eligibility in {"inactive_scope", "excluded_scope"}


def test_critical_blocker_precedes_group_diversity():
    selected, _ = rank("orders checkout", {"checkout"}, answered={"ordering_method"})
    assert {rule.id for rule in selected[:2]} == {"payment_method", "fulfillment_method"}


def test_diversity_penalty_and_score_breakdown_are_explainable():
    selected, rows = rank()
    assert len(selected) == 3
    assert len({group for rule in selected for group in rule.groups}) >= 3
    weights = load_domain_rules().policy.weights
    for row in rows:
        if row.selected:
            expected = sum(value * getattr(weights, key) * (-1 if key in {"burden", "redundancy"} else 1)
                           for key, value in row.components.items())
            assert row.score == pytest.approx(expected, abs=1e-6)


def test_budget_deferral_and_dependencies():
    selected, _ = rank("booking", {"booking"}, asked_count=11)
    assert len(selected) == 1
    assert rank("booking", {"booking"}, asked_count=12)[0] == []
    selected, rows = rank("booking", {"booking"}, deferred={"booking_process"})
    assert "booking_process" not in {rule.id for rule in selected}
    assert next(row for row in rows if row.rule_id == "booking_changes").eligibility == "prerequisite_pending"


def test_configurable_weights_and_threshold_change_selection():
    policy = PrimaryPolicy(minimum_score=1)
    assert rank(policy=policy)[0] == []


def test_catalog_rejects_dependency_cycles():
    data = load_domain_rules().model_dump()
    next(rule for rule in data["decisions"] if rule["id"] == "project_goal")["after_answered"] = ["success_measures"]
    with pytest.raises(ValueError):
        DomainRules.model_validate(data)


def test_explicit_no_ordering_suppresses_catalog_ordering_questions():
    caps = derive_capabilities([RequirementRecord(text="A product catalog. No online ordering is needed.", status="confirmed")])
    assert "no_ordering" in caps
    selected, rows = rank("A catalog with no online ordering", caps)
    assert "ordering_method" not in {rule.id for rule in selected}
    assert next(row for row in rows if row.rule_id == "ordering_method").eligibility == "excluded_scope"


CORPUS = json.loads((Path(__file__).resolve().parents[2] / "benchmarks" / "requests.json").read_text())


@pytest.mark.parametrize("case", CORPUS, ids=lambda case: case["id"])
def test_fixture_selection_is_bounded_deterministic_and_scope_gated(case):
    requirements = [RequirementRecord(text=text, status="confirmed") for text in case["expected"]["confirmed"]]
    caps = derive_capabilities(requirements)
    first, rows = rank(case["request"], caps)
    second, _ = rank(case["request"], caps)
    assert [rule.id for rule in first] == [rule.id for rule in second]
    assert len(first) <= 3 and len({rule.id for rule in first}) == len(first)
    for rule in first:
        assert set(rule.requires_all) <= caps
        assert not set(rule.excludes_any) & caps
        assert not rule.after_answered
    if "checkout" not in caps:
        assert "payment_method" not in {rule.id for rule in first}
