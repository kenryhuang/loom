"""Missing verification capabilities are blockers, never implicit permission grants."""
from copy import deepcopy

import pytest

from tests.autonomy.test_queue_scheduling import paused_work


@pytest.mark.parametrize('guard', ['none', 'human', 'disabled', 'input'])
def test_missing_capability_does_not_reassemble_or_extend_permissions(agent_service, guard):
    service, facade, aid, work, sid = paused_work(agent_service, 'Missing observation capability')
    def blocked(state, emit, db):
        state['acceptance'] = dict(state='awaiting_evidence', cause_code='ACCEPTANCE_CAPABILITY_UNAVAILABLE',
            issues=[dict(kind='evidence_unavailable', requirement_ids=['r'], targets=[dict(kind='tool', value='browser_capture')])])
        if guard == 'human':
            state['control'] = dict(command_id='manual', kind='paused')
        if guard == 'input':
            state['input_request'] = dict(state='pending')
    service.store.update(sid, blocked)
    if guard == 'disabled':
        with service.store.transaction() as db:
            agent = facade.store.get(db, 'agents', aid)
            agent['role']['scheduling_policy']['enabled'] = False
            facade.store.put(db, 'agents', agent)
    before = deepcopy(service.snapshot(sid)['task']['task_spec'])
    facade.supervisor.scheduler.advance(aid, manual=True)
    after = service.snapshot(sid)
    assert after['task']['state'] == 'paused'
    assert after['task']['task_spec'] == before
    assert not any(e['type'] in {'task.tools.extended', 'task.reassembled'} for e in service.events(sid))
