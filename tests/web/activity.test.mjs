import assert from "node:assert/strict";
import test from "node:test";
import { JSDOM } from "jsdom";
import { FeedView } from "../../src/loom/web/assets/views/feed.mjs";
import { builtinPresenters } from "../../src/loom/web/assets/activity/presenters.mjs";
import { meaningfulFields, eventPresentation } from "../../src/loom/web/assets/activity/event-details.mjs";
import { renderVerificationArtifact } from "../../src/loom/web/assets/views/activity-row.mjs";
import {
  outputValue,
  modelText,
} from "../../src/loom/web/assets/activity/content.mjs";
const tick = () => new Promise((resolve) => setTimeout(resolve, 10));
test("acceptance feedback displays repair progress and groups replay by feedback identity", async () => {
  const {presentAcceptance, acceptanceDescriptor, isAcceptanceRound} = await import("../../src/loom/web/assets/activity/acceptance.mjs");
  const acceptance = {state: "needs_repair", attempts: 1, reason: "Source evidence missing",
    contract: {requirements: [{id: "source", description: "Verify source"}]},
    results: [{requirement_id: "source", status: "undetermined", reason: "Read source"}],
    decision: {outcome: "repair", reason_code: "ACCEPTANCE_REPAIR_REQUIRED"},
    feedback: {id: "feedback-1", state: "applied", repair_round: 1, repair_limit: 2}};
  const row = presentAcceptance({data: {acceptance}});
  assert.equal(row.title, "Repairing acceptance gaps");
  assert.equal(row.state, "running");
  const initial = {type: "acceptance.feedback.applied", run_id: "old", payload: {acceptance}};
  const replay = {...initial, run_id: "new"};
  assert.ok(isAcceptanceRound(initial));
  assert.equal(acceptanceDescriptor(initial).key, acceptanceDescriptor(replay).key);
  assert.equal(presentAcceptance({data: {acceptance: {...acceptance, state: "passed", feedback: {...acceptance.feedback, state: "resolved"}}}}).state, "completed");
});

test("context compaction exposes the effective cap and retained evidence", () => {
  const view = eventPresentation("context.compacted", {before_chars: 30000, after_chars: 10000,
    effective_limit_chars: 24000, task_limit_chars: 2400000, plugin_limit_chars: 24000,
    schema_chars: 6420, reserve_chars: 2400, available_chars: 15180, headroom_chars: 5180,
    retained_exchanges: 1, excerpted_messages: 1});
  assert.match(view.subject, /67% saved/);
  const fields = Object.fromEntries(view.sections.map(s => [s.label, s.value]));
  assert.equal(fields["effective window chars"], "24000");
  assert.equal(fields["retained exchanges"], "1");
});
const event = (seq, type, payload = {}, run_id = "run") => ({
  seq,
  type,
  payload,
  run_id,
});
function setup(options = {}) {
  const dom = new JSDOM('<div id="feed"></div>');
  globalThis.document = dom.window.document;
  const root = document.getElementById("feed"),
    feed = new FeedView(root, options);
  return { dom, root, feed };
}
const observation = (value) => ({
  id: "obs",
  source: "tool",
  at: "2026-10-06",
  value,
});

test('paused run reasons stay inside Processing with full details available after snapshot restore', () => {
  const {dom, root, feed} = setup();
  const reason = 'Acceptance blocked: ' + 'Missing package.json evidence. '.repeat(30);
  try {
    feed.restore({snapshot: {session_id: 's', event_cursor: 10, task: {workspace: '/workspace'},
      run: {id: 'run', state: 'suspended', reason}}, events: []});
    const row = root.querySelector('.process-group [data-key="run-status"]');
    assert.ok(row);
    assert.ok(row.querySelector('summary').textContent.length < reason.length);
    row.open = true;
    row.dispatchEvent(new dom.window.Event('toggle'));
    assert.ok(row.textContent.includes(reason));
    feed.syncRunStatus({event_cursor: 10, run: {id: 'run', state: 'suspended', reason}});
    assert.equal(root.querySelectorAll('[data-key="run-status"]').length, 1);
  } finally {feed.destroy(); dom.window.close();}
});

test('Working and Processing show live character progress across SSE channels without counting replay twice', () => {
  const {dom, root, feed} = setup();
  const append = (seq, type, payload = {}) => feed.append(event(seq, type, {llm_call_id: 'call', ...payload}));
  try {
    append(1, 'llm.requested');
    const row = root.querySelector('[data-key="thought:call"]');
    const outcome = () => row.querySelector('.activity-outcome').textContent;
    assert.equal(outcome(), 'Waiting for response');
    append(2, 'llm.reasoning.delta', {offset: 0, delta: '思考😀'});
    assert.equal(outcome(), '3 chars received');
    append(3, 'llm.reasoning.delta', {offset: 1, delta: '考😀中'});
    assert.equal(outcome(), '4 chars received');
    append(4, 'llm.content.delta', {offset: 0, delta: '答'});
    append(5, 'llm.reasoning_context.delta', {offset: 0, delta: '摘要'});
    append(6, 'llm.tool_call.arguments.delta', {tool_call_id: 'tool1', offset: 0, delta: '{"x":'});
    append(7, 'llm.tool_call.arguments.delta', {tool_call_id: 'tool2', offset: 0, delta: '{}'});
    assert.equal(outcome(), '14 chars received');
    append(6, 'llm.tool_call.arguments.delta', {tool_call_id: 'tool1', offset: 0, delta: '{"x":'});
    assert.equal(outcome(), '14 chars received');
    assert.equal(root.querySelector('[data-key="thought:call"]'), row);
    assert.equal(root.querySelectorAll('.event-row').length, 1);
    assert.equal(row.open, false);
    assert.match(root.querySelector('.process-group > summary').textContent, /14 chars received/);
    assert.doesNotMatch(outcome(), /tokens/);
    append(8, 'llm.completed', {response: {usage: {prompt_tokens: 100, completion_tokens: 12, total_tokens: 112}}});
    assert.equal(outcome(), 'Done · 12 output tokens');
    assert.equal(row.classList.contains('running'), false);
    feed.append(event(9, 'llm.requested', {llm_call_id: 'next'}));
    const next = root.querySelector('[data-key="thought:next"] .activity-outcome');
    assert.equal(next.textContent, 'Waiting for response');
    feed.append(event(10, 'llm.content.delta', {llm_call_id: 'next', offset: 0, delta: 'hello'}));
    feed.append(event(11, 'llm.completed', {llm_call_id: 'next', response: {usage: {completion_tokens: 0, total_tokens: 0}}}));
    assert.equal(next.textContent, 'Done · 5 chars received');
  } finally {feed.destroy(); dom.window.close();}
});

test('stream progress restores truncated snapshot offsets and survives replay and failure', () => {
  const {dom, root, feed} = setup();
  const id = 'run:step:call';
  const delta = event(10, 'llm.content.delta', {llm_call_id: id, offset: 100, delta: '文😀'});
  try {
    feed.restore({snapshot: {
      run: {id: 'run'}, task: {workspace: '/workspace'},
      streams: {[`${id}:content`]: '文😀', [`${id}:tool_call.arguments:tool`]: '{}'},
      stream_origins: {[`${id}:content`]: 100, [`${id}:tool_call.arguments:tool`]: 20},
    }, events: [delta]});
    const row = root.querySelector('[data-key="thought:run:step:call"]');
    const outcome = () => row.querySelector('.activity-outcome').textContent;
    assert.equal(root.querySelectorAll('.event-row').length, 1);
    assert.equal(outcome(), '124 chars received');
    feed.append(delta);
    assert.equal(outcome(), '124 chars received');
    feed.append(event(11, 'llm.content.delta', {llm_call_id: id, offset: 102, delta: '新'}));
    assert.equal(outcome(), '125 chars received');
    feed.append(event(12, 'llm.failed', {llm_call_id: id, error: {message: 'Connection lost'}}));
    assert.equal(outcome(), 'Connection lost · 125 chars received');
  } finally {feed.destroy(); dom.window.close();}
});

const evidenceArtifact = () => ({
  assessment: {results: [{requirement_id: "speed", status: "satisfied", reason: "Check planetary orbital speeds"}], issues: []},
  contract: {requirements: [{id: "speed", description: "Compare orbital speeds with real values", verifier: "semantic", scope: ["src/data/planets.ts"]}]},
  binding_before: {candidate: "internal-fingerprint"},
  evidence: [
    {id: "candidate", content: "# Orbital analysis\n\nEarth speed matches the expected value.", sha256: "internal-digest"},
    {id: "tool:one", tool: "shell_execute", input: {command: "node check-speeds.js"},
      output: JSON.stringify({stdout: "Earth: 29.78 km/s", stderr: "", exit_code: 0})},
    {id: "tool:two", tool: "read_file", input: {path: "src/data/planets.ts"}, output: '{"content":"incomplete', truncated: true},
  ],
});

test('Fold all still collapses after delayed evidence adds nested disclosures', async () => {
  let resolve;
  const changes = [];
  const {dom, root, feed} = setup({
    onDetailsChange: state => changes.push(state),
    loadArtifact: () => new Promise(done => {resolve = done;}),
  });
  try {
    feed.append(event(1, 'artifact.created', {artifact: {kind: 'visual_evidence', sha256: 'bundle'}}));
    feed.toggleAll(); await tick();
    assert.equal(changes.at(-1).expanded, true);
    resolve({frames: [{id: 'first', width: 320, height: 240, artifact: {sha256: 'image'}}]});
    await tick();
    assert.ok(root.querySelector('.visual-evidence details'));
    assert.equal(root.querySelectorAll('details:not([open])').length, 0);
    feed.toggleAll(); await tick();
    assert.equal(root.querySelectorAll('details[open]').length, 0);
    assert.equal(changes.at(-1).expanded, false);
  } finally {feed.destroy(); dom.window.close();}
});

test('evidence arriving after Fold all stays folded', async () => {
  let resolve;
  const {dom, root, feed} = setup({loadArtifact: () => new Promise(done => {resolve = done;})});
  try {
    feed.append(event(1, 'artifact.created', {artifact: {kind: 'visual_evidence', sha256: 'bundle'}}));
    feed.toggleAll(true); await tick();
    feed.toggleAll(false);
    resolve({frames: [{id: 'first', width: 320, height: 240, artifact: {sha256: 'image'}}]});
    await tick();
    assert.equal(root.querySelectorAll('details[open]').length, 0);
    feed.toggleAll(true); await tick();
    assert.ok(root.querySelector('.visual-evidence details'));
    assert.equal(root.querySelectorAll('details:not([open])').length, 0);
  } finally {feed.destroy(); dom.window.close();}
});

test('visual evidence loads original screenshots on demand with normalized finding overlays', async () => {
  const {dom, root} = setup();
  const requests = [];
  const value = {frames: [{id: 'overview', width: 640, height: 480, artifact: {sha256: 'image-proof'}}],
    result: {reason: 'Duplicate body detected', findings: [{evidence_id: 'overview', region: [.1,.2,.3,.4], observation: 'Extra body'}]}};
  root.append(renderVerificationArtifact(value, async digest => {
    requests.push(digest); return {media_type: 'image/png', data_url: 'data:image/png;base64,iVBORw0KGgo='};
  }));
  assert.equal(root.querySelector('img'), null);
  root.querySelector('button').click(); await tick();
  assert.deepEqual(requests, ['image-proof']);
  assert.match(root.querySelector('img').src, /^data:image\/png;base64,/);
  assert.equal(root.querySelector('.visual-region').style.left, '10%');
  assert.match(root.textContent, /Duplicate body detected/);
  assert.equal(root.querySelector('details').open, false);
  assert.equal(renderVerificationArtifact({media_type:'image/png', data_url:'javascript:alert(1)'}), null);
  dom.window.close();
});

test('browser evidence events hydrate through the normal authenticated artifact loader', async () => {
  const loaded = [];
  const {dom, root, feed} = setup({loadArtifact: async digest => {
    loaded.push(digest); return {frames:[{id:'first',width:320,height:240,artifact:{sha256:'image'}}],url:'http://localhost:1234'};
  }});
  feed.append(event(1, 'artifact.created', {artifact:{kind:'visual_evidence',sha256:'bundle'}}));
  assert.equal(loaded.length, 0);
  feed.toggleAll(); await tick();
  assert.deepEqual(loaded, ['bundle']);
  assert.match(root.querySelector('.activity-title').textContent, /Browser screenshots saved/);
  assert.equal(root.querySelectorAll('.visual-frame').length, 1);
  dom.window.close();
});

test("verification artifacts lazily load readable goals, criteria, answers and actual tool output", async () => {
  const loaded = [];
  const {dom, root, feed} = setup({loadArtifact: async digest => {loaded.push(digest); return evidenceArtifact();}});
  feed.append(event(1, "artifact.created", {artifact: {kind: "business_assessment", sha256: "proof", relative_path: "artifacts/proof.json"}}));
  assert.equal(loaded.length, 0);
  assert.match(root.querySelector(".activity-title").textContent, /Verification evidence saved/);
  feed.toggleAll();
  await tick();
  assert.deepEqual(loaded, ["proof"]);
  const content = root.querySelector(".activity-content");
  for (const text of ["Check planetary orbital speeds", "Compare orbital speeds", "src/data/planets.ts", "Orbital analysis", "node check-speeds.js", "Earth: 29.78 km/s", "Recorded output was truncated"])
    assert.ok(content.textContent.includes(text), text);
  assert.doesNotMatch(content.textContent, /internal-fingerprint|internal-digest|artifacts\/proof.json/);
  assert.match(root.querySelector(".activity-subject").textContent, /1 checks · 3 evidence items/);
  const descriptor = [...feed.groups.values()][0].records.values().next().value.descriptor;
  assert.equal(descriptor.details.artifact.sha256, "proof");
  assert.equal(descriptor.details.artifact_content.binding_before.candidate, "internal-fingerprint");
  dom.window.close();
});

test("verification evidence dialogs use the same readable content and keep raw records optional", () => {
  const {dom} = setup();
  const view = renderVerificationArtifact(evidenceArtifact());
  assert.match(view.textContent, /Check planetary orbital speeds/);
  assert.match(view.textContent, /Earth: 29.78 km\/s/);
  assert.equal(view.querySelector("details").open, false);
  assert.doesNotMatch(view.textContent, /internal-fingerprint/);
  assert.equal(renderVerificationArtifact({report: "Ordinary report"}), null);
  const check = renderVerificationArtifact({contract: {requirements: [{description: "Tests pass"}]}, assessment: {results: [{status: "violated", reason: "Exit code 1"}]}, evidence: []});
  assert.match(check.textContent, /Tests pass/);
  assert.match(check.textContent, /Exit code 1/);
  dom.window.close();
});

test("proposed acceptance plans show descriptions, scopes and checks instead of snapshot metadata", async () => {
  const {dom, root, feed} = setup();
  feed.append(event(1, "acceptance.definition.proposed", {
    trace_id: "hidden-trace", at: "hidden-time", goal_digest: "hidden-digest",
    acceptance: {reason: "Preparing plan", contract: {requirements: [{description: "Old criterion"}]}},
    proposal: {requirements: [
      {id: "planet-data-review", description: "Examine the default planetary orbital parameters <script>bad()</script>",
        scope: ["src/data/planets.ts"], verifier: "semantic", check: {}},
      {id: "tests", description: "Orbital regression tests pass", scope: ["tests/orbit.test.ts"], verifier: "command",
        check: {input: {argv: ["npm", "test"]}}},
    ], issues: ["Real-world source still needed"]},
  }));
  feed.toggleAll();
  await tick();
  const content = root.querySelector(".activity-content");
  assert.match(root.querySelector(".activity-title").textContent, /Proposed success definition/);
  assert.match(content.textContent, /Examine the default planetary orbital parameters/);
  assert.match(content.textContent, /Scope: src\/data\/planets.ts/);
  assert.match(content.textContent, /Review the result and supporting evidence/);
  assert.match(content.textContent, /npm test/);
  assert.match(content.textContent, /Real-world source still needed/);
  assert.doesNotMatch(content.textContent, /Old criterion|hidden-trace|hidden-time|hidden-digest/);
  assert.equal(content.querySelector("script"), null);
  dom.window.close();
});

test("other events expose nested objectives, errors and evidence with bounded metadata-free fallback", () => {
  const presenters = builtinPresenters();
  const show = (eventType, details) => presenters.present({eventType, details});
  const workflow = show("workflow.node.started", {workflow: {active: "step", workflow: {nodes: [
    {id: "step", objective: "Find the root cause", status: "running"},
  ]}}, trace_id: "internal-trace"});
  assert.equal(workflow.subject, "Find the root cause");
  assert.match(JSON.stringify(workflow.sections), /Find the root cause/);
  const workspace = show("workspace.probed", {profile: {workspace: "present", files: ["package.json"],
    configuration: [{path: "package.json", excerpt: '"test": "vitest"', excerpt_sha256: "internal-digest"}], limitations: ["Inventory bounded"]}});
  assert.match(JSON.stringify(workspace.sections), /vitest/);
  assert.match(JSON.stringify(workspace.sections), /Inventory bounded/);
  assert.doesNotMatch(JSON.stringify(workspace.sections), /internal-digest/);
  const generic = show("custom.completed", {trace_id: "internal-trace", result: {
    findings: [{description: "The configuration caused the timeout", evidence: {path: "config.yaml", reason: "Timeout is too short"}}],
    error: {message: "Connection timed out", remediation: {description: "Increase the request timeout"}},
  }});
  assert.match(JSON.stringify(generic.sections), /The configuration caused the timeout/);
  assert.match(JSON.stringify(generic.sections), /Increase the request timeout/);
  assert.doesNotMatch(JSON.stringify(generic.sections), /internal-trace/);
  const limited = meaningfulFields({metadata: {description: "Internal only"}, results: Array.from({length: 100}, () => ({description: "Finding"}))});
  assert.match(limited.at(-1).value, /Preview shortened/);
  assert.ok(limited.length <= 41);
  assert.doesNotMatch(JSON.stringify(limited), /Internal only/);
});

test("real Observation envelopes decode into meaningful command, read and edit details", () => {
  const presenters = builtinPresenters();
  const show = (name, input, output) =>
    presenters.present(
      {
        kind: "tool",
        details: { tool_id: name, input, output: observation(output) },
      },
      { workspace: "/workspace" },
    );
  const read = show(
    "read_file",
    { path: "/workspace/main.py" },
    { content: "one\ntwo", truncated: true },
  );
  assert.equal(read.subject, "main.py");
  assert.match(read.outcome, /2 lines · truncated/);
  assert.equal(read.sections[1].kind, "lines");
  const command = show(
    "shell_execute",
    { command: "pytest", cwd: "/other" },
    { exit_code: 2, stderr: "bad config" },
  );
  assert.equal(command.state, "failed");
  assert.equal(command.outcome, "Failed · exit 2");
  assert.equal(
    command.sections.find((section) => section.label === "Directory").value,
    "/other",
  );
  const edit = show(
    "edit_file",
    { path: "main.py" },
    { replacements: 1, diff: "-bad\n+good" },
  );
  assert.equal(edit.sections[1].kind, "diff");
  assert.equal(edit.outcome, "1 replacements");
  assert.equal(
    outputValue({ ok: true, value: observation({ exit_code: 0 }) }).exit_code,
    0,
  );
});

test("action protocol and partial JSON do not leak into readable model text", () => {
  assert.equal(
    modelText({
      content:
        '{"reasoning": "Inspect configuration", "action": {"kind":"tool"}}',
    }),
    "Inspect configuration",
  );
  assert.equal(modelText({ content: '{"action":' }), "");
  assert.equal(modelText({ content: '```json\n{"action":' }), "");
});

test("scoped concurrent calls and newest-first replay keep the correct inputs and final states", () => {
  const { dom, root, feed } = setup();
  const records = [
    event(1, "tool.started", {
      trace_id: "a",
      tool_call_id: "same",
      tool_id: "read_file",
      input: { path: "a.py" },
    }),
    event(2, "tool.started", {
      trace_id: "b",
      tool_call_id: "same",
      tool_id: "shell_execute",
      input: { command: "false" },
    }),
    event(3, "tool.completed", {
      trace_id: "b",
      tool_call_id: "same",
      tool_id: "shell_execute",
      output: observation({ exit_code: 1 }),
    }),
    event(4, "tool.completed", {
      trace_id: "a",
      tool_call_id: "same",
      tool_id: "read_file",
      output: observation({ content: "a" }),
    }),
  ];
  for (const value of records.toReversed()) feed.present(value);
  feed.orderRecords();
  assert.equal(root.querySelectorAll(".event-row").length, 2);
  assert.match(
    root.querySelector('[data-key="a:tool:same"]').textContent,
    /a.py/,
  );
  assert.match(
    root.querySelector('[data-key="b:tool:same"]').textContent,
    /false.*Failed/,
  );
  dom.window.close();
});

test("stable details and manual process state survive deltas; raw records are lazy and complete", async () => {
  const { dom, root, feed } = setup();
  feed.append(event(1, "run.started"));
  feed.append(
    event(2, "tool.started", {
      tool_id: "shell_execute",
      tool_call_id: "cmd",
      input: { command: "echo hello" },
    }),
  );
  const process = root.querySelector(".process-group");
  assert.equal(process.open, true);
  const row = root.querySelector(".event-row");
  row.open = true;
  await tick();
  const commandNode = row.querySelector(".activity-section");
  const button = row.querySelector("button");
  button.focus();
  feed.append(
    event(3, "tool.completed", {
      tool_id: "shell_execute",
      tool_call_id: "cmd",
      output: observation({ exit_code: 0, stdout: "hello" }),
    }),
  );
  assert.equal(row.querySelector(".activity-section"), commandNode);
  assert.equal(document.activeElement, button);
  assert.equal(root.querySelector(".event-detail-tabs"), null);
  assert.equal(root.querySelector(".activity-raw-content"), null);
  button.click();
  await tick();
  const inspector = document.querySelector("dialog");
  assert.ok(inspector);
  assert.match(inspector.querySelector("pre").textContent, /echo hello/);
  assert.match(inspector.querySelector("pre").textContent, /tool.completed/);
  inspector.querySelector("header button").click();
  assert.equal(document.activeElement, button);
  process.querySelector("summary").click();
  assert.equal(process.open, false);
  feed.append(event(4, "llm.requested", { llm_call_id: "next" }));
  assert.equal(process.open, false);
  process.querySelector("summary").click();
  feed.append(event(5, "run.completed"));
  assert.equal(process.open, true);
  dom.window.close();
});

test("artifact hydration updates the same summary, handles failures and keeps evidence available", async () => {
  let loads = 0;
  const { dom, root, feed } = setup({
    loadArtifact: async () => {
      loads++;
      return {
        tool_id: "shell_execute",
        input: { command: "check" },
        output: observation({ exit_code: 2, stderr: "Missing file" }),
      };
    },
  });
  feed.append(
    event(1, "tool.completed", {
      tool_id: "shell_execute",
      tool_call_id: "cmd",
      artifact: { sha256: "full" },
    }),
  );
  assert.equal(loads, 0);
  assert.match(root.textContent, /Result pending load/);
  root.querySelector(".event-row").open = true;
  await tick();
  assert.equal(loads, 1);
  assert.match(
    root.querySelector(".event-row > summary").textContent,
    /check.*Failed · exit 2/,
  );
  assert.match(
    root.querySelector(".process-group > summary").textContent,
    /check.*Failed · exit 2/,
  );
  assert.match(root.textContent, /Missing file/);
  dom.window.close();
});

test("continuous reads fold together but failure boundaries and plan revisions are preserved", () => {
  const { dom, root, feed } = setup();
  for (const seq of [1, 2])
    feed.append(
      event(seq, "tool.completed", {
        tool_id: "read_file",
        tool_call_id: String(seq),
        input: { path: `${seq}.py` },
        output: observation({ content: "x" }),
      }),
    );
  assert.equal(root.querySelectorAll(".activity-batch").length, 1);
  feed.append(
    event(3, "tool.failed", {
      tool_id: "read_file",
      tool_call_id: "3",
      error: { message: "Missing" },
    }),
  );
  feed.append(
    event(4, "tool.completed", {
      tool_id: "read_file",
      tool_call_id: "4",
      output: "x",
    }),
  );
  assert.equal(root.querySelectorAll(".activity-batch .event-row").length, 2);
  assert.equal(root.querySelectorAll(".event-row").length, 4);
  feed.append(
    event(5, "plan.updated", {
      trace_id: "a",
      plan_id: "plan",
      plan: { items: [{ content: "Inspect", status: "pending" }] },
    }),
  );
  feed.append(
    event(6, "plan.updated", {
      trace_id: "b",
      plan_id: "plan",
      plan: { items: [{ content: "Inspect", status: "completed" }] },
    }),
  );
  feed.toggleAll();
  assert.equal(root.querySelectorAll(".activity-plan").length, 1);
  assert.match(root.querySelector(".activity-plan").textContent, /completed/);
  dom.window.close();
});

test("user reading above the bottom is not dragged by new actions", () => {
  const { dom, root, feed } = setup();
  feed.append(event(1, "run.started"));
  const rows = root.querySelector(".process-records");
  Object.defineProperties(rows, {
    scrollHeight: { value: 1000 },
    clientHeight: { value: 300 },
  });
  rows.scrollTop = 50;
  feed.append(
    event(2, "tool.started", { tool_id: "read_file", tool_call_id: "read" }),
  );
  assert.equal(rows.scrollTop, 50);
  assert.equal(root.querySelector(".process-new-progress").hidden, false);
  root.querySelector(".process-new-progress").click();
  assert.equal(rows.scrollTop, 1000);
  dom.window.close();
});

test("plan calls remain visible alongside the current checklist with their own raw evidence", async () => {
  const { dom, root, feed } = setup();
  feed.append(
    event(1, "plan.updated", {
      plan_id: "p",
      plan: { items: [{ content: "Inspect", status: "completed" }] },
    }),
  );
  feed.append(
    event(2, "tool.completed", {
      tool_id: "update_plan",
      tool_call_id: "good",
      input: { items: [] },
      output: observation({ accepted: true }),
    }),
  );
  feed.append(
    event(3, "tool.completed", {
      tool_id: "update_plan",
      tool_call_id: "blocked",
      output: observation({ accepted: false, message: "Invalid transition" }),
    }),
  );
  assert.equal(root.querySelectorAll(".event-row").length, 3);
  assert.ok(root.querySelector('[data-key="tool:blocked"].failed'));
  const plan = root.querySelector('[data-key="tool:good"]');
  plan.open = true;
  await tick();
  plan.querySelector("button").click();
  await tick();
  assert.match(
    plan.querySelector(".activity-tool").textContent,
    /Tool · update_plan/,
  );
  assert.match(document.querySelector("dialog pre").textContent, /good/);
  feed.inspector.close();
  dom.window.close();
});

test("a stale artifact response cannot replace the newest tool result", async () => {
  const callbacks = {};
  const { dom, root, feed } = setup({
    loadArtifact: (digest) =>
      new Promise((resolve) => {
        callbacks[digest] = resolve;
      }),
  });
  feed.append(
    event(1, "tool.started", {
      tool_call_id: "call",
      tool_id: "read_file",
      artifact: { sha256: "old" },
    }),
  );
  root.querySelector(".event-row").open = true;
  await tick();
  feed.append(
    event(2, "tool.completed", {
      tool_call_id: "call",
      tool_id: "read_file",
      artifact: { sha256: "new" },
    }),
  );
  callbacks.old({ output: observation({ content: "stale" }) });
  await tick();
  callbacks.new({ output: observation({ content: "latest" }) });
  await tick();
  assert.match(root.textContent, /latest/);
  assert.doesNotMatch(root.textContent, /stale/);
  dom.window.close();
});

test("new model text preserves an active text selection until the reader releases it", async () => {
  const { dom, root, feed } = setup();
  feed.append(
    event(1, "llm.reasoning.delta", {
      llm_call_id: "model",
      delta: "Inspect config",
    }),
  );
  const row = root.querySelector(".event-row");
  row.open = true;
  await tick();
  const paragraph = row.querySelector(".markdown p");
  const range = document.createRange();
  range.selectNodeContents(paragraph);
  document.getSelection().addRange(range);
  feed.append(
    event(2, "llm.reasoning.delta", {
      llm_call_id: "model",
      offset: 14,
      delta: " carefully",
    }),
  );
  assert.equal(row.querySelector(".markdown p"), paragraph);
  assert.equal(document.getSelection().toString(), "Inspect config");
  document.getSelection().removeAllRanges();
  document.dispatchEvent(new dom.window.Event("selectionchange"));
  assert.match(row.textContent, /Inspect config carefully/);
  dom.window.close();
});

test("running process summary shows live elapsed time alongside the latest activity", () => {
  const { dom, root, feed } = setup();
  try {
    feed.append({
      ...event(1, "run.started"),
      at: new Date(Date.now() - 65000).toISOString(),
    });
    feed.append(
      event(2, "tool.started", {
        tool_call_id: "t",
        tool_id: "read_file",
        input: { path: "a.py" },
      }),
    );
    const summary = root.querySelector(".process-group > summary").textContent;
    assert.match(summary, /Processing · 1m 5s · /);
    assert.match(summary, /a\.py/);
  } finally {
    feed.destroy();
    dom.window.close();
  }
});

test("running elapsed time ticks every second and stops when the run completes", (t) => {
  const { dom, root, feed } = setup();
  t.mock.timers.enable({ apis: ["setInterval", "Date"], now: 100000 });
  try {
    feed.append({ ...event(1, "run.started"), at: "1970-01-01T00:00:00Z" });
    const summary = () =>
      root.querySelector(".process-group > summary").textContent;
    assert.match(summary(), /Processing · 1m 40s/);
    t.mock.timers.tick(21000);
    assert.match(summary(), /Processing · 2m 1s/);
    feed.append({
      ...event(2, "run.completed"),
      at: new Date(121000).toISOString(),
    });
    assert.match(summary(), /2m 1s elapsed/);
    assert.equal(feed.ticker, null);
    t.mock.timers.tick(5000);
    assert.match(summary(), /2m 1s elapsed/);
  } finally {
    feed.destroy();
    dom.window.close();
  }
});

test("restored running process shows elapsed time from its started milestone", () => {
  const { dom, root, feed } = setup();
  try {
    feed.restore({
      snapshot: {
        session_id: "s",
        event_cursor: 5,
        task: { workspace: "/w" },
        run: { id: "run", state: "running" },
        messages: [],
      },
      events: [],
      processes: [
        {
          id: "run:1",
          run_id: "run",
          start_seq: 1,
          end_seq: 5,
          state: "running",
          milestones: [
            {
              seq: 1,
              type: "run.started",
              run_id: "run",
              payload: {},
              at: new Date(Date.now() - 95000).toISOString(),
            },
          ],
        },
      ],
    });
    assert.match(
      root.querySelector(".process-group > summary").textContent,
      /Processing · 1m 35s/,
    );
  } finally {
    feed.destroy();
    dom.window.close();
  }
});

test("completed process elapsed time uses lifecycle timestamps, not later detail updates", () => {
  const { dom, root, feed } = setup();
  feed.append({ ...event(1, "run.started"), at: "2026-10-06T00:00:00Z" });
  feed.append({ ...event(2, "run.completed"), at: "2026-10-06T00:00:05Z" });
  feed.append({
    ...event(3, "tool.completed", {
      tool_id: "read_file",
      tool_call_id: "late",
    }),
    at: "2026-10-06T00:00:10Z",
  });
  assert.match(
    root.querySelector(".process-group > summary").textContent,
    /0m 5s elapsed/,
  );
  dom.window.close();
});

test('model failures retain string errors and give legacy empty errors a visible fallback', () => {
  const presenters = builtinPresenters();
  for (const error of ['Acceptance request timed out', {message: 'Request timed out after 75.0s'}]) {
    const result = presenters.present({kind: 'model', status: 'failed', details: {error}});
    assert.match(result.outcome, /timed out/);
  }
  const result = presenters.present({kind: 'model', status: 'failed', details: {error: ''}});
  assert.match(result.outcome, /Request failed; see process status/);
});

test("model summaries use explicit summary or action intent rather than truncating the detail", () => {
  const presenters = builtinPresenters();
  const show = (content) =>
    presenters.present({
      kind: "model",
      details: { response: { content: JSON.stringify(content) } },
    });
  const prose = "This is a long explanation with multiple details. ".repeat(30);
  const explicit = show({
    summary: "Check configuration",
    reasoning: prose,
    action: { kind: "tool", description: "Read the config" },
  });
  assert.equal(explicit.subject, "Check configuration");
  assert.equal(explicit.sections[0].value, prose);
  assert.equal(
    show({
      reasoning: prose,
      action: { kind: "tool", description: "Read the config" },
    }).subject,
    "Read the config",
  );
  assert.equal(show({ reasoning: prose }).subject, "Response received");
  assert.equal(explicit.toolName, "");
});
