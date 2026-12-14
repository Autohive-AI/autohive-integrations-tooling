"""Focused contracts for the extended OpenAPI generator and emitted runtime."""

import base64
import copy
import json
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from autohive_integrations_sdk import HTTPError, ResultType
from jsonschema import Draft7Validator

from hiveup.openapi import GenerationError, generate
from hiveup.openapi.generator import load_document, sample
from hiveup.openapi.provenance import GENERATOR_VERSION, annotate_changes
from hiveup.openapi.schemas import FILE_LIMIT, schema
from test_openapi_generator import context, load_generated, response

pytestmark = pytest.mark.unit


def api(result=None, body=None, media="application/json", parameters=None):
    operation = {
        "operationId": "getThing",
        "parameters": parameters or [],
        "responses": {
            "200": {"description": "ok", "content": {"application/json": {"schema": result or {"type": "string"}}}}
        },
    }
    if body:
        operation["requestBody"] = {"required": True, "content": {media: {"schema": body}}}
    return {
        "openapi": "3.0.3",
        "info": {"title": "test", "version": "1.0.0"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {"/items": {"get": operation}},
    }


def query(name, kind="string", **extra):
    return {"name": name, "in": "query", "schema": {"type": kind}, **extra}


def object_schema(properties, required=None):
    return {"type": "object", "properties": properties, "required": list(properties) if required is None else required}


@pytest.mark.asyncio
async def test_shorthand_omits_optional_body_but_preserves_explicit_null(tmp_path):
    spec = api(body={"type": "string", "nullable": True})
    spec["paths"]["/items"]["get"]["requestBody"]["required"] = False
    output = tmp_path / "generated"
    config = generate(spec, "test-api", output, {"actions": {"lookup": {"operation": "getThing"}}})
    assert "body" not in config["actions"]["lookup"]["input_schema"]["required"]
    _, integration = load_generated(output)
    ctx = context(response("ok"), response("ok"))
    assert (await integration.execute_action("lookup", {}, ctx)).type == ResultType.ACTION
    assert "data" not in ctx.fetch.call_args.kwargs and "json" not in ctx.fetch.call_args.kwargs
    assert (await integration.execute_action("lookup", {"body": None}, ctx)).type == ResultType.ACTION
    assert ctx.fetch.call_args.kwargs["data"] == b"null"


def test_schema_views_and_composition_preserve_constraints():
    source = object_schema(
        {
            "id": {"type": "integer", "readOnly": True},
            "secret": {"type": "string", "writeOnly": True},
            "name": {"type": "string"},
        }
    )
    request = schema(source, "request")
    result = schema(source, "response")
    assert set(request["properties"]) == {"secret", "name"}
    assert set(result["properties"]) == {"id", "name"}
    assert "id" not in request["required"] and "secret" not in result["required"]
    composed = schema({"allOf": [{"type": "integer", "minimum": 2}, {"type": "integer", "maximum": 5}]})
    assert Draft7Validator(composed).is_valid(3)
    assert not Draft7Validator(composed).is_valid(8)
    union = schema({"oneOf": [{"type": "number"}, {"type": "integer"}]})
    assert not Draft7Validator(union).is_valid(1)  # Preserve oneOf exclusivity.


@pytest.mark.asyncio
async def test_openapi31_union_const_and_exclusive_bound(tmp_path):
    body = object_schema(
        {"value": {"type": ["integer", "null"], "exclusiveMinimum": 2}, "kind": {"type": "string", "const": "item"}}
    )
    spec = api(body=body)
    spec["openapi"] = "3.1.0"
    output = tmp_path / "generated"
    generate(spec, "test-api", output)
    _, integration = load_generated(output)
    ctx = context(response("ok"))
    result = await integration.execute_action("get_thing", {"body": {"value": 3, "kind": "item"}}, ctx)
    assert result.type == ResultType.ACTION
    converted = schema(body)
    assert not Draft7Validator(converted).is_valid({"value": 2, "kind": "item"})


def test_local_references_are_relative_to_each_file_and_do_not_change_source(tmp_path):
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / "part.json").write_text(json.dumps({"Value": {"type": "string"}}))
    (tmp_path / "schemas" / "types.json").write_text(json.dumps({"Item": {"$ref": "part.json#/Value"}}))
    spec = api(result={"$ref": "schemas/types.json#/Item"})
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    loaded = load_document(path)
    original = copy.deepcopy(loaded)
    generate(loaded, "test-api", tmp_path / "generated")
    assert loaded == original
    spec["paths"]["/items"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] = {
        "$ref": "../outside.json#/Item"
    }
    path.write_text(json.dumps(spec))
    with pytest.raises(GenerationError, match="source directory"):
        generate(load_document(path), "test-api", tmp_path / "blocked")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "style,explode,expected",
    [
        ("form", True, "tags=a&tags=b"),
        ("form", False, "tags=a%2Cb"),
        ("spaceDelimited", False, "tags=a%20b"),
        ("pipeDelimited", False, "tags=a%7Cb"),
    ],
)
async def test_query_array_wire_encoding(tmp_path, style, explode, expected):
    parameter = query("tags", "array", style=style, explode=explode)
    parameter["schema"]["items"] = {"type": "string"}
    output = tmp_path / "generated"
    generate(api(parameters=[parameter]), "test-api", output)
    _, integration = load_generated(output)
    ctx = context(response("ok"))
    assert (await integration.execute_action("get_thing", {"tags": ["a", "b"]}, ctx)).type == ResultType.ACTION
    assert ctx.fetch.call_args.args[0] == "https://api.example.com/items?" + expected


@pytest.mark.asyncio
async def test_deep_object_query_encoding(tmp_path):
    parameter = query("filter", "object", style="deepObject", explode=True)
    parameter["schema"].update(properties={"name": {"type": "string"}}, additionalProperties=False)
    output = tmp_path / "generated"
    generate(api(parameters=[parameter]), "test-api", output)
    _, integration = load_generated(output)
    ctx = context(response("ok"))
    await integration.execute_action("get_thing", {"filter": {"name": "a/b"}}, ctx)
    assert ctx.fetch.call_args.args[0].endswith("?filter%5Bname%5D=a%2Fb")


@pytest.mark.asyncio
async def test_form_and_multipart_send_bytes(tmp_path):
    form = object_schema({"name": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}})
    output = tmp_path / "form"
    generate(api(body=form, media="application/x-www-form-urlencoded"), "test-api", output)
    _, integration = load_generated(output)
    ctx = context(response("ok"))
    await integration.execute_action("get_thing", {"body": {"name": "A & B", "tags": ["x", "y"]}}, ctx)
    assert ctx.fetch.call_args.kwargs["data"] == b"name=A+%26+B&tags=x&tags=y"
    form["properties"]["file"] = {"type": "string", "format": "binary"}
    output = tmp_path / "multipart"
    generate(api(body=form, media="multipart/form-data"), "test-api", output)
    module, integration = load_generated(output)
    ctx = context(response("ok"))
    file = {"name": "note.txt", "contentType": "text/plain", "content": "aGVsbG8="}
    result = await integration.execute_action("get_thing", {"body": {"name": "test", "tags": [], "file": file}}, ctx)
    assert result.type == ResultType.ACTION
    sent = ctx.fetch.call_args.kwargs
    assert b'filename="note.txt"' in sent["data"] and b"hello\r\n" in sent["data"]
    assert sent["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    with pytest.raises(module.WorkflowError, match="metadata"):
        module.multipart_body({"file": {**file, "name": 'evil"\r\n'}})


@pytest.mark.asyncio
async def test_raw_binary_upload_and_download_transport(tmp_path, monkeypatch):
    output = tmp_path / "upload"
    generate(api(body={"type": "string", "format": "binary"}, media="application/pdf"), "test-api", output)
    module, integration = load_generated(output)
    file = {"name": "note.pdf", "contentType": "application/pdf", "content": "aGVsbG8="}
    ctx = context(response("ok"))
    await integration.execute_action("get_thing", {"body": file}, ctx)
    assert ctx.fetch.call_args.kwargs["data"] == b"hello"
    spec = api()
    spec["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/pdf": {"schema": {"type": "string", "format": "binary"}}
    }
    output = tmp_path / "download"
    generate(spec, "download-api", output)
    module, integration = load_generated(output)
    transport = MagicMock()
    transport.status = 200
    transport.headers = {"Content-Type": "application/pdf"}

    async def chunks(size):
        yield b"hello"

    transport.content.iter_chunked = chunks
    session = MagicMock()
    session.request.return_value.__aenter__ = AsyncMock(return_value=transport)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=session)
    monkeypatch.setattr(module.aiohttp, "ClientSession", MagicMock(return_value=manager))
    ctx = context()
    result = await integration.execute_action("get_thing", {}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data["result"]["content"] == base64.b64encode(b"hello").decode()
    assert session.request.call_args.kwargs["allow_redirects"] is False
    ctx.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_platform_oauth_scope_validation_and_dynamic_server(tmp_path):
    spec = api()
    spec["servers"] = [
        {"url": "https://{region}.example.com", "variables": {"region": {"default": "us", "enum": ["us", "eu"]}}}
    ]
    spec["security"] = [{"OAuth": ["read"]}]
    spec["components"] = {"securitySchemes": {"OAuth": {"type": "oauth2", "flows": {}}}}
    workflow = {
        "auth": {"type": "platform", "provider": "Example", "scopes": ["read"], "use_pkce": True},
        "server_variables": {"region": {"input": "region"}},
        "actions": {"lookup": {"operation": "getThing"}},
    }
    output = tmp_path / "generated"
    config = generate(spec, "test-api", output, workflow)
    assert config["auth"]["type"] == "platform" and config["supports_connected_account"]
    _, integration = load_generated(output)
    ctx = context(response("ok"))
    ctx.auth = {"auth_type": "PlatformOauth2", "credentials": {"access_token": "offline"}}
    assert (await integration.execute_action("lookup", {"region": "eu"}, ctx)).type == ResultType.ACTION
    assert ctx.fetch.call_args.args[0] == "https://eu.example.com/items"
    assert ctx.fetch.call_args.kwargs["headers"]["Authorization"] == "Bearer offline"
    rejected = await integration.execute_action("lookup", {"region": "evil.invalid"}, ctx)
    assert rejected.type == ResultType.VALIDATION_ERROR
    workflow["auth"]["scopes"] = []
    with pytest.raises(GenerationError, match="missing required OAuth scopes"):
        generate(spec, "test-api", tmp_path / "bad", workflow)


def paged_api(mode="cursor"):
    properties = {"items": {"type": "array", "items": {"type": "string"}}}
    if mode == "cursor":
        properties["next"] = {"type": "string", "nullable": True}
    spec = api(
        result=object_schema(properties),
        parameters=[query("cursor" if mode == "cursor" else "page", "string" if mode == "cursor" else "integer")],
    )
    rule = {"mode": mode, "items": "items", "parameter": "cursor" if mode == "cursor" else "page", "max_pages": 3}
    if mode == "cursor":
        rule["next"] = "next"
    return spec, {"actions": {"list_all": {"operation": "getThing", "pagination": rule}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cursor", "page"])
async def test_pagination_aggregates_and_encodes_each_request(tmp_path, mode):
    spec, workflow = paged_api(mode)
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    _, integration = load_generated(output)
    pages = (
        [{"items": ["a"], "next": "two"}, {"items": ["b"], "next": None}]
        if mode == "cursor"
        else [{"items": ["a"]}, {"items": []}]
    )
    ctx = context(*(response(page) for page in pages))
    result = await integration.execute_action("list_all", {}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data["result"]["items"] == (["a", "b"] if mode == "cursor" else ["a"])
    assert ctx.fetch.await_count == 2
    assert ctx.fetch.call_args.kwargs["params"] == ({"cursor": "two"} if mode == "cursor" else {"page": "2"})


@pytest.mark.asyncio
async def test_pagination_repeated_cursor_is_error_without_partial_success(tmp_path):
    spec, workflow = paged_api()
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": ["a"], "next": "same"}), response({"items": ["b"], "next": "same"}))
    assert (await integration.execute_action("list_all", {}, ctx)).type == ResultType.ACTION_ERROR
    assert ctx.fetch.await_count == 2


@pytest.mark.asyncio
async def test_polling_stops_on_complete_failure_and_attempt_limit(tmp_path, monkeypatch):
    spec = api(result=object_schema({"status": {"type": "string"}}))
    rule = {"status": "status", "complete": ["done"], "failed": ["failed"], "max_attempts": 2, "interval": 0.01}
    output = tmp_path / "generated"
    generate(spec, "test-api", output, {"actions": {"wait": {"operation": "getThing", "poll": rule}}})
    module, integration = load_generated(output)
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    for states, expected, calls in [
        (["pending", "done"], ResultType.ACTION, 2),
        (["failed"], ResultType.ACTION_ERROR, 1),
        (["pending", "pending"], ResultType.ACTION_ERROR, 2),
    ]:
        ctx = context(*(response({"status": state}) for state in states))
        assert (await integration.execute_action("wait", {}, ctx)).type == expected
        assert ctx.fetch.await_count == calls


@pytest.mark.asyncio
async def test_conditional_step_defaults_and_string_transforms(tmp_path):
    spec = api(result=object_schema({"name": {"type": "string"}}))
    workflow = {
        "actions": {
            "lookup": {
                "description": "Optional lookup.",
                "input_schema": object_schema({"enabled": {"type": "boolean"}}),
                "steps": [{"id": "call", "operation": "getThing", "when": {"from": "inputs.enabled", "equals": True}}],
                "outputs": {"name": {"from": "steps.call.body.name", "default": "missing", "transform": "lowercase"}},
            }
        }
    }
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"name": "EXAMPLE"}))
    skipped = await integration.execute_action("lookup", {"enabled": False}, ctx)
    assert skipped.type == ResultType.ACTION and skipped.result.data == {"name": "missing"}
    ctx.fetch.assert_not_called()
    result = await integration.execute_action("lookup", {"enabled": True}, ctx)
    assert result.result.data == {"name": "example"}


@pytest.mark.asyncio
async def test_structured_error_mapping_redacts_credentials(tmp_path):
    spec = api()
    spec["paths"]["/items"]["get"]["responses"]["400"] = {"description": "invalid"}
    workflow = {
        "actions": {
            "lookup": {
                "operation": "getThing",
                "on_http_error": {"400": {"error": {"message": "Invalid request.", "fields": {"code": "error.code"}}}},
            }
        }
    }
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    _, integration = load_generated(output)
    ctx = context(HTTPError(400, "secret", {"error": {"code": "test-credential\nINVALID"}}))
    result = await integration.execute_action("lookup", {}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert "test-credential" not in str(result) and "INVALID" in str(result)


def test_provenance_marks_changed_sections_and_keeps_original_hashes(tmp_path):
    output = tmp_path / "generated"
    generate(api(), "test-api", output)
    entry = output / "test_api.py"
    original = (output / ".hiveup-openapi.json").read_bytes()
    assert GENERATOR_VERSION in entry.read_text()
    assert annotate_changes(output, check=True) == []
    entry.write_text(entry.read_text().replace("output_bindings =", "# Agent edit.\n            output_bindings ="))
    with pytest.raises(GenerationError, match="annotations"):
        annotate_changes(output, check=True)
    annotate_changes(output)
    text = entry.read_text()
    assert "# Modified after initial generation: action get_thing" in text
    annotate_changes(output, check=True)
    annotate_changes(output)
    assert entry.read_text() == text
    assert (output / ".hiveup-openapi.json").read_bytes() == original
    (output / "helper.py").write_text("value = 1\n")
    annotate_changes(output)
    assert "(added)" in (output / "helper.py").read_text()


def test_generated_extended_tests_run_without_generator_dependency(tmp_path):
    spec, workflow = paged_api()
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q"], cwd=output, capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
async def test_success_status_variants_validate_actual_status(tmp_path):
    spec = api()
    spec["paths"]["/items"]["get"]["responses"]["201"] = {
        "description": "created",
        "content": {"application/json": {"schema": object_schema({"id": {"type": "string"}})}},
    }
    output = tmp_path / "generated"
    generate(spec, "test-api", output)
    _, integration = load_generated(output)
    ctx = context(response({"id": "new"}, 201), response("wrong", 201))
    assert (await integration.execute_action("get_thing", {}, ctx)).type == ResultType.ACTION
    assert (await integration.execute_action("get_thing", {}, ctx)).type == ResultType.ACTION_ERROR


@pytest.mark.parametrize(
    "rule",
    [
        {"max_pages": 0},
        {"max_items": 10001},
        {"parameter": "missing"},
        {"items": "missing"},
        {"mode": "guess"},
        {"next": "items"},
        {"max_pages": True},
    ],
)
def test_invalid_pagination_fails_before_files(tmp_path, rule):
    spec, workflow = paged_api()
    workflow["actions"]["list_all"]["pagination"].update(rule)
    with pytest.raises(GenerationError):
        generate(spec, "test-api", tmp_path / "generated", workflow)
    assert not (tmp_path / "generated").exists()


@pytest.mark.asyncio
async def test_page_and_item_limits_fail_without_partial_results(tmp_path):
    for index, setting in enumerate([{"max_pages": 1}, {"max_items": 1}]):
        spec, workflow = paged_api()
        workflow["actions"]["list_all"]["pagination"].update(setting)
        output = tmp_path / str(index)
        generate(spec, "test-api", output, workflow)
        _, integration = load_generated(output)
        ctx = context(response({"items": ["a", "b"], "next": "two"}))
        assert (await integration.execute_action("list_all", {}, ctx)).type == ResultType.ACTION_ERROR
        assert ctx.fetch.await_count == 1


@pytest.mark.asyncio
async def test_pagination_accumulated_schema_does_not_keep_per_page_maximum(tmp_path):
    spec, workflow = paged_api()
    item_schema = spec["paths"]["/items"]["get"]["responses"]["200"]["content"]["application/json"]["schema"][
        "properties"
    ]["items"]
    item_schema["maxItems"] = 1
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    _, integration = load_generated(output)
    ctx = context(response({"items": ["a"], "next": "two"}), response({"items": ["b"], "next": None}))
    result = await integration.execute_action("list_all", {}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data["result"]["items"] == ["a", "b"]


@pytest.mark.asyncio
async def test_poll_timeout_cancels_request(tmp_path):
    spec = api(result=object_schema({"status": {"type": "string"}}))
    workflow = {
        "actions": {
            "wait": {"operation": "getThing", "poll": {"status": "status", "complete": ["done"], "timeout": 0.01}}
        }
    }
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    module, integration = load_generated(output)

    async def slow(*args, **kwargs):
        await module.asyncio.sleep(1)

    ctx = context()
    ctx.fetch.side_effect = slow
    assert (await integration.execute_action("wait", {}, ctx)).type == ResultType.ACTION_ERROR
    assert ctx.fetch.await_count == 1


@pytest.mark.asyncio
async def test_condition_guards_http_policy_and_optional_inputs(tmp_path):
    spec = api()
    spec["paths"]["/items"]["get"]["responses"]["404"] = {"description": "missing"}
    workflow = {
        "actions": {
            "maybe": {
                "description": "Optional lookup.",
                "input_schema": object_schema({"id": {"type": "string"}}, []),
                "steps": [
                    {
                        "id": "call",
                        "operation": "getThing",
                        "when": {"from": "inputs.id", "exists": True},
                        "on_http_error": {"404": {"return": {"found": False}}},
                    }
                ],
                "outputs": {"value": {"from": "steps.call.body"}},
            }
        }
    }
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    _, integration = load_generated(output)
    ctx = context(HTTPError(404, "missing"))
    result = await integration.execute_action("maybe", {}, ctx)
    assert result.type == ResultType.ACTION and result.result.data == {"value": None}
    ctx.fetch.assert_not_called()
    result = await integration.execute_action("maybe", {"id": "x"}, ctx)
    assert result.result.data == {"found": False}


def test_inline_file_limit_and_base64_validation(monkeypatch):
    from hiveup.openapi import runtime
    from hiveup.openapi.schemas import file_schema

    assert file_schema()["properties"]["content"]["maxLength"] == 4 * ((FILE_LIMIT + 2) // 3)
    monkeypatch.setattr(runtime, "FILE_LIMIT", 3)
    with pytest.raises(runtime.WorkflowError, match="limit"):
        runtime.file_bytes({"content": base64.b64encode(b"longer").decode()})
    with pytest.raises(runtime.WorkflowError, match="base64"):
        runtime.file_bytes({"content": "@@@"})


def test_provenance_records_non_python_changes_and_new_files(tmp_path):
    output = tmp_path / "generated"
    generate(api(), "test-api", output)
    (output / "config.json").write_text((output / "config.json").read_text() + "\n")
    (output / "tests" / "test_extra.py").write_text("def test_extra():\n    assert True\n")
    annotate_changes(output)
    text = (output / "test_api.py").read_text()
    assert "# Modified after initial generation: file config.json" in text
    assert "# Modified after initial generation: file tests/test_extra.py (added)" in text
    assert annotate_changes(output, check=True)


@pytest.mark.asyncio
async def test_field_direction_filters_nested_wire_data_and_examples(tmp_path):
    item = object_schema(
        {
            "id": {"type": "integer", "readOnly": True},
            "secret": {"type": "string", "writeOnly": True},
            "name": {"type": "string"},
        }
    )
    model = object_schema({"rows": {"type": "array", "items": {"allOf": [item]}}})
    payload = {"rows": [{"id": 42, "secret": "dummy-secret", "name": "ok", "extra": 1}]}
    spec = api(result=model, body=model)
    spec["paths"]["/items"]["get"]["responses"]["200"]["content"]["application/json"]["example"] = payload
    out = tmp_path / "generated"
    generate(spec, "field-test", out)
    _, integration = load_generated(out)
    ctx = context(response(payload))
    result = await integration.execute_action("get_thing", {"body": payload}, ctx)
    assert result.type == ResultType.ACTION
    assert ctx.fetch.await_args.kwargs["json"] == {"rows": [{"secret": "dummy-secret", "name": "ok", "extra": 1}]}
    assert result.result.data == {"result": {"rows": [{"id": 42, "name": "ok", "extra": 1}]}}
    assert payload["rows"][0]["id"] == 42 and payload["rows"][0]["secret"] == "dummy-secret"
    assert "dummy-secret" not in (out / "field_test.py").read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version,bounds",
    [
        ("3.0.3", {"minimum": 0, "exclusiveMinimum": True, "maximum": 1, "exclusiveMaximum": True}),
        ("3.1.0", {"exclusiveMinimum": 0, "exclusiveMaximum": 1}),
    ],
)
async def test_sdk_exclusive_numeric_bounds(tmp_path, version, bounds):
    model = {"type": "number", **bounds}
    spec = api(result=model, body=model)
    spec["openapi"] = version
    out = tmp_path / "generated"
    config = generate(spec, "number-test", out)
    for key in ("input_schema", "output_schema"):
        Draft7Validator.check_schema(config["actions"]["get_thing"][key])
    _, integration = load_generated(out)
    ctx = context(response(0.5), response(1))
    for invalid in (0, 1):
        result = await integration.execute_action("get_thing", {"body": invalid}, ctx)
        assert result.type == ResultType.VALIDATION_ERROR
    ctx.fetch.assert_not_awaited()
    result = await integration.execute_action("get_thing", {"body": 0.5}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data == {"result": 0.5}
    assert (await integration.execute_action("get_thing", {"body": 0.5}, ctx)).type == ResultType.ACTION_ERROR


@pytest.mark.asyncio
async def test_json_boolean_guard_never_writes_for_integer_one(tmp_path):
    spec = api()
    spec["paths"]["/items"]["post"] = spec["paths"]["/items"].pop("get")
    action = {
        "description": "Write only if explicitly enabled.",
        "input_schema": object_schema({"flag": {"type": ["boolean", "integer"], "example": True}}),
        "steps": [{"id": "write", "operation": "getThing", "when": {"from": "inputs.flag", "equals": True}}],
        "outputs": {"result": {"from": "steps.write.body"}},
    }
    out = tmp_path / "generated"
    generate(spec, "guard-test", out, {"actions": {"write": action}})
    module, integration = load_generated(out)
    ctx = context(response("ok"))
    result = await integration.execute_action("write", {"flag": 1}, ctx)
    assert result.result.data == {"result": None}
    ctx.fetch.assert_not_awaited()
    assert (await integration.execute_action("write", {"flag": True}, ctx)).result.data == {"result": "ok"}
    ctx.fetch.assert_awaited_once()
    condition = {"from": "inputs.value", "equals": [False, {"id": 1}]}
    assert not module.condition_matches(condition, {"value": [0, {"id": 1}]}, {})
    assert module.condition_matches(condition, {"value": [False, {"id": 1.0}]}, {})


@pytest.mark.asyncio
async def test_nested_optional_pagination_metadata(tmp_path):
    spec, workflow = paged_api()
    model = spec["paths"]["/items"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    model["properties"]["meta"] = object_schema({"next": model["properties"].pop("next")})
    model["required"] = ["items"]
    workflow["actions"]["list_all"]["pagination"]["next"] = "meta.next"
    out = tmp_path / "generated"
    generate(spec, "paging-test", out, workflow)
    _, integration = load_generated(out)
    ctx = context(response({"items": ["a"], "meta": {"next": "more"}}), response({"items": ["b"]}))
    result = await integration.execute_action("list_all", {}, ctx)
    assert result.result.data == {"result": {"items": ["a", "b"]}}
    assert ctx.fetch.await_args.kwargs["params"] == {"cursor": "more"}
    subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-o", "asyncio_mode=auto"], cwd=out, check=True)


@pytest.mark.parametrize("keyword", ["enum", "const"])
def test_hidden_fields_removed_from_object_choices(tmp_path, keyword):
    model = object_schema({"id": {"type": "string"}, "secret": {"type": "string", "writeOnly": True}})
    choice = {"id": "i", "secret": "hidden-sample"}
    model[keyword] = [choice, dict(choice, secret="hidden-sample-2")] if keyword == "enum" else choice
    assert schema(model, "response")["enum"] == [{"id": "i"}]
    out = tmp_path / "generated"
    generate(api(model), "choice-test", out)
    for path in out.rglob("*"):
        if path.suffix in {".py", ".json"}:
            assert "hidden-sample" not in path.read_text("utf8")


def test_const_checks_json_type():
    with pytest.raises(GenerationError, match="const conflicts"):
        schema({"type": "boolean", "enum": [1], "const": True})


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ({"type": "integer", "minimum": 3, "maximum": 9, "multipleOf": 5}, 5),
        ({"type": "integer", "minimum": 4, "maximum": 7, "multipleOf": 1.5}, 6),
        ({"type": "number", "minimum": 0.2, "maximum": 0.4, "multipleOf": 0.25}, 0.25),
        ({"type": "array", "maxItems": 0, "items": {"type": "integer"}}, []),
    ],
)
def test_constrained_samples(model, expected):
    assert sample(schema(model)) == expected


def test_invalid_pagination_parameter(tmp_path):
    spec, workflow = paged_api()
    workflow["actions"]["list_all"]["pagination"]["parameter"] = ["cursor"]
    with pytest.raises(GenerationError, match="Pagination parameter"):
        generate(spec, "paging-test", tmp_path / "generated", workflow)


@pytest.mark.asyncio
async def test_indexed_pagination(tmp_path):
    spec, workflow = paged_api()
    media = spec["paths"]["/items"]["get"]["responses"]["200"]["content"]["application/json"]
    group = media["schema"]
    group["properties"]["items"]["maxItems"] = 1
    media["schema"] = object_schema({"groups": {"type": "array", "items": group}})
    workflow["actions"]["list_all"]["pagination"].update(items="groups.0.items", next="groups.0.next")
    out = tmp_path / "generated"
    generate(spec, "paging-test", out, workflow)
    _, integration = load_generated(out)
    ctx = context(
        response({"groups": [{"items": ["a"], "next": "c"}]}), response({"groups": [{"items": ["b"], "next": None}]})
    )
    result = await integration.execute_action("list_all", {}, ctx)
    assert result.result.data == {"result": {"groups": [{"items": ["a", "b"], "next": None}]}}
    assert ctx.fetch.await_count == 2
    subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-o", "asyncio_mode=auto"], cwd=out, check=True)


@pytest.mark.asyncio
async def test_optional_body_escaped_input(tmp_path):
    spec = api(body={"type": "string"})
    spec["paths"]["/items"]["get"]["requestBody"]["required"] = False
    action = {
        "description": "Send text.",
        "input_schema": object_schema({"payload.text": {"type": "string"}}, []),
        "steps": [
            {
                "id": "call",
                "operation": "getThing",
                "arguments": {"body": {"from": r"inputs.payload\.text", "optional": True}},
            }
        ],
        "outputs": {"value": {"from": "steps.call.body"}},
    }
    out = tmp_path / "generated"
    generate(spec, "body-test", out, {"actions": {"send": action}})
    _, integration = load_generated(out)
    ctx = context(response("ok"), response("ok"))
    assert (await integration.execute_action("send", {}, ctx)).type == ResultType.ACTION
    assert "json" not in ctx.fetch.call_args.kwargs and "data" not in ctx.fetch.call_args.kwargs
    assert (await integration.execute_action("send", {"payload.text": "ok"}, ctx)).type == ResultType.ACTION
    assert ctx.fetch.call_args.kwargs["json"] == "ok"


@pytest.mark.parametrize("direction,flag", [("request", "readOnly"), ("response", "writeOnly")])
@pytest.mark.parametrize("composition", ["allOf", "anyOf", "oneOf"])
@pytest.mark.parametrize("keyword", ["example", "default", "enum", "const"])
def test_sibling_annotations_follow_field_direction(direction, flag, composition, keyword):
    choice = [{"secret": "private-marker", "name": "public"}]
    items = object_schema({"secret": {"type": "string", flag: True}, "name": {"type": "string"}})
    model = {
        composition: [
            object_schema({"rows": {"type": "array", "items": items}}),
            object_schema(
                {
                    "rows": {
                        "type": "array",
                        "items": {"type": "object"},
                        keyword: [choice] if keyword == "enum" else choice,
                    }
                }
            ),
        ]
    }
    result = schema(model, direction)
    assert "private-marker" not in json.dumps(result)
    assert "public" in json.dumps(result)


def test_composed_response_generated_files_and_tests(tmp_path):
    model = {
        "allOf": [
            object_schema({"secret": {"type": "string", "writeOnly": True}}),
            {"type": "object", "example": {"secret": "private-marker"}},
        ]
    }
    out = tmp_path / "generated"
    generate(api(model), "choice-test", out)
    for path in out.rglob("*"):
        if path.suffix in {".py", ".json"}:
            assert "private-marker" not in path.read_text("utf8")
    subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-o", "asyncio_mode=auto"], cwd=out, check=True)


@pytest.mark.asyncio
async def test_chained_request_sample_uses_runtime_projection(tmp_path):
    model = object_schema({"id": {"type": "integer", "readOnly": True}, "name": {"type": "string"}})
    model["additionalProperties"] = False
    spec = api(model)
    post = api(body=model)["paths"]["/items"]["get"]
    post["operationId"] = "postThing"
    post["parameters"] = [{"name": "filter", "in": "query", "schema": model, "required": True}]
    spec["paths"]["/items"]["post"] = post
    action = {
        "description": "Copy item.",
        "input_schema": object_schema({"send": {"type": "boolean", "example": True}}),
        "steps": [
            {"id": "read", "operation": "getThing"},
            {
                "id": "write",
                "operation": "postThing",
                "when": {"from": "inputs.send", "equals": True},
                "arguments": {
                    "body": {"from": "steps.read.body"},
                    "query": {"filter": {"from": "steps.read.body"}},
                },
            },
        ],
        "outputs": {"value": {"from": "steps.write.body"}, "id": {"from": "steps.read.body.id"}},
    }
    out = tmp_path / "generated"
    generate(spec, "copy-test", out, {"actions": {"copy_item": action}})
    _, integration = load_generated(out)
    ctx = context(response({"id": 1, "name": "ok"}), response("done"))
    result = await integration.execute_action("copy_item", {"send": True}, ctx)
    assert result.result.data == {"id": 1, "value": "done"}
    assert ctx.fetch.await_count == 2
    assert ctx.fetch.call_args.kwargs["json"] == {"name": "ok"}
    assert ctx.fetch.call_args.args[0].endswith("/items?name=ok")


@pytest.mark.parametrize("ref", ["literal", "#/info"])
def test_const_with_literal_reference(tmp_path, ref):
    value = {"$ref": ref}
    spec = api({"type": "object", "const": value})
    spec["openapi"] = "3.1.0"
    config = generate(spec, "literal-test", tmp_path / "generated")
    assert config["actions"]["get_thing"]["output_schema"]["properties"]["result"]["enum"] == [value]
