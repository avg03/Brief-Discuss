"""Validate evidence and apply incremental, reconstructable dialogue updates."""

from copy import deepcopy
import re

from briefready.primary_catalog import CAPABILITIES, DOMAINS, load_slots
from briefready.primary_nlu import DialogueDelta, Intent

_NUMBERS = re.compile(r"\d+(?:[.,]\d+)*")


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
        if (witness is None or slot is None or (slot.value_type == "text" and len(values) > 1)
                or (operation not in {"defer", "exclude"} and not values)
                or (operation in {"correct", "remove"} and Intent.CORRECT not in delta.intents)
                or (operation == "exclude" and Intent.EXCLUDE not in delta.intents and Intent.REJECT not in delta.intents)
                or (operation == "defer" and not {Intent.DEFER, Intent.DELEGATE} & set(delta.intents))
                or not set(_NUMBERS.findall(" ".join(values))) <= set(_NUMBERS.findall(update.evidence))):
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
            if witness is None or not set(_NUMBERS.findall(fact.text)) <= set(_NUMBERS.findall(fact.evidence)):
                rejected += 1
            else:
                message[group].append({"text": fact.text, "conditional": fact.conditional, "evidence": witness})
    message["rejected"] = rejected
    if rejected:
        message["outcome"] = "partial"
    return state


def defer_slots(state: dict, targets: list[str], question_id: str) -> dict:
    state = deepcopy(state)
    state["revision"] += 1
    for target in targets:
        prior = state["slots"].get(target, {})
        if prior.get("status") not in {"filled", "excluded"}:
            state["slots"][target] = {**prior, "status": "deferred", "revision": state["revision"],
                                      "deferred_by": question_id}
    return state
