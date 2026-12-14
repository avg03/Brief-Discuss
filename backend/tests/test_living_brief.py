import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.pool import StaticPool

from briefready import review_service
from briefready.api import briefs, living_brief, questions, shares
from briefready.brief_store import bound_audit, brief_validation_status, current_brief_contents
from briefready.brief_synthesis import DocumentVerdict, DraftedSections
from briefready.contracts import RequirementStatus
from briefready.db import Base, session_scope
from briefready.models import (
    BriefShareRecord, BriefVersionRecord, ChangeProposalRecord, DecisionRecord, EvidenceRecord, ProjectRecord,
    QualityRunRecord, QuestionRecord, RequirementRecord, RequirementRevisionRecord, ScopeEventRecord, SimulationRunRecord, SourceRecord,
    WorkflowStageRecord,
)
from briefready.living_interpretation import Interpretation, InterpretationReview, ProposedChange
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.requirement_review import revise_requirement
from briefready.security import hash_token, issue_share_token
from briefready.secondary_store import schedule_secondary, stop_secondary
from briefready.share_store import create_share, require_share_access
from briefready.workflow_status import workflow_status
from briefready.workflow_compilation import ClauseDisposition, RuleProposal, RuleReview
from briefready.workflow_rules import Compare, FieldReference, GroundedRule, LiteralValue


@pytest.fixture
def proposals(monkeypatch):
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    db = (create_engine(url) if url else
          create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool))
    if not url:
        Base.metadata.create_all(db)
    monkeypatch.setattr(living_brief, "engine", lambda: db)
    monkeypatch.setattr(briefs, "engine", lambda: db)
    monkeypatch.setattr(questions, "engine", lambda: db)
    monkeypatch.setattr(shares, "engine", lambda: db)
    monkeypatch.setenv("BRIEFREADY_LIVING_BRIEF_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    with session_scope(db) as session:
        project = create_project(session, hash_token("owner"))
        other = create_project(session, hash_token("other"))
        facts = []
        for text in ("We offer delivery only in Pune.", "Customers can book an appointment."):
            source = add_source(session, project.id, text)
            row = RequirementRecord(project_id=project.id, status="confirmed", origin="explicit_requirement", text=text)
            session.add(row)
            session.flush()
            session.add(EvidenceRecord(requirement_id=row.id, requirement_version=1, source_id=source.id,
                                       start_offset=0, end_offset=len(text), quote=text))
            facts.append(row)
    app = FastAPI()
    app.include_router(living_brief.router)
    app.include_router(briefs.router)
    app.include_router(questions.router)
    app.include_router(shares.public_router)
    with TestClient(app) as client:
        yield db, client, project.id, other.id, facts
    db.dispose()


def _path(project_id):
    return f"/api/projects/{project_id}/change-proposals"


OWNER = {"X-Project-Token": "Bearer owner"}
CREATE = {**OWNER, "Idempotency-Key": "first-proposal"}
VERSION = {"expected_project_version": 1, "expected_proposal_version": 1}


def _draft(client, project_id, changes):
    response = client.post(_path(project_id), json={"expected_project_version": 1, "raw_request": "Reviewed changes.",
                                                   "changes": changes}, headers=CREATE)
    assert response.status_code == 201
    proposal = response.json()
    path = f"{_path(project_id)}/{proposal['id']}"
    return path, proposal


def _preview_apply_body(client, path):
    response = client.post(path + "/preview", json=VERSION, headers=OWNER)
    assert response.status_code == 200
    preview = response.json()
    return preview, {**VERSION, "confirm_apply": True, "preview_token": preview["preview_token"]}


# Exact reviewed excerpts and extension request from the saved Lens Rent project.
LENS_EXTENSION = (
    "Customers should be able to extend an active rental online, but only if the equipment is not reserved by "
    "another customer. The additional rental fee must be paid before the extension is confirmed. Otherwise, "
    "the original return deadline remains unchanged."
)
LENS_DEPOSIT = "Refund security deposits after equipment inspection, with deductions for damage or late returns."
LENS_COVERAGE = "Delivery is available only within Mumbai and Navi Mumbai."
LENS_NOTICE = "Same-day delivery is available within Mumbai, while Navi Mumbai requires at least 24 hours' notice."
LENS_TIMELINE = "Launch the website within 8 weeks."
LENS_HANDOVER = "Equipment worth more than ₹1 lakh requires insured delivery and OTP verification at handover."


@pytest.fixture
def lens_rent(proposals):
    db, client, project_id, _, _ = proposals
    requirements = {}
    with session_scope(db) as session:
        session.add(BriefVersionRecord(project_id=project_id, version=1, source_project_version=1,
                    content_markdown="# Lens Rent\nOriginal brief.", incomplete=False,
                    review_status="finalized_draft", origin="generated"))
        for name, wording, metadata in [
            ("deposit", LENS_DEPOSIT, {"kind": "policy"}),
            ("coverage", LENS_COVERAGE, {"kind": "constraint", "conditional": True}),
            ("notice", LENS_NOTICE, {"kind": "policy", "conditional": True}),
            ("timeline", LENS_TIMELINE, {"kind": "constraint", "fact_key": "launch_timeline"}),
            ("handover", LENS_HANDOVER, {"kind": "constraint", "conditional": True}),
            ("inventory", "Track equipment inventory and availability in real time.", {"kind": "requirement"}),
            ("payment", "Include online payments at launch.", {"kind": "requirement"}),
            ("rental", "Include rental bookings at launch.", {"kind": "requirement"}),
        ]:
            source = add_source(session, project_id, wording)
            requirement = RequirementRecord(project_id=project_id, status="confirmed", origin="explicit_requirement",
                                            text=wording, decision_coverage=metadata)
            session.add(requirement)
            session.flush()
            session.add(EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=source.id,
                                       start_offset=0, end_offset=len(wording), quote=wording))
            requirements[name] = requirement
    return db, client, project_id, requirements


def _analyse_lens(client, project_id, raw, monkeypatch, interpret, review=None):
    class Provider:
        def generate(self, prompt, schema, *, reasoning):
            assert not reasoning
            data = json.loads(prompt.rsplit("\n", 1)[1])
            assert data["request"] == raw
            if schema is InterpretationReview:
                indexes = [item["index"] for item in data["changes"]]
                return review(indexes) if review else schema(approved_indexes=indexes, questions=[])
            assert schema is Interpretation
            return interpret(data)

    monkeypatch.setattr(living_brief, "_post_primary_provider", lambda *args, **kwargs: Provider())
    proposal = client.post(_path(project_id), headers=CREATE, json={**{"expected_project_version": 1}, "raw_request": raw})
    assert proposal.status_code == 201
    path = f"{_path(project_id)}/{proposal.json()['id']}"
    response = client.post(path + "/preview", headers=OWNER, json={**VERSION, "interpret": True})
    assert response.status_code == 200, response.text
    return path, response.json()


@pytest.mark.parametrize("symbolic", [False, True])
def test_natural_rental_extension_affects_three_workflows_without_retiring_handover(lens_rent, monkeypatch, symbolic):
    db, client, project_id, facts = lens_rent
    clauses = [f"{part}." for part in LENS_EXTENSION.rstrip(".").split(". ")]
    wording = [
        "Customers can extend an active rental online only if another customer has not reserved the equipment.",
        "The additional rental fee must be paid before the rental extension is confirmed.",
        "An unconfirmed rental extension leaves the original return deadline unchanged.",
    ]
    if symbolic:
        pytest.importorskip("spacy")
        pytest.importorskip("z3")
        monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
        fields = dict(zip([clauses[0], *wording[1:]], (
            "extension_requires_unreserved_equipment", "extension_requires_payment_to_confirm",
            "unconfirmed_extension_preserves_deadline",
        ), strict=True))

        class Compiler:
            def generate(self, prompt, schema, *, reasoning):
                payload = json.loads(prompt.rsplit("\n", 1)[1])
                if schema is RuleReview:
                    return schema(approved_rule_ids=[record["id"] for record in payload["rules"]])
                rules, unmapped = [], []
                for item in payload["clauses"]:
                    field = fields.get(item["text"])
                    if field is None:
                        unmapped.append(ClauseDisposition(clause_id=item["id"], status="unmapped"))
                        continue
                    assert "equipment_rental" in item["candidates"]
                    rules.append(GroundedRule(id=field, clause_ids=(item["id"],), workflow_id="equipment_rental",
                        modality="mandatory", expression=Compare(kind="compare", op="eq",
                            left=FieldReference(kind="field", id=f"equipment_rental.{field}"),
                            right=LiteralValue(kind="literal", value=True), evidence_ids=(item["evidence_id"],))))
                return RuleProposal(rules=rules, dispositions=unmapped)

        monkeypatch.setattr(review_service, "_post_primary_provider", lambda *args, **kwargs: Compiler())
    path, preview = _analyse_lens(client, project_id, LENS_EXTENSION, monkeypatch, lambda data: Interpretation(
        summary="Add online rental extensions with inventory and payment checks.", questions=[],
        changes=[
            ProposedChange(kind="modify", target_id=facts["inventory"].id, wording=wording[0], source_index="r1"),
            ProposedChange(kind="change_policy", wording=wording[1], source_index="r2"),
            ProposedChange(kind="change_scope", target_id=facts["timeline"].id, wording=wording[2], source_index="r3"),
        ]))
    assert preview["status"] == "ready" and not preview["mapping_suggestions"]
    assert len(preview["direct_changes"]) == 3
    assert all(change["prior"] is None for change in preview["direct_changes"])
    assert {"equipment_rental", "inventory", "payment_refund"} <= set(preview["affected_workflows"])
    assert "handover" not in preview["removed_capabilities"]
    assert preview["grounded_rule_count"] == (3 if symbolic else 0)
    if symbolic:
        assert preview["consistency"]["status"] == "sat"
    else:
        assert preview["symbolic_coverage"] == "not_run"
    assert str(facts["handover"].id) in preview["unaffected_requirement_ids"]
    with session_scope(db) as session:
        assert session.get(ProjectRecord, project_id).version == 1
        assert all(session.get(RequirementRecord, UUID(change["result_requirement_id"])) is None
                   for change in preview["direct_changes"])
    receipt = client.post(path + "/apply", headers=OWNER, json={**VERSION, "confirm_apply": True,
                                                               "preview_token": preview["preview_token"]})
    assert receipt.status_code == 200, receipt.text
    with session_scope(db) as session:
        for index, key in enumerate(receipt.json()["requirement_ids"]):
            assert session.get(RequirementRecord, UUID(key)).decision_coverage["living_request_evidence"]["quote"] == clauses[index]
        assert session.get(RequirementRecord, facts["handover"].id).version == 1
        scope = session.scalar(select(ScopeEventRecord).where(ScopeEventRecord.project_id == project_id))
        assert "handover" not in scope.changes.get("retired_capabilities", [])
        original = session.scalar(select(BriefVersionRecord).where(BriefVersionRecord.project_id == project_id))
        assert original.content_markdown == "# Lens Rent\nOriginal brief." and original.source_project_version == 1


@pytest.mark.parametrize("scenario", ["deposit", "delivery", "timeline", "compound", "ambiguous"])
def test_natural_lens_targets_and_clarification(lens_rent, monkeypatch, scenario):
    db, client, project_id, facts = lens_rent
    deposit = "Change the security deposit refund policy so refunds are issued within 7 days after inspection."
    delivery = "Remove Navi Mumbai from delivery coverage and remove the Navi Mumbai notice rule. Keep Mumbai delivery."
    timeline = "Correct the project timeline. Launch the website within 10 weeks."
    ambiguous = "Change the deposit."
    def change(name, kind, text, source_index):
        row = facts[name]
        return ProposedChange(kind=kind, target_id=row.id, wording=text, source_index=source_index)

    deposit_edit = change("deposit", "change_policy", "Refund security deposits within 7 days after equipment inspection, "
                          "with deductions for damage or late returns.", "r1")
    timeline_edit = change("timeline", "correct_evidence", "Launch the website within 10 weeks.", "r2")
    raw, proposals, targets = {
        "deposit": (deposit, [deposit_edit], {"deposit"}),
        "delivery": (delivery, [
            change("coverage", "change_scope", "Delivery is available only within Mumbai.", "r1"),
            change("notice", "modify", "Same-day delivery is available within Mumbai.", "r1"),
        ], {"coverage", "notice"}),
        "timeline": (timeline, [timeline_edit], {"timeline"}),
        "compound": (deposit + " " + timeline, [deposit_edit, timeline_edit.model_copy(update={"source_index": "r3"})],
                     {"deposit", "timeline"}),
        "ambiguous": (ambiguous, [], set()),
    }[scenario]

    def interpret(payload):
        assert {str(facts[key].id) for key in targets} <= {row["id"] for row in payload["requirements"]}
        if scenario == "ambiguous":
            if not payload["clarification"]:
                return Interpretation(summary="Change the deposit", changes=[],
                                      questions=["Should we change the amount or the refund timing?"])
            return Interpretation(summary="Change refund timing", changes=[deposit_edit.model_copy(
                update={"source_index": "c1"})], questions=[])
        return Interpretation(summary="Update the brief", changes=proposals, questions=[])

    path, preview = _analyse_lens(client, project_id, raw, monkeypatch, interpret)
    if scenario == "ambiguous":
        assert preview["status"] == "needs_mapping"
        assert preview["analysis"]["questions"] and not preview["direct_changes"]
        assert client.post(path + "/apply", headers=OWNER, json={**VERSION, "confirm_apply": True,
            "preview_token": preview["preview_token"]}).status_code == 409
        first_token = preview["preview_token"]
        clarified = client.post(path + "/preview", headers=OWNER,
            json={**VERSION, "interpret": True, "clarification": deposit})
        assert clarified.status_code == 200, clarified.text
        preview = clarified.json()
        assert preview["status"] == "ready" and preview["preview_token"] != first_token
        assert preview["analysis"]["evidence"][0]["source"] == "clarification"
        targets = {"deposit"}
    assert preview["status"] == "ready"
    assert {change["result_requirement_id"] for change in preview["direct_changes"]} == {str(facts[key].id) for key in targets}
    if scenario == "delivery":
        assert "delivery" in preview["affected_workflows"] and "delivery" not in preview["removed_capabilities"]
        assert all("Navi Mumbai" not in item["edit"]["text"] for item in preview["direct_changes"])
    with session_scope(db) as session:
        assert all(session.get(RequirementRecord, row.id).version == 1 for row in facts.values())


def test_lens_interpretation_rejects_irrelevant_target_and_preserves_raw_request(lens_rent, monkeypatch):
    db, client, project_id, facts = lens_rent
    request = "Correct the timeline to 10 weeks."
    irrelevant = facts["deposit"]
    path, preview = _analyse_lens(client, project_id, request, monkeypatch, lambda _: Interpretation(
        summary="Change a requirement", questions=[], changes=[ProposedChange(
            kind="modify", target_id=irrelevant.id, wording="Launch in 10 weeks.", source_index="r1")]))
    assert preview["status"] == "needs_mapping"
    assert not preview["direct_changes"] and preview["analysis"]["questions"]
    assert client.get(path, headers=OWNER).json()["raw_request"] == request
    with session_scope(db) as session:
        assert session.get(RequirementRecord, irrelevant.id).text == LENS_DEPOSIT


def test_lens_compound_review_blocks_omitted_payment_condition(lens_rent, monkeypatch):
    _, client, project_id, _ = lens_rent
    _, preview = _analyse_lens(client, project_id, LENS_EXTENSION, monkeypatch, lambda _: Interpretation(
        summary="Offer rental extensions", questions=[], changes=[
            ProposedChange(kind="introduce_capability", wording="Offer online extensions.", source_index="r1"),
            ProposedChange(kind="add", wording="Keep the original return date if not confirmed.", source_index="r3"),
        ]), lambda indexes: InterpretationReview(approved_indexes=indexes, questions=[],
                                                omissions=["Payment is required before confirming an extension."]))
    assert preview["status"] == "needs_mapping"
    assert "Payment is required" in preview["analysis"]["questions"][0]
    assert not preview["direct_changes"]


def test_explicit_apply_preserves_history_and_issues_one_targeted_round(proposals):
    db, client, project_id, _, (delivery, booking) = proposals
    share_token = issue_share_token()
    with session_scope(db) as session:
        project = session.get(ProjectRecord, project_id)
        project.secondary_rounds_used = 1
        project.secondary_questions_asked = 3
        project.secondary_stopped = True
        old_brief = BriefVersionRecord(project_id=project_id, version=1, source_project_version=1, incomplete=False,
                                       content_markdown="# Published brief\n\nPrevious scope.", origin="generated",
                                       review_status="finalized_draft")
        session.add(old_brief)
        session.flush()
        share = BriefShareRecord(project_id=project_id, brief_id=old_brief.id, token_hash=share_token.digest)
        session.add(share)
    path, proposal = _draft(client, project_id, [
        {"kind": "remove", "requirement_id": str(booking.id), "expected_requirement_version": 1},
        {"kind": "change_scope", "requirement_id": str(delivery.id), "expected_requirement_version": 1,
         "text": "Offer nationwide delivery."},
        {"kind": "introduce_capability", "text": "Track inventory and stock levels for each product."},
    ])
    assert client.post(path + "/apply", json={**VERSION, "confirm_apply": True, "preview_token": "0" * 64},
                       headers=OWNER).status_code == 409
    preview, body = _preview_apply_body(client, path)
    assert preview["targeted_findings"]
    assert client.post(path + "/apply", json={**body, "confirm_apply": False}, headers=OWNER).status_code == 422
    assert client.post(path + "/apply", json=body, headers={"X-Project-Token": "Bearer other"}).status_code == 404
    result = client.post(path + "/apply", json=body, headers=OWNER)
    assert result.status_code == 200
    receipt = result.json()
    assert receipt["base_revision"] == 1 and receipt["applied_revision"] == receipt["proposal_version"] == 2
    assert 1 <= len(receipt["question_ids"]) <= 3
    assert client.get(path, headers=OWNER).json()["application"] == receipt
    assert client.post(path + "/apply", json=body, headers=OWNER).json() == receipt
    assert client.post(path + "/apply", json={**body, "preview_token": "b" * 64}, headers=OWNER).status_code == 409
    assert client.get(f"/api/projects/{project_id}/brief/pdf?mode=final", headers=OWNER).status_code == 409

    with session_scope(db) as session:
        project = session.get(ProjectRecord, project_id)
        assert project.version == project.living_revision == 2
        assert (project.secondary_rounds_used, project.secondary_questions_asked, project.secondary_stopped) == (1, 3, True)
        assert session.get(RequirementRecord, booking.id).decision_coverage["superseded"]
        assert session.get(RequirementRecord, delivery.id).text == "Offer nationwide delivery."
        for target in (booking, delivery):
            revision = session.scalar(select(RequirementRevisionRecord).where(RequirementRevisionRecord.requirement_id == target.id))
            assert revision.from_version == 1 and revision.to_version == 2 and revision.old_text == target.text
            assert session.scalar(select(EvidenceRecord.id).where(EvidenceRecord.requirement_id == target.id,
                                                                  EvidenceRecord.requirement_version == 1)) is not None
        for item in preview["proposed_evidence"]:
            span = session.get(EvidenceRecord, UUID(item["id"]))
            assert session.get(SourceRecord, span.source_id).raw_text == span.quote == item["quote"]
        event = session.scalars(select(ScopeEventRecord).where(ScopeEventRecord.project_id == project_id)).one()
        assert event.operation == "living_brief_apply" and event.revision == 2
        assert proposal["id"] in event.changes["origin_ids"]
        assert set(event.changes["requirement_versions"]) == set(receipt["requirement_ids"])
        for question_id in receipt["question_ids"]:
            question = session.get(QuestionRecord, UUID(question_id))
            assert question.planning_metadata["living_proposal_id"] == proposal["id"]
            assert question.planning_metadata["source_revision"] == 2
            assert question.prompt in {finding["question"] for finding in preview["targeted_findings"]}
        assert workflow_status(session, project_id).next_action == "answer_secondary"
        assert brief_validation_status(session, session.get(BriefVersionRecord, old_brief.id)) == "stale"
        assert require_share_access(session, share.id, share_token.plaintext).content_markdown == old_brief.content_markdown
        stop_secondary(session, project_id, expected_project_version=2)
    assert client.post(path + "/apply", json=body, headers=OWNER).json() == receipt
    with session_scope(db) as session:
        for question_id in receipt["question_ids"]:
            assert session.get(QuestionRecord, UUID(question_id)).state == "deferred"
        assert schedule_secondary(session, project_id, expected_project_version=3) == []
        assert workflow_status(session, project_id).next_action == "run_simulation"
        _, incomplete = current_brief_contents(session, project_id)
        assert incomplete


def test_reconsidered_decision_keeps_old_answer_when_a_new_question_is_issued(proposals):
    db, client, project_id, _, _ = proposals
    with session_scope(db) as session:
        old = add_question(session, project_id, "Stock record", "Which stock record do you use?", owner="joint",
                           phase="secondary", rule_id="stock_record_owner")
        old.state = "answered"
        decision = session.get(DecisionRecord, old.decision_id)
        decision.state = "answered"
        decision.answer = "Use the warehouse spreadsheet."
        policy = "Track inventory using the warehouse spreadsheet."
        source = add_source(session, project_id, policy)
        requirement = RequirementRecord(project_id=project_id, status="confirmed", origin="explicit_requirement",
                                        text=policy, decision_coverage={"requirement_version": 1,
                                                                       "links": {"stock_record_owner": "resolved"}})
        session.add(requirement)
        session.flush()
        session.add(EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=source.id,
                                   start_offset=0, end_offset=len(policy), quote=policy))
    path, _ = _draft(client, project_id, [
        {"kind": "change_policy", "requirement_id": str(requirement.id), "expected_requirement_version": 1,
         "text": "The website must track inventory."},
    ])
    preview, body = _preview_apply_body(client, path)
    assert "stock_record_owner" in preview["reconsider_decisions"]
    applied = client.post(path + "/apply", json=body, headers=OWNER)
    assert applied.status_code == 200
    [question_id] = applied.json()["question_ids"]
    with session_scope(db) as session:
        question = session.get(QuestionRecord, UUID(question_id))
        assert question.decision_id == old.decision_id and question.id != old.id
        assert session.get(QuestionRecord, old.id).state == "answered"
        assert questions._response(session, session.get(QuestionRecord, old.id)).answer == "Use the warehouse spreadsheet."
        assert questions._response(session, question).answer is None
        submit_answer(session, project_id, question.id, "Use the accounting system.", "new-stock-answer",
                      expected_project_version=2)
        assert questions._response(session, question).answer == "Use the accounting system."
        assert questions._response(session, session.get(QuestionRecord, old.id)).answer == "Use the warehouse spreadsheet."


def test_apply_checks_staleness_and_marks_followups_with_replaced_evidence_deferred(proposals):
    db, client, project_id, _, (delivery, _) = proposals
    path, _ = _draft(client, project_id, [
        {"kind": "introduce_capability", "text": "Track inventory and stock levels for each product."},
    ])
    _, outdated = _preview_apply_body(client, path)
    with session_scope(db) as session:
        revise_requirement(session, project_id, delivery.id, new_text="Offer delivery in Mumbai.",
                           new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
    assert client.post(path + "/apply", json=outdated, headers=OWNER).status_code == 409
    rebound = client.patch(path, json={**VERSION, "expected_project_version": 2,
                           "changes": [{"kind": "introduce_capability", "text": "Track inventory and stock levels for each product."}]},
                           headers=OWNER).json()
    fresh = {"expected_project_version": 2, "expected_proposal_version": rebound["version"]}
    preview = client.post(path + "/preview", json=fresh, headers=OWNER).json()
    receipt = client.post(path + "/apply", json={**fresh, "confirm_apply": True, "preview_token": preview["preview_token"]},
                          headers=OWNER).json()
    assert receipt["question_ids"] and receipt["applied_revision"] == 3
    [stock_id] = receipt["requirement_ids"]
    with session_scope(db) as session:
        revise_requirement(session, project_id, UUID(stock_id), new_text="No inventory tracking is required.",
                           new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
        for question_id in receipt["question_ids"]:
            question = session.get(QuestionRecord, UUID(question_id))
            assert question.state == "deferred" and question.planning_metadata["living_evidence_superseded"]


def test_concurrent_apply_retries_share_a_single_scope_commit(proposals):
    db, client, project_id, _, _ = proposals
    if db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL project row locking is required")
    path, _ = _draft(client, project_id, [{"kind": "add", "text": "Add a contact form to the website."}])
    _, body = _preview_apply_body(client, path)
    gate = Barrier(2)

    def send():
        gate.wait(timeout=5)
        return client.post(path + "/apply", json=body, headers=OWNER)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: send(), range(2)))
    assert first.status_code == second.status_code == 200 and first.json() == second.json()
    with session_scope(db) as session:
        assert session.scalars(select(ScopeEventRecord).where(ScopeEventRecord.project_id == project_id)).one().revision == 2


def test_verified_republication_keeps_owner_exports_and_old_share_pinned(proposals, monkeypatch):
    db, client, project_id, other_id, (delivery, _) = proposals
    root = f"/api/projects/{project_id}/brief"
    with session_scope(db) as session:
        for decision, wording in (
            ("booking_capacity", "When a time slot is full, customers can select a different time."),
            ("booking_staff_availability", "The booking manager updates staff availability."),
        ):
            source = add_source(session, project_id, wording)
            requirement = RequirementRecord(project_id=project_id, status="confirmed",
                origin="explicit_requirement", text=wording,
                decision_coverage={"requirement_version": 1, "links": {decision: "resolved"}})
            session.add(requirement)
            session.flush()
            session.add(EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=source.id,
                                       start_offset=0, end_offset=len(wording), quote=wording))

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            payload = json.loads(prompt.splitlines()[-1])
            if schema is DraftedSections:
                return schema(sections=[{"title": "Project Scope", "bullets": [
                    {"text": fact["text"], "fact_ids": [key], "intent": fact["intent"]}
                    for key, fact in payload["facts"].items()
                ]}])
            assert schema is DocumentVerdict
            return schema(status="passed")

    monkeypatch.setattr(review_service, "_post_primary_provider", lambda stage, **_: Provider()
                        if stage in {"synthesis", "verification"} else None)
    monkeypatch.setenv("CAPABILITY_CLASSIFIER_MODE", "existing")

    def revision():
        with session_scope(db) as session:
            return session.get(ProjectRecord, project_id).version

    def publish():
        generated = client.post(root, json={"expected_project_version": revision()}, headers=OWNER)
        assert generated.status_code == 200 and generated.json()["validation_status"] == "validated"
        approved = client.post(root + "/review", json={
            "expected_project_version": revision(), "confirm_review": True, "allow_incomplete": True,
        }, headers=OWNER)
        assert approved.status_code == 200
        finalized = client.post(root + "/finalize", json={
            "expected_project_version": revision(), "confirm_finalize": True, "allow_incomplete": True,
            "acknowledge_unknown_quality": True,
        }, headers=OWNER)
        assert finalized.status_code == 200
        return finalized.json()

    old = publish()
    old_url = f"{root}/versions/{old['version']}"
    share_revision = revision()
    with session_scope(db) as session:
        share = create_share(session, project_id, UUID(old["id"]), expected_project_version=share_revision)
    base = revision()
    proposal = client.post(_path(project_id), json={
        "expected_project_version": base, "raw_request": "Offer nationwide delivery.",
        "changes": [{"kind": "change_scope", "requirement_id": str(delivery.id), "expected_requirement_version": 1,
                     "text": "Offer nationwide delivery."}],
    }, headers=CREATE).json()
    url = f"{_path(project_id)}/{proposal['id']}"
    versions = {"expected_project_version": base, "expected_proposal_version": 1}
    preview = client.post(url + "/preview", json=versions, headers=OWNER).json()
    applied = client.post(url + "/apply", json={**versions, "confirm_apply": True, "preview_token": preview["preview_token"]},
                          headers=OWNER)
    assert applied.status_code == 200
    if applied.json()["question_ids"]:
        with session_scope(db) as session:
            stop_secondary(session, project_id, expected_project_version=applied.json()["applied_revision"])
    assert client.get(root + "/pdf?mode=final", headers=OWNER).status_code == 409
    assert client.get(old_url, headers=OWNER).json()["historical"]
    assert client.get(old_url, headers=OWNER).json()["audit_status"] == "validated"
    assert client.get(old_url + "/text?mode=final", headers=OWNER).status_code == 200
    review_service.run_freelancer_review(db, project_id, revision())
    new = publish()
    assert new["version"] > old["version"] and new["source_project_version"] >= applied.json()["applied_revision"]
    assert client.get(root + "/pdf?mode=final", headers=OWNER).content.startswith(b"%PDF")

    new_url = f"{root}/versions/{new['version']}"
    archived_text = client.get(old_url + "/text?mode=final", headers=OWNER)
    current_text = client.get(new_url + "/text?mode=final", headers=OWNER)
    assert "only in Pune" in archived_text.text and "nationwide" not in archived_text.text
    assert "nationwide delivery" in current_text.text and "only in Pune" not in current_text.text
    for version_url, version in [(old_url, old["version"]), (new_url, new["version"])]:
        pdf = client.get(version_url + "/pdf?mode=final", headers=OWNER)
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
        assert f" - v{version}.pdf" in pdf.headers["content-disposition"]
    latest = client.get(root + "/versions?limit=1", headers=OWNER).json()
    assert latest["versions"][0]["version"] == new["version"] and not latest["versions"][0]["historical"]
    earlier = client.get(f"{root}/versions?before={latest['next_before']}", headers=OWNER).json()
    assert any(row["version"] == old["version"] and row["historical"] for row in earlier["versions"])
    shared = client.get(f"/api/shares/{share.row.id}", headers={"X-Share-Token": share.token}).json()
    assert shared["review_status"] == "finalized_draft" and shared["brief_version"] == old["version"]
    assert shared["content_markdown"] == old["content_markdown"]
    assert client.get(root + "/versions", headers={"X-Project-Token": "Bearer other"}).status_code == 404
    assert client.get(f"/api/projects/{other_id}/brief/versions/{old['version']}",
                      headers={"X-Project-Token": "Bearer other"}).status_code == 404
    with session_scope(db) as session:
        snapshot = session.get(BriefVersionRecord, UUID(new["id"]))
        audit = bound_audit(session, snapshot).result_json["reliability"]
        assert audit["brief_version"] == new["version"] and audit["source_revision"] == new["source_project_version"]
        assert audit["content_digest"] == audit["verified_content_digest"]


def test_history_labels_legacy_and_mismatched_audits(proposals, monkeypatch):
    db, client, project_id, _, _ = proposals
    root = f"/api/projects/{project_id}/brief/versions"
    with session_scope(db) as session:
        for version in (1, 2):
            snapshot = BriefVersionRecord(project_id=project_id, version=version, source_project_version=1,
                content_markdown="# Delivery\n\n## Open Decisions\n\nInternal question.", incomplete=True,
                origin="generated", review_status="finalized_draft")
            session.add(snapshot)
        session.flush()
        session.add(QualityRunRecord(project_id=project_id, project_version=2, result_json={
            "reliability": {"brief_id": str(snapshot.id), "content_digest": "wrong"},
            "document_audit_status": "passed",
        }))
    assert client.get(root + "/1", headers=OWNER).json()["audit_status"] == "unverified"
    assert client.get(root + "/2", headers=OWNER).json()["audit_status"] == "mismatch"
    assert "Internal question" not in client.get(root + "/1/text", headers=OWNER).text
    for version in (1, 2):
        assert client.get(f"{root}/{version}/text?mode=final", headers=OWNER).status_code == 409
    monkeypatch.setenv("BRIEFREADY_LIVING_BRIEF_ENABLED", "false")
    assert client.get(root, headers=OWNER).status_code == 404


def test_living_preview_compares_changes_and_leaves_authoritative_scope_untouched(proposals):
    db, client, project_id, other_id, (delivery, booking) = proposals
    path = _path(project_id)
    body = {"expected_project_version": 1, "raw_request": "Ship nationwide and track stock.",
            "changes": [
                {"kind": "change_scope", "requirement_id": str(delivery.id), "expected_requirement_version": 1,
                 "text": "Offer nationwide delivery."},
                {"kind": "introduce_capability", "text": "Track inventory and stock levels for each product."},
            ]}
    assert client.get(path).status_code == 401
    assert client.post(path, json=body, headers={**CREATE, "X-Project-Token": "Bearer other"}).status_code == 404
    response = client.post(path, json=body, headers=CREATE)
    assert response.status_code == 201
    proposal = response.json()
    assert proposal["version"] == 1 and proposal["project_version"] == 1
    assert proposal["raw_request"] == body["raw_request"]
    assert proposal["changes"][0]["prior"]["text"] == delivery.text
    assert proposal["changes"][0]["prior"]["evidence_ids"]
    assert client.post(path, json=body, headers=CREATE).json() == proposal
    assert client.post(path, json={**body, "raw_request": "Something else."}, headers=CREATE).status_code == 409
    detail = f"{path}/{proposal['id']}"
    assert client.get(f"{_path(other_id)}/{proposal['id']}", headers={"X-Project-Token": "Bearer other"}).status_code == 404

    response = client.post(detail + "/preview", json=VERSION, headers=OWNER)
    assert response.status_code == 200
    preview = response.json()
    assert preview["status"] == "ready"
    assert preview["direct_changes"] == proposal["changes"]
    assert "inventory_tracking" in preview["introduced_capabilities"] and "inventory" in preview["introduced_workflows"]
    assert "delivery" in preview["affected_workflows"]
    assert str(booking.id) in preview["unaffected_requirement_ids"]
    assert any(item["key"] == "brief_section:fulfilment"
               and item["path"][0] in {"capability:delivery", "decision:delivery_regions"}
               for item in preview["dependency_impacts"])
    assert {item["quote"] for item in preview["proposed_evidence"]} == {item["text"] for item in body["changes"]}
    assert preview["new_findings"] and all(item["evidence_ids"] for item in preview["new_findings"])
    assert client.post(detail + "/preview", json=VERSION, headers=OWNER).json() == preview
    assert client.get(detail, headers=OWNER).json()["preview"] == preview
    assert len(client.get(path, headers=OWNER).json()) == 1
    with session_scope(db) as session:
        assert session.get(ProjectRecord, project_id).version == 1
        assert session.get(RequirementRecord, delivery.id).text == delivery.text
        for record, expected in ((RequirementRecord, 2), (SourceRecord, 2), (ScopeEventRecord, 0),
                                 (SimulationRunRecord, 0), (WorkflowStageRecord, 1)):
            assert session.scalar(select(func.count()).select_from(record).where(record.project_id == project_id)) == expected


def test_raw_proposal_can_be_mapped_rebased_and_discarded_without_overwriting_scope(proposals):
    db, client, project_id, _, (delivery, _) = proposals
    path = _path(project_id)
    body = {"expected_project_version": 1, "raw_request": "Please remove delivery."}
    response = client.post(path, json=body, headers=CREATE)
    detail = f"{path}/{response.json()['id']}"
    raw_preview = client.post(detail + "/preview", json=VERSION, headers=OWNER).json()
    assert raw_preview["status"] == "needs_mapping"
    assert raw_preview["mapping_suggestions"][0]["requirement_id"] == str(delivery.id)
    with session_scope(db) as session:
        revise_requirement(session, project_id, delivery.id, new_text="Offer delivery across Maharashtra.",
                           new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
    assert client.get(detail, headers=OWNER).json()["stale"]
    assert client.post(detail + "/preview", json=VERSION, headers=OWNER).status_code == 409
    edit = {**VERSION, "expected_project_version": 2,
            "changes": [{"kind": "remove", "requirement_id": str(delivery.id), "expected_requirement_version": 1}]}
    assert client.patch(detail, json=edit, headers=OWNER).status_code == 409
    edit["changes"][0]["expected_requirement_version"] = 2
    remapped = client.patch(detail, json=edit, headers=OWNER).json()
    assert remapped["version"] == 2 and not remapped["stale"] and remapped["preview"] is None
    assert remapped["raw_request"] == body["raw_request"]
    assert remapped["changes"][0]["prior"]["text"] == "Offer delivery across Maharashtra."
    assert client.patch(detail, json=edit, headers=OWNER).status_code == 409
    mapped = client.post(detail + "/preview", json={"expected_project_version": 2, "expected_proposal_version": 2}, headers=OWNER).json()
    assert "delivery" in mapped["removed_workflows"] and mapped["proposed_evidence"] == []
    discarded = client.post(detail + "/discard", json={"expected_proposal_version": 2}, headers=OWNER).json()
    assert discarded["state"] == "discarded" and discarded["version"] == 3
    assert client.post(detail + "/discard", json={"expected_proposal_version": 2}, headers=OWNER).json() == discarded
    assert client.post(detail + "/preview", json={"expected_project_version": 2, "expected_proposal_version": 3},
                       headers=OWNER).status_code == 409
    with session_scope(db) as session:
        assert session.get(RequirementRecord, delivery.id).status == "confirmed"


@pytest.mark.parametrize("changed_record", ["scope", "proposal"])
def test_preview_rejects_an_edit_committed_during_analysis(proposals, monkeypatch, changed_record):
    db, client, project_id, _, (delivery, _) = proposals
    path = _path(project_id)
    response = client.post(path, json={"expected_project_version": 1, "raw_request": "Take payment at checkout.",
                                      "changes": [{"kind": "add", "text": "Take payment at checkout."}]}, headers=CREATE)
    proposal_id = UUID(response.json()["id"])
    evaluate = living_brief.evaluate_preview

    def concurrent_edit(inputs):
        with session_scope(db) as session:
            if changed_record == "scope":
                revise_requirement(session, project_id, delivery.id, new_text="Offer delivery across India.",
                                   new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
            else:
                row = session.get(ChangeProposalRecord, proposal_id)
                project = session.get(ProjectRecord, project_id)
                living_brief.update_proposal(session, project, row, living_brief.EditProposal(
                    **VERSION, changes=[{"kind": "add", "text": "Support a contact form."}],
                ))
        return evaluate(inputs)

    monkeypatch.setattr(living_brief, "evaluate_preview", concurrent_edit)
    assert client.post(f"{path}/{proposal_id}/preview", json=VERSION, headers=OWNER).status_code == 409
    with session_scope(db) as session:
        assert session.get(ChangeProposalRecord, proposal_id).preview is None
        stage = session.scalars(select(WorkflowStageRecord).where(WorkflowStageRecord.project_id == project_id)).one()
        assert stage.status == "stale"


def test_symbolic_preview_recompiles_only_the_revised_policy_and_reuses_delivery(proposals, monkeypatch):
    pytest.importorskip("spacy")
    pytest.importorskip("z3")
    db, client, project_id, _, (_, booking) = proposals
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("CAPABILITY_CLASSIFIER_MODE", "existing")
    with session_scope(db) as session:
        private = RequirementRecord(project_id=project_id, status="unclear", origin="explicit_requirement",
                                    text="Project name pending.", decision_coverage={"links": {"project_name": "uncertain"}})
        session.add(private)
    submissions = []

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            assert reasoning
            data = json.loads(prompt.rsplit("\n", 1)[1])
            if schema is RuleReview:
                return RuleReview(approved_rule_ids=[item["id"] for item in data["rules"]])
            assert schema is RuleProposal
            submissions.append([item["text"] for item in data["clauses"]])
            rules, dispositions = [], []
            for clause in data["clauses"]:
                if "three" in clause["text"]:
                    rules.append(GroundedRule(id="limit", workflow_id="appointment_booking", clause_ids=(clause["id"],),
                        modality="mandatory", expression=Compare(kind="compare", op="le",
                            evidence_ids=(clause["evidence_id"],),
                            left=FieldReference(kind="field", id="appointment_booking.capacity"),
                            right=LiteralValue(kind="literal", value=3, unit="bookings"))))
                else:
                    dispositions.append(ClauseDisposition(clause_id=clause["id"], status="unsupported"))
            return RuleProposal(rules=rules, dispositions=dispositions)

    monkeypatch.setattr(review_service, "_post_primary_provider",
                        lambda stage, **kwargs: Provider() if stage == "workflow_compilation" else None)
    initial = review_service.run_freelancer_review(db, project_id, 1)
    assert set(initial.result_json["workflow_compilation"]["artifacts"]) == {"appointment_booking", "delivery"}
    path = _path(project_id)
    new_policy = "Online appointment booking must allow at most three bookings per time slot."
    proposal = client.post(path, json={"expected_project_version": 1, "raw_request": new_policy, "changes": [
        {"kind": "change_policy", "requirement_id": str(booking.id), "expected_requirement_version": 1, "text": new_policy},
        {"kind": "correct_evidence", "requirement_id": str(private.id), "expected_requirement_version": 1,
         "text": "The private project name is Online appointment booking."},
    ]}, headers=CREATE).json()
    response = client.post(f"{path}/{proposal['id']}/preview", json=VERSION, headers=OWNER)
    assert response.status_code == 200
    preview = response.json()
    assert len(submissions) == 2 and submissions[1] == [new_policy]
    assert preview["direct_changes"][1]["private_profile"]
    assert preview["compiler_status"] == "ready" and preview["recompiled_groups"] == 1 and preview["reused_groups"] == 1
    assert preview["consistency"]["status"] == "sat"
    assert preview["reused_workflows"] == 1 and preview["scenarios_rerun"] > 0
    with session_scope(db) as session:
        assert session.get(RequirementRecord, booking.id).text == booking.text
        assert session.scalars(select(SimulationRunRecord).where(SimulationRunRecord.project_id == project_id)).one().id == initial.id
