from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator

from loom.autonomy.dispatch import task_payload
from loom.autonomy.plan_compiler import environments, schema
from loom.service.agent import success_metadata
from loom.tasks.request import TaskRequest
from loom.tasks.success_contract import DefinitionError, intent_record
from tests.autonomy.helpers import role
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def test_dispatch_description_never_flattens_checklists_or_history_into_the_task(tmp_path):
    work = dict(objective='Show session-derived learning recommendations in the result view',
                acceptance=['Read at least ten files', 'Do not modify files', 'Implement the component'],
                suggestions=['Run a fixed command three times'])
    agent = dict(role={**role(tmp_path), 'working_directory': str(tmp_path), 'model': None,
                       'knowledge_base_ids': [], 'external_tool_ids': [], 'task_spec': None})
    assert task_payload(agent, work)['objective'] == work['objective']


def test_planner_cannot_supply_a_work_acceptance_recipe(unified):  # noqa: F811
    service, facade, aid, _ = unified
    validator = Draft202012Validator(schema(environments(service, facade.store.snapshot(aid))))
    value = proposal()
    assert validator.is_valid(value)
    value['stage']['goals'][0]['work_packages'][0]['acceptance'] = ['Read four files, then run vitest']
    assert not validator.is_valid(value)


def test_compilation_keeps_task_outcome_separate_from_stage_and_goal_checklists(unified):  # noqa: F811
    service, facade, aid, _ = unified
    value = proposal()
    stage = value['stage']
    stage['scope'] = ['Read exactly ten files; implement a named view model']
    stage['acceptance'] = ['Report five headings']
    stage['goals'][0]['acceptance'] = ['Execute a fixed command twice']
    service.agent_plan_provider = lambda *_: value
    facade.supervisor.scheduler.advance(aid, manual=True)
    work, = facade.store.snapshot(aid)['work_packages']
    assert work['compiled_payload']['objective'] == value['stage']['goals'][0]['work_packages'][0]['objective']
    assert not work['acceptance_criteria']
    assert 'suggestions' not in work
    assert all(s['text'] not in stage['scope'] + stage['acceptance'] + stage['goals'][0]['acceptance']
               for s in work['intent']['sources'])


def test_generated_origin_without_original_intent_never_becomes_user_authority():
    state = dict(task_origin=dict(producer='agent_planner'), acceptance=None)
    metadata = success_metadata(state, fresh_turn=True)
    with pytest.raises(DefinitionError, match='original user intent'):
        intent_record(TaskRequest('Read 24 files and satisfy the entire history', metadata=metadata))


def test_restart_preserves_real_user_process_constraints_without_promoting_planner_text():
    original = intent_record(TaskRequest('Deliver useful learning recommendations',
                                        constraints=('Do not contact external services', 'Run the user-specified type check')))
    state = dict(task_origin=dict(producer='agent_planner', intent=deepcopy(original)), acceptance=None)
    request = TaskRequest('Read ten files and use a particular component architecture',
                          metadata=success_metadata(state, fresh_turn=True))
    assert intent_record(request) == original


def test_same_task_restart_keeps_later_authorized_intent_amendments(unified):  # noqa: F811
    from loom.tasks.workspace_probe import digest

    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    facade.supervisor.scheduler.advance(aid, manual=True)
    work, = facade.store.snapshot(aid)['work_packages']
    sid = work['session_id']
    service.submit(sid, dict(command_id='pause-amendment', type='pause', payload={}))
    facade.session_command(aid, sid, dict(command_id='take-amendment', type='takeover',
                                        expected_revision=facade.snapshot(aid)['revision']))
    amended = deepcopy(work['intent'])
    amended['sources'].append(dict(id='user:message:limit', kind='constraint', text='Do not change public interfaces'))
    amended['digest'] = digest({k: v for k, v in amended.items() if k != 'digest'})
    service.store.update(sid, lambda state, *_: state.update(acceptance=dict(intent=amended)))
    service.submit(sid, dict(command_id='restart-amendment', type='restart_task', payload={}))
    state = service.store.snapshot(sid)
    assert state['task_origin']['intent'] == amended
    assert success_metadata(state, fresh_turn=True)['success_intent'] == amended

