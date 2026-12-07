"""Original intent records for dispatched work provenance.

Autonomy dispatch and plan compilation attach these records to work packages so
later provenance audits can trace generated objectives back to user sources.
"""

from copy import deepcopy

from loom.tasks.workspace_probe import digest


class DefinitionError(ValueError):
    code = "ACCEPTANCE_DEFINITION"

    def __init__(self, message, *, issues=None):
        super().__init__(message)
        self.issues = issues or [dict(path='/', message=message)]


def intent_record(request):
    """Called at assembly entry, before context/profile/planner additions."""
    supplied = request.metadata.get("success_intent") or (request.metadata.get("autonomy") or {}).get("intent")
    if (request.metadata.get("autonomy") or request.metadata.get('objective_origin') == 'agent_planner') and supplied is None:
        raise DefinitionError("Generated work requires its original user intent and source references")
    if supplied is not None:
        value = deepcopy(supplied)
        validate_intent(value)
        return value
    sources = [dict(id="user:objective", text=request.objective, kind="objective")]
    sources += [dict(id=f"user:constraint:{i}", text=t, kind="constraint") for i, t in enumerate(request.constraints)]
    sources += [dict(id=f"user:output:{i}", text=t, kind="output") for i, t in enumerate(request.expected_outputs)]
    value = dict(sources=sources, authority="user", scope=request.objective)
    value["digest"] = digest(value)
    return value


def validate_intent(value):
    if not isinstance(value, dict) or set(value) != {"sources", "authority", "scope", "digest"}:
        raise DefinitionError("Original intent is missing or malformed")
    if value["authority"] != "user" or not value["sources"] or not isinstance(value["scope"], str):
        raise DefinitionError("Intent requires user authority and a scope")
    ids = set()
    for row in value["sources"]:
        if (set(row) != {"id", "text", "kind"} or not isinstance(row["text"], str) or not row["text"].strip()
                or not isinstance(row["id"], str) or row["id"] in ids
                or row["kind"] not in {"objective", "constraint", "output"}):
            raise DefinitionError("Invalid original intent source")
        ids.add(row["id"])
    if value["digest"] != digest({k: v for k, v in value.items() if k != "digest"}):
        raise DefinitionError("Original intent digest changed")
