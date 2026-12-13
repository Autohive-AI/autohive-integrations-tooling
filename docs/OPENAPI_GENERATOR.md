# Generate integrations from OpenAPI

`hiveup generate-openapi` creates an Autohive SDK 2.1 Python integration from a local
OpenAPI 3.0 or 3.1 document. It uses fixed conversion rules and Python templates. Generation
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
Explicit actions can use the single-call shorthand or full workflow syntax below.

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

Top-level workflow fields are `actions`, `description`, `display_name`, `version`, `endpoint_filters`,
`auth`, and `server_variables`. All additions are optional; existing workflows remain valid.
The version defaults to `1.0.0` and must use `MAJOR.MINOR.PATCH`.
An action accepts `description`, `display_name`, `input_schema`, `steps`, and `outputs`.
For the full form, description, input schema, nonempty steps, and explicit nonempty outputs are required.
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
schema defaults into requests. An optional API body can also bind a direct optional input
with `optional: true`. Automatic and short-form actions omit an absent optional body.
An explicitly supplied JSON null remains a JSON null.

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
For platform OAuth, declare explicit metadata as shown below. The platform performs token
exchange and refresh. This tool does not register a provider or implement an OAuth server.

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

The generator accepts OpenAPI 3.0.x and a bounded OpenAPI 3.1 schema subset. It converts
schemas to Draft 4 for SDK 2.1 validation. Support for a document version does not mean
support for every feature of that version.

| Area | Supported | Limits |
| --- | --- | --- |
| References | Local nonrecursive pointers and relative JSON/YAML file references | Referenced files must remain under the initial spec directory, including after symlink resolution. No remote downloads, recursion, `$ref` siblings, anchors, or dynamic references. Python callers must use `load_document` for file-relative references. |
| Schemas | Typed objects, arrays, scalars, null, type unions, `allOf`, `oneOf`, `anyOf`, `const`, bounds, enums, normal constraints | No boolean schemas, `not`, conditionals, `unevaluatedProperties`, `dependentSchemas`, `prefixItems`, or custom dialects. Unsupported keywords fail. Composite schemas retain their validation rules; sample generation may require an example. |
| Field direction | Omit `readOnly` fields from request schemas and `writeOnly` fields from response schemas | Required lists are adjusted for each view. Workflow input schemas remain explicit. |
| Methods | GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS | No TRACE, callbacks, or deprecated selected operations. |
| Parameters | Scalar path/header/query values; scalar arrays with form/spaceDelimited/pipeDelimited; flat query objects with form/deepObject | Path and header values remain scalar. Query objects must declare scalar properties and `additionalProperties: false`. deepObject requires `explode: true`; space/pipe arrays require `explode: false`. No cookie parameters, nested query structures, or allowReserved. |
| Request bodies | JSON, form-encoded flat objects, multipart flat objects and files, raw binary files | Exactly one content type per request. Form fields are scalars or scalar arrays. Multipart also accepts file fields. No nested form objects or custom `encoding`. |
| Responses | JSON, no body, or declared binary media | Exact success statuses only. Each status can have its own schema. A chain can reference a field only when it exists in every possible response, unless a default is supplied. An operation cannot mix JSON and binary success responses. No response links or form responses. |
| Authentication | One API-key or bearer mapping; explicit platform OAuth metadata | No multiple required/alternative schemes, Basic auth, AWS signing, token endpoint code, or provider registration. |
| Servers | One HTTPS server per selected operation; static variables or input-selected enum values | No arbitrary runtime URLs. Dynamic values must be safe URL labels from the spec enum. |
| Files | Inline `{name, contentType, content}` objects, with base64 content | 16 MiB maximum decoded file size and total encoded multipart request body. No streaming, file URLs, resumable/chunked upload protocols, or SDK 3 File objects. Downloads use a separate byte transport with a 30-second timeout, no redirects, and no retries. |

JSON Schema formats remain annotations. The checks are not a complete OpenAPI validator.
Validate the provider contract separately. Check the actual provider behavior, permissions,
parameter encoding, defaults, and rate limits before release.

### Execution and errors

Steps run sequentially. A missing reference, invalid value, undeclared status, or unmapped
HTTP error stops the action. Earlier calls are not undone. There is no rollback, compensation,
parallel execution, arbitrary script, general loop, or custom transformation hook.
Pagination and polling are bounded features with explicit rules, described below.

The runtime sends a top-level JSON null as bytes because SDK 2.1 treats `json=None` as an
absent body. Empty success responses may use the SDK's empty-string or null representation.
The tool adds no retry layer. JSON and upload calls retain SDK HTTP behavior; binary
downloads use the byte transport described above. Check idempotency before using writes.
Unmapped errors expose the status, not the provider body. Explicit error mappings can expose
selected scalar fields. Unexpected infrastructure exceptions may propagate. These policies
do not suppress the SDK's own logging.

## Single-call shorthand

Use one line per action when the endpoint defines its shape:

```yaml
actions:
  current_user: {operation: getUser}
  get_clicks: {operation: getClicksSummaryForBitlink}
```

Inputs, argument bindings, and output schemas come from OpenAPI. The response body is
returned under `result`. The short form also accepts `description`, `display_name`,
`on_http_error`, `pagination`, and `poll`. It cannot mix these fields with full-form
`steps`, `input_schema`, or `outputs`. Use the full form to change action shapes.
Explicit names still override automatically selected action names.

## Platform OAuth and server values

```yaml
auth:
  type: platform
  provider: ExampleProvider
  scopes: [items:read]
  use_pkce: true
server_variables:
  region: {input: region}
  version: v1
```

The provider must already be registered on the platform. `provider` is its exact platform
name. Every scope required by selected OpenAPI OAuth2 operations must be listed. Bearer
operations can also use this platform metadata. Tokens come from
`context.auth.credentials.access_token`; secrets are not stored in the workflow.

Server definitions come from OpenAPI. Static values use their declared defaults when not
overridden. Each dynamic variable needs an OpenAPI enum and a default. Automatic and
short-form actions gain a required string input with that enum. Full workflows must declare
the corresponding input themselves. Dynamic choices contain only letters, digits,
underscores, and hyphens. This supports a fixed set of regions or tenants, not arbitrary
customer-supplied domains. A separate configuration is needed for each unrestricted tenant.

## Bounded pagination

```yaml
actions:
  list_all:
    operation: listItems
    pagination:
      mode: cursor
      items: items
      parameter: cursor
      next: next_cursor
      max_pages: 10
      max_items: 1000
```

All paths are relative to the response body. `items` must resolve to an array. `parameter`
names an existing query parameter; pagination owns it, so authors do not bind it separately.
Cursor parameters must be optional strings. The first call omits the cursor. A missing,
null, or empty next cursor ends the operation. A repeated cursor fails.

For page numbers, use `mode: page`, an integer `parameter`, and optional `start` (default 1).
Omit `next`. An empty items array ends page pagination. Only GET operations are supported.
The output keeps the last response metadata and replaces its items array with all collected
items. Per-page array count limits are replaced by the aggregate item limit in the output
schema. Other response constraints still apply.

Defaults are 10 pages and 1000 items. Hard maxima are 100 pages and 10000 items. Reaching
either limit before completion fails; partial data is not returned as success. Pagination
and polling cannot share a step. Generated tests use a terminal page sample; authors must
add independent multi-page provider tests.

## Bounded polling

```yaml
actions:
  wait_for_export:
    operation: getExport
    poll:
      status: status
      complete: [done]
      failed: [failed, cancelled]
      max_attempts: 10
      interval: 1
      timeout: 60
```

Polling repeats one GET with the same arguments. A preceding step can supply a job ID.
`status` is a body path. Complete states are required; failed states default to an empty
list. Both lists must match the declared status schema and must not overlap. A complete
state returns the final response. A failed state, timeout, or attempt limit returns an error.
Defaults are 10 attempts, a 1-second interval, and a 60-second total timeout. Hard maxima are
100 attempts, a 60-second interval, and a 600-second timeout. Values must be positive.
Generated tests use a completed sample; add independent pending/failure tests for the provider.

## Conditions, defaults, and small transformations

A full workflow step can use `when: {from: inputs.customer_id, exists: true}` or
`when: {from: inputs.enabled, equals: true}`. Only one test is allowed. A false condition
skips the call and records a null body for that step. Whole-body outputs therefore include
null in their schema. References into a skipped body's fields require a compatible default:

```yaml
outputs:
  name:
    from: steps.lookup.body.name
    default: unavailable
    transform: lowercase
```

Defaults apply to missing values, not explicit null. Transforms support `trim`, `lowercase`,
and `uppercase` on string references. Field selection and renaming use ordinary output
bindings. There is no expression language, arbitrary conversion code, or general branching.

## Explicit provider error mappings

```yaml
on_http_error:
  '400':
    error:
      message: The provider rejected the request.
      fields:
        code: error.code
```

The status must be declared by the operation. `error` requires a fixed message and can map
labels to dotted provider-body paths. Only scalar values are exposed. Control characters
are removed; each selected value is capped at 200 characters and the message at 1000.
Credential string values are redacted. Map only fields that are safe to expose. Missing
or non-scalar fields are omitted. This remains an action error, not a successful result.
The existing `return` policy remains restricted to expected 404/410 absence. Each status
must use exactly one of `error` or `return`.

## Generation history and later edits

Every emitted Python file has a comment with the OpenAPI generator version and HiveUp
package version. The current generator component version is `0.2.0`. Named sections identify
runtime helpers, operation definitions, action handlers, and test code. Original text hashes
are saved in `.hiveup-openapi.json`; keep that file unchanged.

After an agent or person edits generated files, run:

```bash
hiveup annotate-openapi-changes build/my-integration
hiveup annotate-openapi-changes build/my-integration --check
```

The first command adds `# Modified after initial generation: ...` comments to changed Python
sections and files. The entry point also lists changed non-Python files and removed files.
New Python files receive an added-file comment. Other added files and changed binary files
are listed in the entry point. Dependency directories, virtual environments, Git metadata,
Python/tool caches, and `.env` are excluded.
The original hashes are not reset. Annotation is idempotent. `--check` writes nothing and
fails when annotations are missing. Generated `AGENTS.md` tells future agents to run both
commands after edits. The Bitly build annotates its copied contract tests and README notes.

An external editor cannot automatically trigger this command. Run it in the edit workflow
or CI to enforce the rule. Removing or changing the provenance manifest defeats the check;
it is an audit aid, not a signature or tamper-proof record. Regenerate into a new directory and review the diff.

## Maintainer guide

The implementation is in `src/hiveup/openapi`:

Bump `provenance.GENERATOR_VERSION` when generation rules or emitted runtime behavior
change. The component version is separate from the HiveUp package release version.

| File or function | Responsibility |
| --- | --- |
| `cli.py` | Register the Typer command and translate expected failures to CLI errors. |
| `generator.load_document` | Read safe JSON/YAML; reject duplicate keys, aliases, and non-JSON values. |
| `generator.dereference` | Resolve local references and reject cycles. |
| `generator.operation_model` | Build a common endpoint model for URL, method, parameters, auth, bodies, and responses. |
| `generator.referenced_schema` / `validate_arguments` | Check workflow paths, earlier-step references, required arguments, and basic types. |
| `generator.render` | Emit Python handlers, tests, and fixtures; format the source with Ruff. |
| `generator.generate` | Select operations, create config/output schemas, and stage output files. |
| `schemas.py` | Convert directional schemas and preserve composition constraints. |
| `provenance.py` | Record generator versions and annotate edits against original hashes. |
| `runtime.py` | Helpers copied into generated modules for binding resolution, encoding, schema checks, and SDK requests. |

The emitter writes explicit awaited requests for each step. It also embeds an `OPERATIONS`
dictionary and runtime helper source. Execution does not parse the OpenAPI file or load
the generator. Bindings use dictionary/list traversal; they do not use `eval`.
Static binding checks compare basic types. Actual request and response values are checked
against their full schemas at runtime. A statically valid binding can still fail on a
missing optional field or a constraint that differs between the source and target schemas.

Run focused checks when changing this feature:

```bash
python -m pytest tests/test_openapi_generator.py tests/test_openapi_features.py -q -o asyncio_default_fixture_loop_scope=function
ruff check --config ruff.toml src/hiveup/openapi tests/test_openapi_generator.py tests/test_openapi_features.py examples/openapi
ruff format --check --config ruff.toml src/hiveup/openapi tests/test_openapi_generator.py tests/test_openapi_features.py examples/openapi
```

Tests use the released SDK with mocked HTTP responses. They cover chained request mapping,
authentication, path encoding, optional omission, schema failures, invalid workflows,
unsupported features, output protection, reproducibility, and running generated tests.
The Bitly recipe test also runs its independent generated-integration tests and offline demo.
The existing Self Test workflow runs these tests; example changes trigger that workflow too.
The installed-wheel smoke test checks that generation works outside the source checkout.
