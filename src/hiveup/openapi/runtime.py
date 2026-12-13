"""Helpers copied into generated integrations. No generator dependency is required."""

import asyncio
import base64
import binascii
import copy
import re
import uuid
from urllib.parse import quote, urlencode

import aiohttp
from autohive_integrations_sdk import FetchResponse, HTTPError
from jsonschema import Draft4Validator

FILE_LIMIT = 16 * 1024 * 1024


class WorkflowError(ValueError):
    """A workflow contract failed. Messages must not include provider data."""


def check(value, schema, location):
    if not Draft4Validator(schema).is_valid(value):
        raise WorkflowError(f"Schema validation failed at {location}.")


def resolve(binding, inputs, steps):
    """Resolve explicit references; literal values must use {value: ...}."""
    if "object" in binding:
        return {name: resolve(value, inputs, steps) for name, value in binding["object"].items()}
    if "value" in binding:
        return binding["value"]
    parts = binding["from"].split(".")
    value = inputs if parts[0] == "inputs" else steps
    try:
        for part in parts[1:]:
            value = value[int(part)] if isinstance(value, list) else value[part]
        if "select" in binding:
            if not isinstance(value, list) or len(value) != 1:
                raise WorkflowError("Selection requires exactly one item.")
            value = value[0][binding["select"]["field"]]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        if isinstance(exc, WorkflowError):
            raise
        if "default" in binding:
            value = binding["default"]
        else:
            raise WorkflowError("A required workflow value is missing.") from None
    if "transform" in binding:
        if not isinstance(value, str):
            raise WorkflowError("A string transform received a non-string value.")
        value = {"trim": str.strip, "lowercase": str.lower, "uppercase": str.upper}[binding["transform"]](value)
    return value


def arguments(bindings, inputs, steps):
    result = {}
    for group, values in bindings.items():
        if group == "body":
            if values.get("optional") and values["from"].split(".")[1] not in inputs:
                continue
            result[group] = resolve(values, inputs, steps)
            continue
        result[group] = {}
        for name, binding in values.items():
            # Auto-generated optional inputs are omitted, not sent as null.
            if binding.get("optional") and binding["from"].split(".")[1] not in inputs:
                continue
            result[group][name] = resolve(binding, inputs, steps)
    return result


def scalar(value):
    return str(value).lower() if isinstance(value, bool) else str(value)


def field(value, path, default=None):
    try:
        for part in path.split("."):
            value = value[int(part)] if isinstance(value, list) else value[part]
        return value
    except (KeyError, IndexError, TypeError, ValueError):
        return default


def set_field(value, path, data):
    parts = path.split(".")
    for part in parts[:-1]:
        value = value[part]
    value[parts[-1]] = data


def condition_matches(condition, inputs, steps):
    if not condition:
        return True
    missing = object()
    root = {"inputs": inputs, "steps": steps}
    value = field(root, condition["from"], missing)
    if "exists" in condition:
        return (value is not missing) == condition["exists"]
    return value is not missing and value == condition["equals"]


def file_bytes(value):
    try:
        data = base64.b64decode(value["content"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise WorkflowError("File content must be valid base64.") from None
    if len(data) > FILE_LIMIT:
        raise WorkflowError("File exceeds the 16 MiB inline limit.")
    return data


def multipart_body(values):
    boundary = "hiveup" + uuid.uuid4().hex
    chunks = []
    for name, value in values.items():
        for item in value if isinstance(value, list) else [value]:
            if any(char in name for char in '\r\n"'):
                raise WorkflowError("Invalid multipart field name.")
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'.encode())
            if isinstance(item, dict):
                filename, media = item["name"], item["contentType"]
                if any(char in filename for char in '\r\n"') or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", media):
                    raise WorkflowError("Invalid multipart file metadata.")
                chunks.append(f'; filename="{filename}"\r\nContent-Type: {media}\r\n\r\n'.encode())
                chunks.append(file_bytes(item))
            else:
                chunks.extend([b"\r\n\r\n", scalar(item).encode()])
            chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    if len(body) > FILE_LIMIT:
        raise WorkflowError("Multipart body exceeds the 16 MiB inline limit.")
    return body, "multipart/form-data; boundary=" + boundary


async def binary_fetch(context, url, **kwargs):
    """Use bytes directly: SDK 2.1's fetch decodes non-JSON responses as text."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.request(url=url, allow_redirects=False, **kwargs) as response:
            if not 200 <= response.status < 300:
                raise HTTPError(response.status, "Binary API request failed.")
            chunks, size = [], 0
            async for chunk in response.content.iter_chunked(65536):
                size += len(chunk)
                if size > FILE_LIMIT:
                    raise WorkflowError("Download exceeds the 16 MiB inline limit.")
                chunks.append(chunk)
            return FetchResponse(status=response.status, headers=dict(response.headers), data=b"".join(chunks))


async def request(context, operation, values):
    path_values = values.get("path", {})
    query = dict(values.get("query", {}))
    headers = dict(values.get("header", {}))
    encoded_query = []
    for parameter in operation["parameters"]:
        group = values.get(parameter["in"], {})
        name = parameter["name"]
        if name not in group:
            if parameter["required"]:
                raise WorkflowError("A required API parameter is missing.")
            continue
        check(group[name], parameter["schema"], "request parameter")
        if parameter["in"] == "query":
            value = group[name]
            style = parameter.get("style", "form")
            explode = parameter.get("explode", True)
            if isinstance(value, (list, dict)):
                query.pop(name, None)
                if isinstance(value, list):
                    if explode:
                        encoded_query.extend((name, scalar(item)) for item in value)
                    else:
                        delimiter = {"form": ",", "spaceDelimited": " ", "pipeDelimited": "|"}[style]
                        encoded_query.append((name, delimiter.join(scalar(item) for item in value)))
                elif style == "deepObject":
                    encoded_query.extend((f"{name}[{key}]", scalar(item)) for key, item in value.items())
                elif explode:
                    encoded_query.extend((key, scalar(item)) for key, item in value.items())
                else:
                    encoded_query.append(
                        (name, ",".join(part for key, item in value.items() for part in (key, scalar(item))))
                    )
            else:
                query[name] = scalar(value)
        elif parameter["in"] == "header":
            headers[name] = scalar(group[name])
    path = operation["path"]
    for name, value in path_values.items():
        encoded = quote(scalar(value), safe="")
        if encoded in {".", ".."}:
            raise WorkflowError("Dot path segments are not supported.")
        path = path.replace("{" + name + "}", encoded)
    if re.search(r"\{[^}]+\}", path):
        raise WorkflowError("A required path value is missing.")
    auth = operation["auth"]
    if auth:
        credential = context.auth.get("credentials", {}).get(auth["field"])
        if not isinstance(credential, str) or not credential:
            raise WorkflowError("An API credential is missing.")
        target = headers if auth["in"] == "header" else query
        target[auth["name"]] = auth["prefix"] + credential
    kwargs = {"method": operation["method"], "headers": headers, "params": query}
    if "body" in values:
        if not operation["body"]:
            raise WorkflowError("This operation does not accept a request body.")
        check(values["body"], operation["body"]["schema"], "request body")
        body_model = operation["body"]
        content_type = body_model.get("content_type", "application/json")
        if body_model.get("binary"):
            kwargs["data"] = file_bytes(values["body"])
            headers["Content-Type"] = content_type
        elif content_type == "application/x-www-form-urlencoded":
            pairs = [
                (name, scalar(item))
                for name, value in values["body"].items()
                for item in (value if isinstance(value, list) else [value])
            ]
            kwargs["data"] = urlencode(pairs).encode()
            headers["Content-Type"] = content_type
        elif content_type == "multipart/form-data":
            kwargs["data"], headers["Content-Type"] = multipart_body(values["body"])
        elif values["body"] is None:
            # SDK 2.1 treats json=None as an absent body. Send the JSON null bytes explicitly.
            kwargs["data"] = b"null"
            headers["Content-Type"] = "application/json"
        else:
            kwargs["json"] = values["body"]
    elif operation["body"] and operation["body"]["required"]:
        raise WorkflowError("A required request body is missing.")
    base = operation["base_url"]
    if isinstance(base, dict):
        url = base["template"]
        for variable, definition in base["variables"].items():
            value = values.get("server", {}).get(definition["input"])
            if value not in definition["enum"]:
                raise WorkflowError("Server input is outside its allowed values.")
            url = url.replace("{" + variable + "}", value)
        for variable, value in base["fixed"].items():
            url = url.replace("{" + variable + "}", value)
        base = url
    url = base + path
    if encoded_query:
        names = [name for name, _ in encoded_query]
        if set(names) & set(query) or (auth and auth["in"] == "query" and auth["name"] in names):
            raise WorkflowError("Encoded query fields collide with another parameter.")
        url += "?" + urlencode(encoded_query, quote_via=quote)
    binary = [model.get("binary", False) for model in operation.get("response_media", {}).values()]
    response = await (binary_fetch(context, url, **kwargs) if any(binary) else context.fetch(url, **kwargs))
    response_schema = operation["responses"].get(str(response.status))
    if response_schema is None:
        raise WorkflowError("The API returned an undeclared response status.")
    body = response.data
    media = operation.get("response_media", {}).get(str(response.status), {})
    if media.get("binary"):
        if not isinstance(body, bytes) or len(body) > FILE_LIMIT:
            raise WorkflowError("Invalid binary response or inline file limit exceeded.")
        body = {
            "name": "download.bin",
            "contentType": media["content_type"],
            "content": base64.b64encode(body).decode("ascii"),
        }
    if response_schema == {"type": "null"} and body == "":
        # The SDK normalizes only some empty 2xx statuses to None.
        body = None
    check(body, response_schema, "response body")
    return {"body": body}


async def execute_step(context, operation, values, step):
    if "pagination" in step:
        rule = step["pagination"]
        values = copy.deepcopy(values)
        query = values.setdefault("query", {})
        items, seen = [], set()
        if rule["mode"] == "page":
            query[rule["parameter"]] = rule["start"]
        for _ in range(rule["max_pages"]):
            response = await request(context, operation, values)
            page_items = field(response["body"], rule["items"])
            if not isinstance(page_items, list):
                raise WorkflowError("Pagination items are missing.")
            items.extend(page_items)
            if len(items) > rule["max_items"]:
                raise WorkflowError("Pagination item limit reached.")
            cursor = field(response["body"], rule["next"]) if rule["mode"] == "cursor" else None
            if rule["mode"] == "cursor" and not cursor or rule["mode"] == "page" and not page_items:
                set_field(response["body"], rule["items"], items)
                return response
            if rule["mode"] == "cursor":
                if cursor in seen:
                    raise WorkflowError("Pagination cursor repeated.")
                seen.add(cursor)
                query[rule["parameter"]] = cursor
            else:
                query[rule["parameter"]] += 1
        raise WorkflowError("Pagination page limit reached; results are incomplete.")
    if "poll" in step:
        rule = step["poll"]
        try:
            async with asyncio.timeout(rule["timeout"]):
                for attempt in range(rule["max_attempts"]):
                    response = await request(context, operation, values)
                    status = field(response["body"], rule["status"])
                    if status in rule["complete"]:
                        return response
                    if status in rule["failed"]:
                        raise WorkflowError("Polled operation reached a failure state.")
                    if attempt + 1 < rule["max_attempts"]:
                        await asyncio.sleep(rule["interval"])
        except TimeoutError:
            raise WorkflowError("Polling timed out.") from None
        raise WorkflowError("Polling attempt limit reached.")
    return await request(context, operation, values)


def mapped_error(exception, mapping, context):
    secrets = [
        value
        for value in getattr(context, "auth", {}).get("credentials", {}).values()
        if isinstance(value, str) and value
    ]

    def redact(text):
        for secret in secrets:
            text = text.replace(secret, "[redacted]")
        return text

    message = redact(mapping["message"])
    for label, path in mapping.get("fields", {}).items():
        value = field(exception.response_data, path)
        if type(value) in (str, int, float, bool):
            text = re.sub(r"[\x00-\x1f\x7f]", " ", redact(str(value)))[:200]
            message += f" {label}: {text}"
    return message[:1000]
