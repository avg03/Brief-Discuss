"""Interpret only complete, unambiguous answers with known field semantics."""

import re

from briefready.primary_nlu import DialogueDelta, Intent, SlotUpdate
from briefready.question_forms import QuestionFormSchema

_MONEY = re.compile(
    r"(?:₹\s*|INR\s+|USD\s+|EUR\s+|GBP\s+|US\$\s*|€\s*|£\s*)"
    r"(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})(?:\.\d{1,2})?\.?", re.I
)
_DEFER = frozenset({"skip", "defer", "decide later", "to be decided", "not decided yet"})


def interpret_structured(raw: str, targets: list[str], form: QuestionFormSchema) -> DialogueDelta | None:
    value = raw.strip()
    if value.rstrip(".").casefold() in _DEFER:
        return DialogueDelta(intents=[Intent.DEFER], slot_updates=[
            SlotUpdate(slot_id=target, operation="defer", evidence=value) for target in targets
        ])
    if len(targets) != 1:
        return None
    slot_id = targets[0]
    if (form.kind == "single_choice" and value in form.options) or (
            slot_id == "budget" and _MONEY.fullmatch(value)):
        return DialogueDelta(intents=[Intent.PROVIDE], slot_updates=[
            SlotUpdate(slot_id=slot_id, value=[value], evidence=value)
        ])
    return None
