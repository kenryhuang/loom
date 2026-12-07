"""Verify failures cannot grant new capabilities or rewrite the user's success line."""

from copy import deepcopy

import pytest

from loom.tasks.recovery import assess
from tests.autonomy.test_queue_scheduling import paused_work


@pytest.mark.parametrize('kind', ['definition_issue', 'method_issue', 'evidence_unavailable', 'evidence_gap'])
def test_verifier_problems_remain_manual_without_reassembly(agent_service, kind):
    service, facade, aid, work, sid = paused_work(agent_service, 'Verification needs attention')
    def blocked(state, emit, db):
        state['acceptance'] = dict(state='awaiting_evidence', reason='Missing observation',
            issues=[dict(kind=kind, requirement_ids=['result'], reason='Missing observation')])
    service.store.update(sid, blocked)
    before = deepcopy(service.snapshot(sid)['task']['task_spec'])
    def unexpected(*args, **kwargs):
        pytest.fail('Verifier failure must not invoke automatic capability reassembly')
    service.setup_recommender = unexpected
    facade.supervisor.scheduler.advance(aid, manual=True)
    state = service.snapshot(sid)
    assert state['task']['state'] == 'paused'
    assert state['task']['task_spec'] == before
    assert assess(state)['mode'] == 'manual'


def test_transient_transport_can_resume_without_resetting_success():
    state = dict(task=dict(objective='Original outcome'), run=dict(id='run'),
        acceptance=dict(cause_code='ACCEPTANCE_TIMEOUT', issues=[], reason='Transport timeout'))
    recovery = assess(state)
    assert recovery['mode'] == 'resume'
    assert recovery['reset'] == []
    assert recovery['original_objective'] == 'Original outcome'
