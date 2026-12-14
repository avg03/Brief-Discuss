"""Interpret only complete, unambiguous answers with known field semantics."""

import re

from briefready.numeric_normalization import WRITTEN_NUMBER_PATTERN
from briefready.primary_nlu import DialogueDelta, Intent, SlotUpdate
from briefready.question_forms import QuestionFormSchema

_NUM = r"(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})(?:\.\d{1,2})?"
_SCALE = r"(?:\s*(?:lakhs?|lacs?|crores?|thousand|million|k))?"
_MONEY = re.compile(
    rf"(?:(?:₹\s*|Rs\.?\s*|rupees?\s+|INR\s+|USD\s+|EUR\s+|GBP\s+|dollars?\s+|euros?\s+|pounds?\s+|US\$\s*|€\s*|£\s*){_NUM}{_SCALE}"
    rf"|{_NUM}{_SCALE}\s*(?:rupees?|rs\.?|INR|USD|EUR|GBP|dollars?|euros?|pounds?))\.?",
    re.I,
)
_TIMELINE = re.compile(
    rf"(?:(?:within|in|by|around|about|over)\s+)?(?:(?:\d+(?:\.\d+)?|{WRITTEN_NUMBER_PATTERN})\s+(?:days?|weeks?|months?|years?)"
    rf"|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{{1,2}}(?:\s*,?\s*\d{{4}})?|\d{{4}}-\d{{2}}-\d{{2}})\.?$",
    re.I,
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
    if (
        (form.kind == "single_choice" and value in form.options)
        or (slot_id == "budget" and _MONEY.fullmatch(value))
        or (slot_id == "delivery_timeline" and _TIMELINE.fullmatch(value))
    ):
        return DialogueDelta(intents=[Intent.PROVIDE], slot_updates=[
            SlotUpdate(slot_id=slot_id, value=[value], evidence=value)
        ])
    return None
