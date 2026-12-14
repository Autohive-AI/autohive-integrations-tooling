"""Validate a bounded OpenAPI subset and emit reviewable Python source."""

import builtins
import copy
import json
import keyword
import math
import pprint
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from jsonschema import Draft7Validator

from hiveup import __version__

from . import custom
from . import runtime as runtime_support
from .errors import GenerationError, require
from .iteration import iteration_scope
from .schemas import aggregate_schema, file_schema, schema, schema_child, schema_types, transformed_string_schema
from .runtime import WorkflowError, arguments, checked_url, condition_matches, path_parts, resolve
from .provenance import GENERATOR_VERSION, MANIFEST, snapshot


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


class Document(dict):
    """A parsed document with its local reference base."""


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
    result = Document(document)
    result.source_path = Path(path).resolve()
    result.reference_root = result.source_path.parent
    return result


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
LITERAL_ANNOTATIONS = {"example", "default", "enum", "const", "value"}


def dereference(value, root, stack=(), *, named_map=False):
    if isinstance(value, list):
        return [dereference(item, root, stack) for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" in value and not named_map:
        require(len(value) == 1, "$ref siblings are not supported. Use allOf for sibling constraints.")
        ref = value["$ref"]
        require(isinstance(ref, str) and "#" in ref, "Only local file references with a #/ pointer are supported.")
        filename, pointer = ref.split("#", 1)
        require(pointer.startswith("/"), "References need a #/ JSON pointer.")
        if filename:
            require(
                not urlsplit(filename).scheme and not Path(filename).is_absolute(),
                "Only local relative file references are supported.",
            )
            require(hasattr(root, "source_path"), "Local file references require a document loaded from a file.")
            target_path = (root.source_path.parent / filename).resolve()
            require(
                target_path.is_relative_to(root.reference_root),
                "Local references must stay within the source directory.",
            )
            referenced = load_document(target_path)
            referenced.reference_root = root.reference_root
            root = referenced
        identity = (str(getattr(root, "source_path", "")), pointer)
        require(identity not in stack, f"Recursive reference is not supported: {ref}")
        target = root
        try:
            for part in pointer[1:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
        except (KeyError, TypeError):
            raise GenerationError(f"Unresolved reference: {ref}") from None
        return dereference(target, root, (*stack, identity))
    result = {}
    for key, item in value.items():
        if not named_map and key in LITERAL_ANNOTATIONS:
            result[key] = copy.deepcopy(item)
        else:
            result[key] = dereference(
                item, root, stack, named_map=not named_map and key in NAMED_MAPS and isinstance(item, dict)
            )
    return result


def identifier(value):
    require(isinstance(value, str) and value, "Identifiers must be nonempty strings.")
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    value = re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()
    require(value.isidentifier() and not keyword.iskeyword(value), f"Invalid Python identifier: {value}")
    return value


def base_url(servers, variables=None):
    require(isinstance(servers, list) and len(servers) == 1, "Declare exactly one server URL.")
    server = servers[0]
    require(isinstance(server, dict) and isinstance(server.get("url"), str), "Each server must declare a URL string.")
    url = server.get("url", "")
    definitions = server.get("variables", {})
    require(isinstance(definitions, dict), "Server variables must be an object.")
    dynamic = {}
    for variable in re.findall(r"\{([^}]+)\}", url):
        definition = definitions.get(variable, {})
        require(isinstance(definition, dict) and "default" in definition, "Server variables need a default.")
        selection = (variables or {}).get(variable, definition["default"])
        if isinstance(selection, dict):
            keys(selection, {"input"}, "server variable")
            require(
                isinstance(selection.get("input"), str) and selection["input"].isidentifier(),
                "Server inputs need an input name.",
            )
            allowed = definition.get("enum")
            require(isinstance(allowed, list) and allowed, "Dynamic server variables need an OpenAPI enum.")
            dynamic[variable] = {"input": selection["input"], "enum": allowed}
            selection = definition["default"]
        require(
            isinstance(selection, str) and re.fullmatch(r"[A-Za-z0-9._-]+", selection),
            "Server values must be safe URL components.",
        )
        require(not definition.get("enum") or selection in definition["enum"], "Server value is outside its enum.")
        if variable in dynamic:
            require(
                all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]+", v) for v in dynamic[variable]["enum"]),
                "Dynamic server enums must contain safe URL labels.",
            )
        url = url.replace("{" + variable + "}", selection)
    parsed = urlsplit(url)
    require(
        parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password,
        "The server must be an absolute HTTPS URL without credentials.",
    )
    require(
        not parsed.query and not parsed.fragment and "{" not in url,
        "Server query, fragment, or variables are unsupported.",
    )
    if dynamic:
        return {
            "template": server["url"].rstrip("/"),
            "variables": dynamic,
            "fixed": {
                key: (variables or {}).get(key, val["default"])
                for key, val in definitions.items()
                if key not in dynamic
            },
        }
    return url.rstrip("/")


def authentication(operation, spec):
    security = operation.get("security", spec.get("security", []))
    if security == []:
        return None
    require(
        isinstance(security, list) and len(security) == 1 and isinstance(security[0], dict) and security[0],
        "Only one required security scheme is supported; alternatives and combinations are unsupported.",
    )
    environment = spec.get("environment_credentials", {})
    if set(security[0]) & set(environment):
        require(set(security[0]) <= set(environment), "Cannot mix environment and other credentials in one operation.")
        bindings = []
        for name, scopes in security[0].items():
            require(not scopes and isinstance(scopes, list), "Environment credentials cannot request OAuth scopes.")
            binding = security_binding(name, scopes, spec)
            require(
                binding["in"] == "header" or len(security[0]) == 1,
                "Combined environment credentials require header schemes.",
            )
            if binding["in"] == "header":
                require(
                    re.fullmatch(r"[A-Za-z0-9_-]+", binding["name"])
                    and binding["name"].lower()
                    not in {
                        "host",
                        "content-type",
                        "content-length",
                        "cookie",
                        "transfer-encoding",
                        "connection",
                        "proxy-authorization",
                        "upgrade",
                        "trailer",
                        "te",
                    },
                    "Invalid environment credential header.",
                )
            require(
                all(item["name"].lower() != binding["name"].lower() for item in bindings),
                "Environment credential headers must be distinct.",
            )
            bindings.append({**binding, "env": environment[name], "scheme": name})
        return {"environment": bindings, "name": bindings[0]["name"], "in": bindings[0]["in"]}
    require(len(security[0]) == 1, "Only one required security scheme is supported.")
    return security_binding(*next(iter(security[0].items())), spec)


def security_binding(name, scopes, spec):
    require(
        isinstance(scopes, list) and all(isinstance(scope, str) for scope in scopes), "OAuth scopes must be strings."
    )
    definitions = spec.get("components", {}).get("securitySchemes", {})
    require(name in definitions, f"Unknown security scheme: {name}")
    definition = dereference(definitions[name], spec.get("document", spec))
    require(isinstance(definition, dict), "Security scheme definitions must be objects.")
    if definition.get("type") == "oauth2":
        require(
            name not in spec.get("environment_credentials", {}), "Environment credentials require bearer or API keys."
        )
        platform = spec.get("platform_auth")
        require(platform is not None, "OAuth operations require explicit platform auth metadata.")
        require(set(scopes) <= set(platform["scopes"]), "Platform auth metadata is missing required OAuth scopes.")
        return {"field": "access_token", "in": "header", "name": "Authorization", "prefix": "Bearer "}
    require(scopes == [], "Only OAuth2 security schemes can declare scopes.")
    if definition.get("type") == "http" and definition.get("scheme", "").lower() == "bearer":
        return {"field": "access_token", "in": "header", "name": "Authorization", "prefix": "Bearer "}
    require(
        definition.get("type") == "apiKey" and definition.get("in") in {"header", "query"},
        "Only HTTP bearer and header/query API keys are supported.",
    )
    require(isinstance(definition.get("name"), str) and definition["name"], "API keys need a parameter name.")
    return {"field": "api_key", "in": definition["in"], "name": definition["name"], "prefix": ""}


def media_content(content, location, direction):
    require(
        isinstance(content, dict) and len(content) == 1,
        f"{location} must declare exactly one content type.",
    )
    content_type, media = next(iter(content.items()))
    require(isinstance(media, dict), "Media definitions must be objects.")
    require(
        isinstance(content_type, str) and re.fullmatch(r"[\w.+-]+/[\w.+-]+", content_type),
        "Invalid media content type.",
    )
    require(
        content_type in {"application/json", "application/x-www-form-urlencoded", "multipart/form-data"}
        or isinstance(media.get("schema"), dict)
        and media["schema"].get("format") == "binary",
        "Unsupported content type or binary schema.",
    )
    require(
        direction == "request" or content_type not in {"application/x-www-form-urlencoded", "multipart/form-data"},
        "Form responses are unsupported.",
    )
    require(not media.get("encoding"), "Custom body encoding is not supported.")
    result = schema(media.get("schema", {}), direction)
    if "example" in media:
        result["example"] = runtime_support.project_fields(media["example"], result)
    if content_type in {"application/x-www-form-urlencoded", "multipart/form-data"}:
        require(result.get("type") == "object", "Form bodies need an object schema.")
        for prop in result.get("properties", {}).values():
            require(
                prop.get("x-hiveup-file")
                and content_type == "multipart/form-data"
                or prop.get("type") in ("string", "integer", "number", "boolean")
                or prop.get("type") == "array"
                and prop.get("items", {}).get("type") in ("string", "integer", "number", "boolean"),
                "Form fields must be scalars, scalar arrays, or multipart files.",
            )
    binary = bool(result.get("x-hiveup-file"))
    if binary:
        result = file_schema(content_type)
    return {"schema": result, "content_type": content_type, "binary": binary}


def operation_model(spec, path, item, method, operation):
    require(method != "trace", "TRACE operations are not supported.")
    require(not operation.get("callbacks"), "Callbacks are not supported.")
    require(not operation.get("deprecated"), "Deprecated operations must be excluded.")
    url = base_url(operation.get("servers", item.get("servers", spec.get("servers", []))), spec.get("server_variables"))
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
        require(
            isinstance(location, str) and location in {"path", "query", "header"},
            "Cookie parameters are not supported.",
        )
        require(
            isinstance(name, str) and name,
            "Parameter names must be nonempty.",
        )
        require(
            not parameter.get("allowReserved") and not parameter.get("allowEmptyValue"),
            "Special parameter encoding is unsupported.",
        )
        default_style = "form" if location == "query" else "simple"
        style = parameter.get("style", default_style)
        require(isinstance(style, str), "Parameter style must be a string.")
        converted = schema(parameter.get("schema", {}), "request")
        require(
            converted["type"] in ("string", "integer", "number", "boolean")
            or location == "query"
            and converted["type"] in ("array", "object"),
            "Only scalar path/header parameters and scalar/array/object query parameters are supported.",
        )
        require(
            style == default_style
            or location == "query"
            and style in {"spaceDelimited", "pipeDelimited", "deepObject"},
            "Custom parameter styles are unsupported.",
        )
        explode = parameter.get("explode", style == "form")
        require(type(explode) is bool, "Parameter explode must be a boolean.")
        if converted["type"] == "array":
            require(
                converted["items"].get("type") in ("string", "integer", "number", "boolean"),
                "Nested query arrays are unsupported.",
            )
            require(
                style in {"form", "spaceDelimited", "pipeDelimited"} and (style == "form" or not explode),
                "Unsupported array query encoding.",
            )
        elif converted["type"] == "object":
            require(style == "form" or style == "deepObject" and explode, "Unsupported object query encoding.")
            require(
                all(
                    p.get("type") in ("string", "integer", "number", "boolean")
                    for p in converted["properties"].values()
                )
                and converted.get("additionalProperties", True) is False,
                "Query objects must declare scalar properties and additionalProperties: false.",
            )
        else:
            require(style == default_style, "Scalar parameters need the default style.")
        required = parameter.get("required", False)
        require(isinstance(required, bool), "Parameter required must be a boolean.")
        require(location != "path" or required, "Path parameters must be required.")
        if "example" in parameter:
            converted["example"] = runtime_support.project_fields(parameter["example"], converted)
        parameters[(location, name)] = {
            "name": name,
            "in": location,
            "required": required,
            "schema": converted,
            "style": style,
            "explode": explode,
        }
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
            not auth
            or all(
                (location, name.lower()) != (binding["in"], binding["name"].lower())
                for binding in auth.get("environment", [auth])
            ),
            "Auth parameters must use securitySchemes.",
        )
    body = None
    if "requestBody" in operation:
        request_body = operation["requestBody"]
        require(isinstance(request_body, dict), "Request body definitions must be objects.")
        require(isinstance(request_body.get("required", False), bool), "Request body required must be a boolean.")
        body = {
            "required": request_body.get("required", False),
            **media_content(request_body.get("content"), "Request body", "request"),
        }
    responses = {}
    response_media = {}
    response_headers = []
    require(isinstance(operation.get("responses"), dict), "Operation responses must be an object.")
    for status, response in operation.get("responses", {}).items():
        status = str(status)
        if re.fullmatch(r"2\d\d", status):
            require(isinstance(response, dict), "Response definitions must be objects.")
            require(
                not response.get("links"),
                "Response links need explicit workflow mappings; remove links from the selected spec.",
            )
            media = (
                media_content(response["content"], "Response", "response")
                if "content" in response
                else {"schema": {"type": "null"}, "content_type": None, "binary": False}
            )
            declared = response.get("headers", {})
            require(isinstance(declared, dict), "Response headers must be an object.")
            for header, definition in declared.items():
                if isinstance(definition, dict) and isinstance(definition.get("schema"), dict):
                    model = definition["schema"]
                    if model.get("type") == "string":
                        response_headers.append(header.lower())
            responses[status] = media["schema"]
            response_media[status] = {key: media[key] for key in ("content_type", "binary")}
        elif status.upper() == "2XX":
            raise GenerationError("Wildcard success statuses are not supported.")
    require(responses, "Operations must declare at least one exact successful response status.")
    require(
        len({media["binary"] for media in response_media.values()}) == 1,
        "An operation cannot mix binary and JSON success responses.",
    )
    return {
        "base_url": url,
        "path": path,
        "method": method.upper(),
        "parameters": list(parameters.values()),
        "auth": auth,
        "body": body,
        "responses": responses,
        "response_media": response_media,
        "response_headers": response_headers,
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
    if all(option == options[0] for option in options):
        return options[0]
    kinds = sorted(set().union(*(schema_types(option) for option in options)))
    return {"anyOf": options, "type": kinds[0] if len(kinds) == 1 else kinds}


def referenced_schema(binding, inputs, steps, *, allow_optional=False):
    keys(binding, {"from", "value", "object", "select", "optional", "default", "transform"}, "binding")
    require(
        not ({"default", "transform"} & binding.keys()) or "from" in binding,
        "Defaults and transforms require a from binding.",
    )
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
    parts = path_parts(binding["from"])
    require(len(parts) >= 2 and parts[0] in {"inputs", "steps"}, "References must start with inputs. or steps.")
    current = inputs if parts[0] == "inputs" else object_schema(steps)
    for part in parts[1:]:
        child = schema_child(current, part, allow_missing="default" in binding)
        require(child is not None, f"Unknown or forward reference: {binding['from']}")
        current = child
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
    if "default" in binding:
        require(Draft7Validator(current).is_valid(binding["default"]), "Binding default does not match its schema.")
    if "transform" in binding:
        require(
            isinstance(binding["transform"], str)
            and binding["transform"] in runtime_support.STRING_TRANSFORMS
            and current.get("type") == "string",
            "Transforms support trim, lowercase, or uppercase on strings only.",
        )
        return transformed_string_schema(current, binding["transform"])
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
        require(Draft7Validator(target).is_valid(binding["value"]), "Literal binding does not match the API schema.")
    else:
        source_types = schema_types(source)
        target_types = schema_types(target)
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
            validate_binding(values, operation["body"]["schema"], inputs, steps, allow_optional=True)
            if "optional" in values:
                require(
                    values["optional"] is True
                    and not operation["body"]["required"]
                    and values.get("from", "").startswith("inputs.")
                    and len(path_parts(values["from"])) == 2,
                    "optional body needs a direct optional input and an optional API body.",
                )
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
                    and len(path_parts(binding["from"])) == 2,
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
        escaped_name = name.replace("\\", "\\\\").replace(".", "\\.")
        binding = {"from": f"inputs.{escaped_name}"}
        if not parameter["required"]:
            binding["optional"] = True
        bindings.setdefault(parameter["in"], {})[name] = binding
    if operation["body"]:
        properties["body"] = operation["body"]["schema"]
        bindings["body"] = {"from": "inputs.body"}
        if operation["body"]["required"]:
            required.append("body")
        else:
            bindings["body"]["optional"] = True
    if isinstance(operation["base_url"], dict):
        for variable in operation["base_url"]["variables"].values():
            input_name = variable["input"]
            require(input_name not in properties, "Server input collides with an API input.")
            properties[input_name] = {"type": "string", "enum": variable["enum"]}
            required.append(input_name)
    return {
        "description": description,
        "input_schema": object_schema(properties, required),
        "steps": [{"id": "call", "operation": operation_id, "arguments": bindings}],
        "outputs": {"result": {"from": "steps.call.body"}},
    }


def numeric_sample(model, kind):
    """Pick a valid integer or an interior number for a narrow interval."""
    lower = max(model.get("minimum", -math.inf), model.get("exclusiveMinimum", -math.inf))
    upper = min(model.get("maximum", math.inf), model.get("exclusiveMaximum", math.inf))
    candidates = [1, 0]
    if lower != -math.inf:
        candidates.extend([math.ceil(lower), math.floor(lower) + 1])
    if upper != math.inf:
        candidates.extend([math.floor(upper), math.ceil(upper) - 1])
    if kind == "number" and lower != -math.inf and upper != math.inf:
        candidates.extend([lower, upper, lower / 2 + upper / 2])
    if "multipleOf" in model:
        step = model["multipleOf"]
        if kind == "integer":
            step = Fraction(str(step)).numerator
        candidates.extend([step, -step])
        if lower != -math.inf:
            start = math.ceil(lower / step)
            candidates.extend([start * step, (start + 1) * step])
        if upper != math.inf:
            end = math.floor(upper / step)
            candidates.extend([end * step, (end - 1) * step])
    validator = Draft7Validator(model)
    for candidate in candidates:
        if validator.is_valid(candidate):
            return candidate
    raise GenerationError("Cannot create a valid numeric test sample. Add a schema example.")


def _valid_request_sample(value, model):
    return Draft7Validator(model).is_valid(runtime_support.project_fields(value, model))


def sample(value):
    for composition in ("oneOf", "anyOf", "allOf"):
        if composition not in value or "example" in value or "default" in value or "enum" in value:
            continue
        candidates = []
        for branch in value[composition]:
            try:
                candidates.append(sample(branch))
            except GenerationError:
                pass
        if composition == "allOf" and candidates and all(isinstance(candidate, dict) for candidate in candidates):
            candidates.insert(0, {key: item for candidate in candidates for key, item in candidate.items()})
        for candidate in candidates:
            if Draft7Validator(value).is_valid(candidate):
                return candidate
        raise GenerationError("Cannot create a valid composite test sample. Add a schema example.")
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
            count = 0 if value.get("maxItems") == 0 else max(1, value.get("minItems", 0))
            result = [sample(value["items"]) for _ in range(count)]
        elif kind == "string":
            result = "example" + "x" * max(0, value.get("minLength", 0) - 7)
            result = result[: value.get("maxLength", len(result))]
        elif kind in {"integer", "number"}:
            result = numeric_sample(value, kind)
        elif kind == "boolean":
            result = True
        else:
            result = None
    require(Draft7Validator(value).is_valid(result), "Cannot create a valid test sample. Add a schema example.")
    return result


def literal(value):
    return pprint.pformat(value, width=100, sort_dicts=True)


def set_sample_field(body, path, value):
    """Build missing optional containers only for fields needed by a sample."""
    try:
        parent, key = runtime_support.field_parent(body, path, create=True)
    except WorkflowError:
        raise GenerationError(f"Supply an example containing the parent of {path}.") from None
    parent[key] = value
    return parent, key


def output_references(bindings):
    """Yield each output leaf and the step that makes it available."""
    for binding in bindings.values():
        if "object" in binding:
            yield from output_references(binding["object"])
        elif "from" in binding:
            parts = path_parts(binding["from"])
            yield (parts[1] if parts[0] == "steps" else None), binding


def render(config, actions, operations, module, custom_configs, records, environment):
    runtime = Path(__file__).with_name("runtime.py").read_text(encoding="utf-8")
    header = f"# Generated by HiveUp OpenAPI generator {GENERATOR_VERSION} (HiveUp {__version__}).\n"
    sdk_names = "ActionError, ActionHandler, ActionResult, Integration" if actions else "ActionHandler, Integration"
    source = header + (
        '"""Generated by HiveUp. Edit the source spec/workflow and regenerate."""\n\n'
        "from pathlib import Path\n\n"
        f"from autohive_integrations_sdk import {sdk_names}\n\n"
    )
    # Embed helpers in the entry point so imports cannot collide across integrations.
    source += (
        "# hiveup:begin runtime\n"
        + runtime.replace(
            '"""Helpers copied into generated integrations. No generator dependency is required."""\n\n', ""
        )
        + "# hiveup:end runtime\n"
    )
    source += f'\n\n{module} = Integration.load(Path(__file__).with_name("config.json"))\n'
    source += f"\n# hiveup:begin operations\nOPERATIONS = {literal(operations)}\n# hiveup:end operations\n"
    if custom_configs:
        source += custom.LOADER
        for name, model in custom_configs.items():
            source += custom.registration(module, name, records[name]["handler"], model)
    test_cases = []
    empty_cases = []
    for index, (name, action) in enumerate(actions.items()):
        source += f"\n\n# hiveup:begin action {name}\n@{module}.action({name!r})\n"
        source += f"class GeneratedAction{index}(ActionHandler):\n"
        source += "    async def execute(self, inputs, context):\n        action_inputs = {}\n"
        for field in config["actions"][name]["input_schema"]["properties"]:
            source += f"        if {field!r} in inputs:\n            action_inputs[{field!r}] = inputs[{field!r}]\n"
        source += "        steps = {}\n        try:\n"
        # Fail before the next request even if other leaves depend on later steps.
        pending = {}
        for origin, binding in output_references(action["outputs"]):
            pending.setdefault(origin, []).append(binding)
        previous = None
        for step in action["steps"]:
            for binding in pending.get(previous, []):
                source += f"            resolve({literal(binding)}, action_inputs, steps)\n"
            previous = step["id"]
            url_arg = (
                f"'url': resolve({literal({'from': step['url']['from']})}, action_inputs, steps), "
                if "url" in step
                else ""
            )
            call = (
                f"            steps[{step['id']!r}] = await execute_step(\n"
                f"                context, OPERATIONS[{step['operation']!r}],\n"
                f"                {{**arguments({literal(step['arguments'])}, action_inputs, steps),\n"
                f"                 {url_arg}'server': action_inputs}},\n"
                f"                {literal(step)},\n            )\n"
            )
            if "foreach" in step:
                call = (
                    f"            steps[{step['id']!r}] = await execute_foreach(\n"
                    f"                context, OPERATIONS[{step['operation']!r}],\n"
                    f"                action_inputs, steps, {literal(step)},\n"
                    "            )\n"
                )
            policy = step.get("on_http_error", {})
            if policy:
                source += "            try:\n" + "\n".join("    " + line for line in call.splitlines()) + "\n"
                source += "            except HTTPError as exc:\n"
                for status, rule in policy.items():
                    source += f"                if exc.status == {int(status)}:\n"
                    if "return" in rule:
                        source += f"                    return ActionResult(data={literal(rule['return'])})\n"
                    else:
                        source += "                    return ActionError(message=mapped_error(\n"
                        source += f"                        exc, {literal(rule['error'])}, context,\n"
                        source += f"                        OPERATIONS[{step['operation']!r}]['auth']))\n"
                source += "                raise\n"
            else:
                source += call
            if "when" in step:
                # Guard the complete call/error-policy block, not just the request.
                block_start = source.rfind("            try:\n") if policy else source.rfind(call)
                block = source[block_start:]
                source = (
                    source[:block_start]
                    + f"            if condition_matches({literal(step['when'])}, action_inputs, steps):\n"
                )
                source += "\n".join("    " + line for line in block.splitlines()) + "\n"
                source += f"            else:\n                steps[{step['id']!r}] = {{'body': None}}\n"
        source += f"            output_bindings = {literal(action['outputs'])}\n"
        source += (
            "            return ActionResult(data={name: resolve(binding, action_inputs, steps)\n"
            "                                      for name, binding in output_bindings.items()})\n"
            "        except WorkflowError as exc:\n            return ActionError(message=str(exc))\n"
            "        except HTTPError as exc:\n            return ActionError(\n"
            '                message=f"An API request failed (HTTP {exc.status}).'
            + (
                " Earlier calls may have completed."
                if any("foreach" in s for s in action["steps"])
                else " Earlier steps may have completed."
                if len(action["steps"]) > 1
                else ""
            )
            + '")\n'
        )
        source += f"# hiveup:end action {name}\n"
        input_schema = config["actions"][name]["input_schema"]
        inputs = sample(input_schema)
        url_samples = {
            step["url"]["from"]: step["url"]["allowed_prefixes"][0] for step in action["steps"] if "url" in step
        }
        for ref, example in url_samples.items():
            parts = path_parts(ref)
            if parts[0] == "inputs" and len(parts) == 2 and inputs.get(parts[1]) == "example":
                inputs[parts[1]] = example
        require(Draft7Validator(input_schema).is_valid(inputs), "Supply a valid URL example in the input schema.")
        step_samples, responses = {}, []
        for step in action["steps"]:
            operation = operations[step["operation"]]
            if not condition_matches(step.get("when"), inputs, step_samples):
                step_samples[step["id"]] = {"body": None}
                continue
            for status, rule in step.get("on_http_error", {}).items():
                if "return" not in rule:
                    continue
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
                if "url" in step:
                    checked_url(resolve(step["url"], inputs, step_samples), step["url"]["allowed_prefixes"])
                scopes = (
                    runtime_support.iteration_scopes(step, inputs, step_samples)
                    if "foreach" in step
                    else [step_samples]
                )
                requests = [arguments(step["arguments"], inputs, scope) for scope in scopes]
            except WorkflowError as exc:
                raise GenerationError(f"Test samples for {name} cannot resolve arguments: {exc}") from None
            for values in requests:
                for parameter in operation["parameters"]:
                    group = values.get(parameter["in"], {})
                    if parameter["name"] in group:
                        require(
                            _valid_request_sample(group[parameter["name"]], parameter["schema"]),
                            f"Test sample for {name} does not match a request parameter. Add schema examples.",
                        )
                if "body" in values:
                    require(
                        _valid_request_sample(values["body"], operation["body"]["schema"]),
                        f"Test sample for {name} does not match the request body. Add schema examples.",
                    )
            status = min(operation["responses"])
            body = copy.deepcopy(sample(operation["responses"][status]))
            if "poll" in step:
                set_sample_field(body, step["poll"]["status"], step["poll"]["complete"][0])
            if "pagination" in step:
                pagination = step["pagination"]
                if pagination["mode"] == "page" or runtime_support.field(body, pagination["items"]) is None:
                    set_sample_field(body, pagination["items"], [])
                if pagination["mode"] != "page" and runtime_support.field(body, pagination["next"]) is not None:
                    next_schema = response_field(operation, pagination["next"])
                    terminal = None if Draft7Validator(next_schema).is_valid(None) else ""
                    parent, key = set_sample_field(body, pagination["next"], terminal)
                    if not Draft7Validator(operation["responses"][status]).is_valid(body):
                        del parent[key]
            require(
                Draft7Validator(operation["responses"][status]).is_valid(body),
                "Cannot create a valid terminal workflow sample. Add a compatible response example.",
            )
            step_samples[step["id"]] = {"body": body}
            if step.get("poll", {}).get("on_limit") == "return_pending":
                step_samples[step["id"]]["pending"] = False
            response_data = b"example" if operation["response_media"][status]["binary"] else body
            if "foreach" in step:
                step_samples[step["id"]]["body"] = [body for _ in scopes]
            headers = {
                key: url_samples.get(f"steps.{step['id']}.headers.{key}", "example")
                for key in step.get("response_headers", [])
            }
            if headers:
                step_samples[step["id"]]["headers"] = headers
            responses.extend({"status": int(status), "data": response_data, "headers": headers} for _ in scopes)
        try:
            output = {key: resolve(binding, inputs, step_samples) for key, binding in action["outputs"].items()}
        except WorkflowError as exc:
            raise GenerationError(f"Test samples for {name} cannot resolve outputs: {exc}") from None
        test_cases.append({"action": name, "inputs": inputs, "responses": responses, "expected": output})
    auth = config.get("auth")
    fields = auth.get("fields", {}).get("properties", {}) if auth else {}
    credentials = {key: "offline-test-value" for key in fields} if auth else {}
    if auth and auth["type"] == "platform":
        credentials = {"access_token": "offline-test-value"}
    envelope = (
        {"auth_type": "PlatformOauth2" if auth["type"] == "platform" else "Custom", "credentials": credentials}
        if auth
        else {}
    )
    fixture_auth = literal(envelope).replace(repr("offline-test-value"), "credential_value")
    environment_names = set(environment.values())
    tests = (
        '"""Generated contract tests. Add provider-specific request and live tests before release."""\n'
        "import pytest\nfrom autohive_integrations_sdk import FetchResponse, ResultType\n"
        f"from {module} import {module}\n\n"
        "pytestmark = [pytest.mark.unit, pytest.mark.asyncio]\n\n"
        f"CASES = {literal(test_cases)}\n\n"
        '@pytest.mark.parametrize("case", CASES, ids=lambda case: case["action"])\n'
        "async def test_success(case, mock_context):\n"
        "    mock_context.fetch.side_effect = [FetchResponse(**response)\n"
        '                                      for response in case["responses"]]\n'
        f'    result = await {module}.execute_action(case["action"], case["inputs"], mock_context)\n'
        "    assert result.type == ResultType.ACTION\n"
        '    assert result.result.data == case["expected"]\n'
        '    assert mock_context.fetch.await_count == len(case["responses"])\n\n'
        '@pytest.mark.parametrize("case", CASES, ids=lambda case: case["action"])\n'
        "async def test_stops_after_bad_response(case, mock_context):\n"
        '    if not case["responses"]:\n        pytest.skip("All steps skipped for this sample.")\n'
        "    mock_context.fetch.return_value = FetchResponse(status=503, headers={}, data={})\n"
        f'    result = await {module}.execute_action(case["action"], case["inputs"], mock_context)\n'
        "    assert result.type == ResultType.ACTION_ERROR\n"
        "    assert mock_context.fetch.await_count == 1\n"
    )
    if not test_cases:
        tests = (
            '"""Check the registration and contracts of custom actions."""\n'
            "import pytest\n"
            f"from {module} import {module}\n\n"
            "pytestmark = [pytest.mark.unit, pytest.mark.asyncio]\n"
        )
    if custom_configs:
        tests += custom.registration_tests(module, custom_configs)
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
            '        *[FetchResponse(**value) for value in case["responses"]],\n'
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
        f"import {module} as generated_module\n\n"
        "@pytest.fixture\ndef mock_context(monkeypatch):\n    context = MagicMock()\n    context.fetch = AsyncMock()\n"
        "    async def transport_mock(context, url, **kwargs):\n        return await context.fetch(url, **kwargs)\n"
        "    def block_network(*args, **kwargs):\n        pytest.fail('Unexpected network access in contract test')\n"
        "    monkeypatch.setattr(generated_module.aiohttp, 'ClientSession', block_network)\n"
        "    monkeypatch.setattr(generated_module, 'binary_fetch', transport_mock)\n"
        "    monkeypatch.setattr(generated_module, 'restricted_fetch', transport_mock)\n"
        + ('    credential_value = "offline-test-value"  # nosec B105 - offline test credential\n' if auth else "")
        + "".join(f"    monkeypatch.setenv({name!r}, 'offline-test-value')\n" for name in sorted(environment_names))
        + f"    context.auth = {fixture_auth}\n    return context\n"
    )
    if custom_configs:
        conftest += f"\n@pytest.fixture\ndef generated_integration():\n    return generated_module.{module}\n"
    return (
        format_python(source),
        *(
            format_python(header + f"# hiveup:begin {label}\n" + text + f"# hiveup:end {label}\n")
            for label, text in (("contract tests", tests), ("test fixtures", conftest))
        ),
    )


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


def response_field(operation, path):
    require(isinstance(path, str) and path and all(path_parts(path)), "Response field paths must be nonempty strings.")
    current = success_schema(operation)
    for part in path_parts(path):
        current = schema_child(current, part)
        require(current is not None, f"Unknown response field: {path}")
    return current


def validate_prefixes(rule):
    prefixes = rule.get("allowed_prefixes")
    require(isinstance(prefixes, list) and prefixes, "URL rules need nonempty allowed_prefixes.")
    for prefix in prefixes:
        try:
            parsed = checked_url(prefix)
        except WorkflowError as exc:
            raise GenerationError(str(exc)) from None
        require(
            "?" not in prefix and "*" not in prefix and parsed.path.strip("/"),
            "URL prefixes need a specific path and no query or wildcard.",
        )


def validate_step_options(step, operation, inputs, steps):
    if "response_headers" in step:
        names = step["response_headers"]
        require(isinstance(names, list) and names, "response_headers must be a nonempty list.")
        require("foreach" not in step, "foreach does not expose response headers.")
        for name in names:
            require(
                isinstance(name, str)
                and re.fullmatch(r"[a-zA-Z0-9_-]+", name)
                and name.lower() in operation["response_headers"]
                and name.lower() not in {"cookie", "set-cookie", "authorization", "proxy-authorization"},
                "Response headers must name declared, non-sensitive string headers.",
            )
    if "url" in step:
        rule = step["url"]
        keys(rule, {"from", "allowed_prefixes"}, "url")
        validate_prefixes(rule)
        source = referenced_schema({"from": rule.get("from")}, inputs, steps)
        require(source.get("type") == "string", "Dynamic URL sources must be strings.")
        require("foreach" not in step, "foreach does not accept a dynamic URL.")
        require(
            isinstance(step["arguments"], dict) and not ({"path", "query"} & step["arguments"].keys()),
            "Dynamic URLs replace path and query arguments.",
        )
        require(
            "pagination" not in step
            or isinstance(step["pagination"], dict)
            and step["pagination"].get("mode") == "url",
            "Dynamic URLs require URL pagination.",
        )
    if "redirects" in step:
        rule = step["redirects"]
        keys(rule, {"allowed_prefixes", "max_hops"}, "redirects")
        validate_prefixes(rule)
        hops = rule.setdefault("max_hops", 3)
        require(type(hops) is int and 1 <= hops <= 5, "Redirect max_hops must be between 1 and 5.")
        require(
            operation["method"] == "GET"
            and not operation["body"]
            and all(media["binary"] for media in operation["response_media"].values()),
            "Redirects require binary GET downloads without a request body.",
        )
    if "url" in step or isinstance(step.get("pagination"), dict) and step["pagination"].get("mode") == "url":
        require(
            operation["method"] == "GET" and not operation["body"], "Dynamic URLs require GET without a request body."
        )
        require(
            not operation["auth"] or operation["auth"]["in"] != "query",
            "Dynamic URLs do not allow query authentication.",
        )

    require(not ("pagination" in step and "poll" in step), "A step cannot combine pagination and polling.")
    if "pagination" in step:
        rule = step["pagination"]
        keys(rule, {"mode", "items", "parameter", "next", "max_pages", "max_items", "start"}, "pagination")
        require(
            isinstance(rule.get("mode"), str) and rule["mode"] in {"cursor", "page", "url"},
            "Pagination mode must be cursor, page or url.",
        )
        require(operation["method"] == "GET", "Pagination supports GET operations only.")
        require(
            response_field(operation, rule.get("items")).get("type") == "array", "Pagination items must be an array."
        )
        parameter = next(
            (p for p in operation["parameters"] if p["in"] == "query" and p["name"] == rule.get("parameter")), None
        )
        if rule["mode"] == "url":
            require("parameter" not in rule, "URL pagination does not accept a parameter.")
        else:
            require(parameter is not None, "Pagination parameter must name a query parameter.")
        require(
            rule.get("parameter") not in step.get("arguments", {}).get("query", {}),
            "Pagination owns its query parameter.",
        )
        for field, limit, default in (("max_pages", 100, 10), ("max_items", 10000, 1000)):
            rule.setdefault(field, default)
            require(type(rule[field]) is int and 1 <= rule[field] <= limit, f"Pagination {field} exceeds its limit.")
        if rule["mode"] != "page":
            if rule["mode"] == "cursor":
                require(
                    parameter["schema"].get("type") == "string" and not parameter["required"],
                    "Cursor parameters must be optional strings.",
                )
            require(
                schema_types(response_field(operation, rule.get("next"))) <= {"string", "null"},
                "Next cursors must be strings or null.",
            )
            require("start" not in rule, "Cursor and URL pagination do not accept start.")
        else:
            require(parameter["schema"].get("type") == "integer", "Page parameters must be integers.")
            require("next" not in rule, "Page pagination stops on an empty items array.")
            rule.setdefault("start", 1)
            require(type(rule["start"]) is int and rule["start"] >= 0, "Page start must be a nonnegative integer.")
    if "poll" in step:
        rule = step["poll"]
        keys(rule, {"status", "complete", "failed", "max_attempts", "interval", "timeout", "on_limit"}, "poll")
        require(rule.get("on_limit", "error") in ("error", "return_pending"), "Invalid poll on_limit policy.")
        require(operation["method"] == "GET", "Polling supports GET operations only.")
        status_schema = response_field(operation, rule.get("status"))
        require(status_schema.get("type") in ("string", "integer", "boolean"), "Poll status must be scalar.")
        for field in ("complete", "failed"):
            values = rule.setdefault(field, [] if field == "failed" else None)
            require(
                isinstance(values, list)
                and (values or field == "failed")
                and all(Draft7Validator(status_schema).is_valid(v) for v in values),
                "Poll states must match the status schema; complete must be nonempty.",
            )
        require(
            not any(value in rule["failed"] for value in rule["complete"]), "Complete and failed poll states overlap."
        )
        for field, default, maximum in (("max_attempts", 10, 100), ("interval", 1, 60), ("timeout", 60, 600)):
            rule.setdefault(field, default)
            require(
                type(rule[field]) in (int, float) and 0 < rule[field] <= maximum, f"Poll {field} exceeds its limit."
            )
        require(type(rule["max_attempts"]) is int, "Poll max_attempts must be an integer.")
    if "when" in step:
        condition = step["when"]
        keys(condition, {"from", "exists", "equals"}, "when")
        require(("exists" in condition) != ("equals" in condition), "Conditions need exists or equals.")
        source = referenced_schema({"from": condition.get("from")}, inputs, steps)
        if "exists" in condition:
            require(type(condition["exists"]) is bool, "Condition exists must be a boolean.")
        else:
            require(Draft7Validator(source).is_valid(condition["equals"]), "Condition value does not match its source.")


def platform_auth(metadata):
    keys(metadata, {"type", "provider", "scopes", "use_pkce"}, "auth")
    require(
        metadata.get("type") == "platform"
        and isinstance(metadata.get("provider"), str)
        and metadata["provider"].strip(),
        "Auth metadata needs type: platform and a provider.",
    )
    require(
        isinstance(metadata.get("scopes"), list)
        and all(isinstance(scope, str) and scope for scope in metadata["scopes"]),
        "Auth scopes must be a list of nonempty strings.",
    )
    require(type(metadata.get("use_pkce", False)) is bool, "Auth use_pkce must be a boolean.")
    return metadata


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
        module not in {key.lower() for key in vars(runtime_support)}, "Integration name collides with a runtime helper."
    )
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
            "yarl",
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
        isinstance(spec.get("openapi"), str) and re.fullmatch(r"3\.[01]\.\d+", spec["openapi"]),
        "Supports OpenAPI 3.0.x and 3.1.x only.",
    )
    workflow = {} if workflow is None else workflow
    keys(
        workflow,
        {
            "actions",
            "description",
            "display_name",
            "version",
            "endpoint_filters",
            "auth",
            "server_variables",
            "environment_credentials",
        },
        "workflow",
    )
    if "auth" in workflow:
        platform_auth(workflow["auth"])
    environment = workflow.get("environment_credentials", {})
    require(isinstance(environment, dict), "environment_credentials must be a mapping.")
    for scheme, variable in environment.items():
        require(
            isinstance(scheme, str) and scheme in components.get("securitySchemes", {}),
            "Unknown environment credential scheme.",
        )
        require(
            isinstance(variable, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable),
            "Environment credentials must name environment variables.",
        )
    require(isinstance(workflow.get("server_variables", {}), dict), "server_variables must be an object.")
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
        for action_name in raw_actions:
            require(identifier(action_name) == action_name, "Workflow action names must use snake_case.")
    custom_configs, custom_files, records = custom.prepare_custom(workflow, module, load_document)
    # Keep security requirements even when Python replaces an unsupported operation.
    replacements = {}
    generated_ids = []
    for operation_id in automatic_ids:
        action_name = identifier(operation_id)
        if action_name in custom_configs:
            require(action_name not in replacements, f"Action name collision: {action_name}")
            replacements[action_name] = indexed[operation_id][3]
        else:
            generated_ids.append(operation_id)
    automatic_ids = generated_ids
    if "actions" in workflow:
        wanted = []
        for action_name, action in raw_actions.items():
            if action_name in custom_configs:
                continue
            if isinstance(action, dict) and "operation" in action:
                require(isinstance(action["operation"], str), "Single-call actions need an operationId.")
                wanted.append(action["operation"])
                continue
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
    require(wanted or custom_configs, "No operations selected.")
    operations = {}
    server_names = set()
    auth_spec = {
        "security": spec.get("security", []),
        "components": components,
        "document": spec,
        "platform_auth": workflow.get("auth"),
        "environment_credentials": environment,
        "server_variables": workflow.get("server_variables", {}),
    }
    custom_auths = []
    for action_name in custom_configs:
        scheme = raw_actions[action_name]["python"].get("security_scheme")
        if action_name in replacements:
            operation = replacements[action_name]
            security = operation.get("security", auth_spec["security"])
            if scheme is not None:
                require(
                    isinstance(security, list)
                    and len(security) == 1
                    and isinstance(security[0], dict)
                    and set(security[0]) == {scheme},
                    "Python security_scheme conflicts with the replaced operation.",
                )
        elif scheme is not None:
            security = [{scheme: []}]
        else:
            continue
        auth = authentication({"security": security}, auth_spec)
        if auth:
            custom_auths.append(auth)
    for operation_id in sorted(set(wanted)):
        require(operation_id in indexed, f"Unknown operationId: {operation_id}")
        path, item, method, operation = indexed[operation_id]
        # Resolve only selected operations; unused complex components do not block generation.
        merged = dereference(
            {"parameters": item.get("parameters", []), "servers": item.get("servers", spec.get("servers", []))}, spec
        )
        resolved = dereference(operation, spec)
        servers = resolved.get("servers", merged["servers"])
        if isinstance(servers, list):
            for server in servers:
                if isinstance(server, dict) and isinstance(server.get("variables", {}), dict):
                    server_names.update(server.get("variables", {}))
        operations[operation_id] = operation_model(auth_spec, path, merged, method, resolved)
    require(not (set(workflow.get("server_variables", {})) - server_names), "Unknown server_variables override.")
    explicit_actions = {key: value for key, value in (raw_actions or {}).items() if key not in custom_configs}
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
    for action_name, action in list(raw_actions.items()):
        if "operation" in action:
            keys(
                action,
                {
                    "operation",
                    "description",
                    "display_name",
                    "on_http_error",
                    "pagination",
                    "poll",
                    "redirects",
                    "response_headers",
                },
                "single-call action",
            )
            operation_id = action["operation"]
            description = (
                action.get("description") or indexed[operation_id][3].get("summary") or f"Call {operation_id}."
            )
            normalized = automatic_action(operation_id, operations[operation_id], description)
            for option in ("on_http_error", "pagination", "poll", "redirects", "response_headers"):
                if option in action:
                    normalized["steps"][0][option] = action[option]
            if "response_headers" in action:
                normalized["outputs"]["headers"] = {"from": "steps.call.headers"}
            if "display_name" in action:
                normalized["display_name"] = action["display_name"]
            if isinstance(action.get("poll"), dict) and action["poll"].get("on_limit") == "return_pending":
                normalized["outputs"]["pending"] = {"from": "steps.call.pending"}
            if "pagination" in action:
                parameter = action["pagination"].get("parameter") if isinstance(action["pagination"], dict) else None
                require(parameter is None or isinstance(parameter, str), "Pagination parameter must be a string.")
                normalized["steps"][0]["arguments"].get("query", {}).pop(parameter, None)
                normalized["input_schema"]["properties"].pop(parameter, None)
                normalized["input_schema"]["required"] = [
                    n for n in normalized["input_schema"]["required"] if n != parameter
                ]
            raw_actions[action_name] = normalized
            automatic_names.add(action_name)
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
    all_auths = custom_auths + [operation["auth"] for operation in operations.values() if operation["auth"]]
    used = {binding["scheme"] for auth in all_auths for binding in auth.get("environment", [])}
    require(used == set(environment), "Unused environment credential scheme.")
    auths = [auth for auth in all_auths if "environment" not in auth]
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
    if "auth" in workflow:
        require(
            (auths or custom_configs) and all(auth["field"] == "access_token" for auth in auths),
            "Platform auth requires bearer or OAuth2 operations.",
        )
        config["auth"] = {"type": "platform", **workflow["auth"]}
        config["supports_connected_account"] = True
    actions = {}
    for name_, raw in raw_actions.items():
        require(identifier(name_) == name_, "Workflow action names must use snake_case.")
        keys(raw, {"description", "display_name", "input_schema", "steps", "outputs"}, "action")
        require(isinstance(raw.get("description"), str) and raw["description"], "Each action needs a description.")
        display_name = raw.get("display_name", name_.replace("_", " ").title())
        require(
            isinstance(display_name, str) and display_name.strip(), "Action display_name must be a nonempty string."
        )
        # Automatic actions already have converted Draft7 schemas (including nullable type arrays).
        inputs = raw["input_schema"] if name_ in automatic_names else schema(raw.get("input_schema", {}))
        require(inputs.get("type") == "object", "Action inputs must be an object schema.")
        step_schemas = {}
        empty_schemas = []
        for step in raw["steps"]:
            keys(
                step,
                {
                    "id",
                    "operation",
                    "arguments",
                    "on_http_error",
                    "when",
                    "pagination",
                    "poll",
                    "foreach",
                    "url",
                    "redirects",
                    "response_headers",
                },
                "step",
            )
            step_id = step.get("id", "")
            require(
                identifier(step_id) == step_id and step_id not in step_schemas,
                "Step IDs must be unique snake_case identifiers.",
            )
            step.setdefault("arguments", {})
            require(isinstance(step["arguments"], dict), "Step arguments must be an object.")
            operation = operations[step["operation"]]
            if isinstance(operation["base_url"], dict):
                for server_variable in operation["base_url"]["variables"].values():
                    source = inputs.get("properties", {}).get(server_variable["input"], {})
                    require(
                        source.get("type") == "string"
                        and source.get("enum")
                        and set(source["enum"]) <= set(server_variable["enum"]),
                        "Dynamic server inputs must declare an enum within the server's allowed values.",
                    )
            scoped_steps = iteration_scope(step, inputs, step_schemas, referenced_schema)
            validate_step_options(step, operation, inputs, step_schemas)
            resumable = step.get("poll", {}).get("on_limit") == "return_pending"
            if resumable:
                require(
                    len(raw["steps"]) == 1 and "when" not in step and "on_http_error" not in step,
                    "Resumable polling requires one unconditional status step without HTTP mappings.",
                )
                require(
                    isinstance(raw.get("outputs"), dict)
                    and raw["outputs"].get("pending") == {"from": f"steps.{step_id}.pending"},
                    "Resumable polling requires a pending output bound to the step pending flag.",
                )
            policy = step.get("on_http_error", {})
            require(isinstance(policy, dict), "on_http_error must be an object.")
            for status, rule in policy.items():
                require(status in operation["error_statuses"], "Empty-result status must be declared by the operation.")
                keys(rule, {"return", "error"}, "on_http_error rule")
                require(("return" in rule) != ("error" in rule), "HTTP rules need return or error.")
                if "error" in rule:
                    error = rule["error"]
                    keys(error, {"message", "fields"}, "error mapping")
                    require(
                        isinstance(error.get("message"), str) and error["message"],
                        "Error mapping needs a fixed message.",
                    )
                    fields = error.get("fields", {})
                    require(
                        isinstance(fields, dict)
                        and all(
                            isinstance(k, str)
                            and k.isidentifier()
                            and isinstance(v, str)
                            and all(re.fullmatch(r"[A-Za-z0-9_@.-]+", part) for part in path_parts(v))
                            for k, v in fields.items()
                        ),
                        "Error fields must map labels to dotted paths.",
                    )
                    continue
                require("foreach" not in step, "foreach cannot return early on an HTTP error.")
                require(status in {"404", "410"}, "Empty-result rules support only HTTP 404 and 410.")
                data = rule.get("return")
                require(isinstance(data, dict) and data, "Empty-result return must be a nonempty literal object.")
                empty_schemas.append({"type": "object", "enum": [data]})
            validation_operation = copy.deepcopy(operation)
            if "url" in step:
                validation_operation["parameters"] = [p for p in operation["parameters"] if p["in"] == "header"]
            if "pagination" in step:
                for parameter in validation_operation["parameters"]:
                    if parameter["in"] == "query" and parameter["name"] == step["pagination"].get("parameter"):
                        parameter["required"] = False
            validate_arguments(step["arguments"], validation_operation, inputs, scoped_steps)
            result_schema = success_schema(operation)
            if "foreach" in step:
                result_schema = {"type": "array", "items": result_schema, "maxItems": step["foreach"]["max_items"]}
            if "pagination" in step:
                result_schema = aggregate_schema(
                    result_schema, path_parts(step["pagination"]["items"]), step["pagination"]["max_items"]
                )
            if "when" in step:
                result_schema = {
                    "type": sorted(schema_types(result_schema) | {"null"}),
                    "anyOf": [result_schema, {"type": "null"}],
                }
            step_schemas[step_id] = object_schema({"body": result_schema})
            if "response_headers" in step:
                header_model = object_schema({key: {"type": "string"} for key in step["response_headers"]}, [])
                header_model.pop("required")
                step_schemas[step_id]["properties"]["headers"] = header_model
            if resumable:
                step_schemas[step_id]["properties"]["pending"] = {"type": "boolean"}
                step_schemas[step_id]["required"].append("pending")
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
    config["actions"].update(custom_configs)
    source, tests, conftest = render(config, actions, operations, module, custom_configs, records, environment)
    compile(source, module + ".py", "exec")
    readme = (
        f"# {config['display_name']}\n\n{config['description']}\n\n"
        f"Generated with HiveUp {__version__}. Review before release.\n\n"
        "## Authentication\n\n"
        + (
            "Use the configured platform OAuth connection. Provider registration must already exist.\n\n"
            if config.get("auth", {}).get("type") == "platform"
            else f"Supply `{auths[0]['field']}` in the custom credentials form.\n\n"
            if auths
            else ""
            if environment
            else "No authentication is required.\n\n"
        )
        + (
            "Set these environment variables at runtime: "
            + ", ".join(f"`{var}`" for var in sorted(set(environment.values())))
            + ".\n\n"
            if environment
            else ""
        )
        + "## Actions\n\n"
        + "\n".join(f"- `{key}`: {value['description']}" for key, value in config["actions"].items())
        + "\n\nInput and output schemas are in `config.json`.\n\n"
        "## Verification\n\nInstall `requirements.txt`, `pytest`, and `pytest-asyncio`.\n"
        "Run `python -m pytest tests -m unit -o asyncio_mode=auto`.\n\n"
        "Tests use schema samples and mocked API responses. No live API behavior was verified.\n"
        "Add provider-specific request assertions and live tests before release. Replace the placeholder icon.\n\n"
        "## Generation history\n\n"
        f"Generated by HiveUp OpenAPI generator {GENERATOR_VERSION} (HiveUp {__version__}).\n"
        "Original section hashes are in `.hiveup-openapi.json`. After edits, run\n"
        "`hiveup annotate-openapi-changes .` to label changed files and Python sections.\n"
        "Use `--check` to require annotations without writing. Keep the original manifest.\n\n"
        "## Limits\n\nCalls run sequentially. A failure stops the action. Earlier calls are not undone.\n"
        "The generator adds no retries or transaction handling. "
        "Restricted requests bypass SDK retries. Review approved URLs and credential sources before release.\n"
        "Pagination and iteration have hard limits. Polling fails at its limit unless configured to return pending.\n"
        "The caller must store checkpoints and schedule further status checks.\n"
        "Files are inline base64 objects limited to 16 MiB. Binary downloads have a 30-second timeout.\n"
        "Only explicitly allowed binary redirects are followed. No streaming files, arbitrary scripting,\n"
        "GraphQL generation, provider SDK calls,\n"
        "direct database connections, or automatic OAuth provider registration are generated.\n"
    )
    files = {
        # The platform's System.Text.Json polymorphic reader requires auth.type first.
        "config.json": json.dumps(config, indent=2) + "\n",
        module + ".py": source,
        "requirements.txt": "autohive-integrations-sdk~=2.1.0\n",
        "requirements-dev.txt": "-r requirements.txt\npytest>=8\npytest-asyncio>=0.24\n",
        "__init__.py": "",
        "README.md": readme,
        "AGENTS.md": (
            "# Generated integration edits\n\n"
            "Keep the version header, named Python section markers, and `.hiveup-openapi.json`.\n"
            "After changing any generated file or adding Python files, run\n"
            "`hiveup annotate-openapi-changes .` from this directory.\n"
            "Run `hiveup annotate-openapi-changes . --check` before submitting changes.\n"
            "Do not reset the original hashes to hide changes. Review the generated mocked tests\n"
            "and add independent tests for changed behavior. Regenerate into a new directory.\n"
        ),
        "tests/__init__.py": "",
        "tests/conftest.py": conftest,
        f"tests/test_{module}_unit.py": tests,
        "icon.png": placeholder_icon(),
    }
    if custom_configs:
        files.update(custom_files)
        note = (
            "\n## Custom Python actions\n\n"
            "Use Python only when the generator cannot meet the action requirements. "
            "Edit the original recipe files and regenerate. Changes to output copies will be lost. "
            "Review the Python code before loading this integration or running tests.\n\n"
            + "".join(f"- `{name}` uses `custom_actions/{name}.py`.\n" for name in custom_configs)
        )
        files["README.md"] += note
        files["AGENTS.md"] += note
    # Keep the original bytes on disk. Track authored Python as text for edit annotations.
    provenance = snapshot(
        {path: data.decode("utf-8") if path in custom_files else data for path, data in files.items()}, __version__
    )
    if records:
        provenance["custom_actions"] = records
    provenance["entry_point"] = module + ".py"
    files[MANIFEST] = json.dumps(provenance, indent=2) + "\n"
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
