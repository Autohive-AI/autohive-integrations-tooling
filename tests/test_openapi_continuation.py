"""Caller-managed continuation of a generated status action."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from autohive_integrations_sdk import ResultType

from hiveup.openapi import GenerationError, generate
from test_openapi_features import api, object_schema
from test_openapi_generator import context, load_generated, response

pytestmark = pytest.mark.unit


def status_action(output, **options):
    spec = api(result=object_schema({"status": {"type": "string"}}))
    rule = {
        "status": "status",
        "complete": ["done"],
        "failed": ["failed"],
        "max_attempts": 1,
        "on_limit": "return_pending",
        **options,
    }
    return generate(spec, "test-api", output, {"actions": {"check_job": {"operation": "getThing", "poll": rule}}})


@pytest.mark.asyncio
async def test_check_again_after_pending(tmp_path):
    output = tmp_path / "generated"
    config = status_action(output)
    assert "pending" in config["actions"]["check_job"]["output_schema"]["required"]
    _, integration = load_generated(output)
    ctx = context(*(response({"status": state}) for state in ("running", "done", "failed")))
    for state, pending in [("running", True), ("done", False)]:
        result = await integration.execute_action("check_job", {}, ctx)
        assert result.type == ResultType.ACTION
        assert result.result.data == {"pending": pending, "result": {"status": state}}
    assert (await integration.execute_action("check_job", {}, ctx)).type == ResultType.ACTION_ERROR
    assert ctx.fetch.await_count == 3


@pytest.mark.asyncio
async def test_pending_requires_valid_response_before_deadline(tmp_path):
    output = tmp_path / "generated"
    status_action(output, max_attempts=2, interval=1, timeout=0.05)
    _, integration = load_generated(output)
    ctx = context(response({"status": "running"}))
    result = await integration.execute_action("check_job", {}, ctx)
    assert result.result.data["pending"] is True
    assert ctx.fetch.await_count == 1
    ctx.fetch = AsyncMock(side_effect=asyncio.TimeoutError)
    assert (await integration.execute_action("check_job", {}, ctx)).type == ResultType.ACTION_ERROR


def test_unknown_poll_policy(tmp_path):
    with pytest.raises(GenerationError, match="on_limit"):
        status_action(tmp_path / "generated", on_limit="retry_forever")


def test_pending_cannot_replay_previous_steps(tmp_path):
    action = {
        "description": "Unsafe replay.",
        "input_schema": {"type": "object", "properties": {}},
        "steps": [
            {"id": "start", "operation": "getThing"},
            {
                "id": "check",
                "operation": "getThing",
                "poll": {"status": "status", "complete": ["done"], "on_limit": "return_pending"},
            },
        ],
        "outputs": {"pending": {"from": "steps.check.pending"}},
    }
    with pytest.raises(GenerationError, match="one unconditional"):
        generate(
            api(object_schema({"status": {"type": "string"}})),
            "test-api",
            tmp_path / "out",
            {"actions": {"check_job": action}},
        )


@pytest.mark.asyncio
async def test_resume_and_collect_delta_pages_with_environment_token(tmp_path, monkeypatch):
    first = "https://api.example.com/items?checkpoint=old"
    more = "https://api.example.com/items?page=a%2Bb"
    checkpoint = "https://api.example.com/items?checkpoint=new"
    changes = object_schema(
        {
            "value": {"type": "array", "items": {"type": "integer"}},
            "@odata.nextLink": {"type": "string"},
            "@odata.deltaLink": {"type": "string"},
        },
        required=["value"],
    )
    changes["example"] = {"value": [1], "@odata.deltaLink": checkpoint}
    spec = api(changes)
    spec["components"] = {"securitySchemes": {"Bot": {"type": "http", "scheme": "bearer"}}}
    spec["security"] = [{"Bot": []}]
    action = {
        "description": "Read all changes since a saved checkpoint.",
        "input_schema": object_schema({"checkpoint": {"type": "string"}}),
        "steps": [
            {
                "id": "changes",
                "operation": "getThing",
                "url": {"from": "inputs.checkpoint", "allowed_prefixes": ["https://api.example.com/items"]},
                "pagination": {"mode": "url", "items": "value", "next": r"@odata\.nextLink"},
            }
        ],
        "outputs": {
            "changes": {"from": "steps.changes.body.value"},
            "checkpoint": {"from": r"steps.changes.body.@odata\.deltaLink"},
        },
    }
    workflow = {"actions": {"resume": action}, "environment_credentials": {"Bot": "EXAMPLE_BOT_TOKEN"}}
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    module, integration = load_generated(output)
    fetch = AsyncMock(
        side_effect=[
            response({"value": [], "@odata.nextLink": more}),
            response({"value": [2, 3], "@odata.deltaLink": checkpoint}),
        ]
    )
    monkeypatch.setattr(module, "restricted_fetch", fetch)
    monkeypatch.setenv("EXAMPLE_BOT_TOKEN", "test-token")
    result = await integration.execute_action("resume", {"checkpoint": first}, context())
    assert result.type == ResultType.ACTION
    assert result.result.data == {"changes": [2, 3], "checkpoint": checkpoint}
    assert [call.args[1] for call in fetch.await_args_list] == [first, more]
    assert all(call.kwargs["headers"] == {"Authorization": "Bearer test-token"} for call in fetch.await_args_list)
