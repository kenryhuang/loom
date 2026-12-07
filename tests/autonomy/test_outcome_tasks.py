
from jsonschema import Draft202012Validator

from loom.autonomy.dispatch import task_payload
from loom.autonomy.plan_compiler import environments, schema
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
