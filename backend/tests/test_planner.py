from briefready.planner import eligible_questions, load_domain_rules, next_group


def test_whatsapp_only_does_not_activate_payment_gateway() -> None:
    eligible = eligible_questions(
        load_domain_rules(),
        capabilities={"catalog", "whatsapp_ordering", "whatsapp_only"},
        answered={"ordering_method"},
    )
    assert "payment_method" not in {item.id for item in eligible}


def test_checkout_payment_waits_for_ordering_resolution() -> None:
    rules = load_domain_rules()
    before = eligible_questions(rules, capabilities={"checkout"}, answered=set())
    after = eligible_questions(rules, capabilities={"checkout"}, answered={"ordering_method"})
    assert "payment_method" not in {item.id for item in before}
    assert "payment_method" in {item.id for item in after}


def test_independent_questions_can_be_grouped() -> None:
    eligible = eligible_questions(load_domain_rules(), capabilities=set(), answered=set())
    group = next_group(eligible, max_questions=3)
    assert len(group) == 3
    assert len({item.id for item in group}) == 3

