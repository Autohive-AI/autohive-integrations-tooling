"""Validate a bounded OpenAPI subset and emit reviewable Python source."""

import builtins
import copy
import json
import keyword
import pprint
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from jsonschema import Draft4Validator, SchemaError

from hiveup import __version__

from .runtime import WorkflowError, arguments, resolve


class GenerationError(ValueError):
    """The source cannot be converted without losing required behavior."""


def require(condition, message):
    if not condition:
        raise GenerationError(message)


def keys(value, allowed, location):
    require(isinstance(value, dict), f"{location} must be an object.")
    require(not (set(value) - set(allowed)), f"Unsupported fields at {location}: {sorted(set(value) - set(allowed))}")


def unique_mapping(pairs):
    result = {}
    for key, value in pairs:
        require(type(key) in (str, int), "Document keys must be strings or response status numbers.")
        key = str(key)
        require(key not in result, f"Duplicate document key: {key}")
        result[key] = value
    return result


class DocumentLoader(yaml.SafeLoader):
    """Reject duplicate keys instead of silently replacing definitions."""

    def construct_mapping(self, node, deep=False):
        return unique_mapping(
            (self.construct_object(key, deep=deep), self.construct_object(value, deep=deep))
            for key, value in node.value
        )

    def construct_yaml_int(self, node):
        value = self.construct_scalar(node)
        sign = -1 if value.startswith("-") else 1
        value = value.lstrip("+-")
        base = 8 if value.startswith("0o") else 16 if value.startswith("0x") else 10
        return sign * int(value[2:] if base != 10 else value, base)


# Use YAML 1.2 core scalar rules instead of PyYAML's YAML 1.1 bool/numeric rules.
DocumentLoader.yaml_implicit_resolvers = {
    character: [
        (tag, pattern)
        for tag, pattern in resolvers
        if tag not in {"tag:yaml.org,2002:bool", "tag:yaml.org,2002:int", "tag:yaml.org,2002:float"}
    ]
    for character, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
DocumentLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.IGNORECASE), list("tTfF")
)
DocumentLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^[-+]?(?:[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$"), list("-+0123456789")
)
DocumentLoader.add_constructor("tag:yaml.org,2002:int", DocumentLoader.construct_yaml_int)
DocumentLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^(?:[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|[-+]?\.inf|\.nan)$", re.IGNORECASE),
    list("-+0123456789."),
)


def load_document(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
        if Path(path).suffix.lower() == ".json":
            document = json.loads(text, object_pairs_hook=unique_mapping)
        else:
            require(
                not any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(text)),
                "YAML aliases are not supported. Use local OpenAPI $ref references.",
            )
            document = yaml.load(text, Loader=DocumentLoader)
        # Reject timestamps, sets, and non-finite numbers in either input format.
        document = json.loads(json.dumps(document, allow_nan=False))
    except (yaml.YAMLError, UnicodeError, TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, GenerationError):
            raise
        raise GenerationError(f"Cannot parse {path}: {exc}") from None
    require(isinstance(document, dict), f"{path} must contain an object.")
    return document


# These objects contain user-defined names, not OpenAPI/Schema keyword names.
NAMED_MAPS = {
    "properties",
    "schemas",
    "responses",
    "headers",
    "content",
    "examples",
    "securitySchemes",
    "parameters",
    "requestBodies",
    "links",
    "callbacks",
    "paths",
}
LITERAL_ANNOTATIONS = {"example", "default", "enum", "value"}


def dereference(value, root, stack=(), *, named_map=False):
    if isinstance(value, list):
        return [dereference(item, root, stack) for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" in value and not named_map:
        require(len(value) == 1, "$ref siblings are not supported in OpenAPI 3.0.")
        ref = value["$ref"]
        require(isinstance(ref, str) and ref.startswith("#/"), "Only local #/ references are supported.")
        require(ref not in stack, f"Recursive reference is not supported: {ref}")
        target = root
        try:
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
        except (KeyError, TypeError):
            raise GenerationError(f"Unresolved reference: {ref}") from None
        return dereference(target, root, (*stack, ref))
    result = {}
    for key, item in value.items():
        if not named_map and key in LITERAL_ANNOTATIONS:
            result[key] = copy.deepcopy(item)
        else:
            result[key] = dereference(
                item, root, stack, named_map=not named_map and key in NAMED_MAPS and isinstance(item, dict)
            )
    return result


SCHEMA_KEYS = {
    "type",
    "properties",
    "required",
    "items",
    "additionalProperties",
    "description",
    "title",
    "format",
    "enum",
    "default",
    "example",
    "nullable",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "readOnly",
    "writeOnly",
    "deprecated",
    "externalDocs",
    "xml",
}


def schema(value):
    keys(value, SCHEMA_KEYS, "schema")
    require(not value.get("readOnly") and not value.get("writeOnly"), "readOnly/writeOnly schemas need manual mapping.")
    require("xml" not in value, "XML schema metadata is not supported.")
    result = copy.deepcopy(value)
    result.pop("deprecated", None)
    result.pop("externalDocs", None)
    result.pop("readOnly", None)
    result.pop("writeOnly", None)
    nullable = result.pop("nullable", False)
    require(isinstance(nullable, bool), "Schema nullable must be a boolean.")
    kind = result.get("type")
    require(
        isinstance(kind, str) and kind in {"object", "array", "string", "integer", "number", "boolean"},
        "Each schema needs a supported type.",
    )
    require(result.get("format") not in {"binary", "byte"}, "Binary data is not supported.")
    if kind == "object":
        require(isinstance(result.get("properties", {}), dict), "Schema properties must be an object.")
        result["properties"] = {name: schema(prop) for name, prop in result.get("properties", {}).items()}
        if isinstance(result.get("additionalProperties"), dict):
            result["additionalProperties"] = schema(result["additionalProperties"])
        required = result.get("required", [])
        require(
            isinstance(required, list) and all(isinstance(name, str) for name in required),
            "Schema required must be an array of property names.",
        )
        require(set(required) <= set(result["properties"]), "Required properties must be declared.")
    if kind == "array":
        require("items" in result, "Array schemas must declare items.")
        result["items"] = schema(result["items"])
    if nullable:
        result["type"] = [kind, "null"]
    try:
        Draft4Validator.check_schema(result)
    except SchemaError as exc:
        raise GenerationError(f"Invalid schema: {exc.message}") from None
    return result


def identifier(value):
    require(isinstance(value, str) and value, "Identifiers must be nonempty strings.")
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    value = re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()
    require(value.isidentifier() and not keyword.iskeyword(value), f"Invalid Python identifier: {value}")
    return value


def base_url(servers):
    require(isinstance(servers, list) and len(servers) == 1, "Declare exactly one server URL.")
    server = servers[0]
    require(isinstance(server, dict) and isinstance(server.get("url"), str), "Each server must declare a URL string.")
    require(not server.get("variables"), "Server variables are not supported.")
    url = server.get("url", "")
    parsed = urlsplit(url)
    require(
        parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password,
        "The server must be an absolute HTTPS URL without credentials.",
    )
    require(
        not parsed.query and not parsed.fragment and "{" not in url,
        "Server query, fragment, or variables are unsupported.",
    )
    return url.rstrip("/")


def authentication(operation, spec):
    security = operation.get("security", spec.get("security", []))
    if security == []:
        return None
    require(
        isinstance(security, list) and len(security) == 1 and isinstance(security[0], dict) and len(security[0]) == 1,
        "Only one required security scheme is supported; alternatives and combinations are unsupported.",
    )
    name, scopes = next(iter(security[0].items()))
    require(scopes == [], "OAuth scopes are not supported in the MVP.")
    definitions = spec.get("components", {}).get("securitySchemes", {})
    require(name in definitions, f"Unknown security scheme: {name}")
    definition = definitions[name]
    require(isinstance(definition, dict), "Security scheme definitions must be objects.")
    if definition.get("type") == "http" and definition.get("scheme", "").lower() == "bearer":
        return {"field": "access_token", "in": "header", "name": "Authorization", "prefix": "Bearer "}
    require(
        definition.get("type") == "apiKey" and definition.get("in") in {"header", "query"},
        "Only HTTP bearer and header/query API keys are supported.",
    )
    require(isinstance(definition.get("name"), str) and definition["name"], "API keys need a parameter name.")
    return {"field": "api_key", "in": definition["in"], "name": definition["name"], "prefix": ""}


def json_content(content, location):
    require(
        isinstance(content, dict) and set(content) == {"application/json"},
        f"{location} must use application/json only.",
    )
    media = content["application/json"]
    require(isinstance(media, dict), "JSON media definitions must be objects.")
    require(not media.get("encoding"), "Custom body encoding is not supported.")
    result = schema(media.get("schema", {}))
    if "example" in media:
        result["example"] = media["example"]
    return result


def operation_model(spec, path, item, method, operation):
    require(method != "trace", "TRACE operations are not supported.")
    require(not operation.get("callbacks"), "Callbacks are not supported.")
    require(not operation.get("deprecated"), "Deprecated operations must be excluded.")
    url = base_url(operation.get("servers", item.get("servers", spec.get("servers", []))))
    parameters = {}
    require(
        isinstance(item.get("parameters", []), list) and isinstance(operation.get("parameters", []), list),
        "Operation and path parameters must be arrays.",
    )
    for parameter in [*item.get("parameters", []), *operation.get("parameters", [])]:
        keys(
            parameter,
            {
                "name",
                "in",
                "description",
                "required",
                "deprecated",
                "schema",
                "style",
                "explode",
                "allowReserved",
                "allowEmptyValue",
                "example",
                "examples",
            },
            "parameter",
        )
        location, name = parameter.get("in"), parameter.get("name")
        require(location in {"path", "query", "header"}, "Cookie parameters are not supported.")
        require(
            isinstance(name, str) and name and "." not in name,
            "Parameter names must be nonempty and cannot contain dots.",
        )
        require(
            not parameter.get("allowReserved") and not parameter.get("allowEmptyValue"),
            "Special parameter encoding is unsupported.",
        )
        default_style = "form" if location == "query" else "simple"
        require(parameter.get("style", default_style) == default_style, "Custom parameter styles are unsupported.")
        converted = schema(parameter.get("schema", {}))
        require(
            converted["type"] in ("string", "integer", "number", "boolean"),
            "Only non-null scalar parameters are supported.",
        )
        required = parameter.get("required", False)
        require(isinstance(required, bool), "Parameter required must be a boolean.")
        require(location != "path" or required, "Path parameters must be required.")
        if "example" in parameter:
            converted["example"] = parameter["example"]
        parameters[(location, name)] = {"name": name, "in": location, "required": required, "schema": converted}
    require(
        path.startswith("/") and not any(char in path for char in "?#") and not path.startswith("//"),
        "Invalid API path.",
    )
    require(not any(part in {".", ".."} for part in path.split("/")), "Dot path segments are unsupported.")
    require(
        set(re.findall(r"\{([^}]+)\}", path)) == {name for location, name in parameters if location == "path"},
        "Path placeholders must match path parameters.",
    )
    auth = authentication(operation, spec)
    for location, name in parameters:
        require(
            not (location == "header" and name.lower() in {"authorization", "host", "content-type", "cookie"}),
            "Reserved headers must not be operation parameters.",
        )
        require(
            not auth or (location, name.lower()) != (auth["in"], auth["name"].lower()),
            "Auth parameters must use securitySchemes.",
        )
    body = None
    if "requestBody" in operation:
        request_body = operation["requestBody"]
        require(isinstance(request_body, dict), "Request body definitions must be objects.")
        require(isinstance(request_body.get("required", False), bool), "Request body required must be a boolean.")
        body = {
            "required": request_body.get("required", False),
            "schema": json_content(request_body.get("content"), "Request body"),
        }
    responses = {}
    require(isinstance(operation.get("responses"), dict), "Operation responses must be an object.")
    for status, response in operation.get("responses", {}).items():
        status = str(status)
        if re.fullmatch(r"2\d\d", status):
            require(isinstance(response, dict), "Response definitions must be objects.")
            require(
                not response.get("links"),
                "Response links need explicit workflow mappings; remove links from the selected spec.",
            )
            responses[status] = (
                json_content(response["content"], "Response") if "content" in response else {"type": "null"}
            )
        elif status.upper() == "2XX":
            raise GenerationError("Wildcard success statuses are not supported.")
    require(responses, "Operations must declare at least one exact successful response status.")
    return {
        "base_url": url,
        "path": path,
        "method": method.upper(),
        "parameters": list(parameters.values()),
        "auth": auth,
        "body": body,
        "responses": responses,
        "error_statuses": [str(status) for status in operation["responses"] if re.fullmatch(r"[45]\d\d", str(status))],
    }


def object_schema(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": False,
    }


def success_schema(operation):
    options = list(operation["responses"].values())
    # References to step results need one unambiguous shape.
    require(
        all(option == options[0] for option in options),
        "Success responses must have the same schema for workflow mapping.",
    )
    return options[0]


def referenced_schema(binding, inputs, steps, *, allow_optional=False):
    keys(binding, {"from", "value", "object", "select", "optional"}, "binding")
    require(allow_optional or "optional" not in binding, "optional is only supported on parameter bindings.")
    require(
        sum(key in binding for key in ("from", "value", "object")) == 1,
        "Bindings need exactly one of 'from', 'value', or 'object'.",
    )
    if "object" in binding:
        require("select" not in binding and "optional" not in binding, "Object bindings cannot have select/optional.")
        require(isinstance(binding["object"], dict), "Object bindings must contain an object.")
        return object_schema(
            {name: referenced_schema(value, inputs, steps) for name, value in binding["object"].items()}
        )
    if "value" in binding:
        require("select" not in binding and "optional" not in binding, "Literal bindings cannot have select/optional.")
        value = binding["value"]
        kind = (
            "null"
            if value is None
            else "boolean"
            if isinstance(value, bool)
            else "integer"
            if isinstance(value, int)
            else "number"
            if isinstance(value, float)
            else "string"
            if isinstance(value, str)
            else "array"
            if isinstance(value, list)
            else "object"
        )
        return {"type": kind}
    require(isinstance(binding["from"], str), "Binding references must be strings.")
    parts = binding["from"].split(".")
    require(len(parts) >= 2 and parts[0] in {"inputs", "steps"}, "References must start with inputs. or steps.")
    current = inputs if parts[0] == "inputs" else object_schema(steps)
    for part in parts[1:]:
        if current.get("type") == "array":
            require(part.isdigit(), "Array references need an integer index.")
            current = current["items"]
        else:
            require(part in current.get("properties", {}), f"Unknown or forward reference: {binding['from']}")
            current = current["properties"][part]
    if "select" in binding:
        selection = binding["select"]
        keys(selection, {"exactly_one", "field"}, "select")
        require(
            selection.get("exactly_one") is True and isinstance(selection.get("field"), str),
            "Selection needs exactly_one: true and field.",
        )
        require(current.get("type") == "array", "Selection requires an array schema.")
        current = current["items"]
        require(selection["field"] in current.get("properties", {}), "Unknown selection field.")
        current = current["properties"][selection["field"]]
    return copy.deepcopy(current)


def validate_binding(binding, target, inputs, steps, *, allow_optional=False):
    source = referenced_schema(binding, inputs, steps, allow_optional=allow_optional)
    if "object" in binding:
        require(target.get("type") == "object", "Object binding requires an object target.")
        require(set(target.get("required", [])) <= set(binding["object"]), "Object binding misses required properties.")
        for name, child in binding["object"].items():
            child_target = target.get("properties", {}).get(name, target.get("additionalProperties", True))
            require(child_target is not False, f"Unknown object binding property: {name}")
            if isinstance(child_target, dict):
                validate_binding(child, child_target, inputs, steps)
    elif "value" in binding:
        require(Draft4Validator(target).is_valid(binding["value"]), "Literal binding does not match the API schema.")
    else:
        source_types = source["type"] if isinstance(source["type"], list) else [source["type"]]
        target_types = target["type"] if isinstance(target["type"], list) else [target["type"]]
        require(
            all(kind in target_types or kind == "integer" and "number" in target_types for kind in source_types),
            f"Binding type mismatch: {binding['from']}",
        )


def validate_arguments(bindings, operation, inputs, steps):
    keys(bindings, {"path", "query", "header", "body"}, "arguments")
    declared = {(item["in"], item["name"]): item for item in operation["parameters"]}
    for (group, name), parameter in declared.items():
        require(
            not parameter["required"] or name in bindings.get(group, {}), f"Missing required argument: {group}.{name}"
        )
    for group, values in bindings.items():
        if group == "body":
            require(operation["body"] is not None, "Operation has no request body.")
            validate_binding(values, operation["body"]["schema"], inputs, steps)
            require("optional" not in values, "Optional body bindings are unsupported.")
            continue
        require(isinstance(values, dict), f"{group} arguments must be an object.")
        for name, binding in values.items():
            require((group, name) in declared, f"Unknown argument: {group}.{name}")
            validate_binding(binding, declared[(group, name)]["schema"], inputs, steps, allow_optional=True)
            if "optional" in binding:
                require(
                    binding["optional"] is True
                    and not declared[(group, name)]["required"]
                    and binding.get("from", "").startswith("inputs.")
                    and binding["from"].count(".") == 1,
                    "optional is only supported for direct optional action inputs.",
                )
    require(
        not (operation["body"] and operation["body"]["required"]) or "body" in bindings,
        "Missing required body binding.",
    )


def validate_endpoint_filters(filters):
    keys(filters, {"include", "exclude"}, "endpoint_filters")
    for group, rules in filters.items():
        keys(rules, {"tags", "methods", "paths", "operation_ids", "deprecated"}, f"endpoint_filters.{group}")
        for field, values in rules.items():
            if field == "deprecated":
                require(type(values) is bool, f"endpoint_filters.{group}.deprecated must be a boolean.")
                continue
            require(
                isinstance(values, list)
                and values
                and all(isinstance(value, str) and value.strip() for value in values),
                f"endpoint_filters.{group}.{field} must be a nonempty list of nonempty strings.",
            )
            if field == "methods":
                require(
                    all(
                        value in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"}
                        for value in values
                    ),
                    "Endpoint filter methods must use uppercase HTTP method names.",
                )


def endpoint_matches(filters, path, method, operation):
    def matches(field, values):
        if field == "tags":
            tags = operation.get("tags", [])
            require(
                isinstance(tags, list) and all(isinstance(tag, str) for tag in tags), "Operation tags must be strings."
            )
            return any(tag in values for tag in tags)
        if field == "methods":
            return method.upper() in values
        if field == "paths":
            # Only '*' is special. OpenAPI path braces and other characters are literal.
            return any(re.fullmatch(re.escape(pattern).replace(r"\*", ".*"), path) for pattern in values)
        if field == "operation_ids":
            return operation.get("operationId") in values
        deprecated = operation.get("deprecated", False)
        require(type(deprecated) is bool, "Operation deprecated must be a boolean.")
        return deprecated == values

    return all(matches(field, values) for field, values in filters.get("include", {}).items()) and not any(
        matches(field, values) for field, values in filters.get("exclude", {}).items()
    )


def automatic_action(operation_id, operation, description):
    properties, required, bindings = {}, [], {}
    for parameter in operation["parameters"]:
        name = parameter["name"]
        require(name not in properties and name != "body", "Parameter name collision; define an explicit workflow.")
        properties[name] = parameter["schema"]
        if parameter["required"]:
            required.append(name)
        binding = {"from": f"inputs.{name}"}
        if not parameter["required"]:
            binding["optional"] = True
        bindings.setdefault(parameter["in"], {})[name] = binding
    if operation["body"]:
        # Optional bodies need explicit workflows so absence is not converted to null.
        require(operation["body"]["required"], "Optional request bodies need an explicit workflow.")
        properties["body"] = operation["body"]["schema"]
        required.append("body")
        bindings["body"] = {"from": "inputs.body"}
    return {
        "description": description,
        "input_schema": object_schema(properties, required),
        "steps": [{"id": "call", "operation": operation_id, "arguments": bindings}],
        "outputs": {"result": {"from": "steps.call.body"}},
    }


def sample(value):
    if "example" in value:
        result = value["example"]
    elif "default" in value:
        result = value["default"]
    elif "enum" in value:
        result = value["enum"][0]
    else:
        kind = value["type"]
        kind = kind[0] if isinstance(kind, list) else kind
        if kind == "object":
            result = {
                name: sample(prop)
                for name, prop in value.get("properties", {}).items()
                if name in value.get("required", [])
            }
        elif kind == "array":
            result = [sample(value["items"]) for _ in range(max(1, value.get("minItems", 0)))]
        elif kind == "string":
            result = "example" + "x" * max(0, value.get("minLength", 0) - 7)
            result = result[: value.get("maxLength", len(result))]
        elif kind in {"integer", "number"}:
            result = value.get("minimum", 1)
            if value.get("exclusiveMinimum"):
                result += 1
            if "maximum" in value:
                result = min(result, value["maximum"] - int(value.get("exclusiveMaximum", False)))
        elif kind == "boolean":
            result = True
        else:
            result = None
    require(Draft4Validator(value).is_valid(result), "Cannot create a valid test sample. Add a schema example.")
    return result


def literal(value):
    return pprint.pformat(value, width=100, sort_dicts=True)


def render(config, actions, operations, module):
    runtime = Path(__file__).with_name("runtime.py").read_text(encoding="utf-8")
    source = (
        '"""Generated by HiveUp. Edit the source spec/workflow and regenerate."""\n\n'
        "from pathlib import Path\n\n"
        "from autohive_integrations_sdk import ActionError, ActionHandler, ActionResult, HTTPError, Integration\n\n"
    )
    # Embed helpers in the entry point so imports cannot collide across integrations.
    source += runtime.replace(
        '"""Helpers copied into generated integrations. No generator dependency is required."""\n\n', ""
    )
    source += f'\n\n{module} = Integration.load(Path(__file__).with_name("config.json"))\n'
    source += f"\nOPERATIONS = {literal(operations)}\n"
    test_cases = []
    empty_cases = []
    for index, (name, action) in enumerate(actions.items()):
        source += f"\n\n@{module}.action({name!r})\nclass GeneratedAction{index}(ActionHandler):\n"
        source += "    async def execute(self, inputs, context):\n        action_inputs = {}\n"
        for field in config["actions"][name]["input_schema"]["properties"]:
            source += f"        if {field!r} in inputs:\n            action_inputs[{field!r}] = inputs[{field!r}]\n"
        source += "        steps = {}\n        try:\n"
        for step in action["steps"]:
            call = (
                f"            steps[{step['id']!r}] = await request(\n"
                f"                context, OPERATIONS[{step['operation']!r}],\n"
                f"                arguments({literal(step['arguments'])}, action_inputs, steps),\n            )\n"
            )
            policy = step.get("on_http_error", {})
            if policy:
                source += "            try:\n" + "\n".join("    " + line for line in call.splitlines()) + "\n"
                source += "            except HTTPError as exc:\n"
                for status, rule in policy.items():
                    source += f"                if exc.status == {int(status)}:\n"
                    source += f"                    return ActionResult(data={literal(rule['return'])})\n"
                source += "                raise\n"
            else:
                source += call
        source += f"            output_bindings = {literal(action['outputs'])}\n"
        source += (
            "            return ActionResult(data={name: resolve(binding, action_inputs, steps)\n"
            "                                      for name, binding in output_bindings.items()})\n"
            "        except WorkflowError as exc:\n            return ActionError(message=str(exc))\n"
            "        except HTTPError as exc:\n            return ActionError(\n"
            '                message=f"An API request failed (HTTP {exc.status}).'
            + (" Earlier steps may have completed." if len(action["steps"]) > 1 else "")
            + '")\n'
        )
        inputs = sample(config["actions"][name]["input_schema"])
        step_samples, responses = {}, []
        for step in action["steps"]:
            operation = operations[step["operation"]]
            for status, rule in step.get("on_http_error", {}).items():
                empty_cases.append(
                    {
                        "action": name,
                        "inputs": inputs,
                        "responses": copy.deepcopy(responses),
                        "status": int(status),
                        "expected": rule["return"],
                    }
                )
            try:
                values = arguments(step["arguments"], inputs, step_samples)
            except WorkflowError as exc:
                raise GenerationError(f"Test samples for {name} cannot resolve arguments: {exc}") from None
            for parameter in operation["parameters"]:
                group = values.get(parameter["in"], {})
                if parameter["name"] in group:
                    require(
                        Draft4Validator(parameter["schema"]).is_valid(group[parameter["name"]]),
                        f"Test sample for {name} does not match a request parameter. Add schema examples.",
                    )
            if "body" in values:
                require(
                    Draft4Validator(operation["body"]["schema"]).is_valid(values["body"]),
                    f"Test sample for {name} does not match the request body. Add schema examples.",
                )
            status = min(operation["responses"])
            body = sample(operation["responses"][status])
            step_samples[step["id"]] = {"body": body}
            responses.append({"status": int(status), "data": body})
        try:
            output = {key: resolve(binding, inputs, step_samples) for key, binding in action["outputs"].items()}
        except WorkflowError as exc:
            raise GenerationError(f"Test samples for {name} cannot resolve outputs: {exc}") from None
        test_cases.append({"action": name, "inputs": inputs, "responses": responses, "expected": output})
    auth = config.get("auth")
    credentials = {key: "offline-test-value" for key in auth["fields"]["properties"]} if auth else {}
    envelope = {"auth_type": "Custom", "credentials": credentials} if auth else {}
    fixture_auth = literal(envelope).replace(repr("offline-test-value"), "credential_value")
    tests = (
        '"""Generated contract tests. Add provider-specific request and live tests before release."""\n'
        "import pytest\nfrom autohive_integrations_sdk import FetchResponse, ResultType\n"
        f"from {module} import {module}\n\n"
        "pytestmark = [pytest.mark.unit, pytest.mark.asyncio]\n\n"
        f"CASES = {literal(test_cases)}\n\n"
        '@pytest.mark.parametrize("case", CASES, ids=lambda case: case["action"])\n'
        "async def test_success(case, mock_context):\n"
        "    mock_context.fetch.side_effect = [FetchResponse(headers={}, **response)\n"
        '                                      for response in case["responses"]]\n'
        f'    result = await {module}.execute_action(case["action"], case["inputs"], mock_context)\n'
        "    assert result.type == ResultType.ACTION\n"
        '    assert result.result.data == case["expected"]\n'
        '    assert mock_context.fetch.await_count == len(case["responses"])\n\n'
        '@pytest.mark.parametrize("case", CASES, ids=lambda case: case["action"])\n'
        "async def test_stops_after_bad_response(case, mock_context):\n"
        "    mock_context.fetch.return_value = FetchResponse(status=503, headers={}, data={})\n"
        f'    result = await {module}.execute_action(case["action"], case["inputs"], mock_context)\n'
        "    assert result.type == ResultType.ACTION_ERROR\n"
        "    assert mock_context.fetch.await_count == 1\n"
    )
    if empty_cases:
        tests = tests.replace(
            "from autohive_integrations_sdk import FetchResponse, ResultType",
            "from autohive_integrations_sdk import FetchResponse, HTTPError, ResultType",
        )
        tests += (
            f"\n\nEMPTY_CASES = {literal(empty_cases)}\n\n"
            '@pytest.mark.parametrize("case", EMPTY_CASES)\n'
            "async def test_expected_empty_result(case, mock_context):\n"
            "    mock_context.fetch.side_effect = [\n"
            '        *[FetchResponse(headers={}, **value) for value in case["responses"]],\n'
            '        HTTPError(status=case["status"], message="offline expected absence"),\n'
            "    ]\n"
            f'    result = await {module}.execute_action(case["action"], case["inputs"], mock_context)\n'
            "    assert result.type == ResultType.ACTION\n"
            '    assert result.result.data == case["expected"]\n'
            '    assert mock_context.fetch.await_count == len(case["responses"]) + 1\n'
        )
    conftest = (
        "import sys\nfrom pathlib import Path\nfrom unittest.mock import AsyncMock, MagicMock\n\nimport pytest\n\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n\n\n"
        "@pytest.fixture\ndef mock_context():\n    context = MagicMock()\n    context.fetch = AsyncMock()\n"
        + ('    credential_value = "offline-test-value"  # nosec B105 - offline test credential\n' if auth else "")
        + f"    context.auth = {fixture_auth}\n    return context\n"
    )
    return tuple(format_python(text) for text in (source, tests, conftest))


def format_python(source):
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "format",
            "--isolated",
            "--line-length",
            "120",
            "--target-version",
            "py313",
            "-",
        ],
        input=source,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    require(completed.returncode == 0, f"Cannot format generated Python: {completed.stderr.strip()}")
    return completed.stdout.replace("\r\n", "\n")


def placeholder_icon():
    """Create a deterministic 512px solid PNG without image dependencies."""

    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))

    pixels = (b"\0" + bytes((40, 105, 160)) * 512) * 512
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!2I5B", 512, 512, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels, level=9))
        + chunk(b"IEND", b"")
    )


def generate(spec, name, output, workflow=None, selected=None):
    require(isinstance(spec, dict), "OpenAPI document must be an object.")
    require(isinstance(spec.get("info", {}), dict), "OpenAPI info must be an object.")
    components = spec.get("components", {})
    require(isinstance(components, dict), "OpenAPI components must be an object.")
    require(isinstance(components.get("securitySchemes", {}), dict), "Security schemes must be an object.")
    workflow = copy.deepcopy(workflow)
    output = Path(output)
    require(
        re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name),
        "Integration names must use lowercase words separated by hyphens.",
    )
    module = identifier(name)
    require(
        module not in sys.stdlib_module_names
        and module not in vars(builtins)
        and module
        not in {
            "json",
            "sys",
            "re",
            "pathlib",
            "typing",
            "yaml",
            "jsonschema",
            "autohive_integrations_sdk",
            "resolve",
            "request",
            "arguments",
            "check",
            "scalar",
            "quote",
            "pytest",
            "pytest_asyncio",
            "ruff",
            "hiveup",
        },
        "Integration name collides with a runtime dependency.",
    )
    require(
        isinstance(spec.get("openapi"), str) and re.fullmatch(r"3\.0\.\d+", spec["openapi"]),
        "MVP supports OpenAPI 3.0.x only.",
    )
    workflow = {} if workflow is None else workflow
    keys(workflow, {"actions", "description", "display_name", "version", "endpoint_filters"}, "workflow")
    has_filters = "endpoint_filters" in workflow
    if has_filters:
        validate_endpoint_filters(workflow["endpoint_filters"])
        require(selected is None, "Use --operation or endpoint_filters, not both.")
    require(not selected or not workflow.get("actions"), "Use --operation or workflow actions, not both.")
    require(
        not output.exists() and not output.is_symlink(),
        f"Output already exists: {output}. Generate into a new directory and review the diff.",
    )
    indexed = {}
    automatic_ids = []
    require(isinstance(spec.get("paths"), dict), "OpenAPI paths must be an object.")
    for path, item in spec.get("paths", {}).items():
        require(isinstance(item, dict) and "$ref" not in item, "Path item references are unsupported.")
        for method in ("get", "post", "put", "patch", "delete", "head", "options", "trace"):
            if method not in item:
                continue
            operation = item[method]
            require(isinstance(operation, dict), "OpenAPI operations must be objects.")
            matched = has_filters and endpoint_matches(workflow["endpoint_filters"], path, method, operation)
            operation_id = operation.get("operationId")
            if not operation_id and not matched and (has_filters or selected is not None or workflow.get("actions")):
                continue
            require(isinstance(operation_id, str) and operation_id, f"Missing operationId: {method} {path}")
            require(operation_id not in indexed, f"Duplicate operationId: {operation_id}")
            indexed[operation_id] = (path, item, method, operation)
            if matched:
                automatic_ids.append(operation_id)
    raw_actions = workflow.get("actions")
    if "actions" in workflow:
        require(isinstance(raw_actions, dict) and raw_actions, "Workflow actions must be a nonempty object.")
        wanted = []
        for action in raw_actions.values():
            require(
                isinstance(action, dict) and isinstance(action.get("steps"), list) and action["steps"],
                "Each action needs steps.",
            )
            for step in action["steps"]:
                require(
                    isinstance(step, dict) and isinstance(step.get("operation"), str), "Each step needs an operationId."
                )
                wanted.append(step["operation"])
    else:
        wanted = [] if has_filters else list(indexed) if selected is None else selected
    wanted = [*wanted, *automatic_ids]
    require(wanted, "No operations selected.")
    operations = {}
    for operation_id in sorted(set(wanted)):
        require(operation_id in indexed, f"Unknown operationId: {operation_id}")
        path, item, method, operation = indexed[operation_id]
        # Resolve only selected operations; unused complex components do not block generation.
        merged = dereference(
            {"parameters": item.get("parameters", []), "servers": item.get("servers", spec.get("servers", []))}, spec
        )
        resolved = dereference(operation, spec)
        auth_spec = {
            "security": spec.get("security", []),
            "components": {"securitySchemes": dereference(components.get("securitySchemes", {}), spec, named_map=True)},
        }
        operations[operation_id] = operation_model(auth_spec, path, merged, method, resolved)
    explicit_actions = {} if raw_actions is None else raw_actions
    automatic_ids = automatic_ids if has_filters else list(operations) if raw_actions is None else []
    raw_actions = {}
    automatic_names = set()
    for operation_id in sorted(automatic_ids):
        action_name = identifier(operation_id)
        require(action_name not in automatic_names, f"Action name collision: {action_name}")
        automatic_names.add(action_name)
        if action_name not in explicit_actions:
            description = indexed[operation_id][3].get("summary") or f"Call {operation_id}."
            raw_actions[action_name] = automatic_action(operation_id, operations[operation_id], description)
    automatic_names -= explicit_actions.keys()
    raw_actions.update(explicit_actions)
    config = {
        "name": name,
        "display_name": workflow.get("display_name", name.replace("-", " ").title()),
        "description": workflow.get(
            "description", spec.get("info", {}).get("description") or f"Integration for {name}."
        ),
        "version": workflow.get("version", "1.0.0"),
        "entry_point": module + ".py",
        "actions": {},
    }
    for field in ("description", "display_name"):
        require(
            isinstance(config[field], str) and config[field].strip(), f"Integration {field} must be a nonempty string."
        )
    require(
        isinstance(config["version"], str) and re.fullmatch(r"\d+\.\d+\.\d+", config["version"]),
        "Version must be MAJOR.MINOR.PATCH.",
    )
    auths = [operation["auth"] for operation in operations.values() if operation["auth"]]
    if auths:
        require(all(auth == auths[0] for auth in auths), "Selected operations must share one auth scheme.")
        field = auths[0]["field"]
        config["auth"] = {
            "type": "custom",
            "title": "API credentials",
            "fields": object_schema(
                {
                    field: {
                        "type": "string",
                        "minLength": 1,
                        "format": "password",
                        "label": field.replace("_", " ").title(),
                    }
                }
            ),
        }
    actions = {}
    for name_, raw in raw_actions.items():
        require(identifier(name_) == name_, "Workflow action names must use snake_case.")
        keys(raw, {"description", "display_name", "input_schema", "steps", "outputs"}, "action")
        require(isinstance(raw.get("description"), str) and raw["description"], "Each action needs a description.")
        display_name = raw.get("display_name", name_.replace("_", " ").title())
        require(
            isinstance(display_name, str) and display_name.strip(), "Action display_name must be a nonempty string."
        )
        # Automatic actions already have converted Draft4 schemas (including nullable type arrays).
        inputs = raw["input_schema"] if name_ in automatic_names else schema(raw.get("input_schema", {}))
        require(inputs.get("type") == "object", "Action inputs must be an object schema.")
        step_schemas = {}
        empty_schemas = []
        for step in raw["steps"]:
            keys(step, {"id", "operation", "arguments", "on_http_error"}, "step")
            step_id = step.get("id", "")
            require(
                identifier(step_id) == step_id and step_id not in step_schemas,
                "Step IDs must be unique snake_case identifiers.",
            )
            step.setdefault("arguments", {})
            operation = operations[step["operation"]]
            policy = step.get("on_http_error", {})
            require(isinstance(policy, dict), "on_http_error must be an object.")
            for status, rule in policy.items():
                require(status in {"404", "410"}, "Empty-result rules support only HTTP 404 and 410.")
                require(status in operation["error_statuses"], "Empty-result status must be declared by the operation.")
                keys(rule, {"return"}, "on_http_error rule")
                data = rule.get("return")
                require(isinstance(data, dict) and data, "Empty-result return must be a nonempty literal object.")
                empty_schemas.append({"type": "object", "enum": [data]})
            validate_arguments(step["arguments"], operation, inputs, step_schemas)
            step_schemas[step_id] = object_schema({"body": success_schema(operation)})
        outputs = raw.get("outputs")
        require(isinstance(outputs, dict) and outputs, "Each action needs explicit outputs.")
        output_properties = {key: referenced_schema(binding, inputs, step_schemas) for key, binding in outputs.items()}
        config["actions"][name_] = {
            "display_name": display_name,
            "description": raw["description"],
            "input_schema": inputs,
            "output_schema": (
                {"type": "object", "anyOf": [object_schema(output_properties), *empty_schemas]}
                if empty_schemas
                else object_schema(output_properties)
            ),
        }
        actions[name_] = raw
    source, tests, conftest = render(config, actions, operations, module)
    compile(source, module + ".py", "exec")
    readme = (
        f"# {config['display_name']}\n\n{config['description']}\n\n"
        f"Generated with HiveUp {__version__}. Review before release.\n\n"
        "## Authentication\n\n"
        + (
            f"Supply `{auths[0]['field']}` in the custom credentials form.\n\n"
            if auths
            else "No authentication is required.\n\n"
        )
        + "## Actions\n\n"
        + "\n".join(f"- `{key}`: {value['description']}" for key, value in config["actions"].items())
        + "\n\nInput and output schemas are in `config.json`.\n\n"
        "## Verification\n\nInstall `requirements.txt`, `pytest`, and `pytest-asyncio`.\n"
        "Run `python -m pytest tests -m unit -o asyncio_mode=auto`.\n\n"
        "Tests use schema samples and mocked API responses. No live API behavior was verified.\n"
        "Add provider-specific request assertions and live tests before release. Replace the placeholder icon.\n\n"
        "## Limits\n\nCalls run sequentially. A failure stops the action. Earlier calls are not undone.\n"
        "The generator adds no retries or transaction handling. SDK HTTP behavior still applies.\n"
        "Pagination is manual. OAuth setup, loops, conditions, uploads, and custom transforms are unsupported.\n"
    )
    files = {
        # The platform's System.Text.Json polymorphic reader requires auth.type first.
        "config.json": json.dumps(config, indent=2) + "\n",
        module + ".py": source,
        "requirements.txt": "autohive-integrations-sdk~=2.1.0\n",
        "requirements-dev.txt": "-r requirements.txt\npytest>=8\npytest-asyncio>=0.24\n",
        "__init__.py": "",
        "README.md": readme,
        "tests/__init__.py": "",
        "tests/conftest.py": conftest,
        f"tests/test_{module}_unit.py": tests,
        "icon.png": placeholder_icon(),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".openapi-stage-", dir=output.parent))
    try:
        for filename, content in files.items():
            destination = stage / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                destination.write_bytes(content)
            else:
                destination.write_text(content, encoding="utf-8", newline="\n")
        stage.rename(output)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return config
