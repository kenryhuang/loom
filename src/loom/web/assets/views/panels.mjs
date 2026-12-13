import { element } from "../markdown.mjs";
import { parseBudget, canReviseTask } from "../state.mjs";

function panel(title) {
  const root = element("section", "panel");
  root.append(element("h2", "", title));
  return root;
}

export class PanelRegistry {
  constructor() {
    this.factories = new Map();
  }
  register(id, factory) {
    this.factories.set(id, factory);
    return this;
  }
}

export class PanelsView {
  constructor(root, registry, actions) {
    this.widgets = [...registry.factories].map(([id, factory]) => {
      const widget = factory(actions);
      widget.element.dataset.panel = id;
      root.append(widget.element);
      return widget;
    });
  }
  update(state) {
    for (const widget of this.widgets) widget.update(state);
  }
}

export function builtinPanels() {
  return new PanelRegistry()
    .register("info", (actions) => {
      const root = panel("Details"),
        body = element("div");
      root.append(body);
      const edit = element("button", "primary edit-task-button", "Revise task");
      edit.type = "button"; edit.onclick = () => actions.editTask?.();
      root.querySelector("h2").after(edit);
      let signature;
      return {
        element: root,
        update(state) {
          edit.disabled = !canReviseTask(state);
          const rows = [
            ["Session", state.session_id],
            ["Workspace", state.task.workspace || "—"],
            ["State", state.task.state],
            ["Run state", state.run?.state || "—"],
            ...(state.run?.reason ? [["Reason", state.run.reason]] : []),
            ...(state.run?.failure
              ? [
                  [
                    "Error",
                    state.run.failure.message ||
                      state.run.failure.code ||
                      "Execution failed",
                  ],
                ]
              : []),
            ...(state.task.objective
              ? [["Objective", state.task.objective]]
              : []),
            [
              "Time budget",
              state.task.limits.max_duration_seconds == null
                ? "—"
                : `${state.task.limits.max_duration_seconds.toLocaleString()} s`,
            ],
            ["Model", state.task.model || "Service default"],
            [
              "Runtime",
              state.task.task_spec?.execution_runtime?.plugin || "native_os",
            ],
            [
              "Tools",
              (state.task.task_spec?.tools?.collections || []).join(", ") ||
                "—",
            ],
          ];
          const next = JSON.stringify(rows);
          if (signature === next) return;
          signature = next;
          body.replaceChildren();
          for (const [label, value] of rows) {
            const row = element("div", "info-row");
            row.append(element("small", "", label), element("span", "", value));
            body.append(row);
          }
        },
      };
    })
    .register("budget", (actions) => {
      const root = panel("Execution budgets"),
        text = element("div", "muted small"),
        form = element("form", "budget-form"),
        input = element("input"),
        button = element("button", "", "Set");
      input.setAttribute("aria-label", "Token budget");
      input.placeholder = "10M";
      input.inputMode = "decimal";
      form.append(input, button);
      const calls = element("div", "muted small"),
        callForm = element("form", "budget-form"),
        maximum = element("input"),
        setCalls = element("button", "", "Set limit");
      maximum.type = "number";
      maximum.required = true;
      maximum.setAttribute("aria-label", "Maximum model calls");
      callForm.append(maximum, setCalls);
      root.append(text, form, calls, callForm);
      callForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        setCalls.disabled = true;
        try {
          const total = maximum.valueAsNumber;
          if (!Number.isSafeInteger(total) || total < Number(maximum.min))
            throw new Error(`Set a total of at least ${maximum.min} model calls.`);
          await actions.command("set_model_call_budget", {max_llm_calls: total});
          maximum.value = "";
        } catch (error) {
          actions.error(error);
        } finally {
          setCalls.disabled = false;
        }
      });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        button.disabled = true;
        try {
          await actions.command("set_token_budget", {
            max_tokens: parseBudget(input.value),
          });
          input.value = "";
        } catch (error) {
          actions.error(error);
        } finally {
          button.disabled = false;
        }
      });
      return {
        element: root,
        update(state) {
          const budget = state.token_budget || {};
          const limit = budget.limit ?? state.task.limits.max_tokens;
          text.textContent = `${(budget.used || 0).toLocaleString()} tokens used / ${limit == null ? "Agent shared daily budget" : limit.toLocaleString() + " total"}`;
          form.hidden = Boolean(state.autonomy);
          const used = state.run?.llm_calls, cap = state.task.limits.max_llm_calls;
          calls.hidden = callForm.hidden = !cap || state.task.state !== "paused" || state.run?.state !== "suspended";
          maximum.min = String(used == null ? cap + 2 : Math.max(cap, used + 2));
          maximum.placeholder = "New total";
          calls.textContent = used == null ? `Model call limit: ${cap}.` : `Model calls used: ${used} / ${cap}.` +
            (used && cap < used + 2 ? ` Set at least ${used + 2} before resuming. One call is reserved for the final report.` : "");
        },
      };
    })
    .register("knowledge", () => {
      const root = panel("Knowledge bases"),
        text = element("p", "muted");
      root.append(text);
      return {
        element: root,
        update(state) {
          const ids = state.task.knowledge_base_ids || [];
          text.textContent = ids.length
            ? `${ids.length} attached · Model searches when needed`
            : "No knowledge bases attached";
        },
      };
    })
    .register("external-tools", () => {
      const root = panel("External tools"), text = element("p", "muted");
      root.append(text);
      return {element: root, update(state) {
        const tools = state.task.external_tool_bindings || [];
        text.textContent = tools.length ? tools.map(t => `${t.connector_name} / ${t.name}`).join(', ') : 'No external tools attached';
      }};
    })
    .register("workflow", () => {
      const root = panel("Workflow"),
        list = element("ul", "plan-list");
      root.append(list);
      let signature;
      return {
        element: root,
        update(state) {
          const nodes =
            state.workflow?.workflow?.nodes || state.workflow?.nodes;
          const items = nodes
            ? nodes.map((node) => ({
                content: node.objective,
                status: node.status,
                note: node.id,
              }))
            : state.plan?.items || [];
          const next = JSON.stringify(items);
          if (next === signature) return;
          signature = next;
          list.replaceChildren();
          for (const item of items) {
            const node = element("li", item.status, item.content);
            node.title = item.note || "";
            list.append(node);
          }
          if (!items.length)
            list.append(
              element("li", "muted", "The task will choose its next steps."),
            );
        },
      };
    })
    .register("outputs", (actions) => {
      const root = panel("Outputs"),
        body = element("div");
      root.append(body);
      let signature;
      return {
        element: root,
        update(state) {
          const refs = state.output_artifacts || [];
          const next = JSON.stringify(refs);
          if (next === signature) return;
          signature = next;
          body.replaceChildren();
          for (const ref of refs) {
            const button = element(
              "button",
              "output-link",
              `${ref.kind} · ${ref.sha256.slice(0, 10)}`,
            );
            button.addEventListener("click", () =>
              actions.artifact(ref.sha256),
            );
            body.append(button);
            for (const path of ref.workspace_paths || [])
              body.append(
                element(
                  "p",
                  "output-path small",
                  `Saved in workspace: ${path}`,
                ),
              );
          }
          if (!refs.length)
            body.append(
              element(
                "p",
                "muted small",
                "Reports and other outputs appear here.",
              ),
            );
        },
      };
    });
}
