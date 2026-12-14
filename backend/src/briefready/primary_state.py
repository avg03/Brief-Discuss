"""Validate evidence and apply incremental, reconstructable dialogue updates."""

from copy import deepcopy
import re

from briefready.numeric_normalization import extract_budget_and_timeline, numbers_supported
from briefready.primary_catalog import CAPABILITIES, DOMAINS, load_slots
from briefready.primary_nlu import DialogueDelta, Intent


def empty_dialogue() -> dict:
    return {"registry_version": load_slots().version, "slots": {}, "capabilities": {}, "domains": {},
            "messages": {}, "revision": 0}


def apply_delta(state: dict, delta: DialogueDelta | None, message_id: str, raw: str, *,
                method: str) -> dict:
    if message_id in state["messages"]:
        return state
    state = deepcopy(state)
    state["revision"] += 1
    message = {"method": method, "outcome": "failed" if delta is None else "accepted"}
    state["messages"][message_id] = message
    if delta is None:
        return state

    registry = load_slots().by_id
    rejected = 0

    def evidence(quote: str) -> dict | None:
        start = raw.find(quote)
        if start < 0 or not quote.strip():
            return None
        return {"message_id": message_id, "start": start, "end": start + len(quote), "quote": quote}

    message.update(intents=list(delta.intents), additional_facts=[], ambiguities=[], updates=[])
    for update in delta.slot_updates:
        witness = evidence(update.evidence)
        slot = registry.get(update.slot_id)
        operation = update.operation
        values = list(dict.fromkeys(value.strip() for value in update.value if value.strip()))
        if slot is not None and slot.value_type == "text" and len(values) > 1:
            values = ["; ".join(values)]
        if (witness is None or slot is None
                or (operation not in {"defer", "exclude"} and not values)
                or (operation in {"correct", "remove"} and Intent.CORRECT not in delta.intents)
                or (operation == "exclude" and Intent.EXCLUDE not in delta.intents and Intent.REJECT not in delta.intents)
                or (operation == "defer" and not {Intent.DEFER, Intent.DELEGATE} & set(delta.intents))
                or not numbers_supported(" ".join(values), update.evidence)):
            rejected += 1
            continue
        prior = state["slots"].get(slot.id, {})
        old_values = prior.get("value", [])
        status = update.status
        remaining = update.remaining
        historical = prior.get("history", [])
        same = {item.casefold() for item in values} == {item.casefold() for item in old_values}
        if operation in {"defer", "exclude"}:
            status = "deferred" if operation == "defer" else "excluded"
            values = old_values if operation == "defer" else values
            remaining = remaining or prior.get("remaining", [])
        elif operation == "remove":
            values = [value for value in old_values if value.casefold() not in {item.casefold() for item in values}]
            status = "partial" if values else "unknown"
        elif operation == "merge" and slot.value_type == "list":
            values = list({item.casefold(): item for item in [*old_values, *values]}.values())
        elif old_values and not same and operation != "correct" and prior.get("status") in {"filled", "conflicting"}:
            if status == "partial":
                values, status = old_values, prior["status"]
            else:
                status = "conflicting"
                remaining = remaining or ["Confirm which value applies"]
        if prior.get("status") == "filled" and status == "partial" and operation not in {"correct", "remove"}:
            status, remaining = "filled", prior.get("remaining", [])
        replaces = bool(prior and (operation in {"correct", "remove", "exclude"} or status == "conflicting"))
        if replaces:
            historical = [*historical, {key: val for key, val in prior.items() if key != "history"}]
        state["slots"][slot.id] = {"value": values, "status": status, "remaining": remaining,
            "evidence": [*(() if replaces else prior.get("evidence", [])), witness],
            "revision": state["revision"], "history": historical}
        message["updates"].append(update.model_dump(mode="json"))

    for update in delta.capability_updates:
        witness = evidence(update.evidence)
        if (witness is None or update.capability not in CAPABILITIES
                or (update.operation.startswith("correct_") and Intent.CORRECT not in delta.intents)):
            rejected += 1
            continue
        prior = state["capabilities"].get(update.capability)
        status = "excluded" if update.operation.endswith("exclude") else "active"
        if prior and prior["status"] != status and not update.operation.startswith("correct_"):
            status = "conflicting"
        state["capabilities"][update.capability] = {"status": status,
            "evidence": [*(prior["evidence"] if prior else []), witness]}
    for update in delta.domains:
        witness = evidence(update.evidence)
        if witness is None or update.domain not in DOMAINS:
            rejected += 1
        else:
            state["domains"][update.domain] = witness
    for group in ("additional_facts", "ambiguities"):
        for fact in getattr(delta, group):
            witness = evidence(fact.evidence)
            if witness is None or not numbers_supported(fact.text, fact.evidence):
                rejected += 1
            else:
                message[group].append({
                    "text": fact.text, "conditional": fact.conditional,
                    "phase": fact.phase, "kind": fact.kind, "evidence": witness,
                })
    message["rejected"] = rejected
    if rejected:
        message["outcome"] = "partial"
    reconcile_dialogue_slots(state)
    return state


_PAYMENT_METHODS = re.compile(r"\b(?:upi|credit cards?|debit cards?|cards?|net ?banking|cash on delivery|cod|bank transfer|wallet|stripe|razorpay|paypal|cash)\b", re.I)
_PAYMENT_FLOW = re.compile(r"\b(?:advance|milestone|deposit|install?ments?|pay(?:ment)?s?\s+(?:online|on the site|split)|%\s+(?:advance|before|on))\b", re.I)
_JOURNEY_COMPLETION = re.compile(
    r"\b(?:confirm(?:ed|ation)?\s+(?:only\s+)?after|quotation approval|approve[sd]?\s+(?:the\s+)?quot(?:e|ation)|"
    r"advance payment|send\s+(?:a\s+)?request|submitted as requests|initially be requests|on-site checkout|whatsapp)\b",
    re.I,
)
_ENQUIRY_SUBMISSION = re.compile(r"\b(?:submit(?:s|ting)?\s+(?:an?\s+)?enquir|enquir(?:y|ies)\s+form|request\s+(?:a\s+)?(?:customized\s+)?quot)\b", re.I)
_ENQUIRY_RECIPIENT = re.compile(r"\b(?:sent to|notify|assigned to|received by|routed to|handles?\s+enquir|coord\w*\s+team|email\s+\S+@\S+)\b", re.I)
_CANCELLATION_RULE = re.compile(r"\b(?:cancel(?:lation)?|reschedul\w*|refund(?:s|able)?)\b", re.I)


def reconciled_slots(state: dict) -> dict:
    """Return a non-mutating view of slots reconciled against all accepted evidence."""
    view = deepcopy(state)
    reconcile_dialogue_slots(view)
    return view["slots"]


def reconcile_dialogue_slots(state: dict) -> None:
    """Promote unresolved slots when accepted evidence already supplies part or all of the answer."""
    slots = state.setdefault("slots", {})
    revision = state.get("revision", 0)
    messages = state.get("messages", {})
    evidenced_texts: list[tuple[str, dict | None]] = []
    for slot_data in slots.values():
        if slot_data.get("status") in {"filled", "partial"}:
            joined = " ".join(str(v) for v in slot_data.get("value", []))
            ev = (slot_data.get("evidence") or [None])[0]
            if joined:
                evidenced_texts.append((joined, ev))
            for span in slot_data.get("evidence") or []:
                if isinstance(span, dict) and span.get("quote"):
                    evidenced_texts.append((span["quote"], span))
    for info in messages.values():
        for fact in info.get("additional_facts", []):
            if not fact.get("conditional") and fact.get("phase") != "future":
                ev = fact.get("evidence")
                if fact.get("text"):
                    evidenced_texts.append((fact["text"], ev))
                if isinstance(ev, dict) and ev.get("quote"):
                    evidenced_texts.append((ev["quote"], ev))

    if not evidenced_texts:
        return

    def set_if_unknown(slot_id: str, values: list[str], status: str, remaining: list[str], ev: dict | None) -> None:
        current = slots.get(slot_id, {})
        cur_status = current.get("status", "unknown")
        if cur_status in {"filled", "excluded", "deferred", "conflicting"}:
            return
        if cur_status == "partial" and status == "partial":
            return
        slots[slot_id] = {
            "value": values,
            "status": status,
            "remaining": remaining,
            "evidence": [ev] if ev else current.get("evidence", []),
            "revision": revision,
            "history": current.get("history", []),
            "reconciled": True,
        }

    # 1. Booking / enquiry / payment evidence can resolve customer_journey when the main flow is stated.
    booking = slots.get("booking_workflow", {})
    journey_matches = [(txt, ev) for txt, ev in evidenced_texts if _JOURNEY_COMPLETION.search(txt)]
    if journey_matches and (booking.get("status") == "filled" or len(journey_matches) >= 2):
        summary = "; ".join(dict.fromkeys(txt.strip().rstrip(".") for txt, _ in journey_matches[:3]))
        set_if_unknown("customer_journey", [summary], "filled", [], journey_matches[0][1])

    # 2. Payment structure vs payment methods -> mark partial or filled.
    method_matches = [(txt, ev) for txt, ev in evidenced_texts if _PAYMENT_METHODS.search(txt)]
    flow_matches = [(txt, ev) for txt, ev in evidenced_texts if _PAYMENT_FLOW.search(txt)]
    if method_matches:
        summary = "; ".join(dict.fromkeys(txt.strip().rstrip(".") for txt, _ in method_matches[:2]))
        set_if_unknown("payment_preferences", [summary], "filled", [], method_matches[0][1])
    elif flow_matches:
        summary = "; ".join(dict.fromkeys(txt.strip().rstrip(".") for txt, _ in flow_matches[:2]))
        set_if_unknown(
            "payment_preferences",
            [summary],
            "partial",
            ["Which online payment methods (such as UPI, cards, or net banking) should be supported"],
            flow_matches[0][1],
        )

    # 3. Enquiry workflow vs recipient.
    enq_matches = [(txt, ev) for txt, ev in evidenced_texts if _ENQUIRY_SUBMISSION.search(txt)]
    rec_matches = [(txt, ev) for txt, ev in evidenced_texts if _ENQUIRY_RECIPIENT.search(txt)]
    if enq_matches and rec_matches:
        set_if_unknown("service_enquiries", [enq_matches[0][0]], "filled", [], enq_matches[0][1])
    elif enq_matches:
        set_if_unknown(
            "service_enquiries",
            [enq_matches[0][0]],
            "partial",
            ["Who on your team should receive enquiry submissions and how they should be notified"],
            enq_matches[0][1],
        )

    # 4. Cancellation / refund / rescheduling rules.
    cancel_matches = [(txt, ev) for txt, ev in evidenced_texts if _CANCELLATION_RULE.search(txt)]
    if cancel_matches:
        summary = "; ".join(dict.fromkeys(txt.strip().rstrip(".") for txt, _ in cancel_matches[:2]))
        set_if_unknown("cancellation_policy", [summary], "filled", [], cancel_matches[0][1])

    # 5. Deterministic fallback for explicit budget and delivery timeline in evidenced messages.
    for txt, ev in evidenced_texts:
        found_budget, found_timeline = extract_budget_and_timeline(txt)
        if found_budget:
            set_if_unknown("budget", [found_budget], "filled", [], ev)
        if found_timeline:
            set_if_unknown("delivery_timeline", [found_timeline], "filled", [], ev)


def defer_slots(state: dict, targets: list[str], question_id: str) -> dict:
    state = deepcopy(state)
    state["revision"] += 1
    for target in targets:
        prior = state["slots"].get(target, {})
        if prior.get("status") not in {"filled", "excluded"}:
            state["slots"][target] = {**prior, "status": "deferred", "revision": state["revision"],
                                      "deferred_by": question_id}
    return state
