import pytest
from autohive_integrations_sdk import ResultType

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_groups_currencies(generated_integration, mock_context):
    invoices = [
        {"currency": "NZD", "amount": 150},
        {"currency": "USD", "amount": 200},
        {"currency": "NZD", "amount": -30},
    ]
    result = await generated_integration.execute_action("total_invoices", {"invoices": invoices}, mock_context)
    assert result.type == ResultType.ACTION
    assert result.result.data == {"totals": {"NZD": 120, "USD": 200}}
    mock_context.fetch.assert_not_called()


async def test_empty_input(generated_integration, mock_context):
    result = await generated_integration.execute_action("total_invoices", {"invoices": []}, mock_context)
    assert result.type == ResultType.ACTION_ERROR
    assert result.result.message == "Supply at least one invoice."
