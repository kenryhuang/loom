"""Readable event details, prioritizing task content over transport metadata."""

import re

INTERNAL = re.compile(
    r"^(?:id|.*_id|.*_ids|.*_digest|.*_sha256|sha256|fingerprint|at|timestamp|type|schema(?:_version)?|revision|.*_revision|metadata|usage|binding|artifact|messages|tools|view|failed)$"
)
PRIORITY = (
    "description", "objective", "summary", "reason", "validation_error", "error", "message", "content", "text", "proposal", "criteria",
    "requirements", "unresolved_requirements", "limitations", "plan", "workflow", "result", "results", "scope", "path", "status", "state",
)


def meaningful_fields(value):
    sections = []
    shortened = False

    def walk(value, path="", depth=0):
        nonlocal shortened
        if value is None or value == "":
            return
        if len(sections) >= 40 or depth > 7:
            shortened = True
            return
        if isinstance(value, dict):
            keys = sorted((k for k in value if not INTERNAL.fullmatch(k)), key=lambda k: PRIORITY.index(k) if k in PRIORITY else len(PRIORITY))
            for key in keys:
                walk(value[key], " · ".join(filter(None, (path, key.replace("_", " ")))), depth + 1)
        elif isinstance(value, (list, tuple)):
            for index, entry in enumerate(value[:20], 1):
                walk(entry, f"{path} {index}".strip(), depth + 1)
            shortened |= len(value) > 20
        else:
            text = str(value)
            sections.append((path, text[:6000]))
            shortened |= len(text) > 6000

    walk(value)
    if shortened:
        sections.append(("More details", "Preview shortened. Full content remains in the recorded event."))
    return sections


def event_content(kind, data):
    if kind.startswith("workflow.lane."):
        return kind.replace(".", " "), meaningful_fields({"node": data.get("node_id"), "lane": data.get("lane_id"),
            "context": data.get("context_session_id"), "objective": data.get("objective"), "reason": data.get("reason"), "result": data.get("result")})
    if kind.startswith("workflow.node."):
        workflow = data.get("workflow") or {}
        active = next((n for n in workflow.get("workflow", {}).get("nodes", []) if n.get("id") == workflow.get("active")), None)
        return kind.replace(".", " "), meaningful_fields(active or {"plan": data.get("plan")})
    if kind == "artifact.created":
        artifact = data.get("artifact") or {}
        return "Artifact saved", meaningful_fields({"path": artifact.get("relative_path") or artifact.get("local_path"),
            "kind": artifact.get("kind"), "byte_size": artifact.get("byte_size")})
    return None, meaningful_fields(data)


def readable_event_details(kind, data):
    _, sections = event_content(kind, data)
    return "\n\n".join(f"{label}\n{value}" if label else value for label, value in sections) or "No additional details recorded."
