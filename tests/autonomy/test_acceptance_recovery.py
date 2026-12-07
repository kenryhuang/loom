"""Blocked or transient work stays recoverable without capability reassembly."""

import pytest

from loom.tasks.recovery import assess
from tests.autonomy.test_queue_scheduling import paused_work


@pytest.mark.parametrize('code', ['UNKNOWN', 'EXECUTION_UNKNOWN'])
def test_blocked_work_remains_manual_without_reassembly(agent_service, code):
    service, facade, aid, work, sid = paused_work(agent_service, 'Work needs attention')
    def blocked(state, emit, db):
        state['plan'] = dict(items=[dict(id='step_1', status='blocked', blocker=dict(code=code))])
    service.store.update(sid, blocked)
    before = service.snapshot(sid)['task']['task_spec']
    def unexpected(*args, **kwargs):
        pytest.fail('Blocked work must not invoke automatic capability reassembly')
    service.setup_recommender = unexpected
    facade.supervisor.scheduler.advance(aid, manual=True)
    state = service.snapshot(sid)
    assert state['task']['state'] == 'paused'
    assert state['task']['task_spec'] == before
    assert assess(state)['mode'] == 'manual'


def test_transient_stop_can_resume_without_resetting_progress():
    state = dict(task=dict(objective='Original outcome'), run=dict(id='run', stop_code='ACTIVE_TIME_BUDGET_EXCEEDED'))
    recovery = assess(state)
    assert recovery['mode'] == 'resume'
    assert recovery['reset'] == []
    assert recovery['original_objective'] == 'Original outcome'
