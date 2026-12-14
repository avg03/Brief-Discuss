import json
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest

from briefready.capability_classifier import DecisionsClassifier
from briefready.freelancer_v3 import simulate_v3
from briefready.simulation import ConfirmedFeature, SimulationEvidence


def feature(text):
    return ConfirmedFeature(requirement_id=uuid4(), text=text,
                            evidence=[SimulationEvidence(id=uuid4(), quote=text)])


def test_business_maintenance_does_not_activate_site_operations():
    business = feature("UrbanCare is a home cleaning and maintenance business.")
    booking = feature("Customers can select convenient appointment slots.")
    result = simulate_v3([business, booking], resolved_decisions=set(), primary_decisions=set())
    assert result.capabilities[business.requirement_id] == []
    ids = {finding.decision_id for finding in result.findings}
    assert {"appointment_capacity", "technician_allocation", "service_area_eligibility"} <= ids
    assert {"backup_recovery", "maintenance_response"}.isdisjoint(ids)


@pytest.mark.parametrize(("statement", "present", "absent"), [
    ("Include ongoing website maintenance.", {"maintenance"}, set()),
    ("We rent camera equipment and maintain lenses.", set(), {"checkout", "maintenance"}),
    ("Offer newsletter signup on the website.", set(), {"paid_subscription"}),
    ("Customers purchase weekly or monthly subscriptions.", {"paid_subscription"}, set()),
    ("Clients can select appointment slots at the salon.", {"scheduled_services"}, {"maintenance"}),
    ("Customers can book an appointment for a photo shoot.", {"booking"}, {"checkout"}),
    ("Allow members to book classes with limited seats.", {"capacity_reservation"}, set()),
    ("Customers must approve the quotation before additional work starts.", {"quotation_approval"}, {"inspection_pricing", "inspection_fee"}),
    ("No website maintenance is required.", set(), {"maintenance"}),
    ("We might add website maintenance if needed.", set(), {"maintenance"}),
])
def test_labeled_capability_examples(statement, present, absent):
    requirement = feature(statement)
    result = simulate_v3([requirement], resolved_decisions=set(), primary_decisions=set())
    actual = set(result.capabilities[requirement.requirement_id])
    assert present <= actual
    assert absent.isdisjoint(actual)


def test_foundry_retry_shadow_primary_and_incremental_cache(monkeypatch):
    website = feature("Provide website maintenance and site backups.")
    calls = []
    real_client = httpx.Client

    def respond(request):
        assert request.url.path == "/providers/microsoft/v1/systemone"
        assert request.headers["api-key"] == "test-key"
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 1:
            return httpx.Response(429)
        assert data["model"] == "deployment"
        return httpx.Response(200, json={"answers": {
            key: {"type": "choice", "choice": "not_established", "probabilities": {"not_established": .98}}
            for key in data["questions"]
        }})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    classifier = DecisionsClassifier("decisions_shadow", "https://example.test", "deployment", "test-key")
    options = dict(resolved_decisions=set(), primary_decisions=set())
    shadow = simulate_v3([website], classifier=classifier, source_revision=3, **options)
    assert len(calls) == 2
    assert "maintenance" in shadow.capabilities[website.requirement_id]
    item = next(item for item in shadow.capability_classifications if item.capability_id == "maintenance")
    assert item.source_revision == 3 and item.evidence_ids == [website.evidence[0].id]
    primary = simulate_v3([website, feature("The company is based in Mumbai.")],
                          classifier=replace(classifier, mode="decisions_primary"), source_revision=4,
                          cached_classifications=shadow.capability_classifications, **options)
    assert len(calls) == 2
    assert "maintenance" not in primary.capabilities[website.requirement_id]
    assert all(item.source_revision == 4 for item in primary.capability_classifications)


def test_foundry_missing_configuration_does_not_block_graph():
    website = feature("Provide website maintenance.")
    classifier = DecisionsClassifier("decisions_primary", "", "", "")
    result = simulate_v3([website], resolved_decisions=set(), primary_decisions=set(), classifier=classifier)
    assert "maintenance" in result.capabilities[website.requirement_id]
    assert result.discovery_status == "degraded"
    assert result.diagnostics["decisions_failures"] == 1
