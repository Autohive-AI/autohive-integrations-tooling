"""Offline tests for URL, redirect and response field policies."""

import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from autohive_integrations_sdk import ExecutionContext, FetchResponse, HTTPError, ResultType

from hiveup.openapi import GenerationError, generate
from hiveup.openapi.runtime import WorkflowError, checked_url, path_parts
from test_openapi_features import api, object_schema, paged_api, query
from test_openapi_generator import context, load_generated, response

pytestmark = pytest.mark.unit

ORIGIN = "https://api.example.com"
NEXT = ORIGIN + "/items?token=e%2Bq%3D&key=1&key=2"
PAGING = {"mode": "url", "next": r"@odata\.nextLink", "items": r"value\.items"}
MONITOR = "https://files.example.com/jobs/"


def pages():
    spec = api(
        object_schema(
            {
                "value.items": {"type": "array", "items": {"type": "integer"}, "maxItems": 1},
                "@odata.nextLink": {"type": "string"},
                "@odata.deltaLink": {"type": "string"},
            },
            ["value.items"],
        ),
        parameters=[query("filter.value")],
    )
    spec["components"] = {"securitySchemes": {"token": {"type": "http", "scheme": "bearer"}}}
    spec["security"] = [{"token": []}]
    return spec


def workflow(step, *, inputs=None, outputs=None, before=None):
    return {
        "actions": {
            "read": {
                "description": "Read the results.",
                "input_schema": inputs or {"type": "object", "properties": {}},
                "steps": [*(before or []), {"id": "read", "operation": "getThing", **step}],
                "outputs": outputs or {"result": {"from": "steps.read.body"}},
            }
        }
    }


def transport(module, monkeypatch, *responses):
    mock = AsyncMock(side_effect=responses)
    monkeypatch.setattr(module, "restricted_fetch", mock)
    ctx = context()
    ctx.auth = {"auth_type": "PlatformOauth2", "credentials": {"access_token": "private"}}
    return ctx, mock


@pytest.mark.asyncio
async def test_url_pagination_replays_opaque_query_and_literal_keys(tmp_path, monkeypatch):
    generate(
        pages(), "url-test", tmp_path / "out", {"actions": {"read": {"operation": "getThing", "pagination": PAGING}}}
    )
    module, integration = load_generated(tmp_path / "out")
    ctx, mock = transport(
        module,
        monkeypatch,
        response({"value.items": [1], "@odata.nextLink": NEXT}),
        response({"value.items": [2], "@odata.deltaLink": NEXT}),
    )
    result = await integration.execute_action("read", {"filter.value": "abc"}, ctx)
    assert result.result.data == {"result": {"value.items": [1, 2], "@odata.deltaLink": NEXT}}
    assert mock.await_args_list[0].kwargs["params"] == {"filter.value": "abc"}
    assert mock.await_args.args[1] == NEXT
    assert mock.await_args.kwargs["params"] == {}
    assert mock.await_args.kwargs["headers"] == {"Authorization": "Bearer private"}
    ctx.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_resume_delta_input_and_capture_terminal_url(tmp_path, monkeypatch):
    step = {"url": {"from": "inputs.resume", "allowed_prefixes": [ORIGIN + "/items"]}, "pagination": PAGING}
    config = workflow(
        step,
        inputs=object_schema({"resume": {"type": "string"}}),
        outputs={"next": {"from": r"steps.read.body.@odata\.deltaLink", "default": ""}},
    )
    generate(pages(), "url-test", tmp_path / "out", config)
    module, integration = load_generated(tmp_path / "out")
    ctx, mock = transport(
        module,
        monkeypatch,
        response({"value.items": [], "@odata.nextLink": NEXT}),
        response({"value.items": [1], "@odata.deltaLink": NEXT + "x"}),
    )
    result = await integration.execute_action("read", {"resume": ORIGIN + "/items?start=1"}, ctx)
    assert result.result.data == {"next": NEXT + "x"}
    assert mock.await_args_list[0].args[1] == ORIGIN + "/items?start=1"
    assert mock.await_args_list[1].args[1] == NEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [MONITOR + "12", ORIGIN + "/other", ORIGIN + "/items/../other", ORIGIN + "/items#bad"])
async def test_pagination_blocks_changed_origin_or_path(tmp_path, monkeypatch, url):
    generate(pages(), "url-test", tmp_path / "out", workflow({"pagination": PAGING}))
    module, integration = load_generated(tmp_path / "out")
    ctx, mock = transport(module, monkeypatch, response({"value.items": [1], "@odata.nextLink": url}))
    result = await integration.execute_action("read", {}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert mock.await_count == 1


@pytest.mark.asyncio
async def test_header_url_with_poll_does_not_forward_credentials(tmp_path, monkeypatch):
    spec = pages()
    spec["paths"]["/start"] = {
        "post": {
            "operationId": "start",
            "responses": {"202": {"description": "ok", "headers": {"Location": {"schema": {"type": "string"}}}}},
        }
    }
    spec["paths"]["/items"]["get"]["responses"] = api(object_schema({"state": {"type": "string"}}))["paths"]["/items"][
        "get"
    ]["responses"]
    config = workflow(
        {
            "url": {"from": "steps.begin.headers.Location", "allowed_prefixes": [MONITOR]},
            "poll": {"status": "state", "complete": ["done"]},
        },
        before=[{"id": "begin", "operation": "start", "response_headers": ["Location"]}],
    )
    out = tmp_path / "out"
    generate(spec, "url-test", out, config)
    module, integration = load_generated(out)
    ctx, mock = transport(
        module,
        monkeypatch,
        FetchResponse(status=202, headers={"location": MONITOR + "1", "Set-Cookie": "private"}, data=None),
        response({"state": "done"}),
    )
    result = await integration.execute_action("read", {}, ctx)
    assert result.result.data == {"result": {"state": "done"}}
    assert mock.await_args.args[1] == MONITOR + "1"
    assert mock.await_args.kwargs["headers"] == {}
    ctx.fetch.assert_not_called()
    subprocess.run([sys.executable, "-m", "pytest", "tests", "-q", "-o", "asyncio_mode=auto"], cwd=out, check=True)


@pytest.mark.parametrize(
    "url",
    [
        "http://files.example.com/jobs/a",
        "https://bad@files.example.com/jobs/a",
        "https://files.example.com.bad/jobs/a",
        "https://files.example.com:444/jobs/a",
        "https://files.example.com/jobs/../private",
        MONITOR + "%2e./private",
        MONITOR + "foo%2F..",
        MONITOR + "%252e",
        MONITOR + "a#fragment",
        MONITOR + "\\x",
        MONITOR + "a\r\nx",
        "https://files.example.com/jobs2",
    ],
)
def test_restricted_url_rejects_ambiguous_locations(url):
    with pytest.raises(WorkflowError):
        checked_url(url, [MONITOR])


def test_reference_escaping():
    assert path_parts(r"steps.id.body.@odata\.nextLink") == ["steps", "id", "body", "@odata.nextLink"]
    assert path_parts(r"a\\b.c") == ["a\\b", "c"]


@pytest.mark.parametrize(
    "options",
    [
        {"url": {"from": "inputs.id", "allowed_prefixes": [ORIGIN + "/"]}},
        {"url": {"from": "inputs.id", "allowed_prefixes": [ORIGIN + "/items?q=1"]}},
        {"url": {"from": "inputs.id", "allowed_prefixes": []}},
        {"redirects": {"allowed_prefixes": [MONITOR]}},
        {"pagination": {**PAGING, "parameter": "filter.value"}},
        {"response_headers": ["Set-Cookie"]},
        {"response_headers": ["Location"]},
    ],
)
def test_invalid_rules_rejected(tmp_path, options):
    with pytest.raises(GenerationError):
        generate(
            pages(), "url-test", tmp_path / "out", workflow(options, inputs=object_schema({"id": {"type": "string"}}))
        )


def fake_response(status, headers, data=b""):
    async def chunks(size):
        yield data

    result = MagicMock()
    result.status = status
    result.headers = headers
    result.content.iter_chunked = chunks
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=result)
    return manager


@pytest.mark.asyncio
async def test_query_key_and_response_body_stay_out_of_errors_and_logs(tmp_path, monkeypatch, caplog, capsys):
    spec = api()
    spec["components"] = {"securitySchemes": {"Key": {"type": "apiKey", "in": "query", "name": "key"}}}
    spec["security"] = [{"Key": []}]
    generate(spec, "query-test", tmp_path / "out")
    module, integration = load_generated(tmp_path / "out")
    ctx = ExecutionContext(auth={"auth_type": "Custom", "credentials": {"api_key": "dummy-query-key"}})
    session = MagicMock()
    session.request.return_value = fake_response(403, {}, b'{"error": "private-body dummy-query-key"}')
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=session)
    monkeypatch.setattr(module.aiohttp, "ClientSession", MagicMock(return_value=manager))
    result = await integration.execute_action("get_thing", {}, ctx)
    assert result.type == ResultType.ACTION_ERROR
    assert "HTTP 403" in result.result.message
    session.request.assert_called_once()
    assert session.request.call_args.kwargs["params"] == {"key": "dummy-query-key"}
    assert session.request.call_args.kwargs["allow_redirects"] is False
    captured = capsys.readouterr()
    visible = captured.out + captured.err + caplog.text + str(result)
    assert "dummy-query-key" not in visible
    assert "private-body" not in visible


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["page", "cursor", "url"])
@pytest.mark.parametrize("status", [404, 410])
async def test_empty_policy_only_applies_to_first_page(tmp_path, monkeypatch, mode, status):
    spec, config = paged_api("page" if mode == "page" else "cursor")
    spec["paths"]["/items"]["get"]["responses"][str(status)] = {"description": "Missing or expired"}
    action = config["actions"]["list_all"]
    action["on_http_error"] = {str(status): {"return": {"found": False}}}
    page = {"items": ["one"]}
    if mode == "url":
        action["pagination"] = {"mode": "url", "items": "items", "next": "next"}
        # Empty pages with a next link still count as a successful page.
        page = {"items": [], "next": NEXT}
    elif mode == "cursor":
        page["next"] = "next-page"
    generate(spec, "paging-test", tmp_path / "out", config)
    module, integration = load_generated(tmp_path / "out")
    ctx = context()
    fetch = AsyncMock(side_effect=[HTTPError(status, "private"), response(page), HTTPError(status, "private")])
    if mode == "url":
        monkeypatch.setattr(module, "restricted_fetch", fetch)
    else:
        ctx.fetch = fetch
    first = await integration.execute_action("list_all", {}, ctx)
    assert first.type == ResultType.ACTION
    assert first.result.data == {"found": False}
    second = await integration.execute_action("list_all", {}, ctx)
    assert second.type == ResultType.ACTION_ERROR
    assert f"HTTP {status}" in second.result.message and "incomplete" in second.result.message
    assert "private" not in second.result.message
    assert fetch.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target,expected", [(MONITOR + "1", ResultType.ACTION), (ORIGIN + "/wrong", ResultType.ACTION_ERROR)]
)
async def test_download_redirect_strips_credentials(tmp_path, monkeypatch, target, expected):
    spec = pages()
    spec["paths"]["/items"]["get"]["responses"]["200"]["content"] = {
        "application/pdf": {"schema": {"type": "string", "format": "binary"}}
    }
    generate(
        spec,
        "url-test",
        tmp_path / "out",
        {"actions": {"read": {"operation": "getThing", "redirects": {"allowed_prefixes": [MONITOR]}}}},
    )
    module, integration = load_generated(tmp_path / "out")
    session = MagicMock()
    session.request.side_effect = [fake_response(302, {"Location": target}), fake_response(200, {}, b"hello")]
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=session)
    monkeypatch.setattr(module.aiohttp, "ClientSession", MagicMock(return_value=manager))
    ctx = context()
    ctx.auth = {"auth_type": "Custom", "credentials": {"access_token": "private"}}
    result = await integration.execute_action("read", {"filter.value": "secret"}, ctx)
    assert result.type == expected
    assert session.request.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer private"
    if expected == ResultType.ACTION:
        assert session.request.call_count == 2
        assert set(session.request.call_args.kwargs) == {"url", "allow_redirects", "method"}
        assert str(session.request.call_args.kwargs["url"]) == target
    else:
        assert session.request.call_count == 1


@pytest.mark.asyncio
async def test_response_headers_shorthand_does_not_expose_other_headers(tmp_path, monkeypatch):
    spec = api()
    spec["paths"]["/items"]["get"]["responses"]["200"]["headers"] = {
        "ETag": {"schema": {"type": "string"}},
        "Set-Cookie": {"schema": {"type": "string"}},
    }
    generate(
        spec,
        "url-test",
        tmp_path / "out",
        {"actions": {"read": {"operation": "getThing", "response_headers": ["ETag"]}}},
    )
    module, integration = load_generated(tmp_path / "out")
    ctx, _ = transport(
        module, monkeypatch, FetchResponse(status=200, headers={"etag": "123", "Set-Cookie": "secret"}, data="ok")
    )
    result = await integration.execute_action("read", {}, ctx)
    assert result.result.data == {"result": "ok", "headers": {"ETag": "123"}}
    with pytest.raises(GenerationError, match="non-sensitive"):
        generate(spec, "url-test", tmp_path / "invalid", workflow({"response_headers": ["Set-Cookie"]}))


@pytest.mark.asyncio
async def test_transport_preserves_encoded_url_and_stops_redirects(monkeypatch):
    from hiveup.openapi import runtime

    session = MagicMock()
    session.request.side_effect = [
        fake_response(200, {}, b'{"ok":true}'),
        fake_response(302, {"Location": MONITOR + "1"}),
        fake_response(302, {"Location": MONITOR + "2"}),
    ]
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=session)
    monkeypatch.setattr(runtime.aiohttp, "ClientSession", MagicMock(return_value=manager))
    result = await runtime.restricted_fetch(context(), NEXT, method="GET")
    assert result.data == {"ok": True}
    assert str(session.request.call_args.kwargs["url"]) == NEXT
    assert session.request.call_args.kwargs["allow_redirects"] is False
    with pytest.raises(WorkflowError, match="redirect limit"):
        await runtime.binary_fetch(
            context(), NEXT, method="GET", redirects={"allowed_prefixes": [MONITOR], "max_hops": 1}
        )
    assert session.request.call_count == 3
