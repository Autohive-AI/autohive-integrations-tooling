"""Transformed outputs must match SDK validation without weakening API contracts."""

import copy

import pytest
from autohive_integrations_sdk import ResultType
from jsonschema import Draft4Validator

from hiveup.openapi import generate
from hiveup.openapi.generator import referenced_schema
from test_openapi_features import api, object_schema
from test_openapi_generator import context, load_generated, response

pytestmark = pytest.mark.unit


def workflow(transform):
    return {
        "actions": {
            "lookup": {
                "description": "Normalize the provider value.",
                "input_schema": {"type": "object", "properties": {}},
                "steps": [{"id": "read", "operation": "getThing"}],
                "outputs": {"status": {"from": "steps.read.body.status", "transform": transform}},
            }
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transform,model,original,expected",
    [
        ("lowercase", {"enum": ["READY", "Ready", "DONE"]}, "READY", "ready"),
        ("trim", {"minLength": 3, "pattern": "^ .+ $", "example": " X "}, " X ", "X"),
        ("uppercase", {"maxLength": 1, "example": "ß"}, "ß", "SS"),
        ("lowercase", {"maxLength": 1, "example": "İ"}, "İ", "i\u0307"),
    ],
)
async def test_sdk_validates_converted_output(tmp_path, transform, model, original, expected):
    spec = api(object_schema({"status": {"type": "string", **model}}))
    out = tmp_path / "generated"
    config = generate(spec, "test-api", out, workflow(transform))
    output = config["actions"]["lookup"]["output_schema"]["properties"]["status"]
    Draft4Validator.check_schema(output)
    if "enum" in model:
        assert output["enum"] == ["ready", "done"]
    else:
        assert output["example"] == expected
    _, integration = load_generated(out)
    ctx = context(response({"status": original}), response({"status": expected}))
    result = await integration.execute_action("lookup", {}, ctx)
    assert result.type == ResultType.ACTION
    assert result.result.data == {"status": expected}
    # A transformed value would violate the original provider contract in each case.
    invalid = await integration.execute_action("lookup", {}, ctx)
    assert invalid.type == ResultType.ACTION_ERROR


@pytest.mark.parametrize("composition", ["oneOf", "anyOf"])
def test_converted_enum_branches_can_overlap(composition):
    model = {
        "type": "string",
        composition: [
            {"type": "string", "enum": ["a", "b"]},
            {"type": "string", "enum": ["A"]},
        ],
        "minLength": 1,
        "format": "custom",
        "default": "b",
    }
    original = copy.deepcopy(model)
    output = referenced_schema({"from": "inputs.value", "transform": "uppercase"}, object_schema({"value": model}), {})
    assert output == {"type": "string", "enum": ["A", "B"], "minLength": 1, "default": "B"}
    assert model == original


def test_intersection_filters_values_before_converting():
    model = {
        "type": "string",
        "allOf": [{"type": "string", "enum": [" YES ", " NO ", "UNKNOWN"]}, {"type": "string", "pattern": "^ "}],
        "maxLength": 10,
    }
    output = referenced_schema({"from": "inputs.value", "transform": "trim"}, object_schema({"value": model}), {})
    assert output == {"type": "string", "enum": ["YES", "NO"], "maxLength": 10}


def test_exclusive_parent_objects_can_share_enum_values():
    inputs = {
        "type": "object",
        "oneOf": [
            object_schema({"kind": {"type": "string", "enum": [kind]}, "state": {"type": "string", "enum": states}})
            for kind, states in [("a", ["READY", "FAILED"]), ("b", ["READY", "WAIT"])]
        ],
    }
    output = referenced_schema({"from": "inputs.state", "transform": "lowercase"}, inputs, {})
    assert output["enum"] == ["ready", "failed", "wait"]
