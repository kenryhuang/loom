import {element, renderMarkdown} from '../markdown.mjs';
import {panel, badge, number, disclosure} from './dashboard.mjs';

const terminal = new Set(['completed','cancelled','superseded']);
const states = {active:'In progress',ready:'Ready to plan',planning:'Planning',reviewing:'In acceptance review',completed:'Delivered',pending:'Pending',running:'Running',dispatched:'Dispatched',succeeded:'Accepted',failed:'Failed',blocked:'Needs attention',
  waiting:'Waiting for the next check',awaiting_input:'Waiting for an answer',deferred:'Deferred',paused:'Paused',cancelled:'Cancelled',superseded:'Superseded',queued:'Queued'};
const name = state => states[state] || state || 'Ready to plan';
const button = (title,action,cls='quiet') => {const b=element('button',cls,title);b.type='button';b.addEventListener('click',action);return b;};
const lines = value => String(value || '').split('\n').map(x=>x.trim()).filter(Boolean);
function field(form,key,title,value='') {
  const label=element('label','agent-field',title),input=element('textarea');input.name=key;input.rows=3;input.value=value;
  label.append(input);form.append(label);return input;
}
const time = (value,timezone) => value && Number.isFinite(new Date(value).getTime())
  ? new Date(value).toLocaleString(undefined,{hour12:false,...(timezone?{timeZone:timezone,timeZoneName:'short'}:{})}) : '';
const waitingBudget = state => ['waiting','deferred'].includes(state?.state) &&
  (state.blocker?.recovery==='wait_budget' || state.blocker?.code==='PLANNING_BUDGET' && state.blocker.recovery!=='adjust_budget');
function budgetReason(state) {
  const daily=state.blocker?.details?.scopes?.find(s=>s.scope==='daily');
  return daily && [daily.used,daily.limit,daily.remaining,daily.requested].every(Number.isFinite)
    ? `${number(daily.used)} / ${number(daily.limit)} tokens used today; ${number(daily.remaining)} remaining. The next planning request must reserve ${number(daily.requested)} tokens.`
    : state.reason || 'Waiting for the daily budget to become available.';
}

export function editableStage(d,stage) {
  return !!stage && !terminal.has(stage.state) &&
    (d.objective_planning || []).some(s=>s.objective_id===stage.objective_id && s.stage_id===stage.id) &&
    d.role.long_term_objectives.some(o=>o.id===stage.objective_id);
}

export function roadmapDisclosure(view,root,d,key,title,open=false) {
  const node=disclosure(root,title),identity=JSON.stringify([d.id,key]);
  node.open=view.stageExpansionStates.get(identity) ?? open;
  node.addEventListener('toggle',()=>{if(node.isConnected)view.stageExpansionStates.set(identity,node.open);});
  return node;
}
function section(root,title,text) {
  const box=element('section','agent-roadmap-section');box.append(element('h5','',title));
  if(text) box.append(element('p','',text));root.append(box);return box;
}
function planningStatus(run,state) {
  if(run?.state==='planning') {
    const event=(run.events || []).filter(e=>e.type?.includes('.protocol.')).at(-1);
    const phase=event?.type.split('.').at(-1);
    const validation={proposed:'Validating draft',completed:'Validation passed · preparing publication',
      rejected:'Draft rejected',retrying:'Retrying with corrections',fallback:'Retrying model request',exhausted:'Correction attempts exhausted'};
    if(validation[phase] && (!run.stream || (event.attempt || 0)>=(run.stream.attempt || 0)))return validation[phase];
    return {requesting:'Waiting for first output',streaming:'Receiving planning draft',
      received:'Validating draft',failed:'Model request failed'}[run.stream?.state] || 'Preparing plan · waiting for model';
  }
  if(state?.revision_requested && state.state==='ready')return 'Replan queued';
  if(waitingBudget(state))return 'Waiting for daily budget';
  if(['paused','blocked','awaiting_input','deferred'].includes(state?.state))return name(state.state);
  if(run?.state==='failed')return 'Planning failed';
  if(run?.state==='superseded')return 'Inputs changed · waiting for replanning';
  if(run?.state==='committed')return {wait:'Waiting for the next check',request_input:'Waiting for an answer',
    complete_objective:'Objective completed',review_stage:'Stage review completed'}[run.outcome?.action]
    || (run.outcome ? 'Plan published' : 'Planning completed');
  if(state?.state==='waiting')return 'Waiting for the next check';
  return 'No active planning';
}
const phaseNames={stage_running:'Stage running',stage_review:'Stage review',plan_next_stage:'Plan next stage'};
function nextStageHold(phase,state,active) {
  if(phase!=='plan_next_stage' || active)return null;
  if(state?.state==='awaiting_input')return 'Waiting for your answer';
  if(state?.state==='waiting' && state.next_review_at && !state.blocker)return 'Waiting for scheduled review';
  return null;
}
function runPhase(run) {
  return run?.phase || (run?.kind==='stage_review' || run?.outcome?.action==='review_stage' ? 'stage_review'
    : run?.kind==='work_plan' ? 'stage_running' : 'plan_next_stage');
}
function deliveryPhase(d,state,current,runs) {
  const active=runs.find(run=>run.is_current ?? run.state==='planning');
  if(active?.kind==='work_plan' && !current)return 'stage_running';
  if(!current && runs[0]?.kind==='work_plan')return 'stage_running';
  if(active && active.kind!=='work_plan')return active.phase || (active.kind==='stage_review' ? 'stage_review'
    : current && !terminal.has(current.state) && !state?.revision_requested ? 'stage_review' : 'plan_next_stage');
  if(state?.revision_requested)return 'plan_next_stage';
  if(current && !terminal.has(current.state)) {
    const ids=current.goal_ids || [];
    const delivered=ids.length>0 && ids.every(id=>(d.goals || []).some(g=>g.id===id && g.state==='completed'));
    if(current.state==='reviewing' || delivered)return 'stage_review';
    return 'stage_running';
  }
  return 'plan_next_stage';
}
export function planningActivity(root,d,objective,state,view,phase,historicalStage=null) {
  const history=historicalStage && view.stagePlanningHistory.get(JSON.stringify([d.id,historicalStage.id,historicalStage.revision]));
  const runs=historicalStage ? history?.runs || [] : (d.planning_activity || []).filter(run=>run.objective_id===objective.id);
  const active=!historicalStage && runs.find(run=>run.is_current ?? run.state==='planning');
  // A plan that produced the current stage is history, not its successor plan.
  const latest=historicalStage ? null : phase==='stage_running' ? active : active || runs.find(run=>runPhase(run)===phase
    && (!run.stage_id || run.stage_id===state?.stage_id)
    && !(phase==='plan_next_stage' && run.outcome?.stage_id && run.outcome.stage_id===state?.stage_id
      && ['propose_stage','revise_stage'].includes(run.outcome.action)));
  const hold=historicalStage?null:nextStageHold(phase,state,active);
  const box=roadmapDisclosure(view,root,d,`planning-activity:${objective.id}:${historicalStage?.id || phase}`,historicalStage?`Planning · ${historicalStage.title}`:phase==='stage_running'?'Planning':hold || `Planning · ${phaseNames[phase]}`,!!historicalStage || phase!=='stage_running' || state?.state==='awaiting_input');
  box.classList.add('agent-plan-activity','dashboard-wide');box.dataset.planningObjective=objective.id;box.dataset.planningPhase=phase;
  const summary=box.querySelector('summary');
  let statusText=planningStatus(latest,state);
  if(historicalStage)statusText='Stage planning history';
  else if(phase==='stage_running')statusText='Stage running';
  else if(!active && latest?.state==='planning')statusText='No active planning · unfinished record';
  else if(!latest && statusText==='No active planning')statusText=`${phaseNames[phase]} queued`;
  const status=element('span','agent-plan-status',statusText);
  status.setAttribute('role','status');
  if(!hold)summary.append(status);
  if(d.role.long_term_objectives.length>1)summary.append(element('span','agent-plan-objective',objective.desired_outcome));
  if(historicalStage)box.dataset.planningStage=historicalStage.id;
  else {
    box.append(element('h4','',hold || phaseNames[phase]));
    if(hold && state.state==='waiting')box.append(element('p','agent-plan-next-check',`Next check: ${time(state.next_review_at,d.role.timezone)}`));
    answerControls(box,d,objective,state,view);
  }
  if(historicalStage && (!history || history.loading || history.error)) {
    box.append(element('p','muted',history?.error || 'Loading stage planning history…'));
    if(history?.error)box.append(button('Retry loading history',()=>view.loadStagePlanning(d,historicalStage,{retry:true})));
    manageControls(box,d,objective,state,view);return;
  }
  if(!runs.length) {
    box.append(element('p','empty-state',historicalStage ? 'No planning records are linked to this stage.' : d.planning_activity
      ? 'No planning attempts recorded yet.' : 'Planning activity is not available from the running service yet.'));
    manageControls(box,d,objective,state,view);
    return;
  }
  const waiting=latest?.state==='committed' && latest.outcome?.action==='wait';
  const explanation=historicalStage ? 'Planning records for this stage, newest first.' : active ? `${phaseNames[phase]} is processing. Updates automatically.`
    : waiting ? `${phaseNames[phase]} completed with a decision to wait. No new stage was published.`
    : latest ? 'This planning run has finished. Its process and result are shown below.'
    : phase==='stage_running' ? 'Select a completed stage to inspect its planning history.'
    : `${phaseNames[phase]} has no current run. Select a completed stage to inspect its planning history.`;
  box.append(element('p','agent-plan-explanation muted small',explanation));
  if(waiting && !hold && (state?.next_review_at || latest.outcome.next_review_at))
    box.append(element('p','agent-plan-next-check',`Next check: ${time(state?.next_review_at || latest.outcome.next_review_at,d.role.timezone)}`));
  const labels={requesting:'Waiting for the planning model',proposed:'Response received · validating the plan',
    rejected:'Response rejected',retrying:'Retrying with correction feedback',fallback:'Retrying with a compatible response format',
    completed:'Plan validation passed',exhausted:'Correction attempts exhausted',clarification:'Waiting for a direction decision'};
  const rejectionKinds={invalid_json:'JSON syntax',invalid_schema:'Response format',plan_schema:'Response format',
    plan_reference:'Requirement or evidence reference',plan_contract:'Plan contract',plan_direction:'Business direction'};
  const outcomes={planning:'Unfinished record',committed:'Decision recorded',failed:'Planning failed',superseded:'Inputs changed · attempt superseded'};
  const title=run=>run.kind==='work_plan'?'Work package planning':phaseNames[run===active?phase:runPhase(run)];
  const scope=run=>{
    const goal=(d.goals || []).find(g=>g.id===run.goal_id);
    const sid=run.outcome?.stage_id || run.stage_id || goal?.stage_id;
    const stage=(d.stages || []).find(s=>s.id===sid);
    return [sid?`Stage: ${stage?.title || sid}`:'',run.goal_id?`Goal: ${goal?.objective || run.goal_id}`:''].filter(Boolean).join(' · ') || 'Objective-level planning';
  };
  const renderRun=(parent,run,position)=>{
    const record=element('section','agent-plan-attempt');record.dataset.planningRun=run.id;
    const heading=element('div','agent-roadmap-detail-heading');
    heading.append(element('strong','',`${position} · ${title(run)}`),badge(run===active?'In progress':outcomes[run.state] || run.state,run.state));
    record.append(heading,element('p','agent-plan-scope',scope(run)),element('p','muted small',`Started ${time(run.created_at,d.role.timezone) || 'time unavailable'}`));
    if(run.kind==='work_plan')record.append(element('p','muted small','Each run plans one goal. Runs for different goals are separate; retries within a run appear as numbered attempts below.'));
    record.append(element('h5','','Process'));
    const list=element('ol','agent-plan-events');list.setAttribute('aria-label','Planning events');
    const seen=new Set();
    const add=(at,text)=>{
      const row=element('li'),stamp=element('time','muted small',time(at,d.role.timezone));
      if(at)stamp.dateTime=at;row.append(stamp,element('span','',text));list.append(row);
    };
    add(run.created_at,'Planning started');
    for(const event of run.events || []) {
      const phase=event.type?.split('.').at(-1);
      const text=event.type?.includes('.protocol.') ? labels[phase]
        : ['plan.finished','stage.planning.finished','planning.finished'].includes(event.type) ? outcomes[run.state] || 'Planning finished'
        : ['plan.rejected','stage.planning.failed'].includes(event.type) ? 'Planning failed' : null;
      const key=`${event.attempt || 0}:${text}`;
      if(text && !seen.has(key)){
        const diagnosis=phase==='rejected'?` · ${rejectionKinds[event.code] || event.code || 'Validation'}${event.message?`: ${event.message.slice(0,300)}`:''}`:'';
        add(event.at,`${event.attempt?`Attempt ${event.attempt} · `:''}${text}${diagnosis}`);seen.add(key);
      }
    }
    if(run===active)add(run.stream?.updated_at,planningStatus(run));
    record.append(list);
    if(run.stream && run===active) {
      const stream=run.stream,characters=Object.values(stream.channels || {}).reduce((sum,value)=>sum+(value.characters || 0),0);
      record.append(element('p','muted small',`Attempt ${stream.attempt || 1} · ${stream.model || 'Planning model'} · ${number(characters)} characters · Updated ${time(stream.updated_at,d.role.timezone) || 'time unavailable'}`));
    }
    const publication=element('section','agent-plan-publication');publication.append(element('h5','','Result'));
    if(run.state==='committed' && run.outcome) {
      const outcome=run.outcome;
      const action={wait:'Waiting for the next check',request_input:'Waiting for an answer',complete_objective:'Objective completed',review_stage:'Stage review recorded'}[outcome.action];
      publication.append(element('strong','',action || 'Plan published'));
      if(['propose_stage','work_plan'].includes(outcome.action) && outcome.goal_count!=null)publication.append(element('p','',`${number(outcome.goal_count)} goals · ${number(outcome.work_package_count || 0)} work packages published`));
      if(outcome.reason)publication.append(renderMarkdown(outcome.reason));
      if(outcome.work_package_count>0)publication.append(element('p','muted','Work packages have entered the dispatch queue; execution starts when dependencies and resources allow.'));
      else if(outcome.goal_count>0)publication.append(element('p','muted','Ready goals will be planned into work packages on a subsequent scheduling pass.'));
      const works=(d.work_packages || []).filter(w=>w.agent_run_id===run.id || (run.work_package_ids || []).includes(w.id)).sort((a,b)=>(a.order || 0)-(b.order || 0));
      if(works.length) {
        publication.append(element('p','muted small','Published work packages · current execution status'));
        const tasks=element('ol','agent-plan-tasks');
        for(const work of works){
          const item=element('li'),body=element('div');body.append(renderMarkdown(work.objective));
          const goal=(d.goals || []).find(g=>g.id===work.goal_id);
          if(goal)body.append(element('p','muted small',`Goal: ${goal.objective}`));
          item.append(body,badge(name(work.state),work.state));
          if(work.session_id){const link=element('a','','Open Session');link.href=`#/sessions/${encodeURIComponent(work.session_id)}`;item.append(link);}
          tasks.append(item);
        }
        publication.append(tasks);
      }
      if(outcome.next_review_at && !(waiting && run===latest))publication.append(element('p','muted',`Next check: ${time(outcome.next_review_at,d.role.timezone)}`));
    } else {
      publication.append(element('p','',run===active?'No published result yet.':run.state==='committed'?'Planning completed; no result summary was recorded.':run.state==='failed'?'Planning failed; no plan published.':run.state==='superseded'?'Inputs changed; this attempt was not published.':'This record is unfinished and is not the current planning run.'));
      if(run.reason && run!==active)publication.append(renderMarkdown(run.reason));
    }
    record.append(publication);
    const raw=roadmapDisclosure(view,record,d,`planning-raw:${run.id}`,'Raw output & event details');raw.classList.add('agent-plan-stream');
    raw.append(element('p','muted small',`Run ${run.id}`));
    raw.append(element('p','muted small','Draft output is provisional. Goals and work packages are published only after validation and input checks.'));
    if(run.stream) {
      if(!run.stream.streaming)raw.append(element('p','muted','This provider returns the draft when its response is complete.'));
      for(const [channel,value] of Object.entries(run.stream.channels || {})) {
        raw.append(element('p','muted small',`${channel} · ${number(value.characters)} characters${value.truncated?' · showing the latest 6,000 characters':''}`),element('pre','',value.text || ''));
      }
      if(run.stream.error)raw.append(element('p','',run.stream.error));
    }
    raw.append(element('pre','',JSON.stringify(run.events || [],null,2)));
    parent.append(record);
  };
  if(latest)renderRun(box,latest,active?'Current run':'Latest record');
  else if(!historicalStage && !hold && phase!=='stage_running')box.append(element('p','muted',`${phaseNames[phase]} is queued. No published result yet.`));
  if(historicalStage)for(const run of runs) {
    const item=roadmapDisclosure(view,box,d,`planning-run:${run.id}`,`${title(run)} · ${outcomes[run.state] || run.state} · ${time(run.created_at,d.role.timezone)}`);
    renderRun(item,run,'Historical run');
  }
  manageControls(box,d,objective,state,view);
}
function goalIds(stage,d) {
  return [...new Set([...(stage.goal_ids || []),...d.goals.filter(g=>g.stage_id===stage.id).map(g=>g.id)])];
}
function stageGoals(root,stage,d,view) {
  const current=stage.goal_ids || [],old=[];let n=0;
  for(const id of goalIds(stage,d)) {
    const goal=d.goals.find(g=>g.id===id);
    if(!goal) {root.append(element('p','muted',`Goal details unavailable: ${id}`));continue;}
    if(!current.includes(id)) {old.push(goal);continue;}
    view.renderGoal(root,d,goal,`G${++n}`);
  }
  if(!goalIds(stage,d).length) root.append(element('p','muted','No stage goals generated yet.'));
  if(old.length) {
    const history=roadmapDisclosure(view,root,d,`attempts:${stage.id}`,`Historical attempts · ${old.length}`);
    for(const goal of old) view.renderGoal(history,d,goal);
  }
}
function stageDetail(root,stage,d,view,isCurrent) {
  root.dataset.stageId=stage.id;
  const heading=element('div','agent-roadmap-detail-heading');
  heading.append(element('h4','',`${isCurrent?(terminal.has(stage.state)?'Latest stage':'Current stage'):'Historical stage'}: ${stage.title}`),badge(name(stage.state),stage.state));root.append(heading);
  if(stage.expected_outcome) root.append(element('p','agent-roadmap-outcome',stage.expected_outcome));
  const goalSet=new Set(stage.goal_ids || []),works=d.work_packages.filter(w=>goalSet.has(w.goal_id));
  const done=d.goals.filter(g=>goalSet.has(g.id)&&g.state==='completed').length,succeeded=works.filter(w=>w.state==='succeeded').length;
  const progress=element('div','agent-roadmap-progress');
  for(const [label,value,total] of [['Goals accepted',done,goalSet.size],['Work packages accepted',succeeded,works.length]]) {
    const row=element('div','agent-roadmap-progress-row'),bar=element('progress');
    bar.max=Math.max(total,1);bar.value=value;bar.setAttribute('aria-label',`${label} ${value} / ${total}`);
    row.append(element('span','agent-roadmap-progress-label',label),bar,element('span','agent-roadmap-progress-count',`${value} / ${total}`));
    progress.append(row);
  }
  root.append(progress);
  const issues=(d.selection || []).filter(s=>goalSet.has(s.goal_id)&&s.eligible===false && !['DEPENDENCY_WAIT'].includes(s.blocker?.code) && !d.goals.some(g=>g.id===s.goal_id&&terminal.has(g.state)));
  const changed=d.goals.some(g=>goalSet.has(g.id)&&g.source_changed&&!terminal.has(g.state));
  const reasons=[...new Set(issues.map(s=>s.blocker?.code==='SOURCE_UNAVAILABLE'?'Required sources are stale or unrefreshed; work packages are not dispatched yet.':s.reason).filter(Boolean))];
  if(changed) reasons.unshift('A source changed after planning; waiting for the review stage.');
  if(reasons.length && !terminal.has(stage.state)) root.append(element('p','notice',`Current blockers: ${reasons.join('; ')}`));
  const goals=section(root,'Stage goals');stageGoals(goals,stage,d,view);
  const contract=roadmapDisclosure(view,root,d,`contract:${stage.id}`,'Delivery scope & acceptance');
  contract.classList.add('agent-roadmap-block');
  if(stage.expected_contribution) section(contract,'Contribution to the long-term objective',stage.expected_contribution);
  for(const [title,key] of [['Acceptance criteria','acceptance'],['Scope','scope'],['Not included for now','non_goals'],['Assumptions','assumptions'],['Stop conditions','stop_conditions']])
    if(stage[key]?.length) view.showRows(section(contract,title),stage[key]);
  if(stage.estimated_cost) contract.append(element('p','muted',`Estimated cost: ${stage.estimated_cost}`));
  contract.append(element('code','agent-roadmap-id',stage.id));
  const review=(d.stage_reviews || []).find(r=>r.id===stage.review_id);
  if(review) {
    const box=roadmapDisclosure(view,root,d,`review:${stage.id}`,'Acceptance review');
    box.classList.add('agent-roadmap-block');
    box.append(element('p','',review.decision?.reason || 'Review recorded'));
    const gaps=(review.learning || []).filter(c=>c.state!=='completed'||c.coverage!=='full');
    if(gaps.length) box.append(element('p','notice',`Learning has ${gaps.length} gap(s); business acceptance and learning state are tracked separately.`));
  }
  if(isCurrent && !terminal.has(stage.state)) {
    const management=roadmapDisclosure(view,root,d,`manage:${stage.id}`,'Adjust stage');
    management.classList.add('agent-roadmap-block');
    const form=element('form','agent-form');field(form,'reason','Reason for the adjustment');
    const action=(type,payload)=>view.act(()=>view.api.post(d.id,`stages/${encodeURIComponent(stage.id)}/commands`,
      {command_id:crypto.randomUUID(),expected_revision:stage.revision,type,reason:form.elements.reason.value,...(payload?{payload}:{})}));
    field(form,'outcome','Revised deliverable',stage.expected_outcome || '');field(form,'criteria','Revised acceptance criteria',(stage.acceptance || []).join('\n'));
    form.append(button('Save revision & replan',()=>action('revise',{expected_outcome:form.elements.outcome.value,acceptance:lines(form.elements.criteria.value)})));
    const actions=element('div','actions');actions.append(button('Skip stage',()=>action('skip')),button('Cancel stage',()=>action('cancel')));form.append(actions);management.append(form);
  }
  if(editableStage(d,stage)) {
    const add=roadmapDisclosure(view,root,d,`add-goal:${stage.id}`,'Add a stage goal manually');
    add.classList.add('agent-roadmap-block');
    const form=element('form','agent-form');form.dataset.stageGoalForm=stage.id;
    field(form,'objective','Deliverable for this round').required=true;
    field(form,'acceptance','Acceptance criteria (one per line)').required=true;
    form.append(element('p','muted','New goals run after the stage\'s existing goals and are checked against the overall stage acceptance criteria.'));
    const submit=element('button','primary','Add to current stage');submit.type='submit';form.append(submit);
    form.addEventListener('submit',event=>{event.preventDefault();view.act(async()=>{
      await view.api.post(d.id,`stages/${encodeURIComponent(stage.id)}/goals`,{command_id:crypto.randomUUID(),expected_revision:stage.revision,
        goal:{objective:form.elements.objective.value,acceptance:lines(form.elements.acceptance.value)}});
      form.reset();document.activeElement?.blur();
    });});add.append(form);
  }
}
const planningSend=(view,d,objective,state)=>(type,extra={})=>view.act(()=>view.api.post(d.id,`objectives/${encodeURIComponent(objective.id)}/planning/commands`,
  {command_id:crypto.randomUUID(),expected_revision:state.revision,type,...extra}));
function answerControls(root,d,objective,state,view) {
  if(!state || state.state!=='awaiting_input' || !state.question) return;
  const send=planningSend(view,d,objective,state);
  const box=section(root,'Your answer is needed to proceed'),form=element('form','agent-form');box.classList.add('notice');
  form.append(element('p','',state.question.text));view.showRows(form,state.question.options || []);field(form,'answer','Your answer');
  form.append(button('Submit stage answer',()=>send('answer',{question_id:state.question.id,question_revision:state.question.revision,answer:form.elements.answer.value})));box.append(form);
}
function manageControls(root,d,objective,state,view) {
  if(!state) return;
  const send=planningSend(view,d,objective,state);
  const manage=roadmapDisclosure(view,root,d,`planning:${objective.id}`,'Adjust route & progress settings');
  manage.append(button(state.manual_pause?'Resume stage progress':'Pause stage progress',()=>send(state.manual_pause?'resume':'pause')));
  const form=element('form','agent-form');field(form,'reason','What new information or changed conditions are there');
  form.append(button('Replan with the new information',()=>send('replan',{reason:form.elements.reason.value})));manage.append(form);
  const usage=d.objective_budget?.objectives?.find(b=>b.objective_id===objective.id);
  if(usage) manage.append(element('p','muted',`Total tokens: ${number(usage.actual_tokens)} · reserved or unknown: ${number(usage.reserved_or_unknown)} · no cumulative cap · calls: ${number(usage.calls)}`));
  if(d.objective_budget?.unattributed_historical_calls) manage.append(element('p','muted',`Another ${d.objective_budget.unattributed_historical_calls} historical calls cannot be attributed to a specific long-term objective; their usage is not zero.`));
  if(state.next_review_at && !waitingBudget(state)) manage.append(element('p','muted',`Next review: ${time(state.next_review_at)}`));
}

export function renderRoadmaps(root,d,view) {
  for(const [index,objective] of d.role.long_term_objectives.entries()) {
    const key=JSON.stringify([d.id,objective.id ?? index]),state=(d.objective_planning || []).find(s=>s.objective_id===objective.id);
    const stages=(d.stages || []).filter(s=>s.objective_id===objective.id);
    const current=stages.find(s=>s.id===state?.stage_id) || stages.at(-1);
    const roadmap=(d.roadmaps || []).find(r=>r.id===state?.roadmap_id);
    const enabled=objective.stage_planning?.mode==='autonomous';
    const budgetWaiting=waitingBudget(state);
    const statusName=budgetWaiting ? 'Waiting for daily budget'
      : d.planning_engine===2 && state?.state==='waiting' && ['MODEL_PROTOCOL','CONTRACT_INVALID'].includes(state.blocker?.code)
      ? 'Planning needs correction' : name(state?.state);
    const runs=(d.planning_activity || []).filter(run=>run.objective_id===objective.id);
    const phase=deliveryPhase(d,state,current,runs);
    const hold=nextStageHold(phase,state,runs.some(run=>run.is_current ?? run.state==='planning'));
    const block=panel(root,'Delivery roadmap',true);block.classList.add('agent-roadmap');block.dataset.objectiveId=objective.id || '';
    block.dataset.deliveryPhase=phase;
    const header=block.querySelector('header');if(!hold)header.append(badge(phaseNames[phase],phase));header.append(badge(enabled?statusName:'Auto-progress not enabled',state?.state));
    if(roadmap?.revision || roadmap?.created_at) header.append(element('small','muted',`${roadmap.revision?'route v'+roadmap.revision:''}${roadmap.created_at?' · '+time(roadmap.created_at):''}`));
    block.append(element('h4','agent-roadmap-vision',objective.desired_outcome));
    if(roadmap?.baseline) block.append(element('p','agent-roadmap-baseline',`Current baseline · ${roadmap.baseline}`));
    if(!enabled) {
      block.append(element('p','muted',d.planning_engine===2
        ? 'Autonomous progression is off. Scheduled responsibilities and explicit triggers can still publish complete stages; each plan includes its goals, work packages and verification checks.'
        : 'Automatic stage planning is off. Once enabled, it verifies the current state and generates stage goals within the existing scope and budget, then splits them into execution.'));
      block.append(element('p','muted','Long-term objectives have no cumulative token cap; all tasks share the Agent\'s daily total.'));
      if(objective.id) block.append(button('Enable stage planning for this objective',()=>view.act(()=>view.api.post(d.id,`objectives/${encodeURIComponent(objective.id)}/planning/commands`,
        {command_id:crypto.randomUUID(),expected_revision:d.revision,type:'enable'}))));
    }
    if(state && ['blocked','awaiting_input','deferred','paused','waiting'].includes(state.state))
      block.append(element('p','notice',`${statusName}: ${budgetWaiting?budgetReason(state):state.reason || 'Waiting for the next planning update'}`));
    if(budgetWaiting && state.next_review_at)
      block.append(element('p','muted',`Automatic budget check after ${time(state.next_review_at,d.role.timezone)}.`));
    if(state?.revision_requested) block.append(element('p','notice',budgetWaiting
      ? 'The plan revision is saved and will continue automatically when daily budget is available. New work starts after the revised plan passes validation.'
      : 'A plan revision is pending. The previous contract remains in history; new work starts after the replacement plan passes validation.'));
    if(state?.blocker?.details?.issues?.length) for(const issue of state.blocker.details.issues) {
      const detail=`${issue.path}: ${issue.message}`;
      if(!state.reason?.includes(detail)) block.append(element('p','muted',detail));
    }    if(!current) block.append(element('p','empty-state',enabled
      ? (d.planning_engine===2?'Preparing the first complete stage. If project facts are missing, a discovery stage will appear here.':'Enabled; waiting to verify the current state and run the first planning round.')
      :'No stage route yet; historical goals are kept below.'));
    const nodes=[...stages.filter(s=>s.state==='completed' && s.id!==current?.id).map(s=>({id:s.id,title:s.title,state:s.state,tag:'Delivered',stage:s})),
      ...(current?[{id:current.id,title:current.title,state:current.state,tag:terminal.has(current.state)?'Latest stage':current.kind==='discovery'?'Discovery stage':'Current stage',stage:current}]:[]),
      ...(roadmap?.future || []).map((f,i)=>({id:`future:${roadmap.id}:${f.key || i}`,title:f.title,tag:'Tentative direction',future:f,state:'tentative'}))];
    // Replaced/cancelled stages remain inspectable in history, not on the active route.
    const history=stages.filter(s=>!nodes.some(n=>n.id===s.id));
    const all=[...nodes,...history.map(s=>({id:s.id,title:s.title,tag:'Historical stage',state:s.state,stage:s}))];
    const previous=view.roadmapCurrentStages.get(key);
    if(previous && previous!==current?.id)view.roadmapSelections.set(key,current?.id);
    view.roadmapCurrentStages.set(key,current?.id);
    const selected=all.find(n=>n.id===view.roadmapSelections.get(key)) || all.find(n=>n.id===current?.id) || nodes[0];
    const choose=id=>{
      view.roadmapSelections.set(key,id);view.render();
      const scope=[...view.root.querySelectorAll('.agent-roadmap')].find(n=>n.dataset.objectiveId===(objective.id || ''));
      [...scope?.querySelectorAll('[data-roadmap-node]') || []].find(n=>n.dataset.roadmapNode===id)?.focus({preventScroll:true});
    };
    const rail=element('ol','agent-roadmap-rail');rail.setAttribute('aria-label','Stage route');
    nodes.forEach((node,i)=>{
      const item=element('li','agent-roadmap-step');item.dataset.state=node.state;
      const b=button('',()=>choose(node.id),'agent-roadmap-node');b.dataset.roadmapNode=node.id;b.setAttribute('aria-pressed',String(selected?.id===node.id));
      if(node.id===current?.id && phase==='stage_running')b.setAttribute('aria-current','step');
      b.append(element('span','agent-roadmap-node-tag',`${String(i+1).padStart(2,'0')} / ${node.tag}`),element('strong','',node.title),
        element('span','agent-roadmap-node-outcome',node.stage?.expected_outcome || node.future?.expected_outcome || ''),badge(node.future?'To be confirmed at review':name(node.state),node.state));
      item.append(b);rail.append(item);
      if(node.stage && node.id===current?.id)for(const transition of ['stage_review','plan_next_stage']) {
        const step=element('li','agent-roadmap-step agent-roadmap-transition');
        const isCurrent=node.id===current?.id && phase===transition;
        const completed=transition==='stage_review' && node.stage.state==='completed';
        step.dataset.phase=transition;step.dataset.state=isCurrent?(hold?state.state:'active'):completed?'completed':'pending';
        if(isCurrent)step.setAttribute('aria-current','step');
        step.append(element('strong','',isCurrent && hold?hold:phaseNames[transition]),element('span','muted small',isCurrent && hold?(state.state==='waiting'?time(state.next_review_at,d.role.timezone):'Choose how to proceed'):isCurrent?'Current phase':completed?'Completed':'Next'));
        rail.append(step);
      }
    });
    if(nodes.length)block.append(rail);
    queueMicrotask(()=>{
      if(!rail.isConnected || rail.scrollWidth<=rail.clientWidth)return;
      const selectedNode=[...rail.querySelectorAll('[data-roadmap-node]')].find(n=>n.dataset.roadmapNode===(selected?.id || current?.id));
      const target=(selected?.id===current?.id && rail.querySelector('.agent-roadmap-transition[aria-current]')) || selectedNode?.parentElement;
      if(target)rail.scrollLeft=Math.max(0,target.offsetLeft-rail.firstElementChild.offsetLeft-40);
    });
    if(current && selected?.id!==current.id) block.append(button('View current stage',()=>choose(current.id)));
    const detail=element('section','agent-roadmap-detail');detail.setAttribute('aria-label','Selected route node');
    if(selected?.stage) stageDetail(detail,selected.stage,d,view,selected.stage.id===current?.id);
    else if(selected?.future) {
      detail.append(element('h4','',`Tentative long-term: ${selected.title}`),element('p','',selected.future.expected_outcome),element('p','muted','This is a planning direction, not a committed execution goal. It is reassessed against the current stage\'s deliveries, acceptance, and new information.'));
      const names=new Map([['current',current?.title || 'Current stage'],...(roadmap?.future || []).map(f=>[f.key,f.title])]);
      if(selected.future.depends_on?.length)detail.append(element('p','muted',`Depends on: ${selected.future.depends_on.map(id=>names.get(id)||id).join(' → ')}`));
    }
    if(selected)block.append(detail);
    const historicalStage=selected?.stage && terminal.has(selected.stage.state)
      && (selected.id!==current?.id || view.roadmapSelections.get(key)===selected.id) ? selected.stage : null;
    if(historicalStage) {
      view.loadStagePlanning(d,historicalStage);
      block.append(button('View current planning',()=>{view.roadmapSelections.delete(key);view.render();}));
    }
    planningActivity(block,d,objective,state,view,phase,historicalStage);
    const revisions=(d.roadmaps || []).filter(r=>r.objective_id===objective.id || stages.some(s=>s.roadmap_id===r.id));
    if(revisions.length>1 || history.length) {
      const changes=roadmapDisclosure(view,block,d,`history:${objective.id}`,`Route change history · ${Math.max(revisions.length-1,0)} update(s)`);
      for(const stage of history) changes.append(button(`${name(stage.state)} · ${stage.title}`,()=>choose(stage.id)));
      for(const r of revisions.slice().reverse()) {
        const record=section(changes,`${r.id===roadmap?.id?'Current route':'Historical route'}${r.revision?' · v'+r.revision:''}${r.created_at?' · '+time(r.created_at):''}`,r.reason);
        if(r.baseline)record.append(element('p','muted',`State at the time: ${r.baseline}`));
        if(r.future?.length)view.showRows(record,r.future.map(f=>f.title));
      }
    }
  }
}
