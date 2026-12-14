import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from autohive_integrations_sdk import ExecutionContext, FetchResponse, HTTPError, ResultType
from hiveup.openapi import GenerationError, generate
from typer.testing import CliRunner
from hiveup.cli import app
from hiveup.openapi.generator import load_document, schema

pytestmark = pytest.mark.unit
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "openapi"


@pytest.fixture
def spec():
    return load_document(EXAMPLES / "customers.openapi.yaml")


@pytest.fixture
def workflow():
    return load_document(EXAMPLES / "invoice.workflow.yaml")


def load_generated(output):
    module_path = next(path for path in output.glob("*.py") if path.name != "__init__.py")
    spec = importlib.util.spec_from_file_location(module_path.stem, module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, getattr(module, module_path.stem)


def context(*responses):
    result = MagicMock()
    result.auth = {"auth_type": "Custom", "credentials": {"api_key": "test-credential"}}
    result.fetch = AsyncMock(side_effect=list(responses))
    return result


def response(data, status=200):
    return FetchResponse(status=status, headers={}, data=data)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_default", [False, True])
async def test_nested_output_checked_before_invoice_write(spec, workflow, tmp_path, use_default):
    spec["components"]["schemas"]["Customer"]["properties"]["email"]["example"] = "a@example.com"
    spec["components"]["schemas"]["Customer"]["example"] = {"id": "c", "email": "a@example.com"}
    email = {"from": "steps.find_customer.body.items.0.email"}
    if use_default:
        email["default"] = "missing"
    action = workflow["actions"]["create_customer_invoice"]
    action["outputs"] = {"details": {"object": {"email": email, "invoice": action["outputs"]["invoice_id"]}}}
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": [{"id": "c"}]}), response({"id": "i"}, 201))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 5}, ctx)
    if use_default:
        assert result.result.data == {"details": {"email": "missing", "invoice": "i"}}
        assert ctx.fetch.await_count == 2
    else:
        assert result.type == ResultType.ACTION_ERROR
        assert ctx.fetch.await_count == 1


@pytest.mark.asyncio
async def test_blank_path_rejected_before_request(tmp_path):
    output = tmp_path / "generated"
    generate(simple_spec(), "item-api", output)
    _, integration = load_generated(output)
    ctx = context()
    for value in ("", "  "):
        result = await integration.execute_action("get_item", {"id": value}, ctx)
        assert result.type == ResultType.ACTION_ERROR
    ctx.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_chain_maps_customer_id_and_amount_to_invoice(spec, workflow, tmp_path):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": [{"id": "customer/7"}]}), response({"id": "invoice-9"}, 201))

    result = await integration.execute_action(
        "create_customer_invoice", {"email": "person@example.com", "amount": 125}, ctx
    )

    assert result.type == ResultType.ACTION
    assert result.result.data == {"invoice_id": "invoice-9"}
    assert ctx.fetch.await_args_list == [
        call(
            "https://api.example.com/v1/customers",
            method="GET",
            headers={"X-API-Key": "test-credential"},
            params={"email": "person@example.com"},
        ),
        call(
            "https://api.example.com/v1/invoices",
            method="POST",
            headers={"X-API-Key": "test-credential"},
            params={},
            json={"customer_id": "customer/7", "amount": 125},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("items", [[], [{"id": "one"}, {"id": "two"}]])
async def test_exactly_one_failure_stops_before_write(spec, workflow, tmp_path, items):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": items}))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 5}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert result.result.message == "Selection requires exactly one item."
    assert ctx.fetch.await_count == 1


@pytest.mark.asyncio
async def test_invalid_provider_shape_stops_chain_without_data_leak(spec, workflow, tmp_path):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"secret": "never-display-this"}))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 5}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert "never-display-this" not in result.result.message
    assert ctx.fetch.await_count == 1


@pytest.mark.asyncio
async def test_http_error_stops_chain_and_omits_provider_message(spec, workflow, tmp_path):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(HTTPError(status=403, message="secret-provider-data"))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 5}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert "secret-provider-data" not in result.result.message
    assert ctx.fetch.await_count == 1


@pytest.mark.asyncio
async def test_second_call_failure_does_not_repeat_first_call(spec, workflow, tmp_path):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": [{"id": "customer-7"}]}), response({}, 503))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 5}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert ctx.fetch.await_count == 2


@pytest.mark.asyncio
async def test_input_and_auth_validation_prevent_requests(spec, workflow, tmp_path):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context()
    invalid = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": -5}, ctx)
    assert invalid.type == ResultType.VALIDATION_ERROR
    ctx.auth = {"auth_type": "Custom", "credentials": {}}
    missing_auth = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 5}, ctx)
    assert missing_auth.type == ResultType.VALIDATION_ERROR
    ctx.fetch.assert_not_awaited()


def simple_spec():
    return {
        "openapi": "3.0.3",
        "info": {"title": "test", "version": "1.0.0"},
        "servers": [{"url": "https://api.example.com/v1"}],
        "paths": {
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "enabled", "in": "query", "schema": {"type": "boolean", "default": True}},
                        {"name": "X-Count", "in": "header", "schema": {"type": "integer"}},
                    ],
                    "responses": {
                        "200": {"description": "ok", "content": {"application/json": {"schema": {"type": "string"}}}}
                    },
                }
            }
        },
    }


@pytest.mark.asyncio
async def test_path_encoding_optional_omission_and_scalar_serialization(tmp_path):
    output = tmp_path / "generated"
    generate(simple_spec(), "items-example", output)
    _, integration = load_generated(output)
    ctx = context(response("ok"), response("ok"))
    result = await integration.execute_action("get_item", {"id": "a/b ?#", "enabled": False, "X-Count": 0}, ctx)
    assert result.type == ResultType.ACTION
    ctx.fetch.assert_awaited_with(
        "https://api.example.com/v1/items/a%2Fb%20%3F%23",
        method="GET",
        headers={"X-Count": "0"},
        params={"enabled": "false"},
    )
    await integration.execute_action("get_item", {"id": "a"}, ctx)
    ctx.fetch.assert_awaited_with("https://api.example.com/v1/items/a", method="GET", headers={}, params={})


@pytest.mark.asyncio
async def test_bearer_and_query_auth(tmp_path, monkeypatch):
    for index, definition in enumerate(
        [
            {"type": "http", "scheme": "bearer"},
            {"type": "apiKey", "in": "query", "name": "key"},
        ]
    ):
        spec = simple_spec()
        spec["components"] = {"securitySchemes": {"Auth": definition}}
        spec["security"] = [{"Auth": []}]
        output = tmp_path / f"generated-{index}"
        generate(spec, f"auth-example-{index}", output)
        module, integration = load_generated(output)
        restricted = AsyncMock(return_value=response("ok"))
        monkeypatch.setattr(module, "restricted_fetch", restricted)
        ctx = context(response("ok"))
        if index == 0:
            ctx.auth["credentials"] = {"access_token": "test-token"}
        result = await integration.execute_action("get_item", {"id": "a"}, ctx)
        assert result.type == ResultType.ACTION
        if index == 0:
            restricted.assert_not_awaited()
            assert ctx.fetch.await_args.kwargs["headers"] == {"Authorization": "Bearer test-token"}
        else:
            ctx.fetch.assert_not_awaited()
            assert restricted.await_args.kwargs["params"] == {"key": "test-credential"}


@pytest.mark.asyncio
async def test_no_content_response_and_nullable_schema(tmp_path):
    spec = simple_spec()
    operation = spec["paths"]["/items/{id}"]["get"]
    operation["responses"] = {"204": {"description": "No content"}}
    output = tmp_path / "no-content"
    generate(spec, "empty-example", output)
    _, integration = load_generated(output)
    result = await integration.execute_action("get_item", {"id": "a"}, context(response(None, 204)))
    assert result.type == ResultType.ACTION
    assert result.result.data == {"result": None}
    operation["responses"] = {
        "200": {"description": "ok", "content": {"application/json": {"schema": {"type": "string", "nullable": True}}}}
    }
    generate(spec, "null-example", tmp_path / "nullable")
    _, integration = load_generated(tmp_path / "nullable")
    result = await integration.execute_action("get_item", {"id": "a"}, context(response(None)))
    assert result.type == ResultType.ACTION


def test_generation_is_reproducible_and_does_not_overwrite(spec, workflow, tmp_path):
    generate(spec, "invoice-example", tmp_path / "first", copy.deepcopy(workflow))
    generate(spec, "invoice-example", tmp_path / "second", copy.deepcopy(workflow))
    first = {
        path.relative_to(tmp_path / "first"): path.read_bytes()
        for path in (tmp_path / "first").rglob("*")
        if path.is_file()
    }
    second = {
        path.relative_to(tmp_path / "second"): path.read_bytes()
        for path in (tmp_path / "second").rglob("*")
        if path.is_file()
    }
    assert first == second
    assert "pytest.ini" not in {str(path) for path in first}
    with pytest.raises(GenerationError, match="already exists"):
        generate(spec, "invoice-example", tmp_path / "first", workflow)
    assert not list(tmp_path.glob(".openapi-stage-*"))


@pytest.mark.parametrize(
    "mutation, message",
    [
        (lambda s: s.update(openapi="3.2.0"), "3.0"),
        (lambda s: s["servers"][0].update(url="http://example.com"), "HTTPS"),
        (lambda s: s.update(security=[{"missing": []}]), "Unknown security"),
        (lambda s: s.update(security=[{}, {"Auth": []}]), "one required"),
        (
            lambda s: s["paths"]["/items/{id}"]["get"]["parameters"][0]["schema"].update(
                type="array", items={"type": "string"}
            ),
            "scalar",
        ),
        (
            lambda s: s["paths"]["/items/{id}"]["get"]["parameters"][0].update(
                schema={"$ref": "https://example.com/schema"}
            ),
            "local",
        ),
        (
            lambda s: s["paths"]["/items/{id}"]["get"]["parameters"][0].update(schema={"not": {"type": "string"}}),
            "Unsupported fields",
        ),
        (
            lambda s: s["paths"]["/items/{id}"]["get"].update(requestBody={"content": {"multipart/form-data": {}}}),
            "supported type",
        ),
    ],
)
def test_unsupported_features_fail_before_creating_output(tmp_path, mutation, message):
    spec = simple_spec()
    mutation(spec)
    with pytest.raises(GenerationError, match=message):
        generate(spec, "test-example", tmp_path / "output")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    "mutation, message",
    [
        (
            lambda w: w["actions"]["create_customer_invoice"]["steps"][0]["arguments"]["query"]["email"].update(
                {"from": "steps.create_invoice.body.id"}
            ),
            "forward reference",
        ),
        (
            lambda w: w["actions"]["create_customer_invoice"]["steps"][1]["arguments"]["body"]["object"][
                "amount"
            ].update({"from": "inputs.email"}),
            "type mismatch",
        ),
        (lambda w: w["actions"]["create_customer_invoice"]["steps"][0].update(arguments={}), "Missing required"),
        (lambda w: w["actions"]["create_customer_invoice"]["steps"][1].update(id="find_customer"), "unique"),
        (lambda w: w["actions"]["create_customer_invoice"]["steps"][0].update(retry=3), "Unsupported fields"),
    ],
)
def test_invalid_workflows_fail_before_output(spec, workflow, tmp_path, mutation, message):
    mutation(workflow)
    with pytest.raises(GenerationError, match=message):
        generate(spec, "invoice-example", tmp_path / "output", workflow)
    assert not (tmp_path / "output").exists()


def test_recursive_references_fail_without_recursing_forever(tmp_path):
    spec = simple_spec()
    spec["components"] = {
        "schemas": {"Node": {"type": "object", "properties": {"child": {"$ref": "#/components/schemas/Node"}}}}
    }
    spec["paths"]["/items/{id}"]["get"]["parameters"][0]["schema"] = {"$ref": "#/components/schemas/Node"}
    with pytest.raises(GenerationError, match="Recursive reference"):
        generate(spec, "test-example", tmp_path / "output")


def test_selection_excludes_unsupported_operations(spec, tmp_path):
    spec["paths"]["/invoices"]["post"]["requestBody"]["content"] = {"multipart/form-data": {}}
    config = generate(spec, "test-example", tmp_path / "output", selected=["searchCustomers"])
    assert list(config["actions"]) == ["search_customers"]


def test_cli_json_input_and_clear_error(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(simple_spec()))
    command = ["generate-openapi", str(path), "--name", "test-example", "--output", str(tmp_path / "out")]
    assert CliRunner().invoke(app, command).exit_code == 0
    repeated = CliRunner().invoke(app, command)
    assert repeated.exit_code == 1
    assert "already exists" in repeated.stderr


def test_cli_can_generate_a_workflow(tmp_path):
    output = tmp_path / "invoice-example"
    result = CliRunner().invoke(
        app,
        [
            "generate-openapi",
            str(EXAMPLES / "customers.openapi.yaml"),
            "--name",
            "invoice-example",
            "--output",
            str(output),
            "--workflow",
            str(EXAMPLES / "invoice.workflow.yaml"),
        ],
    )
    assert result.exit_code == 0, result.output
    config = json.loads((output / "config.json").read_text(encoding="utf-8"))
    assert list(config["actions"]) == ["create_customer_invoice"]


def test_cli_operation_selection_and_usage_errors(tmp_path):
    output = tmp_path / "selected"
    command = [
        "generate-openapi",
        str(EXAMPLES / "customers.openapi.yaml"),
        "--name",
        "selected-api",
        "--output",
        str(output),
        "--operation",
        "searchCustomers",
    ]
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 0, result.output
    config = json.loads((output / "config.json").read_text(encoding="utf-8"))
    assert list(config["actions"]) == ["search_customers"]
    conflict = CliRunner().invoke(app, command + ["--workflow", str(EXAMPLES / "invoice.workflow.yaml")])
    assert conflict.exit_code == 1
    assert "not both" in conflict.stderr
    assert CliRunner().invoke(app, ["generate-openapi"]).exit_code == 2


def test_cli_missing_spec_is_a_clear_failure(tmp_path):
    output = tmp_path / "output"
    result = CliRunner().invoke(
        app, ["generate-openapi", str(tmp_path / "missing.json"), "--name", "example-api", "--output", str(output)]
    )
    assert result.exit_code == 1
    assert "Generation failed" in result.stderr
    assert not output.exists()


def test_formatter_preserves_unicode():
    from hiveup.openapi.generator import format_python

    source = 'description = "A contact — café"\n'
    assert format_python(source) == source


@pytest.mark.parametrize(
    "filename,text,expected",
    [
        ("spec.json", '{"value": 1e3}', {"value": 1000.0}),
        ("spec.yaml", "value: 1e3\nleading: 010\noctal: 0o10\n", {"value": 1000.0, "leading": 10, "octal": 8}),
    ],
)
def test_document_numbers_follow_json_and_yaml12_rules(tmp_path, filename, text, expected):
    path = tmp_path / filename
    path.write_text(text, encoding="utf-8")
    assert load_document(path) == expected


@pytest.mark.parametrize(
    "filename,text",
    [
        ("spec.json", '{"name": 1, "name": 2}'),
        ("spec.yaml", '200: first\n"200": second\n'),
        ("spec.json", '{"value": NaN}'),
        ("spec.json", '{"value": 1e999}'),
        ("spec.json", '{unquoted: "not JSON"}'),
    ],
)
def test_document_loader_rejects_ambiguous_or_invalid_json(tmp_path, filename, text):
    path = tmp_path / filename
    path.write_text(text, encoding="utf-8")
    with pytest.raises(GenerationError):
        load_document(path)


@pytest.mark.parametrize("name", ["str", "dict", "len"])
def test_name_cannot_shadow_python_builtins(tmp_path, name):
    with pytest.raises(GenerationError, match="collides"):
        generate(simple_spec(), name, tmp_path / "output")


def sdk_transport(status, data=None, empty=False):
    """Run the real SDK fetch method with a fake aiohttp transport; no sockets are opened."""
    provider = MagicMock()
    provider.status = status
    provider.ok = True
    provider.headers = {} if empty else {"Content-Type": "application/json"}
    provider.json = AsyncMock(return_value=data)
    provider.text = AsyncMock(return_value="")
    manager = AsyncMock()
    manager.__aenter__.return_value = provider
    sdk = ExecutionContext(auth={})
    sdk._session = MagicMock()
    sdk._session.request.return_value = manager
    return sdk


@pytest.mark.asyncio
async def test_json_null_body_is_sent_over_the_real_sdk_transport(tmp_path):
    spec = simple_spec()
    spec["paths"]["/items/{id}"]["get"]["requestBody"] = {
        "required": True,
        "content": {"application/json": {"schema": {"type": "string", "nullable": True, "example": None}}},
    }
    output = tmp_path / "generated"
    generate(spec, "null-body", output)
    _, integration = load_generated(output)
    sdk = sdk_transport(200, "ok")
    result = await integration.execute_action("get_item", {"id": "item-1", "body": None}, sdk)
    assert result.type == ResultType.ACTION
    wire = sdk._session.request.call_args.kwargs
    assert wire["data"] == b"null"
    assert wire["headers"]["Content-Type"] == "application/json"


@pytest.mark.asyncio
async def test_empty_202_response_is_accepted_through_the_real_sdk(tmp_path):
    spec = simple_spec()
    spec["paths"]["/items/{id}"]["get"]["responses"] = {"202": {"description": "Accepted without a body"}}
    output = tmp_path / "generated"
    generate(spec, "empty-body", output)
    _, integration = load_generated(output)
    result = await integration.execute_action("get_item", {"id": "item-1"}, sdk_transport(202, empty=True))
    assert result.type == ResultType.ACTION
    assert result.result.data == {"result": None}


@pytest.mark.parametrize(
    "mutation",
    [
        lambda spec: spec.update(info=None),
        lambda spec: spec.update(components=None),
        lambda spec: spec["paths"]["/items/{id}"]["get"]["parameters"][0].update(required="true"),
        lambda spec: spec["paths"]["/items/{id}"]["get"]["parameters"][0]["schema"].update(required=None),
    ],
)
def test_malformed_documents_raise_expected_generation_errors(tmp_path, mutation):
    spec = simple_spec()
    mutation(spec)
    with pytest.raises(GenerationError):
        generate(spec, "example-api", tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_explicit_null_workflow_actions_do_not_generate_all_operations(spec, tmp_path):
    with pytest.raises(GenerationError, match="actions"):
        generate(spec, "example-api", tmp_path / "output", {"actions": None})


@pytest.mark.parametrize(
    "filters,expected",
    [
        ({"include": {"tags": ["Missing", "Customers"]}}, {"search_customers"}),
        ({"include": {"methods": ["GET", "DELETE"]}}, {"search_customers"}),
        ({"include": {"paths": ["/customers", "/absent/*"]}}, {"search_customers"}),
        ({"include": {"operation_ids": ["searchCustomers"]}}, {"search_customers"}),
        ({"exclude": {"deprecated": True}}, {"search_customers"}),
        ({"include": {"deprecated": False}}, {"search_customers"}),
        ({"include": {"tags": ["Customers"], "methods": ["GET"]}}, {"search_customers"}),
        ({"exclude": {"methods": ["POST"], "paths": ["/absent/*"]}}, {"search_customers"}),
        ({"include": {"paths": ["/*"]}, "exclude": {"tags": ["Invoices"]}}, {"search_customers"}),
    ],
)
def test_endpoint_filters_select_operations(spec, tmp_path, filters, expected):
    spec["paths"]["/customers"]["get"]["tags"] = ["Customers"]
    spec["paths"]["/invoices"]["post"].update(tags=["Invoices"], deprecated=True)
    config = generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": filters})
    assert set(config["actions"]) == expected


def test_empty_endpoint_filters_generate_all_operations(spec, tmp_path):
    config = generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": {}})
    assert set(config["actions"]) == {"search_customers", "create_invoice"}


def test_endpoint_filters_do_not_enable_unsupported_deprecated_operations(spec, tmp_path):
    spec["paths"]["/invoices"]["post"]["deprecated"] = True
    with pytest.raises(GenerationError, match="Deprecated operations must be excluded"):
        generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": {"include": {"deprecated": True}}})
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    "filters",
    [
        None,
        False,
        [],
        {"unknown": {}},
        {"include": None},
        {"include": {"summary": ["text"]}},
        {"include": {"methods": "GET"}},
        {"include": {"methods": ["get"]}},
        {"include": {"tags": []}},
        {"include": {"paths": [""]}},
        {"exclude": {"operation_ids": [1]}},
        {"exclude": {"deprecated": "true"}},
        {"exclude": {"deprecated": 1}},
    ],
)
def test_invalid_endpoint_filters_fail_before_output(spec, tmp_path, filters):
    with pytest.raises(GenerationError):
        generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": filters})
    assert not (tmp_path / "output").exists()


def test_endpoint_filters_reject_cli_operation_selection(spec, tmp_path):
    with pytest.raises(GenerationError, match="Use --operation or endpoint_filters"):
        generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": {}}, selected=["searchCustomers"])


def test_endpoint_filters_no_matches_fail_before_output(spec, tmp_path):
    filters = {"include": {"tags": ["Missing"], "methods": ["GET"]}}
    with pytest.raises(GenerationError, match="No operations selected"):
        generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": filters})
    assert not (tmp_path / "output").exists()


def test_endpoint_filters_include_fields_use_and(spec, tmp_path):
    spec["paths"]["/invoices"]["post"]["tags"] = ["Invoices"]
    filters = {"include": {"tags": ["Invoices"], "methods": ["GET"]}}
    with pytest.raises(GenerationError, match="No operations selected"):
        generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": filters})


@pytest.mark.parametrize("filters", [{"include": {}, "exclude": {}}, {"include": {"paths": ["/invoices"]}}])
def test_endpoint_filters_preserve_converted_nullable_inputs(spec, workflow, tmp_path, filters):
    body = spec["paths"]["/invoices"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    body["properties"]["amount"]["nullable"] = True
    workflow["endpoint_filters"] = filters
    config = generate(spec, "filtered-api", tmp_path / "output", workflow)
    inputs = config["actions"]["create_invoice"]["input_schema"]["properties"]
    assert inputs["body"]["properties"]["amount"]["type"] == ["number", "null"]


def test_endpoint_filters_path_patterns_are_case_sensitive_and_only_star_is_special(tmp_path):
    for index, pattern in enumerate(["/Items/*", "/items/?", "/items/[id]"]):
        with pytest.raises(GenerationError, match="No operations selected"):
            generate(
                simple_spec(),
                "filtered-api",
                tmp_path / str(index),
                {"endpoint_filters": {"include": {"paths": [pattern]}}},
            )


@pytest.mark.asyncio
async def test_endpoint_filters_keep_explicit_chain_and_automatic_actions(spec, workflow, tmp_path):
    workflow["endpoint_filters"] = {"include": {"methods": ["GET"]}, "exclude": {"methods": ["POST"]}}
    original = copy.deepcopy(workflow)
    output = tmp_path / "output"
    config = generate(spec, "filtered-api", output, workflow)
    assert set(config["actions"]) == {"search_customers", "create_customer_invoice"}
    assert workflow == original
    _, integration = load_generated(output)
    ctx = context(response({"items": [{"id": "customer-7"}]}), response({"id": "invoice-9"}, 201))
    result = await integration.execute_action(
        "create_customer_invoice", {"email": "person@example.com", "amount": 3}, ctx
    )
    assert result.type == ResultType.ACTION
    assert ctx.fetch.await_count == 2
    auto_ctx = context(response({"items": []}))
    auto_result = await integration.execute_action("search_customers", {"email": "person@example.com"}, auto_ctx)
    assert auto_result.type == ResultType.ACTION
    assert auto_result.result.data == {"result": {"items": []}}
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", str(output / "tests"), "-q"],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_endpoint_filters_with_no_matches_keep_explicit_actions(spec, workflow, tmp_path):
    workflow["endpoint_filters"] = {"include": {"methods": ["DELETE"]}}
    config = generate(spec, "filtered-api", tmp_path / "output", workflow)
    assert set(config["actions"]) == {"create_customer_invoice"}


def test_explicit_action_overrides_automatic_name(spec, workflow, tmp_path):
    workflow["endpoint_filters"] = {}
    workflow["actions"]["search_customers"] = workflow["actions"].pop("create_customer_invoice")
    config = generate(spec, "filtered-api", tmp_path / "output", workflow)
    assert set(config["actions"]) == {"search_customers", "create_invoice"}
    assert set(config["actions"]["search_customers"]["output_schema"]["properties"]) == {"invoice_id"}


def test_endpoint_filters_reject_automatic_name_collisions(spec, tmp_path):
    spec["paths"]["/invoices"]["post"]["operationId"] = "search_customers"
    with pytest.raises(GenerationError, match="Action name collision"):
        generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": {}})


def test_endpoint_filters_skip_unsupported_unselected_operations(spec, tmp_path):
    spec["paths"]["/invoices"]["post"]["requestBody"]["content"] = {"multipart/form-data": {}}
    generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": {"include": {"methods": ["GET"]}}})
    with pytest.raises(GenerationError):
        generate(spec, "all-api", tmp_path / "all", {"endpoint_filters": {}})
    assert not (tmp_path / "all").exists()


def test_endpoint_filters_require_operation_ids_only_for_selected_endpoints(spec, tmp_path):
    del spec["paths"]["/invoices"]["post"]["operationId"]
    generate(spec, "filtered-api", tmp_path / "output", {"endpoint_filters": {"include": {"methods": ["GET"]}}})
    with pytest.raises(GenerationError, match="Missing operationId: post /invoices"):
        generate(spec, "all-api", tmp_path / "all", {"endpoint_filters": {}})


@pytest.mark.parametrize("pattern", ["/items/{id}", "/items/*"])
def test_endpoint_path_filters_match_literal_braces_and_wildcards(tmp_path, pattern):
    config = generate(
        simple_spec(), "filtered-api", tmp_path / "output", {"endpoint_filters": {"include": {"paths": [pattern]}}}
    )
    assert set(config["actions"]) == {"get_item"}


def test_endpoint_filters_cli_loads_yaml(spec, tmp_path):
    workflow_file = tmp_path / "workflow.yaml"
    workflow_file.write_text("endpoint_filters:\n  include:\n    methods: [GET]\n", encoding="utf-8")
    output = tmp_path / "output"
    result = CliRunner().invoke(
        app,
        [
            "generate-openapi",
            str(EXAMPLES / "customers.openapi.yaml"),
            "--name",
            "filtered-api",
            "--output",
            str(output),
            "--workflow",
            str(workflow_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert set(json.loads((output / "config.json").read_text())["actions"]) == {"search_customers"}


def test_payload_ref_fields_and_named_schema_properties_are_not_references(tmp_path):
    spec = simple_spec()
    spec["components"] = {"schemas": {"Text": {"type": "string"}}}
    payload = {"$ref": "opaque-provider-value", "example": "text"}
    result_schema = {
        "type": "object",
        "properties": {
            "$ref": {"type": "string"},
            "example": {"$ref": "#/components/schemas/Text"},
        },
        "required": ["$ref", "example"],
        "default": payload,
        "enum": [payload],
    }
    spec["paths"]["/items/{id}"]["get"]["responses"]["200"]["content"]["application/json"] = {
        "schema": result_schema,
        "example": payload,
    }
    config = generate(spec, "reference-example", tmp_path / "generated")
    result = config["actions"]["get_item"]["output_schema"]["properties"]["result"]
    assert result["example"] == payload
    assert result["default"] == payload
    assert result["enum"] == [payload]
    assert result["properties"]["example"] == {"type": "string"}


def test_failed_staging_write_leaves_no_partial_integration(tmp_path, monkeypatch):
    original_write = Path.write_text

    def fail_config(path, *args, **kwargs):
        if path.name == "config.json" and path.parent.name.startswith(".openapi-stage-"):
            raise OSError("simulated disk write failure")
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_config)
    with pytest.raises(OSError, match="disk write failure"):
        generate(simple_spec(), "disk-example", tmp_path / "output")
    assert not (tmp_path / "output").exists()
    assert not list(tmp_path.glob(".openapi-stage-*"))


@pytest.mark.parametrize("location", ["output", "body"])
def test_optional_flag_is_rejected_outside_parameter_bindings(spec, workflow, tmp_path, location):
    action = workflow["actions"]["create_customer_invoice"]
    binding = action["outputs"]["invoice_id"] if location == "output" else action["steps"][1]["arguments"]["body"]
    binding["optional"] = True
    with pytest.raises(GenerationError, match="optional"):
        generate(spec, "example-api", tmp_path / "output", workflow)


@pytest.mark.parametrize("location", ["integration", "action"])
def test_invalid_display_names_are_rejected_before_emission(spec, workflow, tmp_path, location):
    metadata = workflow if location == "integration" else workflow["actions"]["create_customer_invoice"]
    metadata["display_name"] = None
    with pytest.raises(GenerationError, match="display_name"):
        generate(spec, "example-api", tmp_path / "output", workflow)
    assert not (tmp_path / "output").exists()


@pytest.mark.asyncio
async def test_explicit_empty_rule_returns_data_and_stops_the_chain(spec, workflow, tmp_path):
    spec["paths"]["/customers"]["get"]["responses"]["404"] = {"description": "No matching customer"}
    empty = {"found": False, "items": [], "message": "No matching customer."}
    workflow["actions"]["create_customer_invoice"]["steps"][0]["on_http_error"] = {"404": {"return": empty}}
    output = tmp_path / "generated"
    generate(spec, "empty-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(HTTPError(status=404, message="private-provider-message"))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 1}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data == empty
    assert ctx.fetch.await_count == 1


@pytest.mark.parametrize("status,declared", [("403", True), ("500", True), ("404", False)])
def test_empty_rules_reject_failures_and_undeclared_statuses(spec, workflow, tmp_path, status, declared):
    if declared:
        spec["paths"]["/customers"]["get"]["responses"][status] = {"description": "Error"}
    workflow["actions"]["create_customer_invoice"]["steps"][0]["on_http_error"] = {
        status: {"return": {"found": False}},
    }
    with pytest.raises(GenerationError, match="status|404 and 410"):
        generate(spec, "empty-example", tmp_path / "generated", workflow)


def test_bitly_recipe_builds_and_runs_offline(tmp_path):
    recipe = EXAMPLES / "bitly"
    output = tmp_path / "bitly-generated"
    built = subprocess.run(
        [sys.executable, str(recipe / "build.py"), "--output", str(output)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    demo = subprocess.run(
        [sys.executable, str(recipe / "run_local.py"), "--integration", str(output)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert demo.returncode == 0, demo.stdout + demo.stderr
    assert json.loads(demo.stdout) == {
        "mode": "offline",
        "action": "expand_and_get_clicks",
        "calls": 2,
        "data": {"long_url": "https://example.com/", "total_clicks": 12, "found": True, "result": True},
    }
    tested = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(output / "tests"),
            "--confcutdir",
            str(output),
            "--import-mode=importlib",
            "-m",
            "unit",
            "-o",
            "asyncio_mode=auto",
            "-q",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
        check=False,
    )
    assert tested.returncode == 0, tested.stdout + tested.stderr
    assert "72 passed" in tested.stdout
    assert (output / "icon.png").read_bytes() == (recipe / "icon.png").read_bytes()


@pytest.mark.parametrize(
    "scheme",
    [
        {"type": "http", "scheme": "bearer"},
        {"type": "apiKey", "in": "header", "name": "X-API-Key"},
    ],
)
def test_auth_discriminator_is_first_for_platform_upload(tmp_path, scheme):
    spec = simple_spec()
    spec["components"] = {"securitySchemes": {"Auth": scheme}}
    spec["security"] = [{"Auth": []}]
    output = tmp_path / "generated"
    generate(spec, "auth-example", output)
    config = json.loads((output / "config.json").read_text(encoding="utf-8"))
    assert next(iter(config["auth"])) == "type"
    assert config["auth"]["type"] == "custom"


def test_generated_tests_run_against_released_sdk(spec, workflow, tmp_path):
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    # A subprocess also proves that the emitted module works without generator imports.
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(output / "tests"),
            "--confcutdir",
            str(output),
            "--import-mode=importlib",
            "-m",
            "unit",
            "-o",
            "asyncio_mode=auto",
            "-q",
        ],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "2 passed" in completed.stdout


@pytest.mark.parametrize(
    "text, message",
    [
        ("openapi: 3.0.3\nopenapi: 3.1.0", "Duplicate document key"),
        ("value: &node\n  child: *node", "aliases"),
        ("date: 2026-12-11", "Cannot parse"),
        ("number: .nan", "Cannot parse"),
        ("value: !!python/object/apply:os.system ['echo unsafe']", "Cannot parse"),
    ],
)
def test_document_loader_rejects_ambiguous_or_executable_yaml(tmp_path, text, message):
    path = tmp_path / "invalid.yaml"
    path.write_text(text)
    with pytest.raises(GenerationError, match=message):
        load_document(path)


def test_name_cannot_replace_runtime_helper(tmp_path):
    with pytest.raises(GenerationError, match="collides"):
        generate(simple_spec(), "request", tmp_path / "output")


def test_nullable_does_not_remove_enum_constraints():
    converted = schema({"type": "string", "nullable": True, "enum": ["active"]})
    assert converted["type"] == ["string", "null"]
    assert converted["enum"] == ["active"]


def test_yaml_preserves_on_off_names_and_boolean_values(tmp_path):
    path = tmp_path / "spec.yaml"
    path.write_text("on: off\nflag: true\n")
    assert load_document(path) == {"on": "off", "flag": True}


def test_trace_is_reported_instead_of_silently_omitted(tmp_path):
    spec = simple_spec()
    spec["paths"]["/items/{id}"]["trace"] = spec["paths"]["/items/{id}"].pop("get")
    with pytest.raises(GenerationError, match="TRACE"):
        generate(spec, "items-example", tmp_path / "generated")


def test_generation_does_not_change_input_documents(spec, workflow, tmp_path):
    original_spec, original_workflow = copy.deepcopy(spec), copy.deepcopy(workflow)
    generate(spec, "invoice-example", tmp_path / "generated", workflow)
    assert spec == original_spec
    assert workflow == original_workflow


@pytest.mark.asyncio
async def test_missing_optional_response_property_stops_before_next_request(spec, workflow, tmp_path):
    spec["components"]["schemas"]["Customer"].pop("required")
    spec["paths"]["/customers"]["get"]["responses"]["200"]["content"]["application/json"]["example"] = {
        "items": [{"id": "customer-7"}]
    }
    output = tmp_path / "generated"
    generate(spec, "invoice-example", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": [{}]}))
    result = await integration.execute_action("create_customer_invoice", {"email": "a", "amount": 1}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert ctx.fetch.await_count == 1
