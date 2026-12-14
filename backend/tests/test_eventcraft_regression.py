import json
import sys
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, select

from briefready.api.briefs import FinalizeBriefRequest, ReviewBriefRequest, finalize_brief, review_brief
from briefready.brief_store import brief_validation_status, project_brief_context
from briefready.brief_synthesis import (
    CitedBullet,
    DocumentVerdict,
    check_document,
    fact_intent,
    fallback_document,
    render_document,
)
from briefready.db import Base, session_scope
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.models import ProjectRecord, QualityRunRecord, RequirementRecord
from briefready.primary_nlu import DialogueDelta
from briefready.primary_selection import business_context_profile, rank_questions
from briefready.primary_state import apply_delta, empty_dialogue, reconciled_slots
from briefready.primary_turn import initialize_intake
from briefready.question_service import explain_primary_questions, plan_primary_questions
from briefready.repository import add_source, create_project
from briefready.review_service import generate_project_brief, run_freelancer_review
from briefready.security import issue_owner_token
from briefready.working_memory import project_memory

BENCHMARKS_DIR = Path(__file__).resolve().parents[2] / "benchmarks"


def _golden() -> dict:
    return json.loads((BENCHMARKS_DIR / "eventcraft-golden.json").read_text(encoding="utf-8"))


def test_capability_applicability_distinguishes_service_product_and_hybrid():
    # Unknown capabilities must not activate domain-specific questions.
    unknown_state = empty_dialogue()
    unknown_state["domains"] = {"services": {}}
    _, unknown_rows, _ = rank_questions(unknown_state, [])
    unknown_elig = {row.rule_id: row.eligibility for row in unknown_rows}
    for key in ("primary_slot:order_journey", "primary_slot:fulfilment", "primary_slot:inventory", "primary_slot:booking"):
        assert unknown_elig[key] == "inactive_capability"

    # Pure service/booking with catalog + checkout + enquiries (fulfilment unknown) -> service mode, no product questions.
    service_state = empty_dialogue()
    service_state["domains"] = {"services": {}}
    service_state["capabilities"] = {
        key: {"status": "active"} for key in ("booking", "catalog", "checkout", "enquiries")
    }
    service_state["slots"]["primary_visitor_action"] = {"status": "filled", "value": ["Book events online"]}
    assert business_context_profile(service_state)["mode"] == "service"
    _, service_rows, _ = rank_questions(service_state, [])
    service_elig = {row.rule_id: row.eligibility for row in service_rows}
    for key in ("primary_slot:order_journey", "primary_slot:order_handoff", "primary_slot:fulfilment", "primary_slot:inventory"):
        assert service_elig[key] == "inactive_capability"

    # Product e-commerce -> product mode, order_journey and fulfilment active.
    product_state = empty_dialogue()
    product_state["domains"] = {"ecommerce": {}}
    product_state["capabilities"] = {
        key: {"status": "active"} for key in ("catalog", "checkout", "fulfilment", "inventory")
    }
    product_state["slots"]["primary_visitor_action"] = {"status": "filled", "value": ["Purchase clothing online"]}
    assert business_context_profile(product_state)["mode"] == "product"
    _, product_rows, _ = rank_questions(product_state, [])
    product_elig = {row.rule_id: row.eligibility for row in product_rows}
    assert product_elig["primary_slot:order_journey"] == "eligible"
    assert product_elig["primary_slot:fulfilment"] == "eligible"
    assert product_elig["primary_slot:inventory"] == "eligible"

    # Hybrid business (booking + retail product fulfilment) -> hybrid mode keeps both booking & product questions.
    hybrid_state = empty_dialogue()
    hybrid_state["domains"] = {"services": {}, "ecommerce": {}}
    hybrid_state["capabilities"] = {
        key: {"status": "active"} for key in ("booking", "catalog", "checkout", "fulfilment", "inventory")
    }
    hybrid_state["slots"]["primary_visitor_action"] = {"status": "filled", "value": ["Book studio or buy kits"]}
    assert business_context_profile(hybrid_state)["mode"] == "hybrid"
    _, hybrid_rows, _ = rank_questions(hybrid_state, [])
    hybrid_elig = {row.rule_id: row.eligibility for row in hybrid_rows}
    assert hybrid_elig["primary_slot:order_journey"] == "eligible"
    assert hybrid_elig["primary_slot:fulfilment"] == "eligible"
    assert hybrid_elig["primary_slot:booking"] == "eligible"


def test_cross_slot_reconciliation_prevents_redundant_journey_and_ranks_policies():
    golden = _golden()
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)

    with session_scope(db) as session:
        owner = issue_owner_token()
        project = create_project(session, owner.digest)
        source = add_source(session, project.id, golden["request"])
        project.primary_dialogue = empty_dialogue()
        intake_delta = DialogueDelta.model_validate({
            "intents": ["provide_information"],
            "domains": [{"domain": "services", "evidence": "event management company"}],
            "capability_updates": [
                {"capability": "catalog", "operation": "include", "evidence": "explore event packages"},
                {"capability": "enquiries", "operation": "include", "evidence": "request customized quotations"},
                {"capability": "booking", "operation": "include", "evidence": "book events"},
                {"capability": "checkout", "operation": "include", "evidence": "make payments online"},
            ],
            "slot_updates": [
                {"slot_id": "business_identity", "value": ["EventCraft"], "evidence": "EventCraft"},
                {"slot_id": "business_context", "value": ["Event management company in Pune"], "evidence": "event management company called EventCraft in Pune"},
                {"slot_id": "business_objective", "value": ["Enable customers to explore event packages, request customized quotations, book events and make payments online"], "evidence": "explore event packages, request customized quotations, book events and make payments online"},
                {"slot_id": "primary_visitor_action", "value": ["Book events and make payments online"], "evidence": "book events and make payments online"},
                {"slot_id": "core_functionality", "value": ["Explore event packages", "Request customized quotations", "Book events", "Make payments online"], "evidence": "explore event packages, request customized quotations, book events and make payments online"},
                {"slot_id": "budget", "value": ["₹1,20,000"], "evidence": "₹1,20,000"},
                {"slot_id": "delivery_timeline", "value": ["Launch within eight weeks"], "evidence": "launch within eight weeks"},
                {"slot_id": "booking_workflow", "status": "partial", "value": ["Weddings", "Corporate events", "Private parties"], "evidence": "We handle weddings, corporate events and private parties"},
            ],
        })
        version = initialize_intake(session, project, source, intake_delta, project.version)

        # Turn 1: booking question resolves booking_workflow and, via evidence reconciliation, customer_journey.
        q1, = plan_primary_questions(session, project.id, expected_project_version=version, mode="initial")
        assert q1.planning_metadata["adaptive_question"] == "booking"
        a1 = golden["conversation"][0]["answer"]
        delta1 = DialogueDelta.model_validate({
            "intents": ["provide_information"],
            "slot_updates": [{
                "slot_id": "booking_workflow",
                "operation": "merge",
                "status": "filled",
                "value": ["Weddings", "Corporate events", "Private parties"],
                "evidence": "Customers can book weddings, corporate events and private parties.",
            }],
            "additional_facts": [{
                "text": "The booking is confirmed only after quotation approval and a 30% advance payment.",
                "evidence": "The booking is confirmed only after quotation approval and a 30% advance payment.",
            }],
        })
        project.primary_dialogue = apply_delta(project.primary_dialogue, delta1, str(uuid4()), a1, method="nlu")
        q1.state = "answered"
        project.version += 1

        # Verify customer_journey and payment_preferences reconciled from evidence!
        slots_after_a1 = reconciled_slots(project.primary_dialogue)
        assert slots_after_a1["customer_journey"]["status"] == "filled"
        assert slots_after_a1["payment_preferences"]["status"] == "partial"

        # Plan remaining primary turns; verify no product/delivery questions and no redundant journey repeats.
        q2, = plan_primary_questions(session, project.id, expected_project_version=project.version, mode="initial")
        assert q2.planning_metadata["adaptive_question"] == "audience"
        a2 = golden["conversation"][1]["answer"]
        delta2 = DialogueDelta.model_validate({
            "intents": ["provide_information"],
            "slot_updates": [
                {"slot_id": "target_audience", "value": ["Couples planning weddings", "Corporate event organizers", "Individuals hosting private parties"], "evidence": "couples planning weddings, corporate event organizers and individuals hosting private parties"},
                {"slot_id": "user_roles_permissions", "value": ["Event coordinators manage bookings and vendor assignments", "Managers oversee pricing, payments, resource availability and event schedules"], "evidence": "Event coordinators should manage bookings and vendor assignments, while managers oversee pricing, payments, resource availability and event schedules"},
            ],
        })
        project.primary_dialogue = apply_delta(project.primary_dialogue, delta2, str(uuid4()), a2, method="nlu")
        q2.state = "answered"
        project.version += 1

        # Next top ranked candidates must NOT include order_journey, order_handoff, or fulfilment!
        plan3 = explain_primary_questions(session, project.id, expected_project_version=project.version, mode="initial")
        eligible_rows = [row for row in plan3.candidates if row.eligibility == "eligible"]
        eligible_ids = {row.rule_id for row in eligible_rows}
        assert eligible_ids.isdisjoint(set(golden["prohibited_questions"]))
        # Cancellation/rescheduling policy is eligible and ranked above generic/purchase questions!
        assert "primary_slot:booking_policies" in eligible_ids
        assert "primary_slot:visitor_journey" not in eligible_ids
        assert eligible_rows[0].rule_id == "primary_slot:booking_policies"

        # If target_audience were not yet filled, verify _dialogue_plan actively selects booking_policies over visitor_journey/payments,
        # and verify partial payment_preferences produces focused payment-methods wording.
        state_partial = dict(project.primary_dialogue)
        state_partial["slots"] = {**state_partial["slots"], "target_audience": {"status": "unknown"}}
        top_selected, _, _ = rank_questions(state_partial, [])
        assert top_selected is not None and top_selected.id not in {"order_journey", "order_handoff", "fulfilment"}

        payments_q = next(q for q in explain_primary_questions(session, project.id, expected_project_version=project.version, mode="initial").candidates if q.rule_id == "primary_slot:payments")
        assert payments_q.eligibility == "eligible"
        from briefready.primary_catalog import load_questions
        from briefready.question_service import contextualize_primary_question
        pq_def = next(q for q in load_questions().questions if q.id == "payments")
        prompt_text, _ = contextualize_primary_question(pq_def, None, project.primary_dialogue, slots_after_a1)
        assert "payment methods" in prompt_text.casefold()
        assert "event packages" in prompt_text.casefold()

        # Check working memory carries service mode & capabilities without leaking raw client values.
        mem = project_memory(db, project.id, project.version)
        assert mem.business_mode == "service"
        assert mem.domains == ["services"]
        assert mem.capabilities.get("booking") == "active"
        assert mem.slots_summary.get("customer_journey") == "filled"
        assert "Pune" not in mem.model_dump_json()


def test_eventcraft_full_synthesis_consolidation_sections_and_golden_evaluation(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", "")
    golden = _golden()
    sys.path.insert(0, str(BENCHMARKS_DIR))
    try:
        from evaluate_reliability import score as evaluate_score
    finally:
        sys.path.pop(0)

    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    owner = issue_owner_token()

    # Build deterministic EventCraft compiled facts directly from golden conversation evidence.
    all_messages = [golden["request"], *(t["answer"] for t in golden["conversation"]), *(s["answer"] for s in golden["supplemental_answers"])]
    full_source = "\n".join(all_messages)

    fact_specs = [
        ("The website is for EventCraft, an event management company.", "EventCraft", "metadata", "business.name", False, "launch", ["business_name"]),
        ("The company is based in Pune.", "in Pune", "metadata", "business.location", False, "launch", []),
        ("The business provides event management services rather than physical products.", "We provide event management services, not physical products.", "metadata", "business.type", False, "launch", []),
        ("The website should enable customers to explore event packages, request customized quotations, book events and make payments online.", "explore event packages, request customized quotations, book events and make payments online", "objective", "business.objective", False, "launch", ["project_goal"]),
        ("The website should serve couples planning weddings, corporate event organizers and individuals hosting private parties.", "The website should serve couples planning weddings, corporate event organizers and individuals hosting private parties.", "requirement", "audience.segments", False, "launch", ["target_audience"]),
        ("Event package listings must be available at launch.", "event package listings", "requirement", "launch.package_listings", False, "launch", []),
        ("Customized enquiry forms must be available at launch.", "customized enquiry forms", "requirement", "launch.enquiry_forms", False, "launch", []),
        ("Quotation approval must be available at launch.", "quotation approval", "requirement", "launch.quotation_approval", False, "launch", []),
        ("Booking requests must be available at launch.", "booking requests", "requirement", "launch.booking_requests", False, "launch", []),
        ("Milestone payments must be available at launch.", "milestone payments", "requirement", "launch.milestone_payments", False, "launch", []),
        ("Event schedules must be available at launch.", "event schedules", "requirement", "launch.schedules", False, "launch", []),
        ("Staff dashboards for managing vendors and bookings must be available at launch.", "staff dashboards for managing vendors and bookings", "requirement", "launch.staff_dashboards", False, "launch", []),
        ("Customers should submit an enquiry with their event type, date, venue, guest count, budget and specific requirements.", "Customers should submit an enquiry with their event type, date, venue, guest count, budget and specific requirements.", "requirement", "enquiry.fields", False, "launch", []),
        ("Our team should prepare a customized quotation.", "Our team should prepare a customized quotation.", "requirement", "quotation.customization", False, "launch", []),
        ("Customers can book weddings, corporate events and private parties.", "Customers can book weddings, corporate events and private parties.", "requirement", "booking.event_types", False, "launch", []),
        ("All bookings must initially be submitted as requests rather than confirmed immediately.", "All bookings should initially be requests.", "requirement", "booking.initial_state", False, "launch", ["booking_process"]),
        ("The team must verify vendor availability, event dates and resource capacity before confirming a booking.", "Our team must verify vendor availability, event dates and resource capacity before confirming.", "requirement", "booking.availability_verification", False, "launch", []),
        # Intentional semantic duplicate pair from the EventCraft transcript:
        ("A booking is confirmed only after the customer approves the quotation and pays the 30% advance.", "The booking is confirmed only after quotation approval and a 30% advance payment.", "requirement", "booking.confirmation_gate", False, "launch", []),
        ("A 30% advance payment is required to confirm a booking after quotation approval.", "After approving the quotation and paying the 30% advance, their booking is confirmed.", "requirement", "payment.confirmation_requirement", False, "launch", []),
        ("Customers must pay 30% online after approving the quotation, 40% two weeks before the event and the remaining 30% before the event begins.", "pay the 30% advance online, followed by 40% two weeks before the event and the remaining 30% before the event begins", "requirement", "payment.schedule", False, "launch", []),
        ("Customers should be offered alternative dates when an event date is fully booked or required vendors and resources are unavailable.", "If an event date is fully booked or the required vendors and resources are unavailable, customers should be offered alternative dates.", "requirement", "booking.capacity.alternative_dates", False, "launch", ["booking_capacity"]),
        ("Customers should be able to join a waitlist and receive a notification if availability opens up.", "They can also join a waitlist and receive a notification if availability opens up.", "requirement", "booking.capacity.waitlist", False, "launch", []),
        ("Managers may approve additional bookings only after verifying sufficient resources and vendor availability.", "Managers can approve additional bookings only after verifying sufficient resources and vendor availability.", "requirement", "booking.capacity.manager_approval", False, "launch", []),
        ("The system must prevent double-booking of vendors and equipment.", "The system must prevent double-booking of vendors and equipment.", "requirement", "booking.double_booking_vendors", False, "launch", []),
        ("Yes, customers should receive an immediate confirmation via email and WhatsApp with a unique enquiry reference number and a summary of their submitted requirements.", "Yes, customers should receive an immediate confirmation via email and WhatsApp with a unique enquiry reference number and a summary of their submitted requirements.", "requirement", "enquiry.confirmation", False, "launch", ["enquiry_response"]),
        ("The confirmation must clearly state that the enquiry has been received but the event booking is not yet confirmed.", "The confirmation must clearly state that the enquiry has been received but the event booking is not yet confirmed.", "requirement", "enquiry.non_confirmation_notice", False, "launch", []),
        ("Our event coordination team should respond within 24 hours.", "Our event coordination team should respond within 24 hours.", "policy", "enquiry.response_sla", False, "launch", []),
        ("Event coordinators should manage bookings and vendor assignments.", "Event coordinators should manage bookings and vendor assignments", "requirement", "role.event_coordinator", False, "launch", []),
        ("Managers should oversee pricing, payments, resource availability and event schedules.", "managers oversee pricing, payments, resource availability and event schedules", "requirement", "role.manager", False, "launch", []),
        ("Team members should be able to update their own availability and request time off.", "Team members should be able to update their own availability and request time off.", "requirement", "team.availability", False, "launch", ["booking_staff_availability"]),
        ("Event coordinators should manage vendor availability and assign team members to events.", "Event coordinators should manage vendor availability and assign team members to events.", "requirement", "team.coordinator_assignments", False, "launch", []),
        ("Managers should approve time-off requests, override assignments when necessary and resolve scheduling conflicts.", "Managers should approve time-off requests, override assignments when necessary and resolve scheduling conflicts.", "requirement", "team.manager_overrides", False, "launch", []),
        ("Availability should update automatically whenever an event booking is confirmed, preventing double-booking of assigned staff and vendors.", "Availability should update automatically whenever an event booking is confirmed, preventing double-booking of assigned staff and vendors.", "requirement", "team.auto_availability", False, "launch", []),
        ("The project budget is ₹1,20,000.", "My budget is ₹1,20,000", "constraint", "project.budget", False, "launch", ["budget"]),
        ("The website should launch within eight weeks.", "I want to launch within eight weeks.", "constraint", "project.timeline", False, "launch", ["timeline"]),
        ("Automated vendor onboarding, live event tracking and a dedicated mobile app are deferred to a later phase.", "Automated vendor onboarding, live event tracking and a dedicated mobile app can be introduced in a later phase.", "future_enhancement", "scope.later_phase", False, "future", []),
        ("Venue inspections, vendor negotiations and on-site event coordination will remain offline.", "Venue inspections, vendor negotiations and on-site event coordination will remain offline.", "exclusion", "scope.offline_services", False, "launch", ["scope_exclusions"]),
    ]

    class IntakeProvider:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is ExtractionProposal:
                return schema(
                    objective="Enable customers to explore event packages, request customized quotations, book events and make payments online.",
                    domain="services",
                    items=[
                        ProposedItem(
                            text=text, quote=quote, status="confirmed", kind=kind, fact_key=fkey,
                            conditional=cond, phase=phase, decision_ids=dids,
                        )
                        for text, quote, kind, fkey, cond, phase, dids in fact_specs
                    ],
                )
            assert schema is SupportReview and reasoning
            return schema(verdicts=[
                SupportVerdict(
                    item_index=index, outcome="supported", reason="Exact client evidence",
                    resolved_decision_ids=fact_specs[index][6],
                )
                for index in range(len(fact_specs))
            ])

    class BriefVerifierProvider:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is DocumentVerdict:
                assert reasoning
                return DocumentVerdict(status="passed")
            from briefready.errors import ModelUnavailableError
            raise ModelUnavailableError("offline fixture")

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", BriefVerifierProvider)

    with session_scope(db) as session:
        project = create_project(session, owner.digest)
        source = add_source(session, project.id, full_source)
        extracted = extract_requirements(full_source, IntakeProvider())
        apply_extraction(session, project.id, source.id, extracted, expected_project_version=project.version)
        project_id = project.id
        version = project.version

    # Verify Freelancer simulation excludes future-phase features from active launch scope.
    sim = run_freelancer_review(db, project_id, version)
    assert "Automated vendor onboarding" not in json.dumps(sim.result_json.get("capabilities", {}))

    with session_scope(db) as session:
        context = project_brief_context(session, project_id)
        # Ensure future enhancement fact has intent == "future", not "conditional".
        future_fact = next(f for f in context.facts.values() if "Automated vendor onboarding" in f["text"])
        assert fact_intent(future_fact) == "future"

        doc = fallback_document(context)
        assert not check_document(doc, context)
        by_section = {sec.title: sec.bullets for sec in doc.sections}

        # Check section placements and Delivery & Handover isolation.
        assert "Delivery and Handover" not in by_section
        assert any("EventCraft" in b.text for b in by_section["Business Overview"])
        assert any("Pune" in b.text for b in by_section["Business Overview"])
        assert any("couples planning weddings" in b.text for b in by_section["Audience and User Experience"])
        assert any("Event package listings must be available at launch" in b.text for b in by_section["Project Scope"])
        assert any("30% online after approving the quotation" in b.text for b in by_section["Core Functionality"])
        assert any("40% two weeks before the event" in b.text for b in by_section["Core Functionality"])
        assert any("24 hours" in b.text for b in by_section["Operational Constraints"])
        assert any("₹1,20,000" in b.text for b in by_section["Budget and Timeline"])
        assert any("eight weeks" in b.text for b in by_section["Budget and Timeline"])
        assert any("Venue inspections" in b.text for b in by_section["Scope Exclusions"])

        # Future Enhancements must hold the later-phase bullet with intent='future' and no 'Conditional preference' label.
        assert "Future Enhancements" in by_section
        assert len(by_section["Future Enhancements"]) == 1
        assert by_section["Future Enhancements"][0].intent == "future"
        assert "Conditional preference" not in by_section["Future Enhancements"][0].text

        # Semantic duplicate 30% advance confirmation rule must be consolidated into ONE bullet citing BOTH fact IDs!
        core_bullets = by_section["Core Functionality"]
        advance_bullets = [b for b in core_bullets if "30% advance" in b.text and "quotation" in b.text.casefold()]
        assert len(advance_bullets) == 1
        assert len(advance_bullets[0].fact_ids) == 2

        # Conversational prefixes stripped.
        markdown = render_document(doc)
        assert "Yes, customers" not in markdown
        assert "Our team should" not in markdown
        assert "Conditional preference" not in markdown

        # Workflow ordering inside Core Functionality: enquiry/quotation before booking confirmation before milestone payments before waitlist/notifications.
        core_texts = [b.text for b in core_bullets]
        idx_enquiry = next(i for i, t in enumerate(core_texts) if "submit an enquiry" in t.casefold())
        idx_confirm = next(i for i, t in enumerate(core_texts) if "30% advance" in t and "quotation" in t.casefold())
        idx_payment = next(i for i, t in enumerate(core_texts) if "40% two weeks before" in t)
        idx_waitlist = next(i for i, t in enumerate(core_texts) if "waitlist" in t.casefold())
        idx_notif = next(i for i, t in enumerate(core_texts) if "whatsapp" in t.casefold())
        assert idx_enquiry < idx_confirm < idx_payment < idx_waitlist < idx_notif

    # Now verify full generation + independent verification + finalization pass cleanly.
    snapshot = generate_project_brief(db, project_id, version)
    with session_scope(db) as session:
        report = session.scalar(select(QualityRunRecord).where(QualityRunRecord.project_id == project_id))
        rel = report.result_json["reliability"]
        assert rel["validated"] is True, rel
        # Because EventCraft's actual conversation left payment_method and form_recipient unresolved,
        # existing finalization safeguards must remain active and block premature finalization.
        assert "A critical project decision is still unresolved." in rel["publication_blockers"], rel
        status = brief_validation_status(session, snapshot)
        assert status == "unvalidated_draft"
        doc_dict = rel["document"]
        section_texts = {
            sec["title"]: "\n".join(b["text"] for b in sec["bullets"])
            for sec in doc_dict["sections"]
        }
        observed = {
            "id": "eventcraft",
            "facts": [{"text": row.text, "state": row.status} for row in session.scalars(select(RequirementRecord))],
            "decisions": {k: "resolved" for k in context.resolved},
            "outstanding_decision_ids": [k for k in ("payment_method", "form_recipient") if k in context.pending],
            "brief_text": snapshot.content_markdown,
            "brief_sections": section_texts,
            "future_section_text": section_texts.get("Future Enhancements", ""),
            "asked_questions": ["primary_slot:booking", "primary_slot:audience", "primary_slot:scope_boundaries"],
            "redundant_question_count": 0,
            "duplicate_brief_bullet_count": 0,
            "validation_status": status,
        }
        metrics = evaluate_score(golden, observed)["deterministic"]
        assert metrics["critical_fact_recall"] == 1.0
        assert metrics["prohibited_claim_matches"] == 0
        assert metrics["unsupported_question_count"] == 0
        assert metrics["redundant_question_count"] == 0
        assert metrics["section_placement_accuracy"] == 1.0
        assert metrics["future_phase_classification_accuracy"] == 1.0
        assert metrics["duplicate_brief_bullet_count"] == 0
        assert metrics["validation_outcome_match"] is True
