"""Host recovery classification. Descriptions never choose a transition."""

from copy import deepcopy

from loom.tasks.workspace_probe import digest

TOOL_COLLECTIONS = {
    'list_directory': 'filesystem',
    'read_file': 'filesystem', 'write_file': 'filesystem', 'edit_file': 'filesystem',
    'shell_execute': 'shell', 'process_execute': 'shell', 'browser_capture': 'browser',
    'fetch_url': 'web_research', 'create_report': 'document_outputs', 'finish': 'task_control',
}
PLAN_CODES = {'TOOLS_UNAVAILABLE', 'TOKEN_BUDGET', 'ACCEPTANCE_CONTRACT', 'EXTERNAL_DEPENDENCY', 'EXECUTION_UNKNOWN'}


def assess(state, *, failure=None):
    stop = (state.get('run') or {}).get('stop_code')
    causes = []
    if stop in {'ACTIVE_TIME_BUDGET_EXCEEDED', 'MODEL_RESPONSE_INVALID', 'MODEL_OUTPUT_LIMIT', 'TOKEN_BUDGET_EXCEEDED'}:
        causes.append(dict(code={'ACTIVE_TIME_BUDGET_EXCEEDED': 'ACTIVE_TIME_BUDGET',
                                 'TOKEN_BUDGET_EXCEEDED': 'TOKEN_BUDGET'}.get(stop, stop), details={}))
    failure = failure or (state.get('run') or {}).get('failure') or {}
    if failure.get('retryable') and failure.get('code') in {'LLM_FAILED', 'LLM_TRANSPORT_ERROR', 'TIMEOUT'}:
        causes.append(dict(code='PROVIDER_TRANSIENT', details=dict(failure=failure)))
    for item in (state.get('plan') or {}).get('items', []):
        if item.get('status') == 'blocked':
            causes.append(dict(code=(item.get('blocker') or {}).get('code', 'UNKNOWN'), details=dict(plan_item_id=item['id'])))
    if not causes:
        return None
    resumable = {'ACTIVE_TIME_BUDGET', 'TOKEN_BUDGET', 'MODEL_RESPONSE_INVALID', 'PROVIDER_TRANSIENT'}
    resume = all(c['code'] in resumable and not c['details'].get('plan_item_id') for c in causes)
    source = dict(task=state['task'], run_id=(state.get('run') or {}).get('id'))
    return dict(source_key=digest(source), causes=causes, mode='resume' if resume else 'manual', reset=[],
                original_objective=state['task']['objective'])


def validate_plan_blocker(value):
    if not isinstance(value, dict) or set(value) - {'code', 'tool_ids'} or value.get('code') not in PLAN_CODES:
        raise ValueError('Blocked plan items require a structured blocker code')
    tools = value.get('tool_ids', [])
    if not isinstance(tools, list) or any(not isinstance(t, str) or not t for t in tools):
        raise ValueError('blocker.tool_ids must be tool IDs')
    if value['code'] == 'TOOLS_UNAVAILABLE' and not tools:
        raise ValueError('TOOLS_UNAVAILABLE requires tool_ids')
    return deepcopy(value)
