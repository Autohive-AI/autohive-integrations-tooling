# OpenAPI generation examples

Install HiveUp from this checkout with Python 3.13 or later. See the
[generator guide](../../docs/OPENAPI_GENERATOR.md) for setup and the full workflow reference.

## Single API call

```bash
hiveup generate-openapi examples/openapi/customers.openapi.yaml --name example-customers --output build/example-customers --operation searchCustomers
```

## Chained API calls

```bash
hiveup generate-openapi examples/openapi/customers.openapi.yaml --name example-invoices --output build/example-invoices --workflow examples/openapi/invoice.workflow.yaml
```

The action finds exactly one customer by email and creates an invoice with that customer's ID.
The API is fictional. Its response examples are offline fixtures.

## Bitly

The [Bitly recipe](bitly/README.md) uses a selected official OpenAPI snapshot.
It builds three existing actions and one chained action. It includes independent request tests,
an offline demonstration, spec preparation instructions, and package/upload guidance.
No provider credentials or live calls are needed to build and test it.

All output directories must be new. Use a different directory when generating again.
