"""Helpers copied into generated integrations. No generator dependency is required."""

import asyncio
import base64
import binascii
import copy
import json
import os
import re
import uuid
from urllib.parse import quote, unquote, urlencode, urlsplit

import aiohttp
from autohive_integrations_sdk import FetchResponse, HTTPError
from jsonschema import Draft7Validator
from yarl import URL

FILE_LIMIT = 16 * 1024 * 1024
STRING_TRANSFORMS = {"trim": str.strip, "lowercase": str.lower, "uppercase": str.upper}


class WorkflowError(ValueError):
    """A workflow contract failed. Messages must not include provider data."""


def check(value, schema, location):
    if not Draft7Validator(schema).is_valid(value):
        raise WorkflowError(f"Schema validation failed at {location}.")


def project_fields(value, model):
    """Remove fields excluded from this direction without mutating shared step data."""
    if not isinstance(value, (dict, list)):
        return value
    # An open branch must not restore fields hidden by another branch.
    for keyword in ("allOf", "anyOf", "oneOf"):
        for branch in model.get(keyword, []):
            value = project_fields(value, branch)
    if isinstance(value, list):
        if "items" not in model:
            return value
        return [project_fields(item, model["items"]) for item in value]
    hidden = model.get("x-hiveup-hidden", ())
    properties = model.get("properties", {})
    extra = model.get("additionalProperties")
    result = {}
    for key, item in value.items():
        if key in hidden:
            continue
        child = properties.get(key, extra)
        result[key] = project_fields(item, child) if isinstance(child, dict) else item
    return result


def path_parts(path):
    """An escaped dot or backslash is part of the key."""
    parts = [""]
    for segment in re.findall(r"\\[.\\]|.", path, re.DOTALL):
        if segment == ".":
            parts.append("")
        else:
            parts[-1] += segment[-1]
    return parts


def resolve(binding, inputs, steps):
    """Resolve explicit references; literal values must use {value: ...}."""
    if "object" in binding:
        return {name: resolve(value, inputs, steps) for name, value in binding["object"].items()}
    if "value" in binding:
        return binding["value"]
    parts = path_parts(binding["from"])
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
        value = STRING_TRANSFORMS[binding["transform"]](value)
    return value


def arguments(bindings, inputs, steps):
    result = {}
    for group, values in bindings.items():
        if group == "body":
            if values.get("optional") and path_parts(values["from"])[1] not in inputs:
                continue
            result[group] = resolve(values, inputs, steps)
            continue
        result[group] = {}
        for name, binding in values.items():
            # Auto-generated optional inputs are omitted, not sent as null.
            if binding.get("optional") and path_parts(binding["from"])[1] not in inputs:
                continue
            result[group][name] = resolve(binding, inputs, steps)
    return result


def scalar(value):
    return str(value).lower() if isinstance(value, bool) else str(value)


def field(value, path, default=None):
    try:
        for part in path_parts(path):
            value = value[int(part)] if isinstance(value, list) else value[part]
        return value
    except (KeyError, IndexError, TypeError, ValueError):
        return default


def field_parent(value, path, *, create=False):
    """Locate a writable field with the same array indexing rules as field()."""
    parts = path_parts(path)
    try:
        for part in parts[:-1]:
            if isinstance(value, list):
                value = value[int(part)]
            elif create and isinstance(value, dict):
                value = value.setdefault(part, {})
            else:
                value = value[part]
        if isinstance(value, dict):
            return value, parts[-1]
        if isinstance(value, list):
            index = int(parts[-1])
            if 0 <= index < len(value):
                return value, index
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    raise WorkflowError("The response field path is unavailable.")


def set_field(value, path, data):
    parent, key = field_parent(value, path)
    parent[key] = data


def condition_matches(condition, inputs, steps):
    if not condition:
        return True
    missing = object()
    root = {"inputs": inputs, "steps": steps}
    value = field(root, condition["from"], missing)
    if "exists" in condition:
        return (value is not missing) == condition["exists"]
    # JSON equality distinguishes booleans from numbers, including inside arrays.
    return value is not missing and Draft7Validator({"const": condition["equals"]}).is_valid(value)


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


def checked_url(value, prefixes=None):
    """Validate the authority and path before attaching credentials or following a link."""
    invalid = WorkflowError("The API URL is outside the allowed HTTPS locations.")
    if not isinstance(value, str) or not re.fullmatch(r"https://[!-~]+", value) or "\\" in value or "#" in value:
        raise invalid
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise invalid from None
    if not re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?", parsed.netloc) or not parsed.path.startswith("/"):
        raise invalid
    decoded = unquote(parsed.path)
    if (
        re.search(r"%(?:2f|5c|25)|%(?![a-f0-9]{2})", parsed.path, re.I)
        or any(part in {".", ".."} for part in decoded.split("/"))
        or re.search(r"[\x00-\x1f\x7f]", decoded)
    ):
        raise invalid
    if prefixes is not None:
        for prefix in prefixes:
            target = urlsplit(prefix)
            if target.netloc.lower() == parsed.netloc.lower() and (
                parsed.path == target.path or target.path.endswith("/") and parsed.path.startswith(target.path)
            ):
                break
        else:
            raise invalid
    return parsed


async def restricted_fetch(context, url, *, binary=False, redirects=None, **kwargs):
    """Avoid automatic redirects, cookie forwarding, credential injection and URL logging."""
    try:
        async with asyncio.timeout(30), aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            hops = 0
            while True:
                async with session.request(url=URL(url, encoded=True), allow_redirects=False, **kwargs) as response:
                    if redirects and response.status in {301, 302, 303, 307, 308}:
                        if hops >= redirects["max_hops"]:
                            raise WorkflowError("Download redirect limit reached.")
                        url = response.headers.get("Location")
                        checked_url(url, redirects["allowed_prefixes"])
                        kwargs = {"method": "GET"}
                        hops += 1
                        continue
                    success = 200 <= response.status < 300
                    if binary and not success:
                        raise HTTPError(response.status, "Binary API request failed.")
                    chunks, size = [], 0
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > FILE_LIMIT:
                            raise WorkflowError("Response exceeds the 16 MiB inline limit.")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if not binary:
                        try:
                            data = json.loads(data) if data else None
                        except (ValueError, UnicodeError):
                            if success:
                                raise WorkflowError("Invalid JSON response.") from None
                            data = None
                    if not success:
                        raise HTTPError(response.status, "API request failed.", data)
                    return FetchResponse(status=response.status, headers=dict(response.headers), data=data)
    except WorkflowError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError):
        raise WorkflowError("The restricted API request failed.") from None


async def binary_fetch(context, url, **kwargs):
    """SDK 2.1 decodes non-JSON responses as text."""
    return await restricted_fetch(context, url, binary=True, **kwargs)


async def request(context, operation, values, step):
    path_values = values.get("path", {})
    query = dict(values.get("query", {}))
    headers = dict(values.get("header", {}))
    encoded_query = []
    for parameter in operation["parameters"]:
        if "url" in values and parameter["in"] != "header":
            continue
        group = values.get(parameter["in"], {})
        name = parameter["name"]
        if name not in group:
            if parameter["required"]:
                raise WorkflowError("A required API parameter is missing.")
            continue
        value = project_fields(group[name], parameter["schema"])
        check(value, parameter["schema"], "request parameter")
        if parameter["in"] == "query":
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
    path = "" if "url" in values else operation["path"]
    for name, value in path_values.items():
        if isinstance(value, str) and not value.strip():
            raise WorkflowError("A path parameter must not be blank.")
        encoded = quote(scalar(value), safe="")
        if encoded in {".", ".."}:
            raise WorkflowError("Dot path segments are not supported.")
        path = path.replace("{" + name + "}", encoded)
    if re.search(r"\{[^}]+\}", path):
        raise WorkflowError("A required path value is missing.")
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
    external = False
    if "url" in values or "next_url" in values:
        if "url" in values:
            url = values["url"]
            checked_url(url, step["url"]["allowed_prefixes"])
        if "next_url" in values:
            target = checked_url(url)
            url = values["next_url"]
            page = checked_url(url)
            if (target.netloc.lower(), target.path) != (page.netloc.lower(), page.path):
                raise WorkflowError("Pagination URL changed the API origin or path.")
        external = urlsplit(url).netloc.lower() != urlsplit(base).netloc.lower()
        if external:
            headers.clear()
        query.clear()
        encoded_query.clear()
    auth = operation["auth"]
    if auth and not external:
        for binding in auth.get("environment", [auth]):
            if "env" in binding:
                credential = os.environ.get(binding["env"])
                if not credential or not credential.strip() or re.search(r"[\x00-\x1f\x7f]", credential):
                    raise WorkflowError("An environment credential is missing or invalid.")
            else:
                credential = context.auth.get("credentials", {}).get(binding["field"])
                if not isinstance(credential, str) or not credential:
                    raise WorkflowError("An API credential is missing.")
            target = headers if binding["in"] == "header" else query
            target[binding["name"]] = binding["prefix"] + credential
    kwargs = {"method": operation["method"], "headers": headers, "params": query}
    if "body" in values:
        if not operation["body"]:
            raise WorkflowError("This operation does not accept a request body.")
        body_model = operation["body"]
        body = project_fields(values["body"], body_model["schema"])
        check(body, body_model["schema"], "request body")
        content_type = body_model.get("content_type", "application/json")
        if body_model.get("binary"):
            kwargs["data"] = file_bytes(body)
            headers["Content-Type"] = content_type
        elif content_type == "application/x-www-form-urlencoded":
            pairs = [
                (name, scalar(item))
                for name, value in body.items()
                for item in (value if isinstance(value, list) else [value])
            ]
            kwargs["data"] = urlencode(pairs).encode()
            headers["Content-Type"] = content_type
        elif content_type == "multipart/form-data":
            kwargs["data"], headers["Content-Type"] = multipart_body(body)
        elif body is None:
            # SDK 2.1 treats json=None as an absent body. Send the JSON null bytes explicitly.
            kwargs["data"] = b"null"
            headers["Content-Type"] = "application/json"
        else:
            kwargs["json"] = body
    elif operation["body"] and operation["body"]["required"]:
        raise WorkflowError("A required request body is missing.")
    if encoded_query:
        names = [name for name, _ in encoded_query]
        if set(names) & set(query) or (auth and auth["in"] == "query" and auth["name"] in names):
            raise WorkflowError("Encoded query fields collide with another parameter.")
        url += "?" + urlencode(encoded_query, quote_via=quote)
    binary = [model.get("binary", False) for model in operation.get("response_media", {}).values()]
    if any(binary):
        response = await binary_fetch(context, url, redirects=step.get("redirects"), **kwargs)
    elif (
        "url" in values
        or "response_headers" in step
        or step.get("pagination", {}).get("mode") == "url"
        # SDK fetch can log the request URL and response body on HTTP errors.
        or (auth and (auth["in"] == "query" or auth.get("environment")))
        # SDK fetch would add a bearer token even to an explicitly public endpoint.
        or (not auth and (context.auth or {}).get("auth_type") == "PlatformOauth2")
    ):
        response = await restricted_fetch(context, url, **kwargs)
    else:
        response = await context.fetch(url, **kwargs)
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
    body = project_fields(body, response_schema)
    check(body, response_schema, "response body")
    result = {"body": body}
    if "response_headers" in step:
        headers = {key.lower(): value for key, value in response.headers.items()}
        result["headers"] = {
            name: headers[name.lower()] for name in step["response_headers"] if name.lower() in headers
        }
    return result


async def execute_step(context, operation, values, step):
    if "pagination" in step:
        rule = step["pagination"]
        values = copy.deepcopy(values)
        query = values.setdefault("query", {})
        items, seen = [], set()
        if rule["mode"] == "page":
            query[rule["parameter"]] = rule["start"]
        for page_index in range(rule["max_pages"]):
            try:
                response = await request(context, operation, values, step)
            except HTTPError as exc:
                # An expired continuation does not mean the original lookup was empty.
                policy = step.get("on_http_error", {}).get(str(exc.status), {})
                if page_index and "return" in policy:
                    raise WorkflowError(f"Pagination failed (HTTP {exc.status}). Results are incomplete.") from None
                raise
            page_items = field(response["body"], rule["items"])
            if not isinstance(page_items, list):
                raise WorkflowError("Pagination items are missing.")
            items.extend(page_items)
            if len(items) > rule["max_items"]:
                raise WorkflowError("Pagination item limit reached.")
            cursor = field(response["body"], rule["next"]) if rule["mode"] != "page" else None
            if rule["mode"] != "page" and not cursor or rule["mode"] == "page" and not page_items:
                set_field(response["body"], rule["items"], items)
                return response
            if rule["mode"] != "page":
                if cursor in seen:
                    raise WorkflowError("Pagination cursor repeated.")
                seen.add(cursor)
                if rule["mode"] == "url":
                    values["next_url"] = cursor
                else:
                    query[rule["parameter"]] = cursor
            else:
                query[rule["parameter"]] += 1
        raise WorkflowError("Pagination page limit reached; results are incomplete.")
    if "poll" in step:
        rule = step["poll"]
        resumable = rule.get("on_limit") == "return_pending"
        last_pending = None
        deadline = asyncio.timeout(rule["timeout"])
        try:
            async with deadline:
                for attempt in range(rule["max_attempts"]):
                    response = await request(context, operation, values, step)
                    status = field(response["body"], rule["status"])
                    if status is None:
                        raise WorkflowError("Poll status is missing.")
                    if status in rule["complete"]:
                        if resumable:
                            response["pending"] = False
                        return response
                    if status in rule["failed"]:
                        raise WorkflowError("Polled operation reached a failure state.")
                    last_pending = response
                    if attempt + 1 < rule["max_attempts"]:
                        await asyncio.sleep(rule["interval"])
        except TimeoutError:
            if deadline.expired() and resumable and last_pending is not None:
                return {**last_pending, "pending": True}
            raise WorkflowError("Polling timed out.") from None
        if resumable:
            return {**last_pending, "pending": True}
        raise WorkflowError("Polling attempt limit reached.")
    return await request(context, operation, values, step)


def iteration_scopes(step, inputs, steps):
    """Check the count before sending the first request."""
    rule = step["foreach"]
    items = resolve({"from": rule["from"]}, inputs, steps)
    if not isinstance(items, list):
        raise WorkflowError("foreach requires an array.")
    if len(items) > rule["max_items"]:
        raise WorkflowError("foreach item limit exceeded.")
    return [{**steps, step["id"]: {"item": item}} for item in items]


async def execute_foreach(context, operation, inputs, steps, step):
    bodies = []
    for scope in iteration_scopes(step, inputs, steps):
        values = arguments(step["arguments"], inputs, scope)
        values["server"] = inputs
        response = await execute_step(context, operation, values, step)
        bodies.append(response["body"])
    return {"body": bodies}


def mapped_error(exception, mapping, context, auth=None):
    secrets = [
        value
        for value in (getattr(context, "auth", None) or {}).get("credentials", {}).values()
        if isinstance(value, str) and value
    ]

    for binding in (auth or {}).get("environment", []):
        value = os.environ.get(binding["env"])
        if value:
            secrets.append(value)
    secrets.sort(key=len, reverse=True)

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
