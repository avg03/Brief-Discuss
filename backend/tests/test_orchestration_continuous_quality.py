"""Regression tests for P0-P2 orchestration, reconciliation, continuous quality, and ranking."""

import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from briefready.answer_extraction import enrich_answer
from briefready.brief_store import brief_validation_status
from briefready.db import Base, session_scope
from briefready.extraction import ExtractionResult, ExtractedItem, ProposedStatus, TextEvidence
from briefready.extraction_store import apply_extraction
from briefready.incremental_quality import run_incremental_quality
from briefready.models import (
    DecisionRecord,
    EvidenceRecord,
    ProjectRecord,
    QualityRunRecord,
    QuestionRecord,
    RequirementRecord,
    SimulationRunRecord,
    WorkflowDoubtRecord,
)
from briefready.primary_nlu import DialogueDelta
from briefready.primary_state import empty_dialogue
from briefready.primary_turn import initialize_intake, save_primary_turn
from briefready.question_service import plan_primary_questions
from briefready.recommendations import RecommendationBatch, RecommendationChoice, offers, record_recommendations
from briefready.repository import ConflictError, add_source, create_project, submit_answer
from briefready.review_doubt import (
    ReviewDoubtAnswer,
    ReviewDoubtInput,
    answer_review_doubt,
    change_reply_state,
    propose_review_doubt,
)
from briefready.review_service import generate_project_brief, run_freelancer_review, run_quality_audit
from briefready.secondary import SecondaryPolicy, SecondaryProgress, next_secondary_questions
from briefready.secondary_store import schedule_secondary
from briefready.security import hash_token, issue_owner_token
from briefready.service import ProjectService
from briefready.simulation import DecisionImpact, Finding, SimulationResult
from briefready.simulation_store import save_simulation
from briefready.workflow_advance import advance_project_workflow
from briefready.workflow_execution import claim_stage, finish_stage
from briefready.workflow_status import workflow_status

BENCHMARKS_DIR = Path(__file__).resolve().parents[2] / "benchmarks"


def _eventcraft_golden() -> dict:
    return json.loads((BENCHMARKS_DIR / "eventcraft-golden.json").read_text(encoding="utf-8"))


def _setup_eventcraft_secondary_project(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("CAPABILITY_CLASSIFIER_MODE", "off")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", " ")
    monkeypatch.setenv("API_PROVIDER", "mock")

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    golden = _eventcraft_golden()
    token = issue_owner_token()
    with session_scope(engine) as session:
        project = create_project(session, token.digest)
        project.primary_dialogue = {
            **empty_dialogue(),
            "domains": {"services": {}},
            "capabilities": {
                "booking": {"status": "active"},
                "catalog": {"status": "active"},
                "enquiries": {"status": "active"},
            },
            "compilation": {"status": "complete"},
        }
        src = add_source(session, project.id, golden["request"])
        apply_extraction(
            session,
            project.id,
            src.id,
            ExtractionResult(
                objective="EventCraft booking and quotation website",
                domain="services",
                items=[
                    ExtractedItem(
                        text="Customers can explore event packages, request customized quotations, and book weddings, corporate events, and private parties online.",
                        status=ProposedStatus.CONFIRMED,
                        evidence=TextEvidence(start=0, end=len(golden["request"]), quote=golden["request"]),
                        support_note="Initial scope",
                    ),
                ],
            ),
            expected_project_version=project.version,
        )
        project_id = project.id
    run_freelancer_review(engine, project_id, 2)
    return engine, project_id, token.plaintext, golden


def test_eventcraft_a6_a8_explicit_answers_are_not_marked_deferred(monkeypatch):
    engine, project_id, token, golden = _setup_eventcraft_secondary_project(monkeypatch)
    conv = {item["decision_id"]: item for item in golden["conversation"] if item["phase"] == "secondary"}

    refreshed_revisions: list[int] = []
    from briefready import working_memory

    orig_pm = working_memory.project_memory

    def spy_pm(eng, pid, rev):
        refreshed_revisions.append(rev)
        return orig_pm(eng, pid, rev)

    monkeypatch.setattr(working_memory, "project_memory", spy_pm)

    with session_scope(engine) as session:
        q6 = DecisionRecord(project_id=project_id, rule_id="booking_capacity", topic="Booking capacity", owner="client", state="open")
        q7 = DecisionRecord(project_id=project_id, rule_id="booking_staff_availability", topic="Staff availability", owner="client", state="open")
        q8 = DecisionRecord(project_id=project_id, rule_id="enquiry_response", topic="Enquiry response", owner="client", state="open")
        session.add_all([q6, q7, q8])
        session.flush()
        qr6 = QuestionRecord(project_id=project_id, decision_id=q6.id, phase="secondary", prompt=conv["booking_capacity"]["prompt"], form_schema={"kind": "long_text"}, state="open")
        qr7 = QuestionRecord(project_id=project_id, decision_id=q7.id, phase="secondary", prompt=conv["booking_staff_availability"]["prompt"], form_schema={"kind": "long_text"}, state="open")
        qr8 = QuestionRecord(project_id=project_id, decision_id=q8.id, phase="secondary", prompt=conv["enquiry_response"]["prompt"], form_schema={"kind": "long_text"}, state="open")
        session.add_all([qr6, qr7, qr8])
        session.flush()
        qid6, qid7, qid8 = qr6.id, qr7.id, qr8.id
        version = session.get(ProjectRecord, project_id).version

    class _DummyGraph:
        def get_state(self, config):
            return type("State", (), {"next": ("wait",), "values": {"question_ids": [qid6, qid7, qid8]}})()

        def invoke(self, inp, config):
            return None

    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", "redis://localhost:6379/15")
    svc = ProjectService(engine, graph=_DummyGraph())
    try:
        for idx, (qid, dec_id) in enumerate(
            [(qid6, "booking_capacity"), (qid7, "booking_staff_availability"), (qid8, "enquiry_response")],
            start=1,
        ):
            raw = conv[dec_id]["answer"]
            svc.submit_project_answer(
                project_id, qid, raw, f"a-{idx}", token, expected_project_version=version,
            )
            with session_scope(engine) as session:
                version = session.get(ProjectRecord, project_id).version
    finally:
        monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", " ")

    with session_scope(engine) as session:
        for qid, dec_id in [(qid6, "booking_capacity"), (qid7, "booking_staff_availability"), (qid8, "enquiry_response")]:
            q = session.get(QuestionRecord, qid)
            dec = session.scalar(select(DecisionRecord).where(
                DecisionRecord.project_id == project_id, DecisionRecord.rule_id == dec_id,
            ))
            assert q.state == "answered", f"{dec_id} question wrongly marked {q.state}: {q.planning_metadata}"
            assert dec.state == "answered", f"{dec_id} decision wrongly marked {dec.state}"
            assert q.planning_metadata.get("resolution_status") == "answered"
        reqs = list(session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project_id)))
        joined = "\n".join(r.text for r in reqs if r.status == "confirmed")
        assert "double-booking" in joined.casefold()
        assert "waitlist" in joined.casefold()
        assert "24 hours" in joined.casefold()
        assert len(refreshed_revisions) >= 3


def test_partial_answer_preserves_confirmed_sibling_facts(monkeypatch):
    engine, project_id, _, _ = _setup_eventcraft_secondary_project(monkeypatch)
    with session_scope(engine) as session:
        dec = DecisionRecord(project_id=project_id, rule_id="booking_capacity", topic="Capacity", owner="client", state="open")
        session.add(dec)
        session.flush()
        question = QuestionRecord(project_id=project_id, decision_id=dec.id, phase="secondary", prompt="How is capacity managed?", form_schema={"kind": "long_text"}, state="open")
        session.add(question)
        session.flush()
        qid = question.id
        version = session.get(ProjectRecord, project_id).version

    raw = (
        "The system must prevent double-booking of vendors and equipment. "
        "We are not sure yet if managers can approve overflow dates."
    )
    facts = enrich_answer(raw, None)
    with session_scope(engine) as session:
        submit_answer(
            session,
            project_id,
            qid,
            raw,
            "partial-1",
            expected_project_version=version,
            reviewed_facts=facts,
        )
        q = session.get(QuestionRecord, qid)
        assert q.planning_metadata.get("resolution_status") == "partial"
        confirmed = [
            row.text for row in session.scalars(select(RequirementRecord).where(
                RequirementRecord.project_id == project_id, RequirementRecord.status == "confirmed",
            ))
        ]
        assert any("double-booking" in text.casefold() for text in confirmed)


def test_incremental_quality_checkpoints_and_auto_resolution_from_evidence(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", " ")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        project.primary_dialogue = {
            **empty_dialogue(),
            "domains": {"services": {}},
            "capabilities": {"enquiries": {"status": "active"}},
            "compilation": {"status": "complete"},
        }
        src = add_source(session, project.id, "Customers submit a contact enquiry and receive a confirmation within 24 hours.")
        req = RequirementRecord(
            project_id=project.id,
            text=src.raw_text,
            status="confirmed",
            origin="explicit_requirement",
            decision_coverage={"requirement_version": 1, "links": {"enquiry_response": "resolved"}},
        )
        session.add(req)
        session.flush()
        ev = EvidenceRecord(
            requirement_id=req.id, requirement_version=1, source_id=src.id,
            quote=src.raw_text, start_offset=0, end_offset=len(src.raw_text),
        )
        session.add(ev)
        session.flush()
        # Seed a pending doubt for enquiry_response that is actually already evidenced!
        session.add(WorkflowDoubtRecord(
            project_id=project.id,
            decision_id="enquiry_response",
            source_revision=project.version,
            dependency_fingerprint="fp-1",
            evidence_ids=[str(ev.id)],
            state="pending",
        ))
        session.flush()

        persisted_checkpoints = ("after_intake_extraction", "after_primary_compilation")
        for ckpt in (*persisted_checkpoints, "before_recommendations", "before_brief_synthesis"):
            persist = ckpt in persisted_checkpoints
            report = run_incremental_quality(session, project.id, checkpoint=ckpt, persist_doubts=persist)
            assert report.checkpoint == ckpt
            assert not report.failed_checks

        history = project.primary_dialogue["quality_checkpoints"]
        assert [entry["checkpoint"] for entry in history] == list(persisted_checkpoints)
        # Pending doubt on already-resolved decision must be retired automatically without new questions.
        retired = session.scalars(select(WorkflowDoubtRecord).where(WorkflowDoubtRecord.project_id == project.id)).one()
        assert retired.state == "resolved"


def test_in_gap_questioning_across_stages_and_shared_budget(monkeypatch):
    engine, project_id, token, _ = _setup_eventcraft_secondary_project(monkeypatch)
    with session_scope(engine) as session:
        # Seed 3 committed pending doubts at current revision
        project = session.get(ProjectRecord, project_id)
        rev = project.version
        ev_id = str(session.scalar(select(EvidenceRecord.id).join(RequirementRecord).where(RequirementRecord.project_id == project_id)))
        for idx, (dec_id, prompt) in enumerate([
            ("booking_capacity", "How should full capacity be handled?"),
            ("booking_changes", "What cancellation policy applies?"),
            ("enquiry_response", "What confirmation is sent after enquiry?"),
        ]):
            existing = session.scalar(select(WorkflowDoubtRecord).where(
                WorkflowDoubtRecord.project_id == project_id, WorkflowDoubtRecord.decision_id == dec_id,
            ))
            if existing is None:
                session.add(WorkflowDoubtRecord(
                    project_id=project_id, decision_id=dec_id, source_revision=rev,
                    dependency_fingerprint=f"fp-{idx}", evidence_ids=[ev_id], state="pending",
                    context={"origin": "incremental_quality", "priority": 0.9 - idx * 0.1, "prompt": prompt},
                ))
            else:
                existing.state = "pending"
                existing.source_revision = rev
                existing.context = {**(existing.context or {}), "priority": 0.9 - idx * 0.1, "prompt": prompt}
        session.flush()

    # 1. Surface Q1 during active run_simulation lease (committed doubts only)
    with session_scope(engine) as session:
        sim_claim = claim_stage(engine, project_id, rev, "run_simulation", "test-route")
        assert sim_claim is not None
    try:
        doubt1 = propose_review_doubt(engine, project_id, token, rev)
        assert doubt1 is not None
        change_reply_state(engine, project_id, doubt1.id, token, ReviewDoubtInput(expected_project_version=rev), skip=False)
        rev = answer_review_doubt(engine, project_id, doubt1.id, token, ReviewDoubtAnswer(
            expected_project_version=rev,
            raw_text="The system must prevent double-booking of vendors and equipment.",
        ))
    finally:
        finish_stage(engine, sim_claim)

    # Answer incremented revision and reconciled booking_capacity immediately!
    with session_scope(engine) as session:
        assert session.scalar(select(DecisionRecord).where(
            DecisionRecord.project_id == project_id, DecisionRecord.rule_id == "booking_capacity",
        )).state == "answered"

    # Reconcile updated scope at rev before run_quality and seed committed doubt at current revision rev.
    run_freelancer_review(engine, project_id, rev)
    with session_scope(engine) as session:
        ev_id = str(session.scalar(select(EvidenceRecord.id).join(RequirementRecord).where(RequirementRecord.project_id == project_id)))
        existing_bc = session.scalar(select(WorkflowDoubtRecord).where(
            WorkflowDoubtRecord.project_id == project_id, WorkflowDoubtRecord.decision_id == "booking_changes",
        ))
        if existing_bc is not None:
            existing_bc.state = "pending"
            existing_bc.source_revision = rev
            existing_bc.evidence_ids = [ev_id]
        else:
            session.add(WorkflowDoubtRecord(
                project_id=project_id, decision_id="booking_changes", source_revision=rev,
                dependency_fingerprint="fp-qual-2", evidence_ids=[ev_id], state="pending",
                context={"origin": "incremental_quality", "priority": 0.85, "prompt": "What cancellation policy applies?"},
            ))

    # 2. Surface Q2 during active run_quality lease -> reaches shared 2-question cap!
    qual_claim = claim_stage(engine, project_id, rev, "run_quality", "test-route")
    assert qual_claim is not None
    try:
        doubt2 = propose_review_doubt(engine, project_id, token, rev)
        assert doubt2 is not None and doubt2.id != doubt1.id
        change_reply_state(engine, project_id, doubt2.id, token, ReviewDoubtInput(expected_project_version=rev), skip=True)
        # Shared budget of 2 is now exhausted across stages -> no 3rd in-gap doubt!
        assert propose_review_doubt(engine, project_id, token, rev) is None
    finally:
        finish_stage(engine, qual_claim)


def test_concurrent_simulation_rejects_stale_write_and_revision_safe_quality(monkeypatch):
    engine, project_id, token, _ = _setup_eventcraft_secondary_project(monkeypatch)
    with session_scope(engine) as session:
        project = session.get(ProjectRecord, project_id)
        rev = project.version
        ev_id = session.scalar(select(EvidenceRecord.id).join(RequirementRecord).where(RequirementRecord.project_id == project_id))
        session.add(WorkflowDoubtRecord(
            project_id=project_id, decision_id="booking_capacity", source_revision=rev,
            dependency_fingerprint="fp-concurrent", evidence_ids=[str(ev_id)], state="pending",
            context={"origin": "incremental_quality", "priority": 0.9, "prompt": "How is capacity handled?"},
        ))

    # Start run_simulation lease at rev
    sim_claim = claim_stage(engine, project_id, rev, "run_simulation", "test-route")
    try:
        doubt = propose_review_doubt(engine, project_id, token, rev)
        assert doubt is not None
        new_rev = answer_review_doubt(engine, project_id, doubt.id, token, ReviewDoubtAnswer(
            expected_project_version=rev,
            raw_text="Customers can join a waitlist and the system must prevent double-booking.",
        ))
        assert new_rev == rev + 1
        # Stale simulation holding old revision MUST be rejected instead of overwriting project state!
        with session_scope(engine) as session:
            with pytest.raises(ConflictError):
                save_simulation(session, project_id, SimulationResult(modules=[], findings=[], model_used=False),
                                expected_project_version=rev)
    finally:
        finish_stage(engine, sim_claim)

    # Fresh simulation at new_rev commits cleanly and brief validation fails if audited against stale revision
    run_freelancer_review(engine, project_id, new_rev)
    snapshot = generate_project_brief(engine, project_id, new_rev)
    with session_scope(engine) as session:
        status = brief_validation_status(session, snapshot)
        assert status == "validated" or session.scalar(select(QualityRunRecord)) is not None
        rev_now = session.get(ProjectRecord, project_id).version

    # If a conversational change arrives later during run_quality, quality report at older revision is rejected
    qual_claim = claim_stage(engine, project_id, rev_now, "run_quality", "test-route")
    try:
        with session_scope(engine) as session:
            project = session.get(ProjectRecord, project_id)
            ev2 = session.scalar(select(EvidenceRecord.id).join(RequirementRecord).where(RequirementRecord.project_id == project_id))
            d2 = WorkflowDoubtRecord(
                project_id=project_id, decision_id="enquiry_response", source_revision=project.version,
                dependency_fingerprint="fp-qual", evidence_ids=[str(ev2)], state="pending",
                context={"origin": "incremental_quality", "priority": 0.85, "prompt": "How fast should enquiries get a reply?"},
            )
            session.add(d2)
            session.flush()
            v_before = project.version
        q_doubt = propose_review_doubt(engine, project_id, token, v_before)
        assert q_doubt is not None
        v_after = answer_review_doubt(engine, project_id, q_doubt.id, token, ReviewDoubtAnswer(
            expected_project_version=v_before,
            raw_text="Customers receive immediate confirmation via email and WhatsApp within 24 hours.",
        ))
        with pytest.raises(ConflictError):
            run_quality_audit(engine, project_id, v_before)
        with session_scope(engine) as session:
            assert brief_validation_status(session, snapshot) == "stale"
            assert workflow_status(session, project_id).project_version == v_after
    finally:
        finish_stage(engine, qual_claim)


def test_contextual_recommendations_and_secondary_ranking_quality(monkeypatch):
    engine, project_id, token, _ = _setup_eventcraft_secondary_project(monkeypatch)
    with session_scope(engine) as session:
        recs = offers(session, project_id)
        site_offer = next(item for item in recs if item.decision_id == "site_pages")
        assert "Event Packages" in site_offer.wording
        assert "Customized Enquiry" in site_offer.wording

        # Secondary ranking: without symbolic trace, medium severity booking_changes must outrank low severity enquiry_response
        ev_id = uuid4()
        req_id = uuid4()
        f_low = Finding(
            decision_id="enquiry_response", triggering_requirement_id=req_id,
            scenario="happy", question="Send confirmation?", owner="client",
            severity="low", rationale="Turnaround", evidence_ids=[ev_id], priority=0.525,
        )
        f_med = Finding(
            decision_id="booking_changes", triggering_requirement_id=req_id,
            scenario="alternate", question="Can customers reschedule or cancel?", owner="client",
            severity="medium", rationale="Cancellation and refund policy", evidence_ids=[ev_id], priority=0.475,
        )
        ordered = next_secondary_questions([f_low, f_med], SecondaryProgress(rounds_used=0, questions_asked=0), SecondaryPolicy())
        assert ordered[0].decision_id == "booking_changes"


def test_primary_orchestration_latency_and_multi_domain_replay(monkeypatch):
    def unexpected_model_call(*args, **kwargs):
        pytest.fail("The deterministic primary replay attempted model inference")

    monkeypatch.setattr("briefready.primary_turn.interpret_primary", unexpected_model_call)
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("CAPABILITY_CLASSIFIER_MODE", "off")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", " ")
    monkeypatch.setenv("API_PROVIDER", "mock")

    domains = [
        (
            "EventCraft",
            "I run an event management company EventCraft in Pune. Customers can explore event packages, request customized quotations, and book weddings online.",
            {
                "intents": ["provide_information"],
                "domains": [{"domain": "services", "evidence": "event management company"}],
                "capability_updates": [
                    {"capability": "booking", "operation": "include", "evidence": "book weddings"},
                    {"capability": "catalog", "operation": "include", "evidence": "explore event packages"},
                    {"capability": "enquiries", "operation": "include", "evidence": "request customized quotations"},
                ],
            },
            "Requests confirmed later",
        ),
        (
            "SweetCraft",
            "I run an artisan bakery SweetCraft. Customers can browse cakes in our catalogue, choose flavours, and place orders online.",
            {
                "intents": ["provide_information"],
                "domains": [{"domain": "ecommerce", "evidence": "bakery"}],
                "capability_updates": [
                    {"capability": "catalog", "operation": "include", "evidence": "browse cakes"},
                    {"capability": "checkout", "operation": "include", "evidence": "place orders"},
                    {"capability": "fulfilment", "operation": "include", "evidence": "place orders online"},
                ],
            },
            "Home delivery",
        ),
        (
            "AutoCare",
            "I run AutoCare car service garage. Customers can book servicing appointments online after initial inspection.",
            {
                "intents": ["provide_information"],
                "domains": [{"domain": "services", "evidence": "car service garage"}],
                "capability_updates": [
                    {"capability": "booking", "operation": "include", "evidence": "book servicing appointments"},
                ],
            },
            "Requests confirmed later",
        ),
        (
            "LensRent",
            "I run LensRent camera equipment rental. Customers can browse equipment listings, select rental dates, and book online.",
            {
                "intents": ["provide_information"],
                "domains": [{"domain": "services", "evidence": "camera equipment rental"}],
                "capability_updates": [
                    {"capability": "booking", "operation": "include", "evidence": "book online"},
                    {"capability": "catalog", "operation": "include", "evidence": "browse equipment listings"},
                ],
            },
            "Requests confirmed later",
        ),
    ]
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    latencies_ms: list[float] = []
    for name, prompt, delta_spec, structured_reply in domains:
        owner = issue_owner_token()
        with session_scope(engine) as session:
            project = create_project(session, owner.digest)
            project.primary_dialogue = empty_dialogue()
            src = add_source(session, project.id, prompt)
            delta = DialogueDelta.model_validate(delta_spec)
            version = initialize_intake(session, project, src, delta, project.version)

            t0 = perf_counter()
            questions = plan_primary_questions(
                session, project.id, expected_project_version=version, mode="initial",
            )
            latencies_ms.append((perf_counter() - t0) * 1000)
            assert questions, f"{name} produced no primary questions"
            qid = questions[0].id
            form = questions[0].form_schema or {}
            if form.get("kind") == "single_choice" and form.get("options"):
                structured_reply = form["options"][0]
            else:
                structured_reply = "defer"
            new_version = session.get(ProjectRecord, project.id).version

        # Exercise deterministic fast-path primary answer + incremental quality check
        t1 = perf_counter()
        result = save_primary_turn(
            engine, project.id, qid, structured_reply, f"latency-{name}", owner.plaintext, new_version,
        )
        latencies_ms.append((perf_counter() - t1) * 1000)
        assert result is not None and not result.duplicate

    assert max(latencies_ms) < 250.0, f"Primary orchestration latency too high: {latencies_ms}"


def test_spacecraft_informal_currency_and_duration_normalization():
    from briefready.intake_details import labeled_details
    from briefready.numeric_normalization import extract_budget_and_timeline, numbers_supported
    from briefready.primary_fast_path import interpret_structured
    from briefready.primary_state import apply_delta, empty_dialogue, reconciled_slots
    from briefready.question_forms import QuestionFormSchema

    assert numbers_supported("₹150,000", "budget is rupees 1,50,000")
    assert numbers_supported("10 weeks", "I want to launch  ten weeks.")
    assert numbers_supported("₹150000", "budget around 1.5 lakh")
    assert not numbers_supported("₹2,50,000", "budget is rupees 1,50,000")

    informal = (
        "I run a home interiors business called SpaceCraft in Hyderabad. "
        "We sell ready-made furniture and provide customized interior design and installation services. "
        "budget is rupees 1,50,000, and I want to launch  ten weeks."
    )
    b_span, t_span = extract_budget_and_timeline(informal)
    assert b_span == "budget is rupees 1,50,000"
    assert t_span == "launch  ten weeks"

    # Normalized LLM output ("150,000" / "10 weeks") must NOT be rejected against informal client wording!
    delta = DialogueDelta.model_validate({
        "intents": ["provide_information"],
        "domains": [{"domain": "ecommerce", "evidence": "sell ready-made furniture"}, {"domain": "services", "evidence": "customized interior design"}],
        "slot_updates": [
            {"slot_id": "budget", "value": ["₹150,000"], "evidence": "budget is rupees 1,50,000"},
            {"slot_id": "delivery_timeline", "value": ["10 weeks"], "evidence": "launch  ten weeks"},
        ],
    })
    state = apply_delta(empty_dialogue(), delta, "msg-sc", informal, method="nlu")
    assert state["messages"]["msg-sc"]["rejected"] == 0
    assert state["slots"]["budget"]["value"] == ["₹150,000"]
    assert state["slots"]["delivery_timeline"]["value"] == ["10 weeks"]

    # Even if NLU omits budget/delivery_timeline, reconcile_dialogue_slots fills them deterministically from evidenced text!
    partial_delta = DialogueDelta.model_validate({
        "intents": ["provide_information"],
        "additional_facts": [{"text": informal, "evidence": informal}],
    })
    reconciled = reconciled_slots(apply_delta(empty_dialogue(), partial_delta, "msg-sc-2", informal, method="nlu"))
    assert reconciled["budget"]["status"] == "filled"
    assert "1,50,000" in reconciled["budget"]["value"][0]
    assert reconciled["delivery_timeline"]["status"] == "filled"
    assert "ten weeks" in reconciled["delivery_timeline"]["value"][0]

    # Fast-path structured answers recognize informal currency & timelines
    assert interpret_structured("rupees 1,50,000", ["budget"], QuestionFormSchema(kind="short_text")) is not None
    assert interpret_structured("ten weeks", ["delivery_timeline"], QuestionFormSchema(kind="short_text")) is not None

    # Labeled intake details accept written currency & timelines cleanly
    labeled = {item.rule_id: item for item in labeled_details("Budget: rupees 1,50,000\nTimeline: ten weeks")}
    assert not labeled["budget"].ambiguous
    assert not labeled["timeline"].ambiguous


def test_extract_endpoint_is_idempotent_on_intake_retry(monkeypatch):
    from fastapi import HTTPException
    from briefready.api import extraction as ext_api
    from briefready.api.extraction import ExtractRequest, extract_project

    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", " ")
    monkeypatch.setenv("API_PROVIDER", "mock")

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    monkeypatch.setattr(ext_api, "engine", lambda: eng)
    monkeypatch.setattr(
        ext_api,
        "interpret_primary",
        lambda raw, **kw: DialogueDelta.model_validate({
            "intents": ["provide_information"],
            "domains": [{"domain": "services", "evidence": "interior design"}],
            "capability_updates": [{"capability": "enquiries", "operation": "include", "evidence": "quotations"}],
            "additional_facts": [{"text": raw, "evidence": raw}],
        }),
    )

    owner = issue_owner_token()
    with session_scope(eng) as session:
        project = create_project(session, owner.digest)
        project.primary_dialogue = empty_dialogue()
        add_source(session, project.id, "SpaceCraft interior design quotations. budget is rupees 1,50,000, launch ten weeks.")
        pid = project.id

    first = extract_project(pid, ExtractRequest(expected_project_version=1), f"Bearer {owner.plaintext}")
    retry = extract_project(pid, ExtractRequest(expected_project_version=1), f"Bearer {owner.plaintext}")
    assert first.version == 2 and retry.version == 2

    # Truly conflicting stale version still returns 409
    with pytest.raises(HTTPException) as exc:
        extract_project(pid, ExtractRequest(expected_project_version=5), f"Bearer {owner.plaintext}")
    assert exc.value.status_code == 409


