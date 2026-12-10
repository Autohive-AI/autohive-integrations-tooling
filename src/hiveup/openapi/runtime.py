"""Helpers copied into generated integrations. No generator dependency is required."""

import re
from urllib.parse import quote

from jsonschema import Draft4Validator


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
        raise WorkflowError("A required workflow value is missing.") from None
    return value


def arguments(bindings, inputs, steps):
    result = {}
    for group, values in bindings.items():
        if group == "body":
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


async def request(context, operation, values):
    path_values = values.get("path", {})
    query = dict(values.get("query", {}))
    headers = dict(values.get("header", {}))
    for parameter in operation["parameters"]:
        group = values.get(parameter["in"], {})
        name = parameter["name"]
        if name not in group:
            if parameter["required"]:
                raise WorkflowError("A required API parameter is missing.")
            continue
        check(group[name], parameter["schema"], "request parameter")
        if parameter["in"] == "query":
            query[name] = scalar(group[name])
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
        if values["body"] is None:
            # SDK 2.1 treats json=None as an absent body. Send the JSON null bytes explicitly.
            kwargs["data"] = b"null"
            headers["Content-Type"] = "application/json"
        else:
            kwargs["json"] = values["body"]
    elif operation["body"] and operation["body"]["required"]:
        raise WorkflowError("A required request body is missing.")
    response = await context.fetch(operation["base_url"] + path, **kwargs)
    response_schema = operation["responses"].get(str(response.status))
    if response_schema is None:
        raise WorkflowError("The API returned an undeclared response status.")
    body = response.data
    if response_schema == {"type": "null"} and body == "":
        # The SDK normalizes only some empty 2xx statuses to None.
        body = None
    check(body, response_schema, "response body")
    return {"body": body}
