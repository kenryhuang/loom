import pytest

from loom.autonomy.budget import BudgetLedger, BudgetProvider
from loom.evaluation.provider import evaluator_provider
from loom.llm.api import OpenAIProvider
from loom.llm.provider_wrappers import map_provider, unwrap_provider
from loom.llm.structured import StructuredProtocol, output_mode, protocol_provider

PROTOCOL = StructuredProtocol('agent_acceptance_fixture', 1, {
    'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok'], 'additionalProperties': False,
})


@pytest.mark.asyncio
@pytest.mark.parametrize('cap, expected', [(None, 393216), (8192, 8192), (500000, 393216)])
async def test_agent_output_limit_is_optional_and_preserves_model_configuration(agent_service, cap, expected):
    service, _, aid, _ = agent_service
    requests = []
    async def http(_url, request):
        requests.append(request['body'])
        return {'ok': True, 'json': {'choices': [{'message': {'content': 'done'}, 'finish_reason': 'stop'}],
                                   'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}}}
    original = OpenAIProvider(api_key='fixture', model='fixture', max_completion_tokens=393216, http_client=http)
    wrapper = BudgetProvider(original, BudgetLedger(service.store.path), {'agent_id': aid, 'output_tokens': cap})
    assert (await wrapper.chat([])).ok
    assert requests[0]['max_completion_tokens'] == expected
    assert wrapper.output_tokens == expected
    assert original.max_completion_tokens == 393216
    adapted = wrapper.with_provider(original)
    assert adapted.output_limit == cap and adapted.provider.max_completion_tokens == expected


def test_unconfigured_provider_does_not_receive_a_hidden_generation_cap():
    original = OpenAIProvider(api_key='fixture', model='fixture')
    wrapper = BudgetProvider(original, None, {})
    assert wrapper.output_limit is None
    assert wrapper.provider.max_completion_tokens is None
    assert 'max_completion_tokens' not in wrapper.provider._request_body([], None, None, stream=False)
    assert wrapper.output_tokens > 0  # Accounting estimate only, never sent as a generation cap.


def test_transport_and_image_adaptation_preserve_the_accounting_wrapper():
    original = OpenAIProvider(api_key='fixture', model='qwen3.8-max', max_completion_tokens=65536,
                              request_options={'enable_thinking': True, 'response_format': {'type': 'json_object'}})
    ledger, binding = object(), {'agent_id': 'a'}
    wrapped = BudgetProvider(original, ledger, binding, category='acceptance')
    bounded = evaluator_provider(wrapped, output_tokens=4096, timeout_seconds=120)
    prepared = protocol_provider(bounded, PROTOCOL, output_mode(bounded))
    assert isinstance(prepared, BudgetProvider)
    assert prepared.ledger is ledger and prepared.binding is binding
    assert prepared.category == 'acceptance'
    assert prepared.provider.http_client is not None
    assert prepared.provider.max_completion_tokens == 4096
    assert output_mode(prepared) == 'json_object'
    assert original.http_client is None and wrapped.provider.http_client is None
    from dataclasses import replace

    def reader(ref):
        return ref
    visual = map_provider(prepared, lambda base: replace(base, image_reader=reader))
    assert visual.provider.image_reader is reader
    assert unwrap_provider(visual) is visual.provider
    assert isinstance(visual, BudgetProvider) and visual.ledger is ledger
