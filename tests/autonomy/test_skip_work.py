from copy import deepcopy

import pytest

from loom.service.contracts import ServiceError
from tests.autonomy.test_unified_planning import proposal
from tests.autonomy.test_unified_planning import unified as _unified

unified = _unified


def blocked_work(facade, aid):
    facade.supervisor.scheduler.advance(aid, manual=True)
    snapshot = facade.store.snapshot(aid)
    work = snapshot['work_packages'][0]
    with facade.store.sessions.transaction() as db:
        work.update(state='blocked', blocked_reason='Acceptance capability unavailable')
        facade.store.put(db, 'agent_work_packages', work)
    return work


def skip(facade, aid, work, **changes):
    body = dict(command_id='skip-work', expected_revision=facade.store.snapshot(aid)['revision'], **changes)
    return facade.dispatch('POST', [aid, 'work-packages', work['id'], 'skip'], {}, body), body


def test_skip_requests_plan_and_preserves_unfinished_acceptance(unified):
    service, facade, aid, _ = unified
    work = blocked_work(facade, aid)
    result, body = skip(facade, aid, work)
    assert result['state'] == 'skipped'
    assert facade.dispatch('POST', [aid, 'work-packages', work['id'], 'skip'], {}, body) == result
    snap = facade.store.snapshot(aid)
    assert snap['goals'][0]['state'] != 'completed'
    assert snap['objective_planning'][0]['revision_requested']
    inputs = []

    def replan(_, payload):
        inputs.append(deepcopy(payload))
        return proposal()

    service.agent_plan_provider = replan
    facade.supervisor.scheduler.advance(aid, manual=True)
    payload, = inputs
    carry = payload['answers'][-1]
    assert carry['type'] == 'skip_work'
    assert carry['acceptance'] == work['acceptance_criteria']
    assert carry['reason'] == work['blocked_reason']
    assert payload['required_verification'][0]['work_package_id'] == work['id']
    snap = facade.store.snapshot(aid)
    assert len(snap['plan_revisions']) == 2
    original = next(w for w in snap['work_packages'] if w['id'] == work['id'])
    assert original['state'] == 'skipped' and original['superseded_contract']
    assert any(w['state'] == 'pending' for w in snap['work_packages'])


@pytest.mark.parametrize('state', ['pending', 'running', 'succeeded', 'cancelled', 'skipped'])
def test_skip_rejects_nonblocked_work(unified, state):
    _, facade, aid, _ = unified
    work = blocked_work(facade, aid)
    with facade.store.sessions.transaction() as db:
        work['state'] = state
        facade.store.put(db, 'agent_work_packages', work)
    with pytest.raises(ServiceError, match='Only blocked'):
        skip(facade, aid, work)


def test_skip_rejects_stale_revision(unified):
    _, facade, aid, _ = unified
    work = blocked_work(facade, aid)
    with pytest.raises(ServiceError, match='Revision conflict'):
        facade.dispatch('POST', [aid, 'work-packages', work['id'], 'skip'], {},
                        dict(command_id='stale', expected_revision=0))


@pytest.mark.parametrize("has_run", [True, False])
def test_skip_stops_session_input_and_replans_without_accepting_it(unified, has_run):
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)['work_packages'][0]
    sid = work['session_id']
    if has_run:
        service.prepare_attempt(sid)
    with facade.store.sessions.transaction() as db:
        session = service.store._load(db, sid)
        session['task']['state'] = 'awaiting_input'
        if has_run:
            session['run']['state'] = 'suspended'
        session['input_request'] = dict(id='blocked-acceptance', state='pending', kind='clarification', question='Missing capability')
        service.store._save(db, session)
    work = facade.store.snapshot(aid)['work_packages'][0]
    assert work['state'] == ('blocked' if has_run else 'dispatched')
    skip(facade, aid, work)
    session = service.snapshot(sid)
    assert session['input_request']['state'] == 'cancelled'
    assert not session['run'] or session['run']['state'] == 'stopped'
    snap = facade.store.snapshot(aid)
    assert snap['work_packages'][0]['state'] == 'skipped'
    assert snap['goals'][0]['state'] != 'completed'
    facade.supervisor.scheduler.advance(aid, manual=True)
    assert len(facade.store.snapshot(aid)['plan_revisions']) == 2


def test_skip_rejects_running_session_even_with_stale_work_status(unified):
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)['work_packages'][0]
    with pytest.raises(ServiceError, match='Wait for execution'):
        skip(facade, aid, work)
