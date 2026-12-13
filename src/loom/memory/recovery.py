"""Derive bounded retrieval hints only from completed, host-owned observations."""

import re
from collections.abc import Mapping

CODE = re.compile(r"[a-zA-Z0-9_.:-]{1,80}")
SYMBOL = re.compile(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b")


def recovery_hint(observations):
    seen = set()
    current = ""
    for observation in observations:
        tool, value = observation.source, observation.value
        if tool in {"memory_read", "memory_search", "agent_record_use"} or not isinstance(value, Mapping):
            continue
        if value.get("ok") is not False:
            current = ""
            continue
        error = value.get("error")
        if not isinstance(error, Mapping):
            continue
        code = error.get("code")
        if not isinstance(code, str) or not CODE.fullmatch(code) or not CODE.fullmatch(tool):
            continue
        symbol = SYMBOL.search(str(error.get("message", ""))[:512])
        hint = " ".join(dict.fromkeys([symbol[0], code, tool] if symbol else [code, tool]))
        if hint != current:
            current = hint if hint not in seen and len(seen) < 3 else ""
            seen.add(hint)
    return current


def checked_hint(value):
    return value if isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,80}( [\w.:-]{1,80}){1,2}", value, re.ASCII) else ""
