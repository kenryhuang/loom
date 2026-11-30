from copy import deepcopy

import pytest

from loom.autonomy.plan_compiler import CompileError, environments, retains_evidence, validate_proposal
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def check(verifier, value, tools=()):
    return dict(id='evidence', description='Retain evidence', verifier=verifier, check=value,
                scope=[], required=True, required_tools=list(tools))


@pytest.mark.parametrize(('old', 'new', 'retained'), [
    (dict(min_calls=4, tool_id='read_file'), dict(min_calls=8, tool_id='read_file'), True),
    (dict(min_calls=12, tool_id='read_file'), dict(min_calls=8, tool_id='read_file'), False),
    (dict(tool_id='read_file'), dict(min_calls=1, tool_id='read_file'), True),
    (dict(tool_id='read_file'), dict(min_calls=12, tool_id='list_directory'), False),
])
def test_read_counts_can_only_strengthen(old, new, retained):
    assert retains_evidence(check('tool_call', old), check('tool_call', new)) is retained


@pytest.mark.parametrize(('new', 'retained'), [
    (dict(path='report.md', contains=['测试', 'SRC-BASELINE']), True),
    (dict(path='report.md', contains=['SRC-BASELINE']), False),
    (dict(path='other.md', contains=['测试']), False),
    (dict(path='report.md', contains=['测试'], nonempty=False), False),
])
def test_report_additional_sections_preserve_original_obligation(new, retained):
    old = check('artifact', dict(path='report.md', contains=['测试']), ['read_file'])
    assert retains_evidence(old, check('artifact', new, ['read_file'])) is retained
    assert not retains_evidence(old, check('artifact', new))


def test_baseline_comparison_cannot_replace_clean_tree_check():
    old = check('command', dict(tool_id='shell_execute', input=dict(command='git status --porcelain src/', cwd='.', timeout_seconds=60)))
    new = deepcopy(old)
    new['check']['input']['command'] = 'git status --porcelain src/ > now.txt && diff baseline.txt now.txt'
    assert retains_evidence(old, deepcopy(old))
    assert not retains_evidence(old, new)
    assert not retains_evidence(old, check('semantic', {}))


def test_revision_reports_all_missing_checks_with_original_contracts(unified):  # noqa: F811
    service, facade, aid, _ = unified
    captured = []
    service.agent_plan_provider = lambda agent, payload: (captured.append(payload) or proposal())
    facade.supervisor.scheduler.advance(aid, manual=True)
    payload = captured[0]
    command = check('command', dict(tool_id='shell_execute', input=dict(command='git status --porcelain src/')))
    command['id'] = 'v_src_untouched'
    report = check('artifact', dict(path='report.md', contains=['测试']))
    payload['required_verification'] = [dict(work_package_id='old-work', criterion=c) for c in (command, report)]
    envs = environments(service, facade.store.snapshot(aid))
    with pytest.raises(CompileError) as caught:
        validate_proposal(proposal(), payload, envs)
    issues = caught.value.details['issues']
    assert [i['required_criterion'] for i in issues] == [command, report]
    assert all(i['work_package_id'] == 'old-work' and 'request_input' in i['message'] for i in issues)
    corrected = proposal()
    criteria = corrected['stage']['goals'][0]['work_packages'][0]['verification']['criteria']
    payload['required_verification'] = [dict(work_package_id='old-work', criterion=deepcopy(criteria[0]))]
    criteria[0]['check']['min_calls'] = 8
    validate_proposal(corrected, payload, envs)


def test_command_revision_can_add_baseline_check_but_must_keep_original(unified):  # noqa: F811
    service, facade, aid, _ = unified
    captured = []
    service.agent_plan_provider = lambda agent, payload: (captured.append(payload) or proposal())
    facade.supervisor.scheduler.advance(aid, manual=True)
    payload = captured[0]
    envs = environments(service, facade.store.snapshot(aid))
    old = check('command', dict(tool_id='shell_execute', input=dict(command='git status --porcelain src/', cwd='.', timeout_seconds=60)),
                ['shell_execute'])
    old['id'] = 'v_src_untouched'
    payload['required_verification'] = [dict(work_package_id='old-work', criterion=old)]
    value = proposal()
    work = value['stage']['goals'][0]['work_packages'][0]
    work['environment'] = 'workspace'
    alternative = deepcopy(old)
    alternative['id'] = 'v_src_baseline_equal'
    alternative['check']['input']['command'] = 'git status --porcelain src/ > now.txt && diff baseline.txt now.txt'
    work['verification']['criteria'].append(alternative)
    with pytest.raises(CompileError, match='different command'):
        validate_proposal(value, payload, envs)
    # The repair can add checks without silently dropping the committed one.
    work['verification']['criteria'].append(deepcopy(old))
    validate_proposal(value, payload, envs)
