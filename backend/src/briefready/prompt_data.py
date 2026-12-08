"""Serialize untrusted model context without permitting section delimiters."""

import json
from typing import Any


def data_json(value: Any) -> str:
    return (json.dumps(value, ensure_ascii=False)
            .replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026"))
