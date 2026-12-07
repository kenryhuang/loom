"""Bounded evidence observations replace recursive goal/batch acceptance."""
import asyncio

import pytest

from loom.tasks.acceptance import AcceptanceBlocked
from loom.tasks.business_assessment import fit_evidence
from tests.tasks.test_acceptance import prepare, setup_gate


def test_large_evidence_is_observed_without_page_acceptance(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, evidence_view_tokens=3500)
    prepare(assembly, context, runtime)
    rows = [dict(id='source', content='A relevant fact. ' * 1300)]
    observations = asyncio.run(fit_evidence(assembly.acceptance, runtime, rows))
    assert len(observations) > 1
    assert all(o['assurance'] == 'partial_observations_not_acceptance' for o in observations)
    assert assembly.acceptance.data['results'] == []
    assert not any('accepted' in o for o in observations)


def test_page_limit_is_a_verifier_problem_not_a_business_violation(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, evidence_view_tokens=100, max_evidence_pages=1)
    prepare(assembly, context, runtime)
    with pytest.raises(AcceptanceBlocked, match='bounded page'):
        asyncio.run(fit_evidence(assembly.acceptance, runtime, [dict(id='large', content='x' * 5000)]))
    assert assembly.acceptance.data['failed_attempts'] == 0
    assert assembly.acceptance.data['results'] == []


def test_empty_page_observation_needs_no_citations(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, evidence_view_tokens=3500)
    prepare(assembly, context, runtime)

    async def empty_page(rt, stage, prompt, payload, protocol, validate):
        return validate(dict(observations=[], limitations=['Nothing on this page bears on the requirements'],
                             evidence_ids=[]))

    rows = [dict(id='source', content='A relevant fact. ' * 1300)]
    gate = assembly.acceptance
    gate.structured = empty_page
    result = asyncio.run(fit_evidence(gate, runtime, rows))
    assert result and all(o['observations'] == [] for o in result)


def test_observations_without_any_citation_are_rejected():
    from loom.tasks.business_assessment import validate_observations
    with pytest.raises(ValueError, match='registered source citations'):
        validate_observations(dict(observations=['saw something'], limitations=[], evidence_ids=[]), ['a'])
    with pytest.raises(ValueError, match='registered source citations'):
        validate_observations(dict(observations=[], limitations=[], evidence_ids=['unknown']), ['a'])


def test_page_output_budget_default_is_8192():
    from loom.tasks.acceptance import DEFAULTS
    assert DEFAULTS['page_max_output_tokens'] == 8192
