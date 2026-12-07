"""Wire contracts for definition drafts, replaceable methods and business assessments."""

from copy import deepcopy

from loom.core import thaw_json
from loom.llm.structured import StructuredProtocol
from loom.tasks.success_contract import DEFINITION_FEEDBACK, REQUIREMENT, TEXT, TEXTS, obj

ISSUES = ['evidence_gap', 'evidence_unavailable', 'method_issue', 'business_violation', 'definition_issue']


def methods_schema(assembly):
    variants = []
    available = [n for n, b in assembly.bindings.items() if b.placement != 'control']

    def method(kind, check):
        variants.append(obj(dict(id=TEXT, description=TEXT, requirement_ids={**TEXTS, 'minItems': 1},
                                verifier=dict(enum=[kind]), check=check, scope=TEXTS,
                                required_tools=dict(type='array', items=dict(enum=available) if available else {'not': {}}),
                                rationale=TEXT)))

    method('semantic', obj({}))
    method('artifact', obj(dict(path=TEXT, nonempty=dict(const=True), contains=TEXTS)))
    method('source', obj(dict(urls={**TEXTS, 'minItems': 1})))
    if available:
        method('tool_call', obj(dict(tool_id=dict(enum=available), min_calls=dict(type='integer', minimum=1, maximum=1000))))
    for name in ('shell_execute', 'process_execute'):
        if name in assembly.bindings:
            method('command', obj(dict(tool_id=dict(enum=[name]), input=thaw_json(assembly.bindings[name].ref.input_schema))))
    if 'browser_capture' in assembly.bindings:
        from loom.browser.scenarios import SCENARIO_SCHEMA

        method('visual', obj(dict(scenario=SCENARIO_SCHEMA)))
    return dict(type='array', minItems=1, maxItems=16, items=dict(anyOf=variants))


def draft_protocol(assembly, *, probe_limit=6):
    from loom.tasks.success_contract import intent_record

    requirement = deepcopy(REQUIREMENT)
    origin = requirement['properties']['origin']['properties']
    sources = intent_record(assembly.request)['sources']
    origin['refs'] = dict(type='array', minItems=1,
                          items=dict(enum=[s['id'] for s in sources]))
    origin['quotes'] = dict(type='array', minItems=1, items=dict(enum=list(dict.fromkeys(s['text'] for s in sources))))
    origin['kind'] = dict(enum=['user_explicit', 'necessary_derivation'])
    return StructuredProtocol('success_definition', 1, obj(dict(
        requirements=dict(type='array', minItems=1, maxItems=12, items=requirement),
        methods=methods_schema(assembly), excluded=TEXTS, **DEFINITION_FEEDBACK,
        probe_paths=dict(type='array', maxItems=probe_limit, items=TEXT))))


def assessment_protocol(requirements, evidence, intent):
    ids = [r['id'] for r in requirements]
    issue = obj(dict(kind=dict(enum=ISSUES), requirement_ids=dict(type='array', items=dict(enum=ids)),
                     reason=TEXT, required_fact=TEXT, suggested_action=TEXT,
                     targets=dict(type='array', maxItems=32, items=obj(dict(
                         kind=dict(enum=['workspace_path', 'tool', 'source']), value=TEXT)))))
    result = obj(dict(requirement_id=dict(enum=ids),
                      status=dict(enum=['satisfied', 'violated', 'undetermined', 'not_evaluated']), reason=TEXT,
                      evidence_ids=dict(type='array', items=dict(enum=[r['id'] for r in evidence]))))
    return StructuredProtocol('business_assessment', 1, obj(dict(
        results=dict(type='array', minItems=len(ids), maxItems=len(ids), items=result),
        issues=dict(type='array', items=issue),
        verified_sources=dict(type='array', items=dict(enum=[s['id'] for s in intent['sources']])))))


def validate_assessment(value, requirements, evidence):
    expected = {r['id'] for r in requirements}
    rows = value['results']
    if len(rows) != len(expected) or {r['requirement_id'] for r in rows} != expected:
        raise ValueError('Assess each frozen requirement exactly once')
    available = {e['id']: e for e in evidence}
    for row in rows:
        if any(ref not in available for ref in row['evidence_ids']):
            raise ValueError('Assessment cites unregistered evidence')
        if row['status'] in {'satisfied', 'violated'}:
            usable = [available[r] for r in row['evidence_ids'] if not any(
                available[r].get(k) for k in ('stale', 'unavailable', 'directory_only')) and r != 'tool-call-coverage']
            if not usable:
                raise ValueError('Business judgments need inspected evidence; absence is not a counterexample')
        issues = [i for i in value['issues'] if row['requirement_id'] in i['requirement_ids']]
        if row['status'] == 'violated' and not any(i['kind'] == 'business_violation' for i in issues):
            raise ValueError('A violation requires an explicit business counterexample')
        if row['status'] == 'satisfied' and any(i['kind'] != 'definition_issue' for i in issues):
            raise ValueError('Satisfied requirements cannot have unresolved evidence or business issues')
        if row['status'] in {'undetermined', 'not_evaluated'} and not issues:
            raise ValueError('Unassessed requirements need an explicit issue')
    for issue in value['issues']:
        if issue['kind'] != 'definition_issue' and not issue['requirement_ids']:
            raise ValueError('Evidence and business issues must identify frozen requirements')
    statuses = {r['requirement_id']: r['status'] for r in rows}
    for source in value['verified_sources']:
        mapped = [r for r in requirements if source in r['origin']['refs']]
        if not mapped or any(statuses[r['id']] != 'satisfied' for r in mapped) or any(
                i['kind'] == 'definition_issue' or set(i['requirement_ids']) & {r['id'] for r in mapped} for i in value['issues']):
            raise ValueError('Original outcomes cannot be credited without satisfied, issue-free mapped requirements')
    return value
