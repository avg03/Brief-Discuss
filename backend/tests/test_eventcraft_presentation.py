from briefready.brief_synthesis import _fallback_heading
from briefready.primary_selection import rank_questions
from briefready.primary_state import empty_dialogue


def test_service_catalog_and_milestone_payments_do_not_imply_product_delivery():
    state = empty_dialogue()
    state["capabilities"] = {key: {"status": "active"} for key in ("booking", "catalog", "checkout", "enquiries")}
    state["capabilities"]["fulfilment"] = {"status": "excluded"}
    state["slots"]["primary_visitor_action"] = {"status": "filled"}
    _, rows, _ = rank_questions(state, [])
    eligibility = {item.rule_id: item.eligibility for item in rows}
    assert eligibility["primary_slot:order_journey"] == "inactive_capability"
    assert eligibility["primary_slot:order_handoff"] == "inactive_capability"


def test_later_phase_and_launch_scope_precede_generic_preference_mapping():
    assert _fallback_heading({"kind": "preference", "fact_key": "scope.later_phase"},
                             "Consider a dedicated mobile app in a later phase.", commerce=False) == "Future Enhancements"
    assert _fallback_heading({"kind": "requirement", "fact_key": "launch.quotation_approval"},
                             "Let customers approve quotations at launch.", commerce=False) == "Project Scope"
