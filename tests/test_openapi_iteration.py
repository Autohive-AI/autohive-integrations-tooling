"""Bounded sequential workflow iteration and generated contract tests."""

import subprocess
import sys

import pytest
from autohive_integrations_sdk import HTTPError, ResultType

from hiveup.openapi import GenerationError, generate
from test_openapi_features import api, object_schema, query
from test_openapi_generator import context, load_generated, response

pytestmark = pytest.mark.unit


def workflow():
    spec = api(parameters=[query("id", required=True)])
    spec["paths"]["/items"]["get"]["responses"]["404"] = {"description": "missing"}
    action = {
        "description": "Look up each item.",
        "input_schema": object_schema({"ids": {"type": "array", "items": {"type": "string"}}}),
        "steps": [
            {
                "id": "lookup",
                "operation": "getThing",
                "foreach": {"from": "inputs.ids"},
                "arguments": {"query": {"id": {"from": "steps.lookup.item"}}},
            }
        ],
        "outputs": {"values": {"from": "steps.lookup.body"}},
    }
    return spec, {"actions": {"lookup_all": action}}


@pytest.mark.asyncio
async def test_sequential_calls_order_empty_input_and_limit(tmp_path):
    spec, recipe = workflow()
    output = tmp_path / "generated"
    config = generate(spec, "test-api", output, recipe)
    schema = config["actions"]["lookup_all"]["output_schema"]["properties"]["values"]
    assert schema == {"type": "array", "maxItems": 10, "items": {"type": "string"}}
    _, integration = load_generated(output)
    ctx = context(response("b"), response("a"))
    result = await integration.execute_action("lookup_all", {"ids": ["2", "1"]}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data == {"values": ["b", "a"]}
    assert [call.kwargs["params"] for call in ctx.fetch.await_args_list] == [{"id": "2"}, {"id": "1"}]
    ctx = context()
    result = await integration.execute_action("lookup_all", {"ids": []}, ctx)
    assert result.result.data == {"values": []}
    result = await integration.execute_action("lookup_all", {"ids": ["item"] * 11}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    ctx.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreach_response_items_and_generated_contracts(tmp_path):
    spec, recipe = workflow()
    values = {
        "type": "array",
        "items": object_schema({"id": {"type": "string"}}),
        "example": [{"id": "x"}, {"id": "y"}],
    }
    spec["paths"]["/users"] = api(result=object_schema({"values": values}))["paths"]["/items"]
    spec["paths"]["/users"]["get"]["operationId"] = "listUsers"
    action = recipe["actions"]["lookup_all"]
    action["input_schema"] = {"type": "object", "properties": {}}
    step = action["steps"][0]
    step["foreach"] = {"from": "steps.users.body.values", "max_items": 2}
    step["arguments"]["query"]["id"] = {"from": "steps.lookup.item.id", "transform": "lowercase"}
    action["steps"].insert(0, {"id": "users", "operation": "listUsers"})
    output = tmp_path / "generated"
    generate(spec, "test-api", output, recipe)
    _, integration = load_generated(output)
    ctx = context(response({"values": [{"id": "B"}, {"id": "A"}]}), response("second"), response("first"))
    result = await integration.execute_action("lookup_all", {}, ctx)
    assert result.result.data == {"values": ["second", "first"]}
    assert [call.kwargs["params"] for call in ctx.fetch.await_args_list[1:]] == [{"id": "b"}, {"id": "a"}]
    subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-o", "asyncio_mode=auto"], cwd=output, check=True)


@pytest.mark.asyncio
async def test_foreach_guard_and_stop_on_error(tmp_path):
    spec, recipe = workflow()
    action = recipe["actions"]["lookup_all"]
    action["input_schema"]["properties"]["enabled"] = {"type": "boolean"}
    step = action["steps"][0]
    step["when"] = {"from": "inputs.enabled", "equals": True}
    step["on_http_error"] = {"404": {"error": {"message": "No such item."}}}
    output = tmp_path / "generated"
    generate(spec, "test-api", output, recipe)
    _, integration = load_generated(output)
    ctx = context(response("ok"), HTTPError(status=404, message="not found"), response("never"))
    result = await integration.execute_action("lookup_all", {"ids": ["1"], "enabled": False}, ctx)
    assert result.result.data == {"values": None}
    ctx.fetch.assert_not_awaited()
    result = await integration.execute_action("lookup_all", {"ids": ["1", "2", "3"], "enabled": True}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert ctx.fetch.await_count == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"foreach": None},
        {"foreach": {}},
        {"foreach": {"from": "steps.lookup.item"}},
        {"foreach": {"from": "inputs.ids.0"}},
        {"foreach": {"from": "inputs.ids", "max_items": False}},
        {"foreach": {"from": "inputs.ids", "max_items": 0}},
        {"foreach": {"from": "inputs.ids", "max_items": 101}},
        {"foreach": {"from": "inputs.ids", "parallel": True}},
        {"poll": {}},
        {"pagination": {}},
        {"url": {}},
        {"response_headers": {}},
        {"on_http_error": {"404": {"return": {"found": False}}}},
        {"arguments": {"query": {"id": {"from": "steps.lookup.item.missing"}}}},
    ],
)
def test_unsupported_iteration_fails_before_writing(tmp_path, overrides):
    spec, recipe = workflow()
    recipe["actions"]["lookup_all"]["steps"][0].update(overrides)
    with pytest.raises(GenerationError):
        generate(spec, "test-api", tmp_path / "generated", recipe)
    assert not (tmp_path / "generated").exists()


def test_item_reference_does_not_escape_iteration(tmp_path):
    spec, recipe = workflow()
    recipe["actions"]["lookup_all"]["outputs"]["leaked"] = {"from": "steps.lookup.item"}
    with pytest.raises(GenerationError, match="Unknown or forward reference"):
        generate(spec, "test-api", tmp_path / "generated", recipe)
