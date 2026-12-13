# Generate integrations from OpenAPI

`hiveup generate-openapi` creates an Autohive SDK 2.1 Python integration from a local
OpenAPI 3.0 document. It uses fixed conversion rules and Python templates. Generation
does not call an AI model, download references, contact the provider API, or upload an integration.

The OpenAPI document defines the API contract. An optional workflow file defines the
Autohive actions, argument mappings, chained calls, and returned fields.
Review and test generated code before release.

## Why use this tool

The tool removes repeated implementation work when an API fits the supported subset.
One reviewed API contract supplies the endpoint paths, parameter schemas, body schemas,
authentication mapping, and response schemas. The generator creates both the action
configuration and the Python request handlers from that contract.

This has four practical benefits:

- **Less repeated code.** Authors do not need to write the same SDK request, encoding,
  schema, and fixture setup for each supported endpoint.
- **Consistent changes.** Keep the spec and workflow under version control. When either
  changes, generate a new directory and review the source diff. This makes contract changes
  visible without editing each generated file by hand.
- **Repeatable builds.** Fixed rules replace model prompts and model responses in the
  generation step. The same inputs and tool versions can be checked in CI. Generation
  needs no model credentials or model API calls.
- **Reviewable artifacts.** The result is ordinary Python and JSON. Maintainers can inspect,
  test, package, and run it through the same SDK and HiveUp checks as a handwritten integration.
  HiveUp is not an extra production service or workflow-engine dependency.

The division of work is explicit:

| Work area | Tool output | Author responsibility |
| --- | --- | --- |
| API contract | Request code and schemas for selected supported operations | Check the provider spec against its documentation and behavior. |
| Action design | Single-call actions, or ordered calls from a workflow file | Choose useful actions, names, inputs, and output fields. |
| Chained calls | Resolve earlier results into later arguments | Define the workflow and consider partial completion and idempotency. |
| Tests | Schema-sample tests and mocked response fixtures | Add independent request assertions and safe live API verification. |
| Release | Files that can be checked and packaged with HiveUp | Review permissions, error behavior, branding, compatibility, and deployment. |

### When it is a good fit

Start with a provider that has an accurate OpenAPI 3.0 spec, JSON endpoints, and API-key
or bearer credentials. A small, selected set of operations gives a useful first test.
The [Bitly example](../examples/openapi/bitly/README.md) demonstrates three existing actions
and a fourth action with two calls. It includes independent request tests that check the
actual ID passed between the two calls.

Where uploads, OAuth setup, schema composition, loops, complex pagination, or custom
business rules form most of the integration, this MVP will leave more work for the author.
Its value depends on the share of the contract that it can represent accurately. Use
the supported-feature checks to establish that fit before committing to a full recreation.

Generation speed alone does not measure integration delivery time. API research, workflow
design, independent tests, live verification, and review still take time. This repository
does not claim a measured reduction in end-to-end delivery time across providers.

## Install from this branch

HiveUp requires Python 3.13 or later. Install from this repository; HiveUp is not published to PyPI.

```bash
uv venv --python 3.13
uv pip install --python .venv/bin/python -e .
.venv/bin/hiveup generate-openapi --help
```

On Windows:

```powershell
uv venv --python 3.13 .venv
uv pip install --python .venv/Scripts/python.exe -e .
.venv/Scripts/hiveup.exe generate-openapi --help
```

Generation uses HiveUp's existing Ruff dependency for formatting. PyYAML reads JSON/YAML
documents. JSON Schema checks schemas and sample values. Generated integrations do not
depend on HiveUp, PyYAML, the input spec, or the workflow file at runtime.

## First integration

From the repository root, generate one action from the included example:

```bash
hiveup generate-openapi examples/openapi/customers.openapi.yaml \
  --name example-customers \
  --output build/example-customers \
  --operation searchCustomers
```

Activate your environment first, or use its full executable path from the install section.
In PowerShell, put the command on one line instead of using the Bash line continuations.

Repeat `--operation` to select more endpoints. Without `--operation`, workflow actions, or endpoint filters,
the command generates an action for every operation. Generation never executes those actions.
Use an explicit selection when preparing a provider integration.

Each selected operation needs a unique `operationId`. For automatic actions, the generator
converts this ID to snake_case. Parameters become action inputs with their original names.
A required JSON body becomes the `body` input. The response body is returned as `result`.
Name collisions require an explicit workflow.

### Command reference

| Argument or option | Meaning |
| --- | --- |
| `spec` | Required local JSON or YAML file. URLs are not fetched. |
| `--name` | Required lowercase integration name, with hyphens between words. Python built-ins, standard modules, and runtime helper names are reserved. |
| `--output`, `-o` | Required new output directory. It must not already exist. |
| `--operation` | Include an `operationId`. Repeat to select several. Cannot be combined with workflow actions or `endpoint_filters`. |
| `--workflow` | Local JSON/YAML file defining actions. Cannot be combined with `--operation`. |

Exit code `0` means files were written. Exit code `1` means the source, supported-feature
checks, sample generation, or file operations failed. Typer uses exit code `2` for command
usage errors, such as missing required options. A successful generation is not a provider API test.

Files with a `.json` extension use the strict JSON parser. Other filenames use safe YAML
parsing with YAML 1.2 boolean and number rules. Duplicate keys are rejected, including a
numeric YAML status and a quoted status that both become the same JSON key. Non-finite
numbers and YAML timestamps are rejected. Quote date examples to keep them as strings.

## Select endpoint actions with filters

Add `endpoint_filters` to a workflow file to generate automatic actions alongside any
explicit actions. No enable flag is needed. For example:

```yaml
endpoint_filters:
  include:
    tags: [Users, Bitlinks]
    methods: [GET, POST]
  exclude:
    operation_ids: [deleteBitlink]
    paths: ['/v4/internal/*']
    deprecated: true
```

Pass this file with `--workflow`. Tags depend on the provider's OpenAPI document.
Each operation gets one automatic action with inputs and request bindings from OpenAPI,
and its response body under `result`. Automatic actions use snake_case operation IDs.

Both `include` and `exclude` accept these fields:

| Field | Value | Match rule |
| --- | --- | --- |
| `tags` | Nonempty list of strings | At least one operation tag matches exactly. Untagged operations do not match. |
| `methods` | Nonempty list of uppercase HTTP methods | The method matches one listed value. |
| `paths` | Nonempty list of path patterns | The OpenAPI path matches one pattern. `*` matches zero or more characters, including `/`. All other characters, including `{id}`, are literal. |
| `operation_ids` | Nonempty list of strings | The `operationId` matches one listed value exactly. |
| `deprecated` | Boolean | The operation's deprecated status matches. An omitted status means `false`. |

Matching is case-sensitive. Include fields combine with AND; values within each list
combine with OR. Any matching exclude field removes the endpoint from automatic selection.
Omitted or empty `include` includes every operation before exclusions. Omitted or empty
`exclude` excludes nothing. Unknown fields, invalid types, empty lists, and empty strings fail.

Selection rules:

- `endpoint_filters: {}` generates all endpoint actions, plus any explicit actions.
- With filters present, generate matching endpoint actions, plus any explicit actions.
- With only `actions` present, generate only those explicit actions.
- With neither field present, keep the default: generate all operations, or those selected by `--operation`.

Filters do not remove explicit actions or operations used by their steps. An explicit action
replaces an automatic action with the same name. Different names create separate actions,
even when they call the same operation. Collisions between automatic action names fail.
Explicit actions still use the full workflow syntax below; single-call shorthand is not supported.

If nothing matches and no explicit actions remain, generation fails. Selected endpoints
must have an `operationId` and fit the supported subset. Generation reports unsupported
selected operations instead of silently skipping them. Unselected operation bodies and
schemas are not resolved. Duplicate operation IDs still fail document indexing.
Deprecated selected operations remain unsupported; use `exclude: {deprecated: true}`
to remove them from automatic selection.
`--operation` cannot be combined with `endpoint_filters`, including an empty filter object.

## Chain API calls within one action

The complete example is [invoice.workflow.yaml](../examples/openapi/invoice.workflow.yaml).
It searches for a customer, requires exactly one match, and creates an invoice with that ID.

```bash
hiveup generate-openapi examples/openapi/customers.openapi.yaml \
  --name example-invoices --output build/example-invoices \
  --workflow examples/openapi/invoice.workflow.yaml
```

A workflow action declares its own inputs and ordered steps:

```yaml
actions:
  create_customer_invoice:
    description: Find one customer and create an invoice.
    input_schema:
      type: object
      properties:
        email:
          type: string
          example: person@example.com
        amount:
          type: number
          minimum: 0
      required: [email, amount]
    steps:
      - id: find_customer
        operation: searchCustomers
        arguments:
          query:
            email:
              from: inputs.email
      - id: create_invoice
        operation: createInvoice
        arguments:
          body:
            object:
              customer_id:
                from: steps.find_customer.body.items
                select:
                  exactly_one: true
                  field: id
              amount:
                from: inputs.amount
    outputs:
      invoice_id:
        from: steps.create_invoice.body.id
```

Top-level workflow fields are `actions`, `description`, `display_name`, `version`, and `endpoint_filters`.
The version defaults to `1.0.0` and must use `MAJOR.MINOR.PATCH`.
An action accepts `description`, `display_name`, `input_schema`, `steps`, and `outputs`.
Description, input schema, nonempty steps, and explicit nonempty outputs are required.
Unknown workflow fields cause an error. Action names and step IDs must use snake_case.
Step IDs must be unique within the action.

### Expected absence and empty results

A successful response containing an empty list or zero count remains a success. An HTTP
error is not automatically an empty result. For an operation where the provider uses `404`
or `410` for an expected missing resource, a step can return explicit normal action data:

```yaml
steps:
  - id: expand
    operation: expandBitlink
    arguments:
      body:
        object:
          bitlink_id:
            from: inputs.bitlink
    on_http_error:
      '404':
        return:
          result: true
          found: false
          long_url: null
          message: No matching Bitlink was found.
```

The return value is a nonempty literal JSON object. A matching status ends the whole
action successfully; later steps do not run. The generator includes this return shape
as an alternative in the action's output schema and generates a mocked test for it.
This output-schema union does not add support for composed OpenAPI input schemas.

Only `404` and `410` can use this rule, and the operation must declare the status.
Do not use it to hide authentication, permission, rate-limit, or server failures.
The Bitly recipe applies it to expansion only. A click-summary failure still returns an
error because it can mean analytics are unavailable to that account.

### Argument and output bindings

| Binding | Meaning |
| --- | --- |
| `{from: inputs.email}` | Read an action input. |
| `{from: steps.lookup.body.id}` | Read an earlier response body field. |
| `{from: steps.lookup.body.items.0.id}` | Read an array element's field. |
| `{value: 10}` | Supply a literal JSON value. Objects, arrays, and null are also allowed. |
| `{object: {field: <binding>}}` | Build an object from nested bindings. |
| `select: {exactly_one: true, field: id}` | Require one item in the referenced array, then read its field. |

Each binding has exactly one of `from`, `value`, or `object`. `select` can be used on a
reference binding. References use dot-separated property names; a property containing
a dot cannot be addressed. Expressions and executable Python are not supported.

Step `arguments` accepts `path`, `query`, and `header` maps. `body` accepts one binding
for the complete JSON body. Every required API argument must have a binding.
An optional parameter can use a direct action input binding with `optional: true`:

```yaml
arguments:
  query:
    cursor:
      from: inputs.cursor
      optional: true
```

When the input is absent, that parameter is omitted. The generator does not insert
schema defaults into requests. Optional body bindings are not supported; an explicit
workflow can supply a body to an endpoint whose body is optional.

## Authentication

The generator reads the effective OpenAPI `security` requirement and its
`components.securitySchemes` definition. It does not infer authentication from prose.
Check that the provider's spec declares authentication correctly.

| OpenAPI scheme | Generated custom credential | Request |
| --- | --- | --- |
| `http` with `scheme: bearer` | `access_token` | `Authorization: Bearer <value>` |
| `apiKey` in `header` | `api_key` | Provider-defined header name |
| `apiKey` in `query` | `api_key` | Provider-defined query parameter name |
| No security requirement | None | No credential added |

Credential values are supplied at runtime through the platform envelope:

```python
{"auth_type": "Custom", "credentials": {"access_token": "your-token"}}
```

Do not put real tokens into specs, workflows, examples, or generated source files.
The generated `auth.fields` schema validates the inner credentials object.
Configured operations must share the same credential mapping. A public operation can
coexist with a protected one, but the integration-level credential form still applies.
Platform OAuth registration, token exchange, token refresh, and scope selection are outside this MVP.

The config writer keeps `auth.type` before other auth properties. The platform's
System.Text.Json polymorphic upload reader requires this order. Alphabetical sorting
previously caused the misleading error that the auth type was missing; regression tests
cover both API-key and bearer config output.

## Output and regeneration

The output contains:

```text
example-invoices/
  config.json
  example_invoices.py
  requirements.txt
  requirements-dev.txt
  README.md
  icon.png
  __init__.py
  tests/
    __init__.py
    conftest.py
    test_example_invoices_unit.py
```

Runtime requirements use `autohive-integrations-sdk~=2.1.0`. The PNG is a 512×512 placeholder;
replace it before release. There is no generated `pytest.ini`, so an integrations
monorepo can retain shared root fixtures.

The same inputs, HiveUp version, and dependency versions produce the same files.
Formatting can change with the installed Ruff version. Pin your build environment if
you require identical bytes across machines.
Generated Python files are formatted with isolated Ruff settings for Python 3.13 and a
120-character line length, so machine-level Ruff settings do not change the output.

Generation writes into a staging directory and renames it only after rendering succeeds.
Existing output directories are refused. Keep source specs, workflow files, and custom
tests under version control. Generate a new directory and review its diff when inputs
change. There is no merge, incremental update, or preservation of hand edits in generated files.

## Test, package, and try the result

```bash
uv pip install --python .venv/bin/python -r build/example-invoices/requirements-dev.txt
python -m pytest build/example-invoices/tests -m unit -o asyncio_mode=auto -q
hiveup check structure build/example-invoices
hiveup check sync build/example-invoices
hiveup check fetch build/example-invoices
hiveup check lint build/example-invoices
hiveup check format build/example-invoices
hiveup check security build/example-invoices
hiveup package build/example-invoices --output build/example-invoices.zip
```

These are focused commands for the generated integration. `hiveup package` performs
its normal packaging checks and builds Linux/Python 3.13 deployment dependencies.
It does not run unit tests or live API tests; run those separately.
Packaging does not upload or publish the integration.

Generated tests check successful execution and stopping after an invalid first response.
They use samples from schema `example`, `default`, or `enum` values, or a simple value
constructed from the schema. If valid samples cannot be constructed, generation stops.
Add valid examples to the source schema or response media definition; do not weaken
schema constraints just to generate tests.

Generated tests share assumptions with the generator. Add independent request assertions
and safe provider API tests. The [Bitly recipe](../examples/openapi/bitly/README.md) includes
independent tests and an offline demonstration. It covers three existing Bitly actions
and a fourth action that chains expansion with click-summary retrieval.

## Supported features and limits

Supported features are OpenAPI 3.0.x; local nonrecursive `#/` references; one absolute HTTPS
server per selected operation; operation/path server overrides; GET, POST, PUT, PATCH,
DELETE, HEAD, and OPTIONS; scalar path/query/header parameters with standard styles;
JSON request and response bodies; exact success status codes; and responses with no body.

Schemas support explicitly typed objects, arrays, strings, integers, numbers, and booleans,
with normal constraints such as enum, required fields, bounds, and OpenAPI `nullable` conversion.
JSON Schema `format` values remain annotations; email and date formats are not enforced.
Only selected operations are converted, so unsupported schemas in unrelated operations
do not normally prevent generation.

The MVP rejects OpenAPI 3.1, external/recursive references, YAML aliases and duplicate keys,
composite schemas (`allOf`, `oneOf`, `anyOf`), `readOnly`/`writeOnly`, binary data, non-JSON
content, cookie parameters, array/object parameters, server variables, wildcard success
statuses, response links, callbacks, deprecated selected operations, and TRACE.
Multiple successful responses for one operation must have the same schema, including
schema annotations. Automatic action generation requires request bodies to be required;
use an explicit workflow to supply an optional API body.

The supported-subset checks are not a complete OpenAPI validator. Validate the provider
contract separately if required. Review semantic details, missing auth declarations,
provider-specific defaults, parameter encoding, permissions, and rate limits before release.

### Execution and errors

Steps execute sequentially. A missing reference, invalid request/response value, undeclared
status, or HTTP error stops the action. Earlier API calls are not undone. There is no
rollback, compensation, polling, parallelism, condition, loop, automatic pagination,
or custom transformation hook.

The runtime helper sends a top-level JSON `null` as explicit bytes because SDK 2.1 treats
`json=None` as an absent request body. For a response that declares no body, it accepts the
SDK's empty-string or null representation, including empty `202` responses.

The generator adds no retry layer. The SDK's own HTTP behavior still applies. Check
provider idempotency before using write operations. Unmapped HTTP errors include the
HTTP status and omit provider response bodies and credentials. For chained actions the
message also states that earlier steps may have completed. Unexpected infrastructure
exceptions are allowed to propagate. Structured provider error details remain unsupported.
The generated error message does not suppress the SDK's own transport logging.

## Maintainer guide

The implementation is in `src/hiveup/openapi`:

| File or function | Responsibility |
| --- | --- |
| `cli.py` | Register the Typer command and translate expected failures to CLI errors. |
| `generator.load_document` | Read safe JSON/YAML; reject duplicate keys, aliases, and non-JSON values. |
| `generator.dereference` | Resolve local references and reject cycles. |
| `generator.operation_model` | Build a common endpoint model for URL, method, parameters, auth, bodies, and responses. |
| `generator.referenced_schema` / `validate_arguments` | Check workflow paths, earlier-step references, required arguments, and basic types. |
| `generator.render` | Emit Python handlers, tests, and fixtures; format the source with Ruff. |
| `generator.generate` | Select operations, create config/output schemas, and stage output files. |
| `runtime.py` | Helpers copied into generated modules for binding resolution, encoding, schema checks, and SDK requests. |

The emitter writes explicit awaited requests for each step. It also embeds an `OPERATIONS`
dictionary and runtime helper source. Execution does not parse the OpenAPI file or load
the generator. Bindings use dictionary/list traversal; they do not use `eval`.
Static binding checks compare basic types. Actual request and response values are checked
against their full schemas at runtime. A statically valid binding can still fail on a
missing optional field or a constraint that differs between the source and target schemas.

Run focused checks when changing this feature:

```bash
python -m pytest tests/test_openapi_generator.py -q -o asyncio_default_fixture_loop_scope=function
ruff check --config ruff.toml src/hiveup/openapi tests/test_openapi_generator.py examples/openapi
ruff format --check --config ruff.toml src/hiveup/openapi tests/test_openapi_generator.py examples/openapi
```

Tests use the released SDK with mocked HTTP responses. They cover chained request mapping,
authentication, path encoding, optional omission, schema failures, invalid workflows,
unsupported features, output protection, reproducibility, and running generated tests.
The Bitly recipe test also runs its independent generated-integration tests and offline demo.
The existing Self Test workflow runs these tests; example changes trigger that workflow too.
The installed-wheel smoke test checks that generation works outside the source checkout.
