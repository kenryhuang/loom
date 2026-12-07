from loom.tui.event_details import meaningful_fields, readable_event_details


def test_proposal_shows_business_definition_and_excludes_transport_metadata():
    data = dict(trace_id='internal', acceptance=dict(reason='Defining success'),
        proposal=dict(requirements=[dict(description='Answer the question', satisfaction='Supported answer',
            counterexample='Unsupported key conclusion', evidence_standard='Original sources')]))
    detail = readable_event_details('acceptance.definition.proposed', data)
    assert 'Answer the question' in detail and 'Unsupported key conclusion' in detail
    assert 'internal' not in detail


def test_nested_event_content_and_errors_remain_visible_without_metadata():
    detail = readable_event_details("custom.completed", {"trace_id": "internal-trace", "summary": "Root cause identified", "result": {
        "findings": [{"description": "The request timeout was too short", "evidence": {"path": "config.yaml"}}],
        "error": {"message": "Request timed out", "remediation": {"description": "Increase the timeout"}},
    }})
    for expected in ("Root cause identified", "The request timeout was too short", "config.yaml", "Increase the timeout"):
        assert expected in detail
    assert "internal-trace" not in detail
    fields = meaningful_fields({"results": [{"description": "Finding"}] * 100, "metadata": {"description": "Internal only"}})
    assert len(fields) <= 41
    assert "Preview shortened" in fields[-1][1]
    assert "Internal only" not in str(fields)


def test_workflow_and_workspace_show_work_and_probe_limitations():
    workflow = readable_event_details("workflow.node.started", {"workflow": {"active": "step", "workflow": {"nodes": [
        {"id": "step", "objective": "Find the root cause", "status": "running"},
    ]}}})
    assert "Find the root cause" in workflow
    workspace = readable_event_details("workspace.probed", {"profile": {"workspace": "present", "files": ["package.json"],
        "configuration": [{"path": "package.json", "excerpt": '"test": "vitest"', "excerpt_sha256": "internal-digest"}], "limitations": ["Inventory bounded"]}})
    assert "vitest" in workspace and "Inventory bounded" in workspace
    assert "internal-digest" not in workspace
