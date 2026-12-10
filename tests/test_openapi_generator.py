import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from autohive_integrations_sdk import FetchResponse, HTTPError, ResultType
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
async def test_bearer_and_query_auth(tmp_path):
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
        _, integration = load_generated(output)
        ctx = context(response("ok"))
        if index == 0:
            ctx.auth["credentials"] = {"access_token": "test-token"}
        result = await integration.execute_action("get_item", {"id": "a"}, ctx)
        assert result.type == ResultType.ACTION
        kwargs = ctx.fetch.await_args.kwargs
        if index == 0:
            assert kwargs["headers"] == {"Authorization": "Bearer test-token"}
        else:
            assert kwargs["params"] == {"key": "test-credential"}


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
        (lambda s: s.update(openapi="3.1.0"), "3.0"),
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
            lambda s: s["paths"]["/items/{id}"]["get"]["parameters"][0].update(schema={"oneOf": [{"type": "string"}]}),
            "Unsupported fields",
        ),
        (
            lambda s: s["paths"]["/items/{id}"]["get"].update(requestBody={"content": {"multipart/form-data": {}}}),
            "application/json",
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
        "data": {"long_url": "https://example.com/", "total_clicks": 12, "result": True},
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
    assert "20 passed" in tested.stdout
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
