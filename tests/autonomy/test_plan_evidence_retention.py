"""Plan changes preserve original outcomes, not a planner's old test command."""

from copy import deepcopy

from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def test_generated_verification_is_not_a_published_business_contract(unified):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    snapshot = facade.store.snapshot(aid)
    work = snapshot['work_packages'][0]
    assert 'verification_plan' not in work
    assert work['intent']['authority'] == 'user'
    from loom.tasks.success_contract import validate_intent

    validate_intent(work['intent'])
    assert 'unit_id' not in str(work['intent'])
    assert work['acceptance_criteria'] == []  # Discovery is not a receipt for parent delivery.
    # Planner advice stays with the parent goal, outside the executable task contract.
    goal = next(g for g in snapshot['goals'] if g['id'] == work['goal_id'])
    assert goal['suggestions'] == ['Cite notes.txt']
    assert 'suggestions' not in work
    assert all(s['text'] not in goal['suggestions'] for s in work['intent']['sources'])


def test_unknown_parent_requirement_reference_rejected_before_publication(unified):  # noqa: F811
    service, facade, aid, _ = unified
    value = deepcopy(proposal())
    value['stage']['goals'][0]['work_packages'][0]['requirement_refs'] = ['planner-invented']
    service.agent_plan_provider = lambda *_: value
    facade.supervisor.scheduler.advance(aid, manual=True)
    assert not facade.store.snapshot(aid)['work_packages']
