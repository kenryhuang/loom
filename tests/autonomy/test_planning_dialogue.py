import json

import pytest
from jsonschema import Draft202012Validator

from loom.autonomy import plan_planner
from loom.autonomy.plan_compiler import environments, schema
from loom.autonomy.stage_commands import command
from loom.core import ok
from loom.service.contracts import ServiceError
from tests.autonomy.test_planner import ReplyProvider, reply
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def provider_for(service, monkeypatch, values):
    provider = ReplyProvider([reply(json.dumps(v)) for v in values])
    service.agent_plan_provider = None
    service.config_path = 'fixture.yaml'
    monkeypatch.setattr(plan_planner, 'load_task_config', lambda _: ok(None))
    monkeypatch.setattr(plan_planner, '_create_provider', lambda *_a, **_k: ok(provider))
    return provider


def completed_stage(facade, aid):
    facade.supervisor.scheduler.advance(aid, manual=True)
    snap = facade.store.snapshot(aid)
    with facade.store.sessions.transaction() as db:
        for table, rows in [('agent_stages', snap['stages']), ('agent_goals', snap['goals'])]:
            for row in rows:
                facade.store.put(db, table, {**row, 'state': 'completed'})
    return snap


def test_repeated_direction_conflict_asks_then_resumes_without_changing_success(unified, monkeypatch):  # noqa: F811
    service, facade, aid, _ = unified
    before = completed_stage(facade, aid)
    next_plan = proposal()
    next_plan['stage'].update(delivery_key='new-capability', expected_outcome='Explain dependency ownership and missing interfaces')
    next_plan['stage']['goals'][0]['objective'] = 'Map dependencies and identify unowned interfaces'
    provider = provider_for(service, monkeypatch, [proposal(), proposal(), next_plan])
    facade.supervisor.unified.advance(aid, 'quality')
    snap = facade.store.snapshot(aid)
    state = snap['objective_planning'][0]
    assert len(provider.payloads) == 2
    assert state['state'] == 'awaiting_input' and not state.get('blocker')
    assert before['stages'][0]['expected_outcome'] in state['question']['text']
    assert len(state['question']['options']) == 3
    assert len(snap['plan_revisions']) == 1  # No rejected draft entered the queue.
    assert snap['objective_contracts'] == before['objective_contracts']
    for _ in range(2):
        facade.supervisor.unified.advance(aid, 'quality')
        facade.supervisor.scheduler.advance(aid, manual=True)
    assert len(provider.payloads) == 2
    body = dict(command_id='direction-answer', type='answer', expected_revision=state['revision'],
                question_id=state['question']['id'], question_revision=state['question']['revision'],
                answer='Focus on dependency ownership and missing interfaces next.')
    stale = dict(body, command_id='stale-answer', question_revision=state['question']['revision'] - 1)
    with pytest.raises(ServiceError, match='stale'):
        command(facade, aid, 'quality', stale)
    command(facade, aid, 'quality', body)
    facade.supervisor.unified.advance(aid, 'quality')
    after = facade.store.snapshot(aid)
    assert len(provider.payloads) == 3 and len(after['plan_revisions']) == 2
    assert provider.payloads[-1]['answers'][-1]['text'] == body['answer']
    assert after['objective_contracts'] == before['objective_contracts']
    assert after['objective_planning'][0]['state'] == 'active'
    with facade.store.sessions.read() as db:
        runs = facade.store.rows(db, 'agent_runs', aid)
    assert [r['outcome']['action'] for r in runs] == ['propose_stage', 'request_input', 'propose_stage']


def test_planner_can_choose_clarification_during_semantic_correction(unified, monkeypatch):  # noqa: F811
    service, facade, aid, _ = unified
    completed_stage(facade, aid)
    question = dict(action='request_input', source_refs=[], reason='The remaining product priority is unclear',
                    question='Prioritize faster loading or clearer selection feedback?', options=['Faster loading', 'Clearer selection feedback'])
    provider = provider_for(service, monkeypatch, [proposal(), question])
    facade.supervisor.unified.advance(aid, 'quality')
    state = facade.store.snapshot(aid)['objective_planning'][0]
    assert len(provider.payloads) == 2 and state['question']['text'] == question['question']
    assert state['state'] == 'awaiting_input'


def test_baseline_requirement_is_visible_before_model_generation(unified):  # noqa: F811
    service, facade, aid, _ = unified
    validator = Draft202012Validator(schema(environments(service, facade.store.snapshot(aid))))
    value = proposal()
    del value['baseline']
    assert any(e.validator == 'required' and 'baseline' in e.message for e in validator.iter_errors(value))
    assert not list(validator.iter_errors(dict(action='wait', reason='No new work', source_refs=[])))
    assert list(validator.iter_errors(dict(action='request_input', reason='A choice is needed', source_refs=[])))


def test_reference_errors_do_not_become_business_questions(unified, monkeypatch):  # noqa: F811
    service, facade, aid, _ = unified
    bad = proposal()
    bad['stage']['covers'] = [dict(criterion_id='invented', criterion_revision=1)]
    provider = provider_for(service, monkeypatch, [bad, bad])
    facade.supervisor.scheduler.advance(aid, manual=True)
    state = facade.store.snapshot(aid)['objective_planning'][0]
    assert len(provider.payloads) == 2
    assert state['state'] == 'waiting' and not state.get('question')
    assert not facade.store.snapshot(aid)['plan_revisions']


def test_compiler_bug_stops_without_paid_rewrites_or_user_questions(unified, monkeypatch):  # noqa: F811
    service, facade, aid, _ = unified
    provider = provider_for(service, monkeypatch, [proposal()])
    def broken(*_a, **_k):
        raise KeyError('internal-index')
    monkeypatch.setattr(plan_planner, 'compile_plan', broken)
    facade.supervisor.scheduler.advance(aid, manual=True)
    state = facade.store.snapshot(aid)['objective_planning'][0]
    assert len(provider.payloads) == 1 and not state.get('question')
    assert 'Internal plan compiler error' in state['reason']


def test_concurrent_pause_prevents_clarification_publication(unified):  # noqa: F811
    service, facade, aid, _ = unified
    completed_stage(facade, aid)
    def pause_and_repeat(*_):
        facade.store.command(aid, 'pause-during-question', 'pause', facade.store.snapshot(aid)['revision'])
        return proposal()
    service.agent_plan_provider = pause_and_repeat
    facade.supervisor.unified.advance(aid, 'quality')
    snap = facade.store.snapshot(aid)
    assert not snap['objective_planning'][0].get('question')
    assert len(snap['plan_revisions']) == 1
