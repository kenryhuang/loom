import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { JSDOM } from "jsdom";
import { SessionProjection } from "../../src/loom/web/assets/state.mjs";
import { builtinPanels } from "../../src/loom/web/assets/views/panels.mjs";

test("paused Agent session can change only its model call limit before resuming", async () => {
  const dom = new JSDOM();
  const previous = globalThis.document;
  globalThis.document = dom.window.document;
  try {
    const commands = [];
    const panel = builtinPanels().factories.get("budget")({
      command: (...args) => commands.push(args),
      error: assert.fail,
    });
    const projection = new SessionProjection({
      session_id: "s", event_cursor: 0, autonomy: {},
      task: {state: "running", limits: {max_tokens: null, max_llm_calls: 200}},
    });
    const input = panel.element.querySelector('[aria-label="Maximum model calls"]');
    panel.update(projection.snapshot);
    assert.ok(input.form.hidden);
    const emit = (type, payload) => {
      projection.apply({session_id: "s", seq: projection.cursor + 1, type, payload});
      panel.update(projection.snapshot);
    };
    emit("run.state.changed", {state: "suspended", llm_calls: 200});
    emit("task.state.changed", {state: "paused"});
    assert.ok(!input.form.hidden);
    assert.ok(panel.element.querySelector('[aria-label="Token budget"]').form.hidden);
    assert.equal(input.min, "202");
    input.value = "220";
    input.form.requestSubmit();
    await Promise.resolve();
    assert.deepEqual(commands, [["set_model_call_budget", {max_llm_calls: 220}]]);
    emit("task.budget.changed", {max_llm_calls: 220});
    assert.match(panel.element.textContent, /200 \/ 220/);
    assert.doesNotMatch(panel.element.textContent, /Set at least/);
  } finally {
    globalThis.document = previous;
    dom.window.close();
  }
});

async function until(predicate, timeout = 30000) {
  const deadline = Date.now() + timeout;
  while (!predicate()) {
    if (Date.now() > deadline)
      throw new Error("Timed out waiting for UI state");
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}

test("browser app connects to real service, answers input, creates sessions, controls tasks and loads artifacts", async () => {
  const root = fileURLToPath(new URL("../../", import.meta.url));
  const child = spawn(
    process.env.LOOM_TEST_PYTHON || `${root}.venv/bin/python`,
    ["tests/web/smoke.py"],
    {
      cwd: root,
      env: { ...process.env, PYTHONPATH: "src:." },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  let output = "",
    stderr = "",
    dom;
  child.stdout.on("data", (value) => {
    output += value;
  });
  child.stderr.on("data", (value) => {
    stderr += value;
  });
  const exited = new Promise((resolve) => child.once("exit", resolve));
  const originalFetch = globalThis.fetch;
  try {
    await until(() => output.includes("Credential:"));
    const url = /http:\/\/127\.0\.0\.1:\d+\/web\//.exec(output)[0];
    const html = await readFile(
      new URL("../../src/loom/web/assets/index.html", import.meta.url),
      "utf8",
    );
    const listing = await originalFetch(
      new URL("/v1/sessions?limit=200", url),
      { headers: { Authorization: "Bearer browser-smoke-token" } },
    );
    const questionId = (await listing.json()).sessions.find(
      (session) => session.title === "Pending question",
    ).session_id;
    dom = new JSDOM(html, {
      url: `${url}#/sessions/${questionId}`,
      pretendToBeVisual: true,
    });
    for (const key of ["window", "document", "history", "location"])
      globalThis[key] = dom.window[key];
    // jsdom lacks native dialog methods; the rest of the DOM is real jsdom.
    dom.window.HTMLDialogElement.prototype.showModal = function () {
      this.open = true;
    };
    dom.window.HTMLDialogElement.prototype.close = function () {
      this.open = false;
      this.dispatchEvent(new dom.window.Event("close"));
    };
    globalThis.fetch = (path, options) =>
      originalFetch(new URL(path, url), options);
    const $ = (id) => document.getElementById(id);
    const submit = (id) =>
      $(id).dispatchEvent(
        new dom.window.Event("submit", { bubbles: true, cancelable: true }),
      );
    await import("../../src/loom/web/assets/app.mjs");
    $("credential").value = "browser-smoke-token";
    submit("auth-form");
    await until(
      () =>
        !$("auth-dialog").open &&
        $("session-title").textContent === "Pending question" &&
        !$("pending-input").hidden,
    );
    assert.match($("pending-input").textContent, /Which audience/);
    const toggle = document.querySelector('[data-execution-toggle]');
    assert.equal(toggle.textContent, 'Pause');
    toggle.click();
    await until(() => $("task-status").textContent === 'paused' && !toggle.disabled);
    assert.equal(toggle.textContent, 'Resume');
    toggle.click();
    await until(() => $("task-status").textContent === 'awaiting_input' && !toggle.disabled);
    assert.equal(toggle.textContent, 'Pause');
    assert.match($("pending-input").textContent, /Which audience/);
    $("message").value = "General audience";
    submit("composer");
    await until(() => $("event-feed").querySelector(".result h1"));
    assert.equal(
      $("event-feed").querySelector(".result h1").textContent,
      "浏览器结果",
    );
    assert.equal($("event-feed").querySelector(".result").tagName, "DETAILS");
    await until(() => !$("event-feed").querySelector(".process-group").open);
    assert.equal($("event-feed").querySelector(".process-group").open, false);
    assert.equal($("session-objective"), null);
    assert.ok($("event-feed").querySelector(".task-block .result"));
    $("nav-evaluation").click();
    await until(() =>
      $("trajectory-page").querySelector(".trace-dashboard"),
    );
    assert.equal(location.hash, `#/evaluation/${questionId}`);
    assert.equal($("conversation-page").hidden, true);
    assert.match($("trajectory-page").textContent, /Basic info/);
    assert.doesNotMatch($("trajectory-page").textContent, /Use Deep evaluation/);
    history.back();
    await until(() => !$("conversation-page").hidden);
    assert.equal($("trajectory-page").hidden, true);
    history.forward();
    await until(() => !$("trajectory-page").hidden);
    assert.equal($("nav-evaluation").getAttribute("aria-pressed"), "true");
    assert.equal(
      $("trajectory-page").getAttribute("aria-label"),
      "Trajectory analysis",
    );
    assert.equal(document.querySelector(".session-tabs"), null);
    assert.equal($("evaluation-panel").hidden, false);
    $("nav-sessions").click();
    await until(() => !$("conversation-page").hidden);
    assert.equal(location.hash, `#/sessions/${questionId}`);
    assert.equal($("nav-sessions").getAttribute("aria-pressed"), "true");
    assert.equal($("evaluation-panel").hidden, true);
    assert.ok($("event-feed").querySelector(".task-block .result"));
    assert.equal($("toggle-details").textContent, "Expand all");
    $("toggle-details").click();
    assert.equal(
      $("event-feed").querySelectorAll("details:not([open])").length,
      0,
    );
    assert.equal($("toggle-details").textContent, "Fold all");
    $("toggle-details").click();
    assert.equal($("event-feed").querySelectorAll("details[open]").length, 0);
    assert.equal($("toggle-details").textContent, "Expand all");
    await until(() => document.querySelector('[data-panel="outputs"] button'));
    document.querySelector('[data-panel="outputs"] button').click();
    await until(() => document.querySelector("dialog:not([id])[open] h1"));
    assert.equal(
      document.querySelector("dialog:not([id])[open] h1").textContent,
      "浏览器结果",
    );
    document.querySelector("dialog:not([id])[open] button").click();
    [...$("session-list").querySelectorAll("button")]
      .find((button) => button.textContent.includes("Failed route"))
      .click();
    await until(
      () =>
        $("session-title").textContent === "Failed route" &&
        /MODEL_RESPONSE_INVALID.*Model response needs correction/.test($("event-feed").textContent),
    );
    assert.match(
      $("event-feed").textContent,
      /MODEL_RESPONSE_INVALID.*Model response needs correction/,
    );
    assert.equal($("run-failure").hidden, true);
    assert.doesNotMatch($("notice").textContent, /MODEL_RESPONSE_INVALID/);
    $("new-session").click();
    await until(() => !$("create-page").hidden && !$("create-submit").disabled);
    assert.equal($("create-title"), null);
    $("create-objective").value = "Created in browser";
    submit("create-form");
    await until(
      () =>
        $("session-title").textContent === "Created in browser" &&
        $("event-feed").querySelector(".result"),
    );
    assert.equal($("run-failure").hidden, true);
    const sessionButton = [
      ...$("session-list").querySelectorAll("button"),
    ].find((button) => button.textContent.includes("Browser demo"));
    assert.ok(sessionButton);
    sessionButton.click();
    await until(
      () =>
        $("session-title").textContent === "Browser demo" &&
        $("event-feed").querySelector(".result"),
    );
    assert.equal($("controls").querySelectorAll("button").length, 2);
    assert.equal(document.querySelector('[data-execution-toggle]').textContent, 'Pause');
    assert.equal(document.querySelector('[data-execution-toggle]').disabled, true);
    assert.equal(document.querySelector('[data-command="stop_run"]'), null);
    assert.equal(document.querySelector('[data-command="complete_task"]'), null);
    assert.equal(document.querySelector('[data-command="reopen_task"]'), null);
    assert.equal(document.querySelector('[data-command="restart_task"]'), null);
    document.querySelector('[aria-label="Token budget"]').value = "500k";
    document
      .querySelector(".budget-form")
      .dispatchEvent(new dom.window.Event("submit", { cancelable: true }));
    await until(() =>
      document
        .querySelector('[data-panel="budget"]')
        .textContent.includes("500,000"),
    );
    const edit = [...document.querySelectorAll('[data-panel="info"] button')].find(b => b.textContent === "Revise task");
    assert.equal(edit.disabled, false);
    assert.equal(edit.classList.contains('primary'), true);
    document.querySelector('[data-command="revise_task"]').click();
    await until(() => !$("create-page").hidden && $("create-submit").textContent === "Save & run");
    assert.equal($("create-title"), null);
    assert.equal($("restart-max_tokens").value, "500000");
    assert.equal($("create-template").value, "current-task");
    assert.equal($("create-workspace").readOnly, true);
    assert.equal($("restart-settings-block").open, false);
    $("restart-max_tokens").value = "0";
    assert.equal($("restart-max_tokens").checkValidity(), false);
    assert.equal($("restart-settings-block").open, true);
    $("create-objective").value = "Analyze the updated task";
    $("restart-max_tokens").value = "600000";
    $("setup-workflow").value = "legacy_planning";
    $("restart-plan-mode").value = "off";
    submit("create-form");
    await until(() => $("create-page").hidden && $("session-title").textContent === "Browser demo" && $("task-status").textContent === "idle"
      && $("event-feed").querySelectorAll(".result").length === 2);
    assert.equal($("event-feed").querySelectorAll(".result").length, 2);
    assert.match(document.querySelector('[data-panel="budget"]').textContent, /600,000/);
    $("new-session").click();
    await until(() => !$("create-page").hidden && !$("create-submit").disabled);
    assert.equal($("create-workspace").readOnly, false);
    $("cancel-create").click();
    $("disconnect").click();
    assert.equal($("auth-dialog").open, true);
    assert.equal($("connection").textContent, "Disconnected");
    assert.equal($("credential").value, "");
    assert.equal($("toggle-details").disabled, true);
  } catch (error) {
    error.message += `\nService stderr: ${stderr}\nUI state: ${dom?.window.document.getElementById("task-status")?.textContent}\nNotice: ${dom?.window.document.getElementById("notice")?.textContent}\nFeed: ${dom?.window.document.getElementById("event-feed")?.textContent.slice(-3000)}`;
    throw error;
  } finally {
    dom?.window.dispatchEvent(new dom.window.Event("pagehide"));
    dom?.window.close();
    globalThis.fetch = originalFetch;
    child.kill("SIGINT");
    await exited;
  }
});
