import assert from 'node:assert/strict';
import test from 'node:test';
import {JSDOM} from 'jsdom';
import {AgentsView} from '../../src/loom/web/assets/views/agents.mjs';
import {AgentsApi} from '../../src/loom/web/assets/agents-api.mjs';

function fixture(){return {id:'a',revision:2,state:'enabled',activity:'waiting',service_enabled:true,goals:[],work_packages:[],learning:[],guidance:[],sessions:[],budget:[],
 role:{name:'<img src=x>',role_text:'Follow evidence',long_term_objectives:[{desired_outcome:'Keep design accurate'}],working_directory:'/project',
 methods:[],source_routes:[],knowledge_base_ids:[],budget:{daily_tokens:1000000}}};}
function setup(api){const dom=new JSDOM('<main><header id="agents-heading" class="workspace-header"></header><section id="agents-page" class="trajectory-page"></section></main><aside></aside>');globalThis.document=dom.window.document;
 const view=new AgentsView(document.querySelector('#agents-page'),document.querySelector('aside'),{api:()=>api});return {dom,view};}


function expandQueues(view,dom) {
 for(const node of view.root.querySelectorAll('[data-queue-section]')) {
  node.open=true;node.dispatchEvent(new dom.window.Event('toggle'));
 }
}

test('Work details fetch the scoped full record only after expansion',async()=>{
 const data=fixture();data.view='work';data.work_packages=[{id:'w/a',goal_id:'g',state:'running',objective:'Current task',details_lazy:true}];
 let calls=0;
 const {dom,view}=setup({json:async path=>{
  if(path.endsWith('/work-packages/w%2Fa')){calls++;return {...data.work_packages[0],latest_context:{memory_refs:[{id:'memory-evidence'}]},binding:{source:'recommended',rationale:'detail-only'}};}
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  assert.equal(calls,0);assert.doesNotMatch(view.root.textContent,/memory-evidence|detail-only/);
  const detail=view.root.querySelector('[data-queue-id="w/a"] details');
  detail.open=true;detail.dispatchEvent(new dom.window.Event('toggle'));await tick();
  assert.equal(calls,1);assert.match(detail.textContent,/memory-evidence/);assert.match(detail.textContent,/detail-only/);
  detail.open=false;detail.dispatchEvent(new dom.window.Event('toggle'));
  detail.open=true;detail.dispatchEvent(new dom.window.Event('toggle'));await tick();assert.equal(calls,1);
 }finally{view.close();dom.window.close();}
});

test('Changing tabs aborts an obsolete refresh without waiting for it',async()=>{
 const data=fixture();let hold=false,aborted=false,goals=0;
 const {dom,view}=setup({json:async(path,options)=>{
  if(path==='/v1/agents')return {agents:[data]};
  if(path.endsWith('/views/goals')){goals++;return {...data,view:'goals'};}
  if(hold)return new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>{aborted=true;reject(new DOMException('Cancelled','AbortError'));},{once:true}));
  return {...data,view:'overview'};
 }});
 try{
  await view.open();await view.select('a');hold=true;const stale=view.refresh();
  await view.changeTab('Goals');await stale;
  assert.equal(aborted,true);assert.equal(goals,1);assert.equal(view.detail.view,'goals');
 }finally{view.close();dom.window.close();}
});

test('Agent API encodes identity and retains supplied command identity',async()=>{const calls=[];const api=new AgentsApi({json:async(...args)=>{calls.push(args);return {};}});
 await api.command('a/b','pause',3,'same-command');assert.equal(calls[0][0],'/v1/agents/a%2Fb/commands');
 assert.equal(calls[0][1].body.command_id,'same-command');assert.equal(calls[0][1].body.expected_revision,3);});

test('Agent details show actual states, tabs and literal text',async()=>{const data=fixture();const {dom,view}=setup({json:async(path)=>path==='/v1/agents'?{agents:[data]}:data});
 try{await view.open();await view.select('a');assert.match(view.root.textContent,/Keep design accurate/);assert.equal(view.root.querySelector('img'),null);
 assert.equal(view.root.querySelectorAll('.agent-tabs button').length,6);view.tab='Learning';data.learning=[{state:'deferred',coverage:'partial',blocked_reason:'Budget exhausted',session_id:'s',analysis_id:'an'}];view.render();
 assert.match(view.root.textContent,/Deferred · Partial/);assert.match(view.root.textContent,/Budget exhausted/);assert.equal(view.root.querySelector('a').getAttribute('href'),'#/evaluation/s?analysis=an');
 }finally{view.close();dom.window.close();}});

test('Closing Agent view ignores stale catalog replies',async()=>{let resolve;const {dom,view}=setup({json:()=>new Promise(r=>resolve=r)});
 const pending=view.open();view.close();view.root.textContent='another view';resolve({agents:[]});await pending;
 assert.equal(view.root.textContent,'another view');view.close();dom.window.close();});

test('Create form submits a reviewable role and stays disabled until enabled',async()=>{let sent;const data=fixture();const {dom,view}=setup({json:async(path,options)=>{
 if(options?.body){sent=options.body;return {id:'a'};}return path==='/v1/agents'?{agents:[]}:data;}});
 try{await view.open();await view.createForm();const form=view.root.querySelector('form');form.elements.objective.value='Improve quality';form.elements.workspace.value='/project';
 form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));await new Promise(r=>setTimeout(r,20));
 assert.equal(sent.role.long_term_objectives[0].desired_outcome,'Improve quality');assert.equal(sent.role.workspace,'/project');assert.equal(sent.type,undefined);
 }finally{view.close();dom.window.close();}});

test('Details reuse Evaluation shell, dashboards and keyboard tab navigation',async()=>{
 const data=fixture(); const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  const heading=document.querySelector('#agents-heading');
  assert.equal(heading.querySelector('.eyebrow').textContent,'AGENTS');
  assert.equal(heading.querySelector('h1').textContent,data.role.name);
  assert.equal(document.querySelector('img'),null);
  assert.ok(view.root.querySelector('.evaluation-tabs[role="tablist"]'));
  assert.ok(view.root.querySelector('.trace-dashboard .dashboard-stats'));
  assert.equal(view.root.querySelector('[role="tab"][aria-selected="true"]').textContent,'Overview');
  view.root.querySelector('[role="tab"]').dispatchEvent(new dom.window.KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));
  assert.equal(view.tab,'Goals');
  assert.equal(document.activeElement.id,'agent-tab-Goals');
  assert.equal(view.root.querySelector('[role="tabpanel"]').getAttribute('aria-labelledby'),'agent-tab-Goals');
  assert.doesNotMatch(view.root.textContent,/Add a stage goal/);
  for(const tab of ['Work','Profile','Knowledge','Learning']){
   view.tab=tab;view.render();
   assert.ok([...view.root.querySelector('.agent-content').children].every(n=>n.classList.contains('dashboard-panel') || n.classList.contains('dashboard-disclosure')));
  }
  await view.createForm(data); assert.equal(heading.hidden,false); assert.ok(view.root.querySelector('.agent-configuration-form'));
  assert.equal(view.root.querySelector('[name=workspace], [name=objective]'),null);
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Cancel').click();
  await new Promise(r=>setTimeout(r,0));
  assert.equal(heading.hidden,false); assert.ok(view.root.querySelector('.evaluation-tabs'));
 }finally{view.close();dom.window.close();}
});

test('Unchanged polling retains inspected records; server state changes refresh the dashboard',async()=>{
 const data=fixture();const {dom,view}=setup({json:async path=>path.endsWith('/runs')?{runs:[{state:'no_action',reason:'No ready goal',created_at:'2026-10-30'}]}:path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='View recent orchestration reasons').click();
  await new Promise(r=>setTimeout(r,0));
  assert.match(view.root.textContent,/No ready goal/);
  const body=view.root.querySelector('[role="tabpanel"]');await view.refresh();
  assert.equal(view.root.querySelector('[role="tabpanel"]'),body);
  data.state='paused';await view.refresh();
  assert.match(document.querySelector('#agents-heading').textContent,/Paused/);
 }finally{view.close();dom.window.close();}
});

test('Manual scheduling shows submission, queued and actual scheduler outcome',async()=>{
 const data=fixture();data.scheduler={id:'old',state:'intervention'};
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 let resolveCommand,calls=0;
 try{
  await view.open();await view.select('a');
  view.api.command=()=>{calls++;return new Promise(resolve=>resolveCommand=resolve);};
  const heading=document.querySelector('#agents-heading');
  [...heading.querySelectorAll('button')].find(b=>b.textContent==='Schedule now').click();
  assert.match(heading.textContent,/Submitting scheduling request/);
  assert.equal([...heading.querySelectorAll('button')].find(b=>b.textContent==='Schedule now').disabled,true);
  await view.scheduleNow(data);assert.equal(calls,1);
  resolveCommand({state:'enabled',schedule_requested:true,scheduler:{id:'old',state:'intervention'}});
  await tick();assert.match(heading.textContent,/Scheduling request submitted; waiting for the scheduler check/);
  data.scheduler={id:'new',state:'checking',trigger:'manual'};data.schedule_requested=false;
  await view.refresh();assert.match(heading.textContent,/Scheduling started; checking the queue/);
  data.scheduler={id:'new',state:'dispatched',trigger:'manual',finished_at:'2026-11-08T01:40:47Z',reason:'已派发一个工作包。'};
  await view.refresh();assert.match(heading.textContent,/Scheduling check finished: 已派发一个工作包/);
  assert.equal([...heading.querySelectorAll('button')].find(b=>b.textContent==='Schedule now').disabled,false);
 }finally{view.close();dom.window.close();}
});

test('Manual scheduling reports a failed request and allows retry',async()=>{
 const data=fixture(),{dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.api.command=async()=>{throw new Error('网络不可用');};
  await view.scheduleNow(data);
  assert.match(document.querySelector('#agents-heading').textContent,/Failed to submit the scheduling request/);
  assert.match(view.root.textContent,/网络不可用/);
  assert.equal([...document.querySelector('#agents-heading').querySelectorAll('button')].find(b=>b.textContent==='Schedule now').disabled,false);
 }finally{view.close();dom.window.close();}
});

const tick = () => new Promise(resolve => setTimeout(resolve,0));

test('Polling shares in-flight requests and requests list and current page concurrently',async()=>{
 const data=fixture(),requests=[];let slow=false,releaseList,releaseDetail;
 const {dom,view}=setup({json:async path=>{
  requests.push(path);
  if(!slow)return path==='/v1/agents'?{agents:[data]}:data;
  if(path==='/v1/agents')return new Promise(resolve=>releaseList=resolve);
  return new Promise(resolve=>releaseDetail=resolve);
 }});
 try{
  await view.open();await view.select('a');requests.length=0;slow=true;
  const pending=view.refresh(),again=view.refresh(),third=view.refresh();
  assert.deepEqual(requests,['/v1/agents','/v1/agents/a/views/overview']);
  assert.equal(typeof releaseDetail,'function');
  releaseList({agents:[data]});releaseDetail(data);await Promise.all([pending,again,third]);
  assert.equal(requests.length,2);
 }finally{view.close();dom.window.close();}
});

test('Tab changes during polling ignore the old page and fetch the chosen page once',async()=>{
 const data=fixture(),requests=[];let delayed=false,resolveOld;
 const {dom,view}=setup({json:async path=>{
  requests.push(path);
  if(path==='/v1/agents')return {agents:[data]};
  if(delayed && path.endsWith('/overview'))return new Promise(resolve=>resolveOld=resolve);
  return {...structuredClone(data),view:path.split('/').at(-1)};
 }});
 try{
  await view.open();await view.select('a');requests.length=0;delayed=true;
  const old=view.refresh(),selected=view.changeTab('Knowledge');
  assert.match(view.root.textContent,/Loading…/);
  resolveOld({...structuredClone(data),view:'overview'});await Promise.all([old,selected]);
  assert.equal(view.detail.view,'knowledge');
  assert.equal(requests.filter(path=>path.endsWith('/views/knowledge')).length,1);
  assert.equal(view.tab,'Knowledge');
 }finally{view.close();dom.window.close();}
});

test('Analysis diagnostics are loaded only when their detail is expanded and reused across polling',async()=>{
 const data=fixture();data.view='work';data.work_packages=[{id:'w',state:'succeeded',objective:'Finished task'}];
 data.learning=[{id:'c',work_package_id:'w',state:'incomplete',evaluation_id:'eval',session_id:'s'}];
 let diagnosticRequests=0;
 const {dom,view}=setup({json:async path=>{
  if(path.endsWith('/diagnostics')){diagnosticRequests++;return {state:'incomplete',usage:{calls:3},units:[{id:'missing',issues:['Actual source gap']}]};}
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();expandQueues(view,dom);
  assert.equal(diagnosticRequests,0);
  let detail=[...view.root.querySelectorAll('details')].find(node=>node.textContent.includes('eval') && node.querySelector('summary')?.textContent==='Details');
  assert.ok(detail);detail.open=true;detail.dispatchEvent(new dom.window.Event('toggle'));await tick();
  assert.equal(diagnosticRequests,1);assert.match(detail.textContent,/Actual source gap/);
  view.render();await tick();assert.equal(diagnosticRequests,1);
 }finally{view.close();dom.window.close();}
});

test('Overview exposes scoped configuration panels and read-only goals and workspace',async()=>{
 const data=fixture();const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  const panels=[...view.root.querySelectorAll('[data-configuration-section]')];
  assert.deepEqual(panels.map(panel=>panel.dataset.configurationSection).sort(),
   ['budget','execution','identity','learning','models','resources','scheduling']);
  assert.ok(panels.every(panel=>panel.querySelector('button[aria-label^="Edit"]')));
  assert.match(view.root.textContent,/Long-term objectives \(read-only\)/);assert.match(view.root.textContent,/Workspace \(fixed\)/);
  assert.equal(view.root.querySelector('[name=workspace], [name=objective]'),null);
  [...view.root.querySelectorAll('button')].find(button=>button.textContent==='Go to Goals').click();
  assert.equal(view.tab,'Goals');
 }finally{view.close();dom.window.close();}
});

test('Budget cancel closes immediately after focused editing and polling retains a blurred draft',async()=>{
 let data=fixture(),posts=0;
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body)posts++;return path==='/v1/agents'?{agents:[data]}:structuredClone(data);
 }});
 try{
  await view.open();await view.select('a');
  const edit=view.root.querySelector('[data-configuration-section="budget"] button[aria-label="Edit Daily budget"]');
  assert.ok(edit && !edit.disabled);edit.click();await tick();
  const form=view.root.querySelector('.agent-configuration-form');
  assert.deepEqual([...form.querySelectorAll('input,select,textarea')].map(input=>input.name),['daily_tokens','daily_tokens_custom','output_tokens','output_tokens_custom']);
  form.elements.daily_tokens.value='10000000';form.elements.daily_tokens.focus();
  data={...data,activity:'planning'};document.activeElement.blur();await view.refresh();
  assert.equal(view.root.querySelector('.agent-configuration-form'),form);
  assert.equal(form.elements.daily_tokens.value,'10000000');
  form.elements.daily_tokens.focus();[...form.querySelectorAll('button')].find(button=>button.textContent==='Cancel').click();
  assert.equal(view.root.querySelector('.agent-configuration-form'),null);
  assert.ok(view.root.querySelector('[data-configuration-section=budget]'));
  assert.equal(posts,0);assert.equal(data.role.budget.daily_tokens,1000000);
 }finally{view.close();dom.window.close();}
});

test('Budget save stages daily tokens and the optional output limit',async()=>{
 let data=fixture(),sent,pathSent;
 const original=structuredClone(data.role);
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body){sent=options.body;pathSent=path;
   data={...data,revision:3,pending_configuration:{sections:{budget:sent.changes}},
    configuration:{pending:true,role:{...data.role,budget:{...data.role.budget,...sent.changes.budget}}}};
   return data;
  }
  return path==='/v1/agents'?{agents:[data]}:structuredClone(data);
 }});
 try{
  await view.open();await view.select('a');await view.createForm(data,'budget');
  const form=view.root.querySelector('.agent-configuration-form');form.elements.daily_tokens.value='10000000';
  form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));await tick();
  assert.equal(pathSent,'/v1/agents/a/configuration/budget');assert.equal(sent.expected_revision,2);
  assert.deepEqual(sent.changes,{budget:{daily_tokens:10000000,output_tokens:null}});assert.ok(sent.command_id);
  assert.deepEqual(data.role,original);assert.equal(view.root.querySelector('.agent-configuration-form'),null);
  const budget=view.root.querySelector('[data-configuration-section=budget]');
  assert.match(budget.textContent,/10,000,000/);assert.match(budget.textContent,/Applies to next task/);
 }finally{view.close();dom.window.close();}
});

test('Cancel during model loading ignores a stale catalog response',async()=>{
 let resolve;const data=fixture();const {dom,view}=setup({json:async path=>{
  if(path==='/v1/web/catalog')return new Promise(r=>resolve=r);
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');const loading=view.createForm(data,'models');
  const form=view.root.querySelector('.agent-configuration-form');
  assert.equal(form.querySelector('button[type=submit]').disabled,true);
  [...form.querySelectorAll('button')].find(button=>button.textContent==='Cancel').click();
  assert.equal(view.root.querySelector('.agent-configuration-form'),null);
  resolve({models:[{id:'late-model'}]});await loading;
  assert.equal(view.root.querySelector('.agent-configuration-form'),null);assert.equal(view.configurationEditor,null);
 }finally{view.close();dom.window.close();}
});

test('Cancel creation immediately restores selected Agent even while an input is focused',async()=>{
 const data=fixture();const {dom,view}=setup({json:async path=>path==='/v1/web/catalog'?{}:path==='/v1/knowledge-bases'?{knowledge_bases:[]}:path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');await view.createForm();
  const form=view.root.querySelector('.setup-form');form.elements.name.focus();
  [...form.querySelectorAll('button')].find(button=>button.textContent==='Cancel').click();
  assert.equal(view.root.querySelector('.setup-form'),null);assert.ok(view.root.querySelector('.agent-tabs'));
  assert.equal(document.querySelector('#agents-heading').hidden,false);
 }finally{view.close();dom.window.close();}
});

test('Overview omits scheduling details while Work retains packages and Session links',async()=>{
 const data=fixture();
 data.goals=[{id:'baseline',objective:'调研项目技术架构',state:'completed',acceptance:['形成架构文档'],created_at:'2026-10-30'}];
 data.work_packages=[
  {id:'w2',goal_id:'baseline',objective:'构建与测试',state:'succeeded',order:1,session_id:'session/b',run_ids:['run-test']},
  {id:'w1',goal_id:'baseline',objective:'代码调研',state:'succeeded',order:0,session_id:'session-a',run_ids:['run-old','run-retry']},
  {id:'w3',goal_id:'baseline',objective:'撰写架构文档',state:'succeeded',order:2,session_id:'session/b',run_ids:['run-doc']},
 ];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  assert.doesNotMatch(view.root.textContent,/Scheduling details|Standalone and historical goals/);
  assert.equal(view.root.querySelector('[data-scheduled-goal-id]'),null);
  view.tab='Work';view.render();expandQueues(view,dom);
  assert.match(view.root.textContent,/代码调研/);assert.match(view.root.textContent,/构建与测试/);assert.match(view.root.textContent,/撰写架构文档/);
  assert.ok([...view.root.querySelectorAll('a')].some(a=>a.getAttribute('href')==='#/sessions/session%2Fb'));
 }finally{view.close();dom.window.close();}
});

test('Roadmap selects one stage and retains inspected goals across polling',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Improve Solaris',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{id:'p',objective_id:'quality',revision:2,state:'active',stage_id:'new'}];
 data.stages=[
  {id:'old',objective_id:'quality',title:'Rendering',state:'completed',goal_ids:['render'],acceptance:[],estimated_cost:'One package'},
  {id:'new',predecessor_id:'old',objective_id:'quality',title:'Navigation',state:'active',goal_ids:['camera'],acceptance:[],estimated_cost:'Two packages'},
 ];
 data.goals=[
  {id:'render',stage_id:'old',objective:'Verify renderer',state:'completed',acceptance:[]},
  {id:'camera-old',stage_id:'new',objective:'First camera attempt',state:'blocked',acceptance:[],revision:1},
  {id:'camera',stage_id:'new',objective:'Implement camera controls',state:'active',acceptance:[],revision:1},
 ];
 data.work_packages=[
  {id:'render-work',goal_id:'render',objective:'Renderer checks',state:'succeeded',session_id:'renderer',run_ids:['run-render']},
  {id:'camera-work',goal_id:'camera',objective:'Camera controls',state:'running',session_id:'camera',run_ids:['run-camera']},
  {id:'camera-failure',goal_id:'camera-old',objective:'Earlier camera attempt',state:'failed',session_id:'earlier',run_ids:['run-failed']},
 ];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  assert.equal(view.root.querySelector('[data-scheduled-stage-id]'),null);
  view.tab='Goals';view.render();
  const current=view.root.querySelector('[data-stage-id="new"]');
  assert.match(current.textContent,/Current stage: Navigation/);assert.match(current.textContent,/Implement camera controls/);
  assert.match(current.textContent,/Historical attempt/);assert.doesNotMatch(current.textContent,/Renderer checks/);
  assert.equal(view.root.querySelectorAll('[data-goal-id="camera"]').length,1);
  assert.equal(view.root.querySelector('[data-stage-id="old"]'),null);
  view.root.querySelector('[data-roadmap-node="old"]').click();
  assert.match(view.root.querySelector('[data-stage-id="old"]').textContent,/Verify renderer/);
  assert.equal(view.root.querySelector('[data-stage-id="new"]'),null);
  const goal=view.root.querySelector('[data-goal-id="render"]');goal.open=true;await tick();
  data.activity='working';await view.refresh();
  assert.equal(view.root.querySelector('[data-goal-id="render"]').open,true);
  assert.equal(view.root.querySelector('[data-roadmap-node="old"]').getAttribute('aria-pressed'),'true');
  assert.ok(view.root.querySelector('a[href="#/sessions/renderer"]'));
  view.focusGoal('camera-old');
  assert.equal(view.root.querySelector('[data-goal-id="camera-old"]').open,true);
  assert.equal(view.root.querySelector('[data-roadmap-node="new"]').getAttribute('aria-pressed'),'true');
 }finally{view.close();dom.window.close();}
});

test('Stage roadmap shows actual delivery, learning gaps and versioned human answers',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Improve Solaris',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{id:'p',objective_id:'quality',revision:4,state:'awaiting_input',reason:'Choose the next scope',stage_id:'stage1',roadmap_id:'roadmap1',
  question:{id:'question1',revision:2,text:'Which interaction matters?',options:['Camera','Selection']}}];
 data.roadmaps=[{id:'roadmap1',baseline:'Recorded source inspection',future:[{title:'Galaxy',expected_outcome:'Tentative larger scale'}]}];
 data.stages=[{id:'stage1',objective_id:'quality',title:'Camera navigation',state:'completed',expected_contribution:'Stable controls',acceptance:['Recorded test passed'],
  goal_ids:['goal1'],estimated_cost:'Bounded package',review_id:'review1'}];
 data.stage_reviews=[{id:'review1',decision:{reason:'Original acceptance verified'},learning:[{state:'deferred',coverage:'partial'}]}];
 let sent;
 const {dom,view}=setup({json:async(path,options)=>{if(options?.body){sent={path,body:options.body};return {};}
  return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.match(view.root.textContent,/Recorded source inspection/);assert.match(view.root.querySelector('.agent-roadmap-rail').textContent,/Galaxy/);
  assert.match(view.root.textContent,/Learning has 1 gap/);assert.match(view.root.textContent,/goal1/);
  view.root.querySelector('[name="answer"]').value='Camera';
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Submit stage answer').click();await tick();
  assert.equal(sent.path,'/v1/agents/a/objectives/quality/planning/commands');
  assert.equal(sent.body.expected_revision,4);assert.equal(sent.body.question_revision,2);assert.equal(sent.body.answer,'Camera');
 }finally{view.close();dom.window.close();}
});

test('Planning answers and route controls live inside the Planning activity block',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Improve Solaris',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{id:'p',objective_id:'quality',revision:4,state:'awaiting_input',reason:'Choose the next scope',stage_id:'stage1',roadmap_id:'roadmap1',
  question:{id:'question1',revision:2,text:'Which interaction matters?',options:['Camera','Selection']}}];
 data.planning_activity=[{id:'run1',objective_id:'quality',kind:'unified_plan',state:'committed',created_at:'2026-11-15T08:30:24+00:00',
  outcome:{action:'wait',reason:'Waiting for the next review',committed_at:'2026-11-15T08:30:24+00:00'}}];
 data.stages=[{id:'stage1',objective_id:'quality',title:'Camera navigation',state:'completed',goal_ids:[],acceptance:['Recorded test passed']}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  const planning=view.root.querySelector('.agent-plan-activity');
  assert.equal(planning.open,true,'Planning block opens itself while awaiting an answer');
  assert.ok(planning.querySelector('[name="answer"]'),'answer form rendered inside the Planning block');
  assert.match(planning.textContent,/Adjust route &amp; progress settings|Adjust route & progress settings/);
  const roadmap=view.root.querySelector('.agent-roadmap');
  assert.equal(roadmap.querySelector('[name="answer"]'),planning.querySelector('[name="answer"]'));
  assert.match(roadmap.textContent,/Adjust route/);
 }finally{view.close();dom.window.close();}
});

test('Stage planning is explicitly enabled per objective with the Agent revision',async()=>{
 const data=fixture();data.role.long_term_objectives[0].id='quality';let sent;
 const {dom,view}=setup({json:async(path,options)=>{if(options?.body){sent=options.body;return {};}
  return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.match(view.root.textContent,/Automatic stage planning is off/);assert.doesNotMatch(view.root.textContent,/Enabled; waiting/);
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Enable stage planning for this objective').click();await tick();
  assert.equal(sent.type,'enable');assert.equal(sent.expected_revision,2);
 }finally{view.close();dom.window.close();}
});
const resourceCatalog = {external_tools:[{id:'lookup',connector_name:'Research',name:'Lookup',kind:'mcp',description:'Find references',effect_kind:'read_only'}]};
const resourceBases = {knowledge_bases:[{id:'docs',name:'Project documents',description:'Design notes'}]};

test('Knowledge tab stages only resource settings without losing advanced configuration',async()=>{
 let data=fixture(),sent;
 Object.assign(data.role,{external_tool_ids:['old-tool'],knowledge_base_ids:['old-base'],model:'judge',task_spec:{custom:'keep'},
  source_routes:[{id:'docs',topic:'Design',paths:['docs'],knowledge_base_ids:['old-base'],external_tool_ids:['old-tool'],freshness:'latest'}]});
 const prior=structuredClone(data.role);
 const {dom,view}=setup({json:async(path,options)=>{
  if(path==='/v1/web/catalog')return resourceCatalog;
  if(path==='/v1/knowledge-bases')return resourceBases;
  if(options?.body){assert.equal(path,'/v1/agents/a/configuration/resources');sent=options.body;
   data={...data,revision:data.revision+1,configuration:{pending:true,role:{...data.role,...sent.changes}}};return data;}
  return path==='/v1/agents'?{agents:[data]}:structuredClone(data);
 }});
 try{
  await view.open();await view.select('a');view.tab='Knowledge';view.render();
  const form=view.root.querySelector('.agent-resource-form');
  assert.equal(form.querySelector('button[type=submit]').disabled,true);await tick();
  assert.match(form.textContent,/Project documents/);assert.match(form.textContent,/Research \/ Lookup/);
  assert.match(form.textContent,/old-base \(currently unavailable\)/);
  for(const input of form.querySelectorAll('input')){input.checked=['docs','lookup'].includes(input.value);input.dispatchEvent(new dom.window.Event('change',{bubbles:true}));}
  assert.match(form.textContent,/1 knowledge bases · 1 external tools selected/);
  // A background state update must not discard a draft once focus leaves a checkbox.
  data={...data,activity:'planning'};document.activeElement?.blur();await view.refresh();
  assert.equal(view.root.querySelector('.agent-resource-form'),form);
  form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));await tick();
  assert.equal(sent.expected_revision,2);assert.ok(sent.command_id);
  assert.deepEqual(sent.changes.knowledge_base_ids,['docs']);assert.deepEqual(sent.changes.external_tool_ids,['lookup']);
  assert.deepEqual(Object.keys(sent.changes).sort(),['external_tool_ids','knowledge_base_ids','source_routes']);
  assert.deepEqual(data.role,prior);
  assert.deepEqual(sent.changes.source_routes,[{...prior.source_routes[0],knowledge_base_ids:[],external_tool_ids:[]}]);
  assert.deepEqual(prior.source_routes[0].knowledge_base_ids,['old-base']);
  assert.equal(view.tab,'Knowledge');
  const saved=view.root.querySelector('.agent-resource-form');assert.notEqual(saved,form);
  assert.deepEqual([...saved.querySelectorAll('input:checked')].map(n=>n.value),['docs','lookup']);
 }finally{view.close();dom.window.close();}
});

test('Knowledge resource loading can retry and a revision conflict preserves selections',async()=>{
 const data=fixture();let unavailable=true,posts=0;
 const {dom,view}=setup({json:async(path,options)=>{
  if(path==='/v1/web/catalog'){if(unavailable)throw new Error('Catalog offline');return resourceCatalog;}
  if(path==='/v1/knowledge-bases')return resourceBases;
  if(options?.body){posts++;throw Object.assign(new Error('Revision conflict'),{status:409});}
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');view.tab='Knowledge';view.render();await tick();
  const form=view.root.querySelector('.agent-resource-form'),save=form.querySelector('button[type=submit]');
  assert.match(form.textContent,/Catalog offline/);assert.equal(save.disabled,true);
  unavailable=false;[...form.querySelectorAll('button')].find(b=>b.textContent==='Reload choices').click();await tick();
  const check=form.querySelector('input[value="docs"]');check.click();assert.equal(save.disabled,false);
  save.click();await tick();
  assert.equal(posts,1);assert.equal(check.checked,true);assert.equal(check.disabled,false);
  assert.match(form.querySelector('[role=alert]').textContent,/Configuration changed/);
  await view.refresh();assert.equal(view.root.querySelector('.agent-resource-form'),form);
 }finally{view.close();dom.window.close();}
});

test('Leaving Knowledge ignores catalog responses for the detached resource editor',async()=>{
 const data=fixture(),pending=[];
 const {dom,view}=setup({json:async path=>{
  if(['/v1/web/catalog','/v1/knowledge-bases'].includes(path))return new Promise(resolve=>pending.push(resolve));
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');view.tab='Knowledge';view.render();
  const form=view.root.querySelector('.agent-resource-form');view.tab='Overview';view.render();
  pending[0](resourceCatalog);pending[1](resourceBases);await tick();
  assert.equal(form.querySelector('input'),null);
  assert.equal(view.root.querySelector('.agent-resource-form'),null);
 }finally{view.close();dom.window.close();}
});

test('Overview shows local next scheduling time and updates its countdown without rebuilding the page',async t=>{
 const data=fixture();let now=Date.parse('2026-10-30T08:00:00Z');data.next_wake_at='2026-10-30T08:02:00+00:00';
 t.mock.method(Date,'now',()=>now);
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  const body=view.root.querySelector('[role=tabpanel]'),schedule=body.querySelector('[data-agent-schedule]');
  assert.match(schedule.textContent,/Next schedule/);
  assert.equal(schedule.querySelector('time').dateTime,'2026-10-30T08:02:00.000Z');
  assert.match(schedule.textContent,/in ~2m/);
  assert.ok(schedule.textContent.includes(Intl.DateTimeFormat().resolvedOptions().timeZone));
  now+=90000;await view.refresh();
  assert.equal(view.root.querySelector('[role=tabpanel]'),body);
  assert.match(schedule.textContent,/in 30s/);
  now+=31000;await view.refresh();
  assert.match(schedule.textContent,/Scheduling time reached/);
  assert.doesNotMatch(schedule.textContent,/-1s|NaN|Invalid/);
 }finally{view.close();dom.window.close();}
});

test('Overview distinguishes paused, disabled, unscheduled and invalid scheduling times',async()=>{
 const data=fixture();data.next_wake_at='2026-10-30T08:02:00Z';
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');
  for(const [state,title] of [['draft','Not enabled yet'],['paused','Paused'],['archived','Archived']]){
   data.state=state;await view.refresh();const schedule=view.root.querySelector('[data-agent-schedule]');
   assert.match(schedule.textContent,new RegExp(title));assert.equal(schedule.querySelector('time'),null);
  }
  data.state='enabled';data.service_enabled=false;await view.refresh();
  assert.match(view.root.querySelector('[data-agent-schedule]').textContent,/Autonomy not enabled/);
  data.service_enabled=true;data.next_wake_at='';await view.refresh();
  assert.match(view.root.querySelector('[data-agent-schedule]').textContent,/Waiting for scheduling/);
  data.next_wake_at='invalid';await view.refresh();
  const schedule=view.root.querySelector('[data-agent-schedule]');
  assert.match(schedule.textContent,/Schedule time unavailable/);assert.doesNotMatch(schedule.textContent,/Invalid|NaN/);
 }finally{view.close();dom.window.close();}
});

test('Overview shows one daily allowance and local reset instead of cumulative quotas',async()=>{
 const data=fixture();data.role.timezone='Asia/Shanghai';
 data.daily_budget={window:'2026-11-03',used:250000,remaining:750000,resets_at:'2026-11-03T16:00:00+00:00'};
 data.learning_budget={initial_tokens:null,effective_tokens:null,mode:'daily'};
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{await view.open();await view.select('a');const text=view.root.textContent;
  assert.match(text,/Used & reserved today/);assert.match(text,/250,000/);assert.match(text,/750,000/);
  assert.match(text,/Asia\/Shanghai/);assert.match(text,/Next reset/);
  assert.doesNotMatch(text,/Per-objective cumulative cap|Per-work-package cap|Today's learning allowance|Daily call limit/);
 }finally{view.close();dom.window.close();}
});

test('Completed Goals retain source-change history without a dispatch blocker',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Deliver navigation',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'quality',state:'ready',revision:3,stage_id:'current'}];
 data.stages=[{id:'current',objective_id:'quality',state:'active',title:'Navigation',goal_ids:['g'],acceptance:['tests'],revision:2}];
 data.goals=[{id:'g',stage_id:'current',objective:'Verify navigation',state:'completed',acceptance:['tests'],revision:2,source_changed:'event'}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.match(view.root.textContent,/History: the source changed after planning/);
  assert.doesNotMatch(view.root.textContent,/Current blockers: A source|later dispatches wait for goal review/);
  data.goals[0].state='active';view.render();
  assert.match(view.root.textContent,/Current blockers: A source/);
  assert.match(view.root.textContent,/later dispatches wait for goal review/);
 } finally {view.close();dom.window.close();}
});

test('Profile shows shared scope, conflicts, review and versioned adoption controls',async()=>{
 const data=fixture(),calls=[];
 data.shared_roles=[{id:'a',name:'Research'},{id:'b',name:'Writer'}];
 data.profile_entries=[{id:'p',key:'style',text:'<script>concise</script>',scope:'owner',state:'candidate',revision:3,
  independent_episodes:2,counterexamples:[],review_at:'2026-11-30',locked_by_user:false}];
 const {dom,view}=setup({json:async(path,options)=>{if(options?.body)calls.push([path,options.body]);
  return path==='/v1/agents'?{agents:[data]}:data;}});
 try {
  await view.open();await view.select('a');view.tab='Profile';view.render();
  assert.match(view.root.textContent,/Research, Writer/);assert.equal(view.root.querySelector('script'),null);
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Trial for 7 days').click();await tick();
  assert.equal(calls[0][1].expected_revision,3);assert.equal(calls[0][1].type,'trial');
 } finally {view.close();dom.window.close();}
});

test('Roadmap updates tentative directions, separates replaced stages and falls back to the current stage',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Solar → Galaxy',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'quality',state:'active',revision:3,stage_id:'current',roadmap_id:'r2'}];
 data.stages=[{id:'replaced',objective_id:'quality',roadmap_id:'r1',state:'superseded',title:'Old approach',goal_ids:[],acceptance:[]},
  {id:'current',objective_id:'quality',roadmap_id:'r2',state:'active',title:'Current delivery',goal_ids:['g'],acceptance:['tests'],revision:2}];
 data.goals=[{id:'g',stage_id:'current',objective:'Concrete implementation',state:'queued',acceptance:['tests'],revision:1}];
 data.selection=[{goal_id:'g',eligible:false,reason:'Refresh required source routes',blocker:{code:'SOURCE_UNAVAILABLE'}}];
 data.roadmaps=[{id:'r1',objective_id:'quality',revision:1,baseline:'Old baseline',reason:'Old evidence',future:[{key:'abandoned',title:'Abandoned direction'}]},
  {id:'r2',objective_id:'quality',revision:2,baseline:'Verified baseline',reason:'New evidence',future:[{key:'next',title:'Galaxy',expected_outcome:'Larger scale',depends_on:['current']}]}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  const rail=view.root.querySelector('.agent-roadmap-rail');
  assert.doesNotMatch(rail.textContent,/Old approach|Abandoned direction/);
  assert.match(view.root.querySelector('.agent-roadmap-detail').textContent,/Current blockers: Required sources are stale or unrefreshed/);
  assert.equal(view.root.querySelectorAll('[data-goal-id="g"]').length,1);
  assert.equal(view.root.querySelector('[name="outcome"]').closest('details').open,false);
  view.root.querySelector('[data-roadmap-node="future:r2:next"]').click();
  assert.match(view.root.querySelector('.agent-roadmap-detail').textContent,/Tentative long-term: Galaxy/);
  assert.match(view.root.querySelector('.agent-roadmap-detail').textContent,/Depends on: Current delivery/);
  assert.equal(view.root.querySelector('.agent-roadmap-detail form'),null);
  data.activity='working';await view.refresh();
  assert.equal(view.root.querySelector('[data-roadmap-node="future:r2:next"]').getAttribute('aria-pressed'),'true');
  data.roadmaps.push({id:'r3',objective_id:'quality',revision:3,reason:'Scope changed after review',future:[{key:'new',title:'Local group'}]});
  data.objective_planning[0].roadmap_id='r3';await view.refresh();
  assert.equal(view.root.querySelector('[data-roadmap-node="current"]').getAttribute('aria-pressed'),'true');
  assert.match(view.root.querySelector('.agent-roadmap-rail').textContent,/Local group/);
  assert.doesNotMatch(view.root.querySelector('.agent-roadmap-rail').textContent,/Galaxy/);
  assert.match(view.root.textContent,/Route change history/);
 }finally{view.close();dom.window.close();}
});

test('Standalone goals cannot be revised and stage revisions retain the selected contract version',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Improve',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'quality',state:'active',revision:3,stage_id:'s'}];
 data.stages=[{id:'s',objective_id:'quality',state:'active',title:'Current',goal_ids:['g'],acceptance:['original'],expected_outcome:'Original',revision:7}];
 data.goals=[{id:'g',stage_id:'s',objective:'Stage goal',state:'active',acceptance:[],revision:2},
  {id:'manual',objective:'Manual goal',state:'queued',acceptance:[],revision:4}];
 let sent;const {dom,view}=setup({json:async(path,options)=>{if(options?.body){sent={path,body:options.body};return {};}
  return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.equal(view.root.querySelectorAll('[data-goal-id]').length,2);
  const standalone=view.root.querySelector('[data-goal-id="manual"]');assert.equal(standalone.closest('.dashboard-panel').open,false);
  assert.doesNotMatch(standalone.textContent,/Revise goal|Create new attempt with backoff/);
  assert.match(view.root.querySelector('[data-goal-id="g"]').textContent,/Revise goal/);
  const form=view.root.querySelector('[name="outcome"]').form;form.elements.reason.value='New requirement';form.elements.outcome.value='Changed';form.elements.criteria.value='Keep original\nNew check';
  [...form.querySelectorAll('button')].find(b=>b.textContent==='Save revision & replan').click();await tick();
  assert.equal(sent.path,'/v1/agents/a/stages/s/commands');assert.equal(sent.body.expected_revision,7);
  assert.deepEqual(sent.body.payload,{expected_outcome:'Changed',acceptance:['Keep original','New check']});
  view.focusGoal('manual');assert.equal(view.root.querySelector('[data-goal-id="manual"]').open,true);
 }finally{view.close();dom.window.close();}
});

test('Manual Goals can only be added under the current unfinished stage',async()=>{
 const data=fixture();data.role.long_term_objectives=[{id:'quality',desired_outcome:'Improve',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'quality',state:'active',revision:3,stage_id:'s',roadmap_id:'r'}];
 data.roadmaps=[{id:'r',future:[{key:'future',title:'Later'}]}];
 data.stages=[{id:'s',objective_id:'quality',state:'active',title:'Current',goal_ids:['g'],acceptance:['original'],revision:7},
  {id:'old',objective_id:'quality',state:'completed',title:'Delivered',goal_ids:['old-g'],acceptance:[],revision:2}];
 data.goals=[{id:'g',stage_id:'s',objective:'Stage goal',state:'queued',acceptance:[],revision:2},
  {id:'old-g',stage_id:'old',objective:'Old goal',state:'queued',acceptance:[],revision:2}];
 let sent;const {dom,view}=setup({json:async(path,options)=>{if(options?.body){sent={path,body:options.body};return {};}
  return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.equal([...view.root.querySelectorAll('summary')].some(s=>s.textContent==='Add goal'),false);
  const form=view.root.querySelector('[data-stage-goal-form="s"]');assert.ok(form);
  form.elements.objective.value='Manual addition';form.elements.acceptance.value='First check\nSecond check';
  form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));await tick();
  assert.equal(sent.path,'/v1/agents/a/stages/s/goals');assert.equal(sent.body.expected_revision,7);
  assert.deepEqual(sent.body.goal,{objective:'Manual addition',acceptance:['First check','Second check']});
  view.root.querySelector('[data-roadmap-node="old"]').click();
  assert.equal(view.root.querySelector('[data-stage-goal-form]'),null);
  assert.doesNotMatch(view.root.querySelector('[data-goal-id="old-g"]').textContent,/Revise goal|Create new attempt with backoff/);
  view.root.querySelector('[data-roadmap-node="future:r:future"]').click();
  assert.equal(view.root.querySelector('[data-stage-goal-form]'),null);
  view.root.querySelector('[data-roadmap-node="s"]').click();
  for(const state of ['completed','cancelled','superseded']) {
   data.stages[0].state=state;view.render();assert.equal(view.root.querySelector('[data-stage-goal-form]'),null);
   assert.doesNotMatch(view.root.querySelector('[data-goal-id="g"]').textContent,/Revise goal|Create new attempt with backoff/);
  }
 }finally{view.close();dom.window.close();}
});

test('Execution shows concrete blockers, recovery steps, slices and bounded background analysis',async()=>{
 const data=fixture();data.execution={policy:{enabled:true,tick_seconds:60,min_slice_seconds:60,max_slice_seconds:900},
  blockers:[{id:'source:g',code:'SOURCE_NOT_CURRENT',scope_id:'g',reason:'必需来源不可用或已过期',details:['来源 implementation','失效项：tests'],
    next_steps:['核对项目实际路径','刷新已绑定来源'],action:'refresh_sources'}],
  learning_policy:{max_attempts:6,max_evaluation_calls:500,max_learning_tokens:5000000},
  runtime:[{work_package_id:'w',task_state:'paused',run_state:'suspended',steps:4,active_seconds:300,checkpoint_available:true}],history:[]};
 data.work_packages=[{id:'w',goal_id:'g',objective:'Inspect source',state:'blocked',session_id:'s',slice:{phase:'paused',number:2,seconds:300},
  latest_context:{id:'ctx',memory_refs:[{record_id:'memory1'}],guidance_ids:[],completed_learning_ids:['c']}}];
 data.learning=[{id:'c',session_id:'s',work_package_id:'w',state:'incomplete',attempts:6,coverage:'partial',memory_result:{accepted:3},blocked_reason:'Analysis attempt limit reached'}];
 let sent;const {dom,view}=setup({json:async(path,options)=>{if(options?.body){sent=path;return {};}return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();expandQueues(view,dom);
  assert.match(view.root.textContent,/失效项：tests/);assert.match(view.root.textContent,/核对项目实际路径/);
  assert.match(view.root.textContent,/Historical slice #2 · Paused/);assert.match(view.root.textContent,/checkpoint \/ recovery context available/);
  assert.match(view.root.textContent,/1 related memories/);assert.match(view.root.textContent,/This round 6\/6/);
  assert.match(view.root.textContent,/Analysis attempt limit reached/);
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Refresh bound sources').click();await tick();
  assert.equal(sent,'/v1/agents/a/sources/refresh');
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Requeue analysis').click();await tick();
  assert.equal(sent,'/v1/agents/a/learning/c/commands');
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Check analysis queue').click();await tick();
  assert.equal(sent,'/v1/agents/a/learning/schedule');
 }finally{view.close();dom.window.close();}
});

test('Work package details show task binding source and recovery exhaustion',async()=>{
 const data=fixture();
 data.work_packages=[
  {id:'w1',goal_id:'g',objective:'Bound work',state:'blocked',blocked_reason:'recovery_exhausted',recovery:{exhausted:true,attempts:5,pending:null},execution_budget:{tokens:1000},binding:{source:'recommended',rationale:'需要浏览器截图'}},
  {id:'w2',goal_id:'g',objective:'Fallback work',state:'pending',binding:{source:'fallback',reason:'推荐服务不可用'}}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();expandQueues(view,dom);
  assert.match(view.root.textContent,/Suspended; waiting for manual recovery/);
  assert.doesNotMatch(view.root.textContent,/recovery_exhausted/);
  assert.match(view.root.textContent,/Binding: recommended · 需要浏览器截图/);
  assert.match(view.root.textContent,/Binding: fallback · 推荐服务不可用/);
 }finally{view.close();dom.window.close();}
});

test('Work rationale remains text and stale blocker does not override a successful result',async()=>{
 const data=fixture();data.work_packages=[{id:'w',goal_id:'g',objective:'Delivered work',state:'succeeded',blocked_reason:'failed',reason:'Verify before integration'}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();expandQueues(view,dom);
  assert.match(view.root.textContent,/Goal contribution: Verify before integration/);
  const row=view.root.querySelector('[data-queue-id="w"]');assert.match(row.textContent,/Delivered work/);assert.match(row.textContent,/Accepted/);
  assert.doesNotMatch(view.root.textContent,/Current blocker: failed/);
 }finally{view.close();dom.window.close();}
});

test('Queue scheduling warns on intervention and ignores manual checks while planning',async()=>{
 const data=fixture();data.execution={policy:{enabled:true,tick_seconds:180},scheduler:{state:'intervention',manual_required:true,reason:'目标预算不足'},blockers:[],runtime:[],history:[]};
 const calls=[];const {dom,view}=setup({json:async(path,options)=>{if(options?.body){calls.push(options.body);return data;}return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  assert.match(view.root.textContent,/Scheduled queue checks/);assert.match(view.root.textContent,/up to 1 hour per run/);
  assert.match(view.root.querySelector('.agent-schedule-warning').textContent,/目标预算不足/);
  let manual=[...document.querySelectorAll('button')].find(b=>b.textContent==='Schedule now');manual.click();await tick();
  assert.equal(calls[0].type,'wake');
  data.execution.scheduler={state:'planning'};view.render();
  manual=[...document.querySelectorAll('button')].find(b=>b.textContent==='Schedule now');assert.equal(manual.disabled,true);
  assert.equal(view.root.querySelector('.agent-schedule-warning'),null);
 }finally{view.close();dom.window.close();}
});

test('Execution focuses two tabular queues, collapses reverse chronological history and links exact analysis',async()=>{
 const data=fixture();data.execution={policy:{enabled:true,tick_seconds:900},scheduler:{work_package_id:'failed',state:'intervention'},runtime:[],blockers:[]};
 data.work_packages=[
  {id:'active',objective:'Current execution',state:'running',created_at:'2026-11-01T01:00:00Z',session_id:'session/a'},
  {id:'old',objective:'Older delivery',state:'succeeded',created_at:'2026-11-01T02:00:00Z',session_id:'s'},
  {id:'failed',objective:'Newer failure',state:'failed',created_at:'2026-11-01T03:00:00Z',session_id:'s'},
  {id:'waiting',objective:'Queued work',state:'pending',created_at:'2026-11-01T04:00:00Z'}];
 data.learning=[
  {id:'current',work_package_id:'active',state:'running',queue_order:1,session_id:'session/a',analysis_id:'snapshot/a',evaluation_id:'eval/a',run_id:'run/a'},
  {id:'previous',work_package_id:'old',state:'completed',queue_order:2,session_id:'s'},
  {id:'latest',work_package_id:'failed',state:'incomplete',queue_order:3,session_id:'s'},
  {id:'queued',work_package_id:'waiting',state:'pending',queue_order:4,session_id:'s'}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  const panels=[...view.root.querySelectorAll('.agent-queue-panel')];assert.equal(panels.length,2);
  assert.deepEqual(panels.map(p=>p.querySelector('h3').textContent),['Execution queue','Analysis queue']);
  const ids=(panel,kind)=>[...panel.querySelectorAll(`[data-queue-table="${kind}"] [data-queue-id]`)].map(row=>row.dataset.queueId);
  assert.deepEqual(ids(panels[0],'current'),['active']);assert.deepEqual(ids(panels[1],'current'),['current']);
  assert.deepEqual(ids(panels[0],'history'),[]);assert.deepEqual(ids(panels[1],'waiting'),[]);
  assert.ok([...view.root.querySelectorAll('[data-queue-section]')].every(d=>d.tagName==='DETAILS' && !d.open));
  expandQueues(view,dom);
  assert.deepEqual(ids(panels[0],'history'),['failed','old']);assert.deepEqual(ids(panels[1],'history'),['latest','previous']);
  assert.deepEqual(ids(panels[0],'waiting'),['waiting']);assert.deepEqual(ids(panels[1],'waiting'),['queued']);

  const refs=panels[0].querySelector('[data-queue-id="active"]');
  assert.equal(refs.querySelector('a').getAttribute('href'),'#/sessions/session%2Fa');
  const deep=[...refs.querySelectorAll('a')].find(a=>a.textContent==='Deep Eval').getAttribute('href');
  assert.equal(deep,'#/evaluation/session%2Fa?analysis=snapshot%2Fa&evaluation=eval%2Fa&run=run%2Fa');
  const history=panels[0].querySelector('[data-queue-section="history"]');history.open=true;history.dispatchEvent(new dom.window.Event('toggle'));
  view.render();assert.equal(view.root.querySelector('.agent-queue-panel [data-queue-section="history"]').open,true);
  data.work_packages[0].state='succeeded';view.render();
  assert.equal(view.root.querySelector('.agent-queue-panel [data-queue-table="current"] [data-queue-id]').dataset.queueId,'failed');
 }finally{view.close();dom.window.close();}
});

test('Execution reassessment submits the exact work and agent revision',async()=>{
 const data=fixture();data.state='enabled';data.work_packages=[{id:'blocked-work',goal_id:'g',state:'blocked',objective:'Verify delivery',recovery:{attempts:3,exhausted:true}}];
 let sent;
 const {dom,view}=setup({json:async(path,options)=>{if(options?.body)sent={path,body:options.body};return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Re-evaluate recovery').click();await tick();
  assert.equal(sent.path,'/v1/agents/a/commands');assert.equal(sent.body.type,'recover');
  assert.equal(sent.body.expected_revision,data.revision);assert.equal(sent.body.payload.work_package_id,'blocked-work');
 }finally{view.close();dom.window.close();}
});

test('Recovery uses the latest snapshot when an editor keeps an older button mounted',async()=>{
 const data=fixture();data.revision=17;data.work_packages=[{id:'w',state:'blocked',objective:'Verify delivery'}];
 const posts=[];
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body)posts.push(options.body);
  return structuredClone(path==='/v1/agents'?{agents:[data]}:data);
 }});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  const recover=[...view.root.querySelectorAll('button')].find(b=>b.textContent==='Re-evaluate recovery');
  const editor=document.createElement('textarea');view.root.append(editor);editor.focus();
  data.revision=18;await view.refresh();
  assert.ok(recover.isConnected);assert.equal(view.detail.revision,18);
  recover.click();await tick();
  assert.equal(posts.length,1);assert.equal(posts[0].expected_revision,18);
  assert.equal(posts[0].payload.work_package_id,'w');
 }finally{view.close();dom.window.close();}
});

test('Recovery cannot be submitted twice while its first request or refreshed button is pending',async()=>{
 const data=fixture();data.work_packages=[{id:'w',state:'blocked',objective:'Verify delivery'}];
 const posts=[];let release;
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body){posts.push(options.body);return new Promise(resolve=>release=resolve);}
  return structuredClone(path==='/v1/agents'?{agents:[data]}:data);
 }});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  const recover=()=>[...view.root.querySelectorAll('button')].find(b=>b.textContent==='Re-evaluate recovery');
  const first=recover();first.click();assert.ok(first.disabled);first.click();
  data.revision++;await view.refresh();recover().click();
  assert.equal(posts.length,1);
  release(data);await tick();assert.equal(view.pendingAction,null);
 }finally{release?.(data);view.close();dom.window.close();}
});

test('A recovery conflict refreshes state without automatically replaying the command',async()=>{
 const data=fixture();data.revision=17;data.work_packages=[{id:'w',state:'blocked',objective:'Verify delivery'}];
 const posts=[];
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body){
   posts.push(options.body);
   if(posts.length===1){data.revision=18;throw Object.assign(new Error('Revision conflict; current revision is 18'),{status:409});}
  }
  return structuredClone(path==='/v1/agents'?{agents:[data]}:data);
 }});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  const recover=()=>[...view.root.querySelectorAll('button')].find(b=>b.textContent==='Re-evaluate recovery');
  recover().click();await tick();
  assert.equal(posts.length,1);assert.equal(view.detail.revision,18);
  assert.match(view.root.querySelector('.agent-error').textContent,/Revision conflict/);
  recover().click();await tick();
  assert.equal(posts.length,2);assert.equal(posts[1].expected_revision,18);
  assert.notEqual(posts[0].command_id,posts[1].command_id);
 }finally{view.close();dom.window.close();}
});

test('An older recovery button cannot act on a task that has already succeeded',async()=>{
 const data=fixture();data.work_packages=[{id:'w',state:'blocked',objective:'Verify delivery'}];let posts=0;
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body)posts++;
  return structuredClone(path==='/v1/agents'?{agents:[data]}:data);
 }});
 try{
  await view.open();await view.select('a');view.tab='Work';view.render();
  const recover=[...view.root.querySelectorAll('button')].find(b=>b.textContent==='Re-evaluate recovery');
  const editor=document.createElement('textarea');view.root.append(editor);editor.focus();
  data.revision++;data.work_packages[0].state='succeeded';await view.refresh();
  recover.click();await tick();
  assert.equal(posts,0);assert.match(view.root.querySelector('.agent-error').textContent,/no longer needs recovery/);
 }finally{view.close();dom.window.close();}
});

test('Goal work packages link to their session and show execution metrics',()=>{
 const {dom,view}=setup({});const root=document.createElement('div');
 try{
  view.renderGoalWork(root,{work_packages:[{goal_id:'g',objective:'First',reason:'Establish the capability baseline for the implementation plan',state:'running',session_id:'s/1',execution_seconds:75,actual_tokens:1234},
   {goal_id:'g',objective:'Pending',state:'pending'}]},{id:'g'});
  const table=root.querySelector('.agent-goal-work-table');
  assert.deepEqual([...table.querySelectorAll('th')].map(x=>x.textContent),['Work package','Status','Execution time','Tokens used']);
  const rows=table.tBodies[0].rows;
  assert.equal(rows[0].cells[0].querySelector('a'),null);
  assert.match(rows[0].cells[0].textContent,/Goal contribution: Establish the capability baseline for the implementation plan/);
  assert.doesNotMatch(table.textContent,/Orchestration rationale/);
  assert.equal(rows[0].cells[1].querySelector('a').getAttribute('href'),'#/sessions/s%2F1');
  assert.equal(rows[0].cells[2].textContent,'1 m 15 s');assert.equal(rows[0].cells[3].textContent,(1234).toLocaleString());
  assert.equal(rows[1].cells[1].querySelector('a'),null);assert.equal(rows[1].cells[2].textContent,'—');
 }finally{view.close();dom.window.close();}
});

test('Goal metrics fall back to Session snapshots with older servers',async()=>{
 const calls=[];const {dom,view}=setup({json:async path=>{calls.push(path);return {run:{active_seconds:75},token_budget:{used:1234}};}});
 try{
  const detail={work_packages:[{session_id:'s/1'},{session_id:'s/1'},{session_id:'s/2',execution_seconds:9,actual_tokens:8}]};
  await view.fillSessionMetrics(detail);
  assert.deepEqual(calls,['/v1/sessions/s%2F1/snapshot']);
  assert.equal(detail.work_packages[0].execution_seconds,75);assert.equal(detail.work_packages[1].actual_tokens,1234);
  assert.equal(detail.work_packages[2].actual_tokens,8);
  await view.fillSessionMetrics({work_packages:[{session_id:'s/1'}]});assert.equal(calls.length,1);
 }finally{view.close();dom.window.close();}
});


test('Legacy planning migration previews effects before applying the versioned command',async()=>{
 const data=fixture();data.planning_engine=1;
 const writes=[];
 const {dom,view}=setup({json:async(path,options)=>{
  if(path.endsWith('/planning/migration')){
   if(options?.body){writes.push(options.body);data.planning_engine=2;return {migrated:true};}
   return {agent_id:'a',revision:7,retire_work_ids:['w1','w2'],preserve_completed_goal_ids:['g1'],blockers:[]};
  }
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.ok(![...view.root.querySelectorAll('button')].some(b=>b.textContent==='Apply planning migration'));
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Review planning migration').click();await tick();
  assert.equal(writes.length,0);assert.match(view.root.textContent,/Replace 2 unfinished work contracts; preserve 1 completed goals/);
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Apply planning migration').click();await tick();
  assert.equal(writes.length,1);assert.equal(writes[0].expected_revision,7);
 }finally{view.close();dom.window.close();}
});


test('Planning validation diagnostics are shown once when already present in the waiting reason',async()=>{
 const data=fixture();data.planning_engine=2;
 data.role.long_term_objectives=[{id:'primary',desired_outcome:'Inspect implementation',stage_planning:{mode:'autonomous'}}];
 const issue={path:'/source_refs',message:'Unknown evidence IDs; use the registered citation IDs'};
 data.objective_planning=[{id:'p',objective_id:'primary',revision:5,state:'waiting',reason:`${issue.path}: ${issue.message}`,
  blocker:{code:'MODEL_PROTOCOL',details:{issues:[issue]}}}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.equal(view.root.textContent.split(issue.message).length-1,1);
  assert.match(view.root.textContent,/Planning needs correction/);
  assert.doesNotMatch(view.root.textContent,/Waiting for review/);
 }finally{view.close();dom.window.close();}
});

test('Budget waiting shows the allowance and automatic reset instead of review',async()=>{
 const data=fixture();data.planning_engine=2;data.role.timezone='Asia/Shanghai';
 data.role.long_term_objectives=[{id:'primary',desired_outcome:'Inspect implementation',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{id:'p',objective_id:'primary',revision:14,state:'waiting',revision_requested:true,
  reason:'Agent daily token budget exhausted: internal details',next_review_at:'2026-11-09T16:00:00+00:00',
  blocker:{code:'PLANNING_BUDGET',recovery:'wait_budget',details:{scopes:[{
   scope:'daily',used:977754,limit:1000000,remaining:22246,requested:133083,
  }]}}}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');view.tab='Goals';view.render();
  assert.match(view.root.textContent,/Waiting for daily budget/);
  assert.ok(view.root.textContent.includes(`${(977754).toLocaleString()} / ${(1000000).toLocaleString()} tokens used today`));
  assert.ok(view.root.textContent.includes(`must reserve ${(133083).toLocaleString()} tokens`));
  assert.match(view.root.textContent,/Automatic budget check after/);
  assert.match(view.root.textContent,/plan revision is saved and will continue automatically/);
  assert.doesNotMatch(view.root.textContent,/Waiting for review|Next review:|A plan revision is pending|internal details/);
 }finally{view.close();dom.window.close();}
});

test('Planning block opens the active phase, preserves expansion and updates its status',async()=>{
 const data=fixture();data.planning_engine=2;data.view='goals';data.role.timezone='Asia/Shanghai';
 data.role.long_term_objectives=[{id:'primary',desired_outcome:'Build next stage',stage_planning:{mode:'autonomous'}},
  {id:'other',desired_outcome:'Other objective',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'primary',revision:1,state:'ready'}];
 data.planning_activity=[{id:'run-1',objective_id:'primary',kind:'unified_plan',state:'planning',created_at:'2026-11-10T01:00:00Z',events:[]},
  {id:'run-other',objective_id:'other',kind:'stage_review',state:'committed',reason:'Other review result',events:[]}];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');await view.changeTab('Goals');
  let activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.tagName,'DETAILS');
  assert.equal(activity.open,true);
  assert.ok(activity.closest('.agent-roadmap'));
  assert.match(activity.querySelector('summary').textContent,/Planning.*Preparing plan/);
  assert.doesNotMatch(activity.querySelector('summary').textContent,/Planning started|Draft output/);
  assert.match(activity.textContent,/Planning started/);
  assert.doesNotMatch(activity.textContent,/Other review result/);
  data.planning_activity[0].stream={state:'streaming',streaming:true,attempt:2,channels:{content:{text:'draft <img src=x>',characters:123}}};
  data.planning_activity[0].events=[
   {type:'plan.protocol.rejected',at:'2026-11-10T01:01:00Z',attempt:1,message:'Output truncated <img src=x>'},
   {type:'plan.protocol.retrying',at:'2026-11-10T01:01:00Z',attempt:1},
   {type:'plan.protocol.requesting',at:'2026-11-10T01:01:01Z',attempt:2}];
  await view.refresh();activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.open,true); // Polling preserves the active phase expansion.
  assert.match(activity.querySelector('summary').textContent,/Receiving planning draft/);
  activity.open=true;activity.dispatchEvent(new dom.window.Event('toggle'));
  data.planning_activity[0].stream.channels.content={text:'new live draft',characters:456};
  await view.refresh();activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.open,true);
  assert.match(activity.textContent,/new live draft/);
  assert.equal(view.root.querySelector('[data-planning-objective="other"]').open,true);
  assert.match(activity.textContent,/Receiving planning draft/);
  assert.match(activity.textContent,/456 characters/);
  assert.match(activity.textContent,/Draft output is provisional/);
  assert.doesNotMatch(activity.textContent,/work packages published/);
  assert.match(activity.textContent,/Attempt 1 · Response rejected/);
  assert.match(activity.textContent,/Retrying with correction feedback/);
  assert.match(activity.textContent,/Attempt 2 · Waiting for the planning model/);
  assert.equal(activity.querySelector('img'),null);
  data.planning_activity[0].state='committed';
  data.planning_activity[0].outcome={action:'propose_stage',goal_count:2,work_package_count:3,reason:'Concrete next delivery'};
  data.planning_activity[0].events.push({type:'plan.protocol.completed',at:'2026-11-10T01:02:00Z',attempt:2},
   {type:'plan.finished',at:'2026-11-10T01:02:00Z'});
  await view.refresh();activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.open,true);
  assert.match(activity.querySelector('summary').textContent,/Plan published/);
  assert.match(activity.textContent,/Plan validation passed/);assert.match(activity.textContent,/Decision recorded/);
  activity.open=false;activity.dispatchEvent(new dom.window.Event('toggle'));
  assert.doesNotMatch(activity.textContent,/Planning in progress/);
  assert.match(activity.textContent,/2 goals · 3 work packages published/);
  assert.match(activity.textContent,/dispatch queue/);
  assert.doesNotMatch(activity.textContent,/Receiving planning draft/);
  data.planning_activity[0].outcome={action:'wait',reason:'No valuable gap remains',next_review_at:'2026-11-10T02:00:00Z'};
  await view.refresh();activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.open,false);
  assert.match(activity.querySelector('summary').textContent,/Waiting for the next check/);
  assert.match(activity.textContent,/No valuable gap remains/);
  assert.match(activity.querySelector('.agent-plan-explanation').textContent,/Plan next stage completed with a decision to wait/);
  assert.doesNotMatch(activity.textContent,/No active planning/);
  assert.match(activity.querySelector('.agent-plan-next-check').textContent,/Next check:.*10:00:00/);
  assert.match(activity.textContent,/Next check:/);
  assert.doesNotMatch(activity.textContent,/work packages published/);
 }finally{view.close();dom.window.close();}
});


test('Planning direction conflicts show a pending question and submit a revision-checked answer',async()=>{
 const data=fixture();data.planning_engine=2;data.view='goals';let sent;
 data.role.long_term_objectives=[{id:'primary',desired_outcome:'Improve navigation',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'primary',revision:7,state:'awaiting_input',question:{id:'direction',revision:7,
  text:'Prioritize loading speed or selection feedback?',options:['Loading speed','Selection feedback']}}];
 data.planning_activity=[{id:'run-question',objective_id:'primary',kind:'unified_plan',state:'committed',
  outcome:{action:'request_input',reason:'The proposed delivery repeats existing work',goal_count:0,work_package_count:0},
  events:[{type:'plan.protocol.rejected',attempt:2,code:'plan_direction',message:'Existing navigation result overlaps'},
   {type:'plan.protocol.clarification',attempt:2}]}];
 const {dom,view}=setup({json:async(path,options)=>{
  if(options?.body){sent=options.body;return {};}
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');await view.changeTab('Goals');
  assert.match(view.root.textContent,/Business direction: Existing navigation result overlaps/);
  assert.match(view.root.textContent,/Waiting for a direction decision/);
  assert.match(view.root.textContent,/Prioritize loading speed or selection feedback/);
  assert.doesNotMatch(view.root.textContent,/Planning failed|0 work packages published/);
  view.root.querySelector('[name="answer"]').value='Loading speed';
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='Submit stage answer').click();await tick();
  assert.equal(sent.type,'answer');assert.equal(sent.expected_revision,7);
  assert.equal(sent.question_id,'direction');assert.equal(sent.question_revision,7);assert.equal(sent.answer,'Loading speed');
 }finally{view.close();dom.window.close();}
});

test('Planning separates the leased run from history and formats published tasks without exposing raw drafts',async()=>{
 const data=fixture();data.planning_engine=2;data.view='goals';
 data.role.long_term_objectives=[{id:'primary',desired_outcome:'Deliver',stage_planning:{mode:'autonomous'}}];
 data.goals=[{id:'g1',objective:'First goal',state:'active',acceptance:[]},{id:'g2',objective:'Second goal',state:'active',acceptance:[]}];
 data.planning_activity=[
  {id:'newer',objective_id:'primary',kind:'work_plan',goal_id:'g2',state:'committed',is_current:false,
   outcome:{action:'work_plan',reason:'**Validated** delivery',goal_count:0,work_package_count:1},events:[],
   stream:{channels:{content:{text:'{"private_draft":true}',characters:22}}}},
  {id:'leased',objective_id:'primary',kind:'work_plan',goal_id:'g1',state:'planning',is_current:true,events:[]},
  {id:'stale',objective_id:'primary',kind:'work_plan',goal_id:'g2',state:'planning',is_current:false,events:[]}];
 data.work_packages=[{id:'w1',goal_id:'g2',agent_run_id:'newer',objective:'**Ship** the change',state:'running',session_id:'s/1'}];
 data.stages=[{id:'old',objective_id:'primary',title:'Old stage',state:'completed',goal_ids:[],acceptance:[]},
  {id:'current',objective_id:'primary',title:'Current stage',state:'active',goal_ids:['g1'],acceptance:[]}];
 data.objective_planning=[{objective_id:'primary',stage_id:'current',state:'active'}];
 let historyCalls=0;
 const {dom,view}=setup({json:async path=>{
  if(path.endsWith('/stages/old/planning-history')){historyCalls++;return {stage_id:'old',planning_activity:data.planning_activity.filter(r=>r.id!=='leased')};}
  return path==='/v1/agents'?{agents:[data]}:data;
 }});
 try{
  await view.open();await view.select('a');await view.changeTab('Goals');
  let activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.querySelector('[data-planning-run]').dataset.planningRun,'leased');
  assert.match(activity.querySelector('[data-planning-run="leased"]').textContent,/Current run.*Work package planning.*Goal: First goal/s);
  assert.equal(activity.querySelector('[data-planning-run="newer"]'),null);
  assert.doesNotMatch(activity.textContent,/Planning history ·/);
  view.root.querySelector('[data-roadmap-node="old"]').click();await tick();
  activity=view.root.querySelector('[data-planning-stage="old"]');
  assert.ok(activity);assert.equal(historyCalls,1);
  assert.equal(activity.querySelector('[data-planning-run="leased"]'),null);
  const historical=activity.querySelector('[data-planning-run="newer"]');
  assert.equal(historical.parentElement.open,false);
  assert.match(historical.querySelector('.agent-plan-publication strong').textContent,/Plan published/);
  assert.equal(historical.querySelector('.agent-plan-publication .markdown strong').textContent,'Validated');
  assert.equal(historical.querySelector('.agent-plan-tasks strong').textContent,'Ship');
  assert.equal(historical.querySelector('.agent-plan-tasks a').getAttribute('href'),'#/sessions/s%2F1');
  assert.equal(historical.querySelector('.agent-plan-stream').open,false);
  assert.equal(historical.querySelector('.agent-plan-stream pre').textContent,'{"private_draft":true}');
  assert.match(activity.querySelector('[data-planning-run="stale"]').textContent,/not the current planning run/);
  const raw=historical.querySelector('.agent-plan-stream');raw.open=true;raw.dispatchEvent(new dom.window.Event('toggle'));
  await view.refresh();activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.equal(activity.querySelector('[data-planning-run="newer"] .agent-plan-stream').open,true);
  data.planning_activity=data.planning_activity.filter(r=>r.id!=='leased');
  await view.refresh();activity=view.root.querySelector('[data-planning-objective="primary"]');
  assert.match(activity.textContent,/Planning records for this stage/);
  assert.equal(historyCalls,1);
  [...view.root.querySelectorAll('button')].find(b=>b.textContent==='View current planning').click();
  assert.equal(view.root.querySelector('[data-planning-stage]'),null);
  assert.match(view.root.textContent,/Adjust route/);
  assert.match(activity.querySelector('[data-planning-run]').textContent,/Historical run/);
 }finally{view.close();dom.window.close();}
});

test('Roadmap follows running, review and next-stage planning, then selects the published stage',async()=>{
 const data=fixture();data.view='goals';data.planning_engine=2;
 data.role.long_term_objectives=[{id:'quality',desired_outcome:'Deliver navigation',stage_planning:{mode:'autonomous'}}];
 data.objective_planning=[{objective_id:'quality',state:'active',stage_id:'a',revision:1}];
 data.stages=[{id:'a',objective_id:'quality',title:'Stage A',state:'active',goal_ids:['ga'],acceptance:[]}];
 data.goals=[{id:'ga',stage_id:'a',objective:'First delivery',state:'active',acceptance:[]}];
 data.planning_activity=[];
 const {dom,view}=setup({json:async path=>path==='/v1/agents'?{agents:[data]}:data});
 try{
  await view.open();await view.select('a');await view.changeTab('Goals');
  const phase=()=>view.root.querySelector('.agent-roadmap').dataset.deliveryPhase;
  const planning=()=>view.root.querySelector('[data-planning-objective="quality"]');
  assert.equal(phase(),'stage_running');assert.equal(planning().open,false);
  assert.ok(view.root.querySelector('[data-stage-id="a"]'));
  assert.equal(planning().parentElement,view.root.querySelector('.agent-roadmap'));
  assert.doesNotMatch(view.root.textContent,/Current state & planning basis/);
  assert.equal(view.root.querySelectorAll('.agent-roadmap-transition').length,2);
  data.goals[0].state='completed';
  data.planning_activity=[{id:'review',objective_id:'quality',stage_id:'a',kind:'unified_plan',phase:'stage_review',state:'planning',is_current:true,
   stream:{state:'streaming',channels:{content:{text:'Reviewing evidence',characters:18}}},events:[]}];
  await view.refresh();assert.equal(phase(),'stage_review');assert.equal(planning().open,true);
  assert.match(planning().textContent,/Current run · Stage review/);
  assert.match(planning().textContent,/Receiving planning draft/);
  data.planning_activity[0].state='failed';data.planning_activity[0].is_current=false;
  data.planning_activity[0].reason='Review model failed';
  await view.refresh();assert.equal(phase(),'stage_review');assert.match(planning().textContent,/Review model failed/);
  data.planning_activity[0].state='committed';data.planning_activity[0].outcome={action:'review_stage',reason:'Evidence accepted'};
  data.planning_activity.push({id:'original',objective_id:'quality',kind:'unified_plan',phase:'plan_next_stage',state:'committed',is_current:false,
   outcome:{action:'propose_stage',stage_id:'a'},events:[]});
  data.stages[0].state='completed';data.objective_planning[0].state='ready';
  await view.refresh();assert.equal(phase(),'plan_next_stage');assert.equal(planning().open,true);
  assert.match(planning().querySelector('summary').textContent,/Plan next stage queued/);
  assert.doesNotMatch(planning().textContent,/Historical run · Stage review/);
  Object.assign(data.objective_planning[0],{state:'waiting',next_review_at:'2026-11-28T17:33:54Z'});
  await view.refresh();
  const step=()=>view.root.querySelector('[data-phase="plan_next_stage"][aria-current="step"]');
  assert.equal(step().dataset.state,'waiting');
  assert.match(step().textContent,/Waiting for scheduled review/);
  assert.doesNotMatch(planning().querySelector('summary').textContent,/Plan next stage|queued/);
  assert.match(planning().querySelector('.agent-plan-next-check').textContent,/Next check:/);
  data.objective_planning[0].state='awaiting_input';
  await view.refresh();
  assert.match(step().textContent,/Waiting for your answer/);
  assert.doesNotMatch(planning().textContent,/Plan next stage is queued/);
  data.objective_planning[0].state='ready';
  data.planning_activity.unshift({id:'next',objective_id:'quality',stage_id:'a',kind:'unified_plan',phase:'plan_next_stage',state:'planning',is_current:true,events:[]});
  await view.refresh();assert.match(planning().textContent,/Current run · Plan next stage/);
  view.root.querySelector('[data-roadmap-node="a"]').click();
  data.stages.push({id:'b',objective_id:'quality',title:'Stage B',state:'active',goal_ids:['gb'],acceptance:[]});
  data.goals.push({id:'gb',stage_id:'b',objective:'Next delivery',state:'active',acceptance:[]});
  data.objective_planning[0].stage_id='b';data.objective_planning[0].state='active';
  data.planning_activity[0].state='committed';data.planning_activity[0].is_current=false;
  data.planning_activity[0].outcome={action:'propose_stage',stage_id:'b',goal_count:1};
  await view.refresh();assert.equal(phase(),'stage_running');assert.equal(planning().open,false);
  assert.equal(view.root.querySelector('[data-roadmap-node="b"]').getAttribute('aria-pressed'),'true');
  assert.equal(view.root.querySelectorAll('.agent-roadmap-transition').length,2);
  assert.equal(view.root.querySelector('[data-roadmap-node="a"]').parentElement.nextElementSibling.querySelector('[data-roadmap-node]').dataset.roadmapNode,'b');
  assert.match(view.root.querySelector('.agent-roadmap-detail').textContent,/Next delivery/);
  view.root.querySelector('[data-roadmap-node="a"]').click();await view.refresh();
  assert.equal(view.root.querySelector('[data-roadmap-node="a"]').getAttribute('aria-pressed'),'true');
 }finally{view.close();dom.window.close();}
});

test('Session management table shows execution state so blocked sessions are identifiable',()=>{
 const {dom,view}=setup({});const root=document.createElement('div');
 try{
  const d=Object.assign(fixture(),{view:'work',execution:{runtime:[]},sessions:[
   {session_id:'s/1',work_package_id:'w1',taken_over:0,task_state:'paused',run_state:'suspended',work_state:'blocked',blocked_reason:'Plan revision limit reached; provide new input'},
   {session_id:'s/2',work_package_id:null,taken_over:0,task_state:'idle'}]});
  view.renderWork(root,d);
  const table=[...root.querySelectorAll('table')].find(t=>[...t.querySelectorAll('th')].some(th=>th.textContent==='Ownership'));
  assert.deepEqual([...table.querySelectorAll('th')].map(x=>x.textContent),['Session','State','Ownership','Actions']);
  const rows=table.tBodies[0].rows;
  assert.match(rows[0].cells[1].textContent,/Blocked/);
  assert.match(rows[0].cells[1].textContent,/Paused/);
  assert.equal(rows[0].cells[1].querySelector('[title]')?.getAttribute('title'),'Plan revision limit reached; provide new input');
  assert.match(rows[1].cells[1].textContent,/Idle/);
 }finally{view.close();dom.window.close();}
});

test('Skip is in the work package Status cell and sends the scoped command',async()=>{
 const data=fixture();data.planning_engine=2;
 data.work_packages=[{id:'w/blocked',goal_id:'g',state:'blocked',objective:'Blocked acceptance',session_id:'s'},
  {id:'done',goal_id:'g',state:'succeeded',objective:'Accepted'},
  {id:'old',goal_id:'g',state:'blocked',superseded_contract:true,objective:'Old contract'}];
 let sent;
 const {dom,view}=setup({json:async(path,options)=>{if(options?.body)sent={path,body:options.body};return path==='/v1/agents'?{agents:[data]}:data;}});
 try{
  await view.open();await view.select('a');
  const root=document.createElement('div');view.renderGoalWork(root,data,{id:'g'});
  const rows=root.querySelector('tbody').rows;
  assert.equal(root.querySelectorAll('button').length,1);
  assert.equal(rows[0].cells[1].querySelector('button').textContent,'Skip');
  assert.equal(rows[0].cells[1].querySelector('a button'),null);
  rows[0].cells[1].querySelector('button').click();await tick();
  assert.equal(sent.path,'/v1/agents/a/work-packages/w%2Fblocked/skip');
  assert.equal(sent.body.expected_revision,data.revision);
  view.tab='Work';view.render();
  assert.equal(view.root.querySelector('[data-queue-id="w/blocked"] td:nth-child(2) button').textContent,'Skip');
 }finally{view.close();dom.window.close();}
});
