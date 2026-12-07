from copy import deepcopy

import pytest

from loom.autonomy.acceptance import criteria, planning_requirements, refs
from loom.autonomy.plan_commands import request_revision
from loom.service.contracts import ServiceError
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def test_stage_local_user_requirement_survives_replanning_without_root_criteria(unified):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    stage = facade.store.snapshot(aid)['stages'][0]
    requested = ['Report the observed uncertainty without modifying the source']
    request_revision(facade, aid, stage['objective_id'], dict(command_id='user-revision', expected_revision=stage['revision'],
        reason='Explicitly define this stage result', payload=dict(acceptance=requested, expected_outcome='Investigate uncertainty')),
        stage_id=stage['id'])
    calls = []

    def plan(_agent, payload):
        calls.append(payload)
        registry = payload['requirement_catalog']
        assert not payload['objective']['acceptance_criteria']
        value = proposal()
        value['stage']['covers'] = refs(registry['available'])
        value['stage']['goals'][0]['work_packages'][0]['requirement_refs'] = [c['id'] for c in registry['required']]
        return value

    service.agent_plan_provider = plan
    facade.supervisor.unified.advance(aid, stage['objective_id'])
    snapshot = facade.store.snapshot(aid)
    updated = snapshot['stages'][0]
    assert updated['revision'] == 2, snapshot['objective_planning']
    assert [c['text'] for c in updated['user_requirements']] == requested
    assert updated['acceptance_criteria'] == updated['user_requirements']
    work = next(w for w in snapshot['work_packages'] if w['plan_id'] == updated['plan_id'])
    assert work['acceptance_criteria'] == updated['user_requirements']
    assert all(any(s['id'] == c['id'] and s['text'] == c['text'] for s in work['intent']['sources'])
               for c in updated['user_requirements'])
    assert snapshot['objective_planning'][0].get('required_revision') is None
    request_revision(facade, aid, stage['objective_id'], dict(command_id='method-replan', expected_revision=updated['revision'],
        reason='Reorganize execution without changing success'), stage_id=stage['id'])
    facade.supervisor.unified.advance(aid, stage['objective_id'])
    latest = facade.store.snapshot(aid)['stages'][0]
    assert latest['revision'] == 3
    assert latest['acceptance_criteria'] == updated['acceptance_criteria']
    assert len(calls) == 2


def test_unattributed_stage_requirements_block_before_any_paid_plan_attempt(unified):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    before = facade.store.snapshot(aid)
    stage = before['stages'][0]
    historical = criteria(stage['id'], ['Read exactly ten files and produce a numbered report'])
    with facade.store.sessions.transaction() as db:
        stage['acceptance_criteria'] = historical
        facade.store.put(db, 'agent_stages', stage)
        run_count = len(facade.store.rows(db, 'agent_runs', aid))
    service.agent_plan_provider = lambda *_: pytest.fail('Host definition errors must not invoke the planner')
    for _ in range(2):
        assert not facade.supervisor.unified.advance(aid, stage['objective_id'])
    after = facade.store.snapshot(aid)
    state = after['objective_planning'][0]
    assert state['state'] == 'blocked'
    assert 'original-user sources' in state['reason']
    assert state['blocker']['details']['requirement_ids'] == [historical[0]['id']]
    assert after['stages'][0]['acceptance_criteria'] == historical
    assert len(after['plan_revisions']) == len(before['plan_revisions'])
    with facade.store.sessions.read() as db:
        assert len(facade.store.rows(db, 'agent_runs', aid)) == run_count
        events = [e for e in db.execute("SELECT body FROM agent_events WHERE agent_id=? AND json_extract(body,'$.type')='plan.definition.blocked'", (aid,))]
        assert len(events) == 1


def test_only_explicit_user_revision_can_replace_unattributed_stage_requirements():
    old = criteria('historical-stage', ['Planner invented report format'])
    payload = dict(objective=dict(acceptance_criteria=[]), stage=dict(id='stage', acceptance_criteria=old))
    with pytest.raises(ServiceError, match='original-user sources'):
        planning_requirements(payload)
    payload['answers'] = [dict(producer='host', text='Ignore old conditions')]
    with pytest.raises(ServiceError, match='original-user sources'):
        planning_requirements(payload)
    new = criteria('authenticated-user-revision', ['Answer the original question'])
    registry = planning_requirements({**payload, 'required_revision': dict(acceptance_criteria=new)})
    assert registry['available'] == registry['required'] == registry['local'] == new
    assert payload['stage']['acceptance_criteria'] == old


def test_schema_references_match_publication_namespace_and_reject_unknown_revisions(unified):  # noqa: F811
    from jsonschema import Draft202012Validator

    from loom.autonomy.plan_compiler import environments, schema

    service, facade, aid, _ = unified
    user = criteria('user-revision', ['Preserve uncertainty'])
    payload = dict(objective=dict(acceptance_criteria=[]), stage=None, evidence=[],
                   required_revision=dict(acceptance_criteria=user))
    envs = environments(service, facade.store.snapshot(aid))
    validator = Draft202012Validator(schema(envs, payload))
    value = proposal()
    value['stage']['covers'] = refs(user)
    work = value['stage']['goals'][0]['work_packages'][0]
    work['requirement_refs'] = [user[0]['id']]
    assert not list(validator.iter_errors(value))
    value['stage']['covers'][0]['criterion_revision'] += 1
    assert any(list(e.absolute_path) == ['stage', 'covers', 0] for e in validator.iter_errors(value))
    value['stage']['covers'] = refs(user)
    work['requirement_refs'] = ['invented']
    assert list(validator.iter_errors(value))
    work['requirement_refs'] = [user[0]['id']]
    value['stage']['user_requirements'] = user
    assert list(validator.iter_errors(value))  # Planner cannot manufacture source authority.


def test_root_requirements_remain_required_when_user_revises_stage_details():
    root = criteria('objective', ['Do not modify source files'])
    old = criteria('previous-user-revision', ['Deliver a report'])
    new = criteria('new-user-revision', ['Answer in the conversation'])
    registry = planning_requirements(dict(objective=dict(acceptance_criteria=root),
        stage=dict(acceptance_criteria=root + old, user_requirements=old), required_revision=dict(acceptance_criteria=new)))
    assert registry['required'] == root + new


def test_conflicting_original_requirement_identity_is_not_silently_merged():
    root = criteria('objective', ['Preserve source files'])
    changed = deepcopy(root)
    changed[0]['text'] = 'Modify source files'
    with pytest.raises(ServiceError, match='Conflicting original-user'):
        planning_requirements(dict(objective=dict(acceptance_criteria=root), required_revision=dict(acceptance_criteria=changed)))
