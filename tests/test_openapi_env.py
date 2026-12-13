"""Runtime-only environment credentials for generated OpenAPI actions."""

import copy
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from autohive_integrations_sdk import HTTPError, ResultType

from hiveup.openapi import GenerationError, generate
from test_openapi_features import api
from test_openapi_generator import context, load_generated, response

pytestmark = pytest.mark.unit


def secured(**schemes):
    spec = api()
    spec["components"] = {"securitySchemes": schemes}
    spec["security"] = [{name: [] for name in schemes}]
    return spec


def api_key(name, location="header"):
    return {"type": "apiKey", "in": location, "name": name}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheme,group,name,prefix",
    [
        ({"type": "http", "scheme": "bearer"}, "headers", "Authorization", "Bearer "),
        (api_key("X-Api-Key"), "headers", "X-Api-Key", ""),
        (api_key("key", "query"), "params", "key", ""),
    ],
)
async def test_environment_credentials_read_at_request_time(tmp_path, monkeypatch, scheme, group, name, prefix):
    output = tmp_path / "generated"
    monkeypatch.setenv("MY_SERVICE_TOKEN", "never-write-this-to-disk")
    config = generate(
        secured(Token=scheme), "test-api", output, {"environment_credentials": {"Token": "MY_SERVICE_TOKEN"}}
    )
    assert "auth" not in config
    assert "MY_SERVICE_TOKEN" in (output / "README.md").read_text()
    assert all(b"never-write-this-to-disk" not in path.read_bytes() for path in output.rglob("*") if path.is_file())
    module, integration = load_generated(output)
    ctx = context()
    ctx.auth = {}
    fetch = AsyncMock(return_value=response("ok"))
    monkeypatch.setattr(module, "restricted_fetch", fetch)
    for value in ("first", "rotated"):
        monkeypatch.setenv("MY_SERVICE_TOKEN", value)
        result = await integration.execute_action("get_thing", {}, ctx)
        assert result.type == ResultType.ACTION
        assert fetch.await_args.kwargs[group][name] == prefix + value
    ctx.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_combined_headers_redact_errors_and_fail_closed(tmp_path, monkeypatch):
    spec = secured(Id=api_key("X-Client-Id"), Secret=api_key("X-Client-Secret"))
    spec["paths"]["/items"]["get"]["responses"]["400"] = {"description": "invalid"}
    workflow = {
        "environment_credentials": {"Id": "APP_ID", "Secret": "APP_SECRET"},
        "actions": {
            "lookup": {
                "operation": "getThing",
                "on_http_error": {"400": {"error": {"message": "Failed.", "fields": {"code": r"error\.code"}}}},
            }
        },
    }
    output = tmp_path / "generated"
    generate(spec, "test-api", output, workflow)
    module, integration = load_generated(output)
    monkeypatch.setenv("APP_ID", "fake-id")
    monkeypatch.delenv("APP_SECRET", raising=False)
    ctx = context()
    ctx.auth = None
    fetch = AsyncMock(side_effect=HTTPError(400, "bad", {"error.code": "fake-id fake-id-private INVALID"}))
    monkeypatch.setattr(module, "restricted_fetch", fetch)
    for value in (None, "", "   ", "abc\r\nX-Bad: yes"):
        if value is not None:
            monkeypatch.setenv("APP_SECRET", value)
        result = await integration.execute_action("lookup", {}, ctx)
        assert result.type == ResultType.ACTION_ERROR
        assert "environment credential" in str(result)
    fetch.assert_not_awaited()
    monkeypatch.setenv("APP_SECRET", "fake-id-private")
    result = await integration.execute_action("lookup", {}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert "INVALID" in str(result) and "fake-id" not in str(result) and "private" not in str(result)
    assert fetch.await_args.kwargs["headers"] == {"X-Client-Id": "fake-id", "X-Client-Secret": "fake-id-private"}
    ctx.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_environment_and_platform_schemes_are_isolated(tmp_path, monkeypatch):
    spec = secured(Bot=api_key("X-Bot-Key"))
    spec["components"]["securitySchemes"]["User"] = {"type": "oauth2", "flows": {}}
    user = copy.deepcopy(spec["paths"]["/items"]["get"])
    user.update(operationId="getUser", security=[{"User": ["read"]}])
    spec["paths"]["/user"] = {"get": user}
    spec["paths"]["/public"] = {"get": {**user, "operationId": "getPublic", "security": []}}
    output = tmp_path / "generated"
    workflow = {
        "environment_credentials": {"Bot": "EXAMPLE_BOT_KEY"},
        "auth": {"type": "platform", "provider": "Example", "scopes": ["read"]},
    }
    config = generate(spec, "test-api", output, workflow)
    assert config["auth"]["type"] == "platform"
    module, integration = load_generated(output)
    ctx = context(response("ok"))
    ctx.auth = {"auth_type": "PlatformOauth2", "credentials": {"access_token": "user-value"}}
    fetch = AsyncMock(return_value=response("ok"))
    monkeypatch.setattr(module, "restricted_fetch", fetch)
    monkeypatch.setenv("EXAMPLE_BOT_KEY", "bot-value")
    for action in ("get_thing", "get_user"):
        assert (await integration.execute_action(action, {}, ctx)).type == ResultType.ACTION
    fetch.assert_awaited_once()
    ctx.fetch.assert_awaited_once()
    assert fetch.await_args.kwargs["headers"] == {"X-Bot-Key": "bot-value"}
    assert ctx.fetch.await_args.kwargs["headers"] == {"Authorization": "Bearer user-value"}
    assert (await integration.execute_action("get_public", {}, ctx)).type == ResultType.ACTION
    assert fetch.await_args.kwargs["headers"] == {}
    ctx.fetch.assert_awaited_once()
    monkeypatch.delenv("EXAMPLE_BOT_KEY")
    # A missing generated transport mock must never make a live request.
    script = (
        "from unittest.mock import patch\n"
        "import pytest\n"
        "with patch('aiohttp.ClientSession', side_effect=AssertionError('Unexpected network request')):\n"
        "    raise SystemExit(pytest.main(['-q', 'tests/test_test_api_unit.py']))\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=output, check=True)


@pytest.mark.parametrize(
    "spec,mapping,error",
    [
        (secured(A=api_key("A")), {"B": "VALUE"}, "Unknown environment"),
        (secured(A=api_key("A")), {"A": "not a variable"}, "name environment"),
        (secured(A=api_key("A")), {"A": 12}, "name environment"),
        (secured(A=api_key("A")), [], "must be a mapping"),
        (secured(A=api_key("Host")), {"A": "NAME"}, "Invalid environment"),
        (secured(A=api_key("X\nTest")), {"A": "NAME"}, "Invalid environment"),
        (secured(A=api_key("A"), B=api_key("a")), {"A": "ONE", "B": "TWO"}, "must be distinct"),
        (secured(A=api_key("A"), B=api_key("B")), {"A": "ONE"}, "Cannot mix"),
        (secured(A=api_key("A"), B=api_key("B", "query")), {"A": "ONE", "B": "TWO"}, "require header"),
        (secured(A={"type": "oauth2", "flows": {}}), {"A": "TOKEN"}, "require bearer"),
    ],
)
def test_invalid_environment_credentials(tmp_path, spec, mapping, error):
    with pytest.raises(GenerationError, match=error):
        generate(spec, "test-api", tmp_path / "generated", {"environment_credentials": mapping})


def test_unused_environment_mapping_and_parameter_collisions(tmp_path):
    spec = secured(Id=api_key("X-Id"), Secret=api_key("X-Secret"))
    env = {"environment_credentials": {"Id": "CLIENT_ID", "Secret": "CLIENT_SECRET"}}
    spec["paths"]["/items"]["get"]["security"] = []
    with pytest.raises(GenerationError, match="Unused environment"):
        generate(spec, "test-api", tmp_path / "generated", env)
    del spec["paths"]["/items"]["get"]["security"]
    spec["paths"]["/items"]["get"]["parameters"] = [{"in": "header", "name": "x-secret", "schema": {"type": "string"}}]
    with pytest.raises(GenerationError, match="Auth parameters"):
        generate(spec, "test-api", tmp_path / "generated", env)
