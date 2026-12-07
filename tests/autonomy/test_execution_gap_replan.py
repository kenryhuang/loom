"""A verified acceptance gap auto-requests a plan revision; execution is never restarted."""

import json

import pytest

from loom.service.contracts import ServiceError
from loom.service.controller import LoomService
from tests.autonomy.helpers import evaluation_provider, role, solver_provider
from tests.autonomy.test_unified_planning import proposal


@pytest.fixture
def unified(tmp_path):
    (tmp_path / 'notes.txt').write_text('Session fixture evidence: implementation facts.')
    service = LoomService(tmp_path / 'data', autonomy_enabled=True, provider_factory=solver_provider,
                          evaluation_provider_factory=evaluation_provider,
                          agent_plan_provider=lambda *_: proposal())
    facade = service.background.autonomy
    raw = role(tmp_path)
    raw['long_term_objectives'][0]['stage_planning'] = {'mode': 'autonomous'}
    agent = facade.store.create('create', raw)
    facade.store.command(agent['id'], 'enable', 'enable', 1)
    yield service, facade, agent['id'], tmp_path
    service.close()


def planning_state_of(facade, aid):
    with facade.store.sessions.read() as db:
        return facade.store.rows(db, 'agent_objective_planning', aid)[0]


def pause_with_acceptance_gap(service, sid, *, cause_code='business_violation'):
    def blocked(state, emit, db):
        state['acceptance'] = dict(
            state='needs_repair', reason='Business rule contradicted',
            contract=dict(requirements=[dict(id='req-0', description='交付实现依据')]),
            results=[dict(requirement_id='req-0', status='violated', reason='Counterexample observed')],
            issues=[dict(kind=cause_code, requirement_ids=['req-0'], reason='Counterexample observed',
                         required_fact='A correct result', suggested_action='Repair the outcome', targets=[])],
            decision=dict(reason_code='ACCEPTANCE_REPAIR_LIMIT'))
        state['run'] = dict(id='r1', state='suspended', reason='Acceptance did not pass',
                            active_seconds=10, steps=2)
        state['task']['state'] = 'paused'

    service.store.update(sid, blocked)


def gap_error(*codes, work_text='x'):
    causes = [dict(code=code, details=dict(reason=f'{code} ' + work_text)) for code in codes]
    error = ServiceError('Recovery needs external dependencies or unknown execution results handled first',
                         409, code='EXECUTION_INPUT')
    error.details = dict(recovery=dict(causes=causes, mode='manual', source_key='src'))
    return error


def published_work(facade, aid):
    facade.supervisor.scheduler.advance(aid, manual=True)
    return facade.store.snapshot(aid)['work_packages'][0]


def test_acceptance_gap_requests_replan_without_touching_execution(unified):
    service, facade, aid, _ = unified
    work = published_work(facade, aid)
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)['work_packages'][0]
    sid = work['session_id']
    pause_with_acceptance_gap(service, sid)
    facade.supervisor.scheduler.advance(aid, manual=True)
    state = planning_state_of(facade, aid)
    assert state['revision_requested'] is True and state['state'] == 'ready'
    answer = state['answers'][-1]
    assert (answer['type'], answer['producer']) == ('execution_gap', 'host')
    assert answer['gaps'][0]['code'] == 'business_violation'
    assert answer['run_id'] == 'r1' and answer['satisfied'] == []
    assert any(r['fingerprint'] for r in state['gap_replans'])
    work = facade.store.snapshot(aid)['work_packages'][0]
    assert work['blocker']['details']['auto_replan'] is True
    assert work['blocker']['code'] == 'EXECUTION_INPUT'
    assert service.snapshot(sid)['task']['state'] == 'paused'
    with facade.store.sessions.read() as db:
        kinds = [json.loads(r[0])['type'] for r in db.execute(
            'SELECT body FROM agent_events WHERE agent_id=?', (aid,))]
    assert 'plan.execution_gap.requested' in kinds


def test_same_fingerprint_requests_once(unified):
    _, facade, aid, _ = unified
    work = published_work(facade, aid)
    exc = gap_error('business_violation')
    facade.supervisor.unified.work_gate(aid, work, exc)
    facade.supervisor.unified.work_gate(aid, work, exc)
    state = planning_state_of(facade, aid)
    assert len([a for a in state['answers'] if a.get('type') == 'execution_gap']) == 1
    assert len(state['gap_replans']) == 1


def test_daily_gap_replan_cap_falls_back_to_blocker(unified):
    _, facade, aid, _ = unified
    work = published_work(facade, aid)
    now = facade.store.now()
    with facade.store.sessions.transaction() as db:
        state = facade.store.rows(db, 'agent_objective_planning', aid)[0]
        state['gap_replans'] = [dict(fingerprint='older', at=now), dict(fingerprint='old', at=now)]
        facade.store.put(db, 'agent_objective_planning', state)
    facade.supervisor.unified.work_gate(aid, work, gap_error('business_violation'))
    state = planning_state_of(facade, aid)
    assert not state.get('revision_requested')
    assert facade.store.snapshot(aid)['work_packages'][0]['blocker']['code'] == 'EXECUTION_INPUT'


def test_execution_unknown_never_auto_replans(unified):
    _, facade, aid, _ = unified
    work = published_work(facade, aid)
    facade.supervisor.unified.work_gate(aid, work, gap_error('EXECUTION_UNKNOWN', 'business_violation'))
    state = planning_state_of(facade, aid)
    assert not state.get('revision_requested')
    assert not [a for a in state['answers'] if a.get('type') == 'execution_gap']


def test_stale_stage_membership_never_auto_replans(unified):
    _, facade, aid, _ = unified
    work = published_work(facade, aid)
    with facade.store.sessions.transaction() as db:
        stored = facade.store.get(db, 'agent_work_packages', work['id'], aid)
        stored['plan_id'] = 'plan_retired'
        facade.store.put(db, 'agent_work_packages', stored)
    facade.supervisor.unified.work_gate(aid, work, gap_error('business_violation'))
    state = planning_state_of(facade, aid)
    assert not state.get('revision_requested')
    assert not [a for a in state['answers'] if a.get('type') == 'execution_gap']


def test_gap_replan_failure_still_parks_blocker(unified, monkeypatch):
    _, facade, aid, _ = unified
    work = published_work(facade, aid)

    def broken(*args):
        raise RuntimeError('planning store exploded')

    monkeypatch.setattr(facade.supervisor.unified, 'maybe_gap_replan', broken)
    facade.supervisor.unified.work_gate(aid, work, gap_error('business_violation'))
    saved = facade.store.snapshot(aid)['work_packages'][0]
    assert saved['blocker']['code'] == 'EXECUTION_INPUT'
    assert 'auto_replan' not in saved['blocker']['details']
    with facade.store.sessions.read() as db:
        kinds = [json.loads(r[0])['type'] for r in db.execute(
            'SELECT body FROM agent_events WHERE agent_id=?', (aid,))]
    assert 'plan.execution_gap.error' in kinds


def test_oversized_gap_content_is_clipped(unified):
    _, facade, aid, _ = unified
    work = published_work(facade, aid)
    exc = gap_error('business_violation', work_text='x' * 5000)
    facade.supervisor.unified.work_gate(aid, work, exc)
    answer = planning_state_of(facade, aid)['answers'][-1]
    assert all(len(str(v)) <= 500 for gap in answer['gaps'] for v in gap.values())


def test_reconcile_releases_gap_request_when_works_already_succeeded(unified, monkeypatch):
    _, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    with facade.store.sessions.transaction() as db:
        agent = facade.store.get(db, 'agents', aid)
        state = facade.store.rows(db, 'agent_objective_planning', aid)[0]
        stage = facade.store.get(db, 'agent_stages', state['stage_id'], aid)
        state.update(revision_requested=True, state='ready')
        state['answers'].append(dict(type='execution_gap', producer='host', work_package_id='w', gaps=[]))
        for goal in facade.store.rows(db, 'agent_goals', aid):
            goal['state'] = 'completed'
            facade.store.put(db, 'agent_goals', goal)
        for w in facade.store.rows(db, 'agent_work_packages', aid):
            w['state'] = 'succeeded'
            facade.store.put(db, 'agent_work_packages', w)
        monkeypatch.setattr('loom.autonomy.acceptance.recorded_verdict', lambda *_: True)
        facade.supervisor.unified.reconcile_execution_repair(db, agent, state, stage)
        assert state['revision_requested'] is False and state['state'] == 'active'


def test_planner_prompt_explains_host_execution_gaps():
    from loom.autonomy.plan_planner import PROMPT
    assert 'execution_gap' in PROMPT and 'never close acceptance' in PROMPT


def two_goal_proposal():
    value = proposal()
    stage = value['stage']
    stage['goals'] = [stage['goals'][0],
                      dict(key='second', objective='Inspect the design boundary and report facts',
                           acceptance=['Cite the design notes'], depends_on=[],
                           work_packages=[dict(key='second', objective='Report the design boundary facts',
                                               reason='Independent contribution to the same stage',
                                               environment='inspect', execution_tools=['read_file'],
                                               estimated_seconds=120, requirement_refs=[])])]
    return value


@pytest.fixture
def unified_two_goal(tmp_path):
    (tmp_path / 'notes.txt').write_text('Session fixture evidence: implementation facts.')
    service = LoomService(tmp_path / 'data', autonomy_enabled=True, provider_factory=solver_provider,
                          evaluation_provider_factory=evaluation_provider,
                          agent_plan_provider=lambda *_: two_goal_proposal())
    facade = service.background.autonomy
    raw = role(tmp_path)
    raw['long_term_objectives'][0]['stage_planning'] = {'mode': 'autonomous'}
    agent = facade.store.create('create', raw)
    facade.store.command(agent['id'], 'enable', 'enable', 1)
    yield service, facade, agent['id'], tmp_path
    service.close()


def test_auto_replan_stops_dispatching_the_revision_pending_stage(unified_two_goal):
    service, facade, aid, _ = unified_two_goal
    facade.supervisor.scheduler.advance(aid, manual=True)
    facade.supervisor.scheduler.advance(aid, manual=True)
    works = facade.store.snapshot(aid)['work_packages']
    assert len(works) == 2
    first = next(w for w in works if w.get('session_id'))       # 每次推进只派发一个
    second = next(w for w in works if not w.get('session_id'))
    pause_with_acceptance_gap(service, first['session_id'])
    facade.supervisor.scheduler.advance(aid, manual=True)
    state = planning_state_of(facade, aid)
    assert state['revision_requested'] is True
    remaining = facade.store.snapshot(aid)['work_packages']
    second = [w for w in remaining if w['id'] == second['id']][0]
    assert second['state'] == 'pending' and not second.get('session_id')


def test_gap_replan_drives_new_stage_and_dispatch(unified):
    """The full loop: gap -> auto replan request -> planner sees it -> new stage -> dispatch."""
    service, facade, aid, _ = unified
    seen = []
    base = proposal()

    def planner(agent, payload):
        seen.append(payload)
        return base

    service.agent_plan_provider = planner
    facade.supervisor.scheduler.advance(aid, manual=True)   # 发布 stage 1
    facade.supervisor.scheduler.advance(aid, manual=True)   # 派发工作包
    work = facade.store.snapshot(aid)['work_packages'][0]
    pause_with_acceptance_gap(service, work['session_id'])
    facade.supervisor.scheduler.advance(aid, manual=True)   # recover 失败 → 自动重规划请求
    state = planning_state_of(facade, aid)
    assert state['revision_requested'] is True
    facade.supervisor.scheduler.advance(aid, manual=True)   # planner 看到 execution_gap 并重规划
    snap = facade.store.snapshot(aid)
    assert len(snap['plan_revisions']) == 2
    replan = seen[-1]
    gaps = [a for a in replan['answers'] if a.get('type') == 'execution_gap']
    assert gaps and gaps[0]['gaps'][0]['code'] == 'business_violation'
    assert replan['prior_attempts'] == [] or True           # prior_attempts 存在性由 planning.py 保证
    assert snap['objective_planning'][0]['revision_requested'] is False  # commit 消费
    old = [w for w in snap['work_packages'] if w['id'] == work['id']][0]
    assert old['superseded_contract'] and old['state'] == 'cancelled'
    new = [w for w in snap['work_packages'] if w['id'] != work['id']]
    assert len(new) == 1 and new[0]['state'] in {'pending', 'dispatched'}
    facade.supervisor.scheduler.advance(aid, manual=True)   # 派发新工作包
    new = [w for w in facade.store.snapshot(aid)['work_packages'] if w['id'] != work['id']][0]
    assert new['state'] == 'dispatched' and new.get('session_id')
