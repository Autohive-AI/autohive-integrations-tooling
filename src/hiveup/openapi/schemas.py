"""Convert a bounded OpenAPI 3.0/3.1 schema subset to Draft 7."""

import copy

from jsonschema import Draft7Validator, SchemaError

from .errors import GenerationError, require
from .runtime import STRING_TRANSFORMS, project_fields

FILE_LIMIT = 16 * 1024 * 1024


def file_schema(content_type="application/octet-stream"):
    return {
        "type": "object",
        "properties": {
            "name": {"type": "string", "example": "download.bin"},
            "contentType": {"type": "string", "example": content_type},
            "content": {"type": "string", "example": "ZXhhbXBsZQ==", "maxLength": 4 * ((FILE_LIMIT + 2) // 3)},
        },
        "required": ["name", "contentType", "content"],
        "additionalProperties": False,
        "x-hiveup-file": True,
    }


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
    "examples",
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
    "allOf",
    "oneOf",
    "anyOf",
    "const",
    "$schema",
    "$id",
}


def _branches(model):
    yield model
    for keyword in ("allOf", "anyOf", "oneOf"):
        for branch in model.get(keyword, []):
            yield from _branches(branch)


def _project_annotations(models):
    """Apply the same field exclusions to every schema at this instance path."""
    peers = [branch for model in models for branch in _branches(model)]
    hidden = {name for peer in peers for name in peer.get("x-hiveup-hidden", ())}
    view = {"allOf": models}
    children = {}
    for peer in peers:
        properties = peer.get("properties", {})
        for name in hidden:
            properties.pop(name, None)
        if hidden and "required" in peer:
            peer["required"] = [name for name in peer["required"] if name not in hidden]
            if not peer["required"]:
                peer.pop("required")
        for name, child in properties.items():
            children.setdefault(("properties", name), []).append(child)
        for key in ("items", "additionalProperties"):
            if isinstance(peer.get(key), dict):
                children.setdefault((key,), []).append(peer[key])
    for group in children.values():
        _project_annotations(group)
    for peer in peers:
        for key in ("example", "default"):
            if key in peer:
                peer[key] = project_fields(peer[key], view)
        if "enum" in peer and schema_types(peer) & {"object", "array"}:
            # Alternatives may differ only in fields hidden in this direction.
            projected = []
            for item in peer["enum"]:
                visible = project_fields(item, view)
                if not Draft7Validator({"enum": projected}).is_valid(visible):
                    projected.append(visible)
            peer["enum"] = projected


def schema(value, direction=None):
    result = _convert(value, direction)
    if direction:
        _project_annotations([result])
    return result


def _convert(value, direction):
    require(isinstance(value, dict), "schema must be an object.")
    require(not set(value) - SCHEMA_KEYS, f"Unsupported fields at schema: {sorted(set(value) - SCHEMA_KEYS)}")
    require("xml" not in value, "XML schema metadata is not supported.")
    require(
        value.get("$schema", "https://json-schema.org/draft/2020-12/schema")
        in {"https://json-schema.org/draft/2020-12/schema", "https://spec.openapis.org/oas/3.1/dialect/base"},
        "Unsupported JSON Schema dialect.",
    )
    result = copy.deepcopy(value)
    for annotation in ("deprecated", "externalDocs", "$schema", "$id"):
        result.pop(annotation, None)
    for annotation in ("readOnly", "writeOnly"):
        require(type(result.get(annotation, False)) is bool, f"Schema {annotation} must be a boolean.")
        result.pop(annotation, None)
    if value.get("format") == "binary":
        require(value.get("type") == "string", "Binary schemas must have type string.")
        return file_schema()
    nullable = result.pop("nullable", False)
    require(type(nullable) is bool, "Schema nullable must be a boolean.")
    if "examples" in result:
        examples = result.pop("examples")
        require(isinstance(examples, list), "Schema examples must be an array.")
        if examples:
            result.setdefault("example", examples[0])
    if "const" in result:
        const = result.pop("const")
        if "enum" in result:
            require(
                isinstance(result["enum"], list) and Draft7Validator({"enum": result["enum"]}).is_valid(const),
                "Schema const conflicts with enum.",
            )
        result["enum"] = [const]
    branches = []
    for composition in ("allOf", "oneOf", "anyOf"):
        if composition in result:
            require(isinstance(result[composition], list) and result[composition], "Composite schemas need branches.")
            result[composition] = [_convert(branch, direction) for branch in result[composition]]
            branches.extend(result[composition])
    kind = result.get("type")
    if kind is None and branches:
        kinds = set().union(*(schema_types(branch) for branch in branches))
        kind = sorted(kinds)[0] if len(kinds) == 1 else sorted(kinds)
        result["type"] = kind
    kinds = kind if isinstance(kind, list) else [kind]
    require(
        kinds
        and all(
            isinstance(k, str) and k in {"object", "array", "string", "integer", "number", "boolean", "null"}
            for k in kinds
        ),
        "Each schema needs a supported type.",
    )
    require(len(kinds) == len(set(kinds)), "Schema types must be unique.")
    if "object" in kinds:
        properties = result.get("properties", {})
        require(isinstance(properties, dict), "Schema properties must be an object.")
        require(
            all(
                isinstance(prop, dict)
                and type(prop.get("readOnly", False)) is bool
                and type(prop.get("writeOnly", False)) is bool
                for prop in properties.values()
            ),
            "Property readOnly/writeOnly annotations must be booleans.",
        )
        hidden = {
            name
            for name, prop in properties.items()
            if isinstance(prop, dict)
            and (direction == "request" and prop.get("readOnly") or direction == "response" and prop.get("writeOnly"))
        }
        result["properties"] = {
            name: _convert(prop, direction) for name, prop in properties.items() if name not in hidden
        }
        if hidden:
            result["x-hiveup-hidden"] = sorted(hidden)
        required = result.get("required", [])
        require(
            isinstance(required, list) and all(isinstance(name, str) for name in required),
            "Schema required must be an array of property names.",
        )
        require(set(required) <= set(properties), "Required properties must be declared.")
        if "required" in result:
            result["required"] = [name for name in required if name not in hidden]
            if not result["required"]:
                result.pop("required")
        if isinstance(result.get("additionalProperties"), dict):
            result["additionalProperties"] = _convert(result["additionalProperties"], direction)
    if "array" in kinds:
        require("items" in result or branches, "Array schemas must declare items.")
        if "items" in result:
            result["items"] = _convert(result["items"], direction)
    for bound in ("Minimum", "Maximum"):
        key = "exclusive" + bound
        if isinstance(result.get(key), bool):
            # OpenAPI 3.0 uses a flag. OpenAPI 3.1 and Draft 7 use a numeric bound.
            inclusive_key = bound.lower()
            if result.pop(key):
                require(inclusive_key in result, f"{key} requires {inclusive_key}.")
                result[key] = result.pop(inclusive_key)
    if nullable and "null" not in kinds:
        result["type"] = [*kinds, "null"]
        if branches:
            # OpenAPI nullable applies to the full composed value.
            result = {"anyOf": [result, {"type": "null"}], "type": result["type"]}
    try:
        Draft7Validator.check_schema(result)
    except SchemaError as exc:
        raise GenerationError(f"Invalid schema: {exc.message}") from None
    return result


def schema_types(value):
    kind = value.get("type")
    return set(kind if isinstance(kind, list) else [kind])


def schema_child(value, part, allow_missing=False):
    """Get a field valid in every union branch, or a field from an intersection."""
    if part in value.get("properties", {}):
        return value["properties"][part]
    if value.get("type") == "array" and part.isdigit() and "items" in value:
        return value["items"]
    for composition in ("allOf", "oneOf", "anyOf"):
        if composition not in value:
            continue
        children = [schema_child(branch, part, allow_missing) for branch in value[composition]]
        if composition == "allOf" or allow_missing:
            children = [child for child in children if child is not None]
        if children and all(child is not None for child in children):
            if len(children) == 1 or all(child == children[0] for child in children):
                return children[0]
            kinds = sorted(set().union(*(schema_types(child) for child in children)))
            # Distinct object branches may share the same field value. Exclusivity
            # applies to the original objects and cannot be inferred for a child.
            projected = "anyOf" if composition == "oneOf" else composition
            return {projected: children, "type": kinds[0] if len(kinds) == 1 else kinds}
    return None


def _string_candidates(model):
    """Find a finite superset of source strings, or None for an open domain."""
    if "enum" in model:
        return [item for item in model["enum"] if isinstance(item, str)]
    for branch in model.get("allOf", []):
        values = _string_candidates(branch)
        if values is not None:
            return values
    for key in ("oneOf", "anyOf"):
        if key in model:
            groups = [_string_candidates(branch) for branch in model[key]]
            if None not in groups:
                return [item for group in groups for item in group]
    return None


def transformed_string_schema(model, transform):
    """Project constraints onto the result without changing validation of the source."""
    convert = STRING_TRANSFORMS[transform]
    # Trimming can shorten a value. Unicode case conversion can expand one character
    # into several. A source pattern, format or exclusive choice may no longer hold.
    bound = "maxLength" if transform == "trim" else "minLength"
    result = {key: model[key] for key in ("type", "title", "description", bound) if key in model}
    validator = Draft7Validator(model)
    for key in ("default", "example"):
        if isinstance(model.get(key), str) and validator.is_valid(model[key]):
            result[key] = convert(model[key])
    candidates = _string_candidates(model)
    if candidates is not None:
        values = [convert(item) for item in candidates if validator.is_valid(item)]
        require(values, "Transformed reference has no valid source strings.")
        result["enum"] = list(dict.fromkeys(values))
    return result


def aggregate_schema(value, path, limit):
    """Remove per-page item counts from the accumulated output schema only."""
    result = copy.deepcopy(value)

    def visit(current, parts):
        if not parts:
            current.pop("minItems", None)
            current["maxItems"] = limit
            return
        child = current.get("properties", {}).get(parts[0])
        if child is not None:
            visit(child, parts[1:])
        if parts[0].isdigit() and "items" in current:
            visit(current["items"], parts[1:])
        for composition in ("allOf", "oneOf", "anyOf"):
            for branch in current.get(composition, []):
                visit(branch, parts)

    visit(result, path)
    return result
