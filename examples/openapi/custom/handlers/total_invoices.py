"""Custom action. The workflow language cannot group and sum values by currency."""

from autohive_integrations_sdk import ActionError, ActionHandler, ActionResult


class TotalInvoices(ActionHandler):
    async def execute(self, inputs, context):
        if not inputs["invoices"]:
            return ActionError(message="Supply at least one invoice.")
        totals = {}
        for invoice in inputs["invoices"]:
            currency = invoice["currency"]
            totals[currency] = totals.get(currency, 0) + invoice["amount"]
        return ActionResult(data={"totals": totals})
