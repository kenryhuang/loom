const internal = /^(?:id|.*_id|.*_ids|.*_digest|.*_sha256|sha256|fingerprint|at|timestamp|type|schema(?:_version)?|revision|.*_revision|metadata|usage|binding|artifact|messages|tools|view|failed)$/;
const priority = ["description", "objective", "summary", "reason", "validation_error", "error", "message", "content", "text", "proposal", "criteria", "requirements", "unresolved_requirements", "limitations", "plan", "workflow", "result", "results", "scope", "path", "status", "state"];
const label = value => value.replace(/_/g, " ");

/** Include nested user-facing facts; transport identifiers belong in raw records. */
export function meaningfulFields(value) {
  const sections = [];
  let shortened = false;
  function walk(value, path = "", depth = 0) {
    if (value == null || value === "") return;
    if (sections.length >= 40 || depth > 7) {shortened = true; return;}
    if (typeof value !== "object") {
      const text = String(value);
      sections.push({label: path, value: text.slice(0, 6000)});
      if (text.length > 6000) shortened = true;
    } else if (Array.isArray(value)) {
      value.slice(0, 20).forEach((entry, i) => walk(entry, `${path} ${i + 1}`.trim(), depth + 1));
      if (value.length > 20) shortened = true;
    } else {
      const rank = key => priority.includes(key) ? priority.indexOf(key) : priority.length;
      const entries = Object.entries(value).filter(([key]) => !internal.test(key));
      entries.sort(([a], [b]) => rank(a) - rank(b));
      for (const [key, entry] of entries)
        walk(entry, [path, label(key)].filter(Boolean).join(" · "), depth + 1);
    }
  }
  walk(value);
  if (shortened) sections.push({label: "More details", value: "Preview shortened. Open raw records for the full content."});
  return sections;
}

export function eventPresentation(kind, data) {
  if (kind === "context.compacted") {
    const n = value => value == null ? "—" : Number(value).toLocaleString();
    const saved = data.before_chars - data.after_chars;
    return {title: "Context compacted", subject: `${n(data.before_chars)} → ${n(data.after_chars)} chars · ${Math.round(saved / Math.max(1, data.before_chars) * 100)}% saved`,
      sections: meaningfulFields({effective_window_chars: data.effective_limit_chars, task_limit_chars: data.task_limit_chars,
        plugin_limit_chars: data.plugin_limit_chars, tool_schema_chars: data.schema_chars, reply_reserve_chars: data.reserve_chars,
        available_message_chars: data.available_chars, remaining_headroom_chars: data.headroom_chars,
        retained_exchanges: data.retained_exchanges, excerpted_messages: data.excerpted_messages,
        archive: data.artifact?.sha256})};
  }
  if (kind?.startsWith('workflow.lane.')) {
    return {title: kind.replaceAll('.', ' '), subject: data.objective || data.node_id || '',
      sections: meaningfulFields({node: data.node_id, lane: data.lane_id, context: data.context_session_id, reason: data.reason, result: data.result})};
  }
  if (kind?.startsWith("workflow.node.")) {
    const workflow = data.workflow || {};
    const nodes = workflow.workflow?.nodes || [];
    const active = nodes.find(n => n.id === workflow.active);
    return {title: kind.replaceAll(".", " "), subject: active?.objective || "",
      sections: meaningfulFields(active || {plan: data.plan})};
  }
  if (kind === "artifact.created") {
    const artifact = data.artifact || {};
    if (artifact.kind === "visual_evidence") {
      const value = data.artifact_content;
      return {title: "Browser screenshots saved", subject: value ? `${value.frames?.length || 0} frames · ${value.url || ''}` : "Expand to view actual captures",
        sections: value ? [{label: '', kind: 'visual-evidence', value}] : [{label: '', value: 'Browser evidence loads when expanded.'}]};
    }
    return {title: "Artifact saved", subject: artifact.kind || "",
      sections: meaningfulFields({path: artifact.relative_path || artifact.local_path, kind: artifact.kind, byte_size: artifact.byte_size})};
  }
  return null;
}

export function verificationArtifactSections(value) {
  if (value?.row) return evidenceSections([value.row]);
  return null;
}

function evidenceSections(evidenceRows) {
  const sections = [];
  for (const [i, evidence] of evidenceRows.entries()) {
    const label = evidence.id === "candidate" ? "Candidate answer under review" : `Evidence ${i + 1}${evidence.tool ? ` · ${evidence.tool}` : ""}`;
    if (evidence.content) sections.push({label, value: evidence.content, kind: "markdown"});
    if (evidence.observation) sections.push(...meaningfulFields({[label]: evidence.observation}));
    if (evidence.input) sections.push(...meaningfulFields({[label]: {input: evidence.input}}));
    if (evidence.output != null) {
      const output = outputValue(decode(evidence.output));
      if (typeof output === "string" && /^\s*[{[]/.test(output)) {
        sections.push({label, value: "The recorded structured output is incomplete. Open raw records for the available fragment."});
      } else if (output && typeof output === "object" && ("stdout" in output || "stderr" in output)) {
        for (const key of ["stdout", "stderr"])
          if (output[key]) sections.push({label: `${label} · ${key}`, value: output[key], kind: "code"});
        if (output.exit_code != null) sections.push({label: `${label} · Exit code`, value: String(output.exit_code)});
      } else if (output && typeof output === "object" && typeof output.content === "string") {
        sections.push({label: `${label} · Recorded content`, value: output.content, kind: "code"});
        sections.push(...meaningfulFields({[label]: Object.fromEntries(Object.entries(output).filter(([key]) => key !== "content"))}));
      } else sections.push(...meaningfulFields({[label]: {output}}));
    }
    sections.push(...meaningfulFields({[label]: {result: evidence.result, detail: evidence.detail, error: evidence.error}}));
    if (evidence.truncated) sections.push({label, value: "Recorded output was truncated; omitted content was not included in this evidence."});
  }
  return sections;
}
import { decode, outputValue } from "./content.mjs";
