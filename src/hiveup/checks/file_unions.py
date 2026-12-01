"""The check on a file reference in a union.

An action declares a file field with a reference to the SDK's file schema. The platform does not
validate a value against the schema: it reads a value as a file from its form. In ``anyOf`` or
``oneOf``, it can thus handle an ordinary value as a file when a branch that does not apply declares
a file at the same position.

So a file reference can be in a union in one way only: as a branch that is the reference itself,
where each other branch is ``{"type": "null"}`` or ``{"type": "string"}``. That gives "a file or
null" and "a file or a string". A union that holds a file reference in another way is an error, for
example a branch that is an object with a file property.

No integration needs more than this now. Make the rule wider when one does.
"""

from __future__ import annotations

from typing import Iterator
from urllib.parse import unquote

# The reference that declares a file field.
FILE_SCHEMA_ID = "https://cdn.autohive.com/schemas/sdk/file/v1.json"

_UNION_KEYWORDS = ("anyOf", "oneOf")
_TYPES_BESIDE_A_FILE = frozenset({"null", "string"})

# JSON Schema keywords that hold nested schemas. Only these are walked, so the values of
# keywords such as default, examples, const and enum are never read as schemas.
_ONE_SCHEMA_KEYWORDS = frozenset(
    {
        "items",
        "additionalItems",
        "additionalProperties",
        "contains",
        "contentSchema",
        "else",
        "if",
        "not",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_SCHEMA_LIST_KEYWORDS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems", "items"})
_SCHEMA_MAP_KEYWORDS = frozenset(
    {"$defs", "definitions", "dependencies", "dependentSchemas", "patternProperties", "properties"}
)


def _subschemas(schema: dict) -> Iterator[tuple[object, str]]:
    """Yield each schema nested directly in ``schema``, with the text to add to the parent's path."""
    for key, value in schema.items():
        if key in _SCHEMA_LIST_KEYWORDS and isinstance(value, list):
            for index, subschema in enumerate(value):
                yield subschema, f".{key}[{index}]"
        elif key in _ONE_SCHEMA_KEYWORDS:
            yield value, f".{key}"
        elif key in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
            for name, subschema in value.items():
                yield subschema, f".{key}.{name}"


def _resolve(schema: object, root: dict) -> object:
    """Follow references into the same schema. A reference that cannot be followed is kept.

    A reference is followed the same way the platform follows it: ``#`` is the root, and ``#/a/0``
    is a JSON pointer whose parts are the names of object members or the positions of array items.
    """
    followed: set[str] = set()
    while isinstance(schema, dict):
        reference = schema.get("$ref")
        if not isinstance(reference, str) or reference in followed or not reference.startswith("#"):
            break
        pointer = unquote(reference[1:])
        if pointer and not pointer.startswith("/"):
            break
        followed.add(reference)
        target: object = root
        for token in pointer[1:].split("/") if pointer else []:
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and token in target:
                target = target[token]
            elif isinstance(target, list) and token.isascii() and token.isdigit() and int(token) < len(target):
                target = target[int(token)]
            else:
                return schema
        schema = target
    return schema


def _is_file_reference(schema: object) -> bool:
    return isinstance(schema, dict) and schema.get("$ref") == FILE_SCHEMA_ID


def _holds_file_reference(schema: object, root: dict, seen: set[int]) -> bool:
    """Return whether a schema is the file reference, or has it anywhere in it."""
    schema = _resolve(schema, root)
    if _is_file_reference(schema):
        return True
    if not isinstance(schema, dict) or id(schema) in seen:
        return False
    seen.add(id(schema))
    return any(_holds_file_reference(subschema, root, seen) for subschema, _suffix in _subschemas(schema))


def _is_only_null_or_string(schema: object) -> bool:
    if not isinstance(schema, dict):
        return False
    schema_type = schema.get("type")
    types = [schema_type] if isinstance(schema_type, str) else schema_type
    return isinstance(types, list) and bool(types) and all(each in _TYPES_BESIDE_A_FILE for each in types)


def _union_problem(branches: list, path: str, root: dict) -> str | None:
    if not any(_holds_file_reference(branch, root, set()) for branch in branches):
        return None

    unsupported = []
    for index, branch in enumerate(branches):
        branch = _resolve(branch, root)
        if _is_file_reference(branch):
            continue
        if _is_only_null_or_string(branch) and not _holds_file_reference(branch, root, set()):
            continue
        unsupported.append(str(index))
    if not unsupported:
        return None

    if len(unsupported) == 1:
        which = f"Branch {unsupported[0]} is"
    else:
        which = f"Branches {', '.join(unsupported[:-1])} and {unsupported[-1]} are"
    return (
        f"{path} holds a file reference in a way that is not supported. In a union, a file can only be "
        'a branch that is the file reference itself, and each other branch must be {"type": "null"} or '
        f'{{"type": "string"}}. {which} not one of those. Declare the file outside the union'
    )


def file_union_problems(schema: object, path: str) -> list[str]:
    """Return a message for each union in an action schema that holds a file reference in a way
    that is not supported.

    ``path`` is the name of the schema, for example ``output_schema``. See the module text for the
    rule.
    """
    if not isinstance(schema, dict):
        return []

    problems: list[str] = []
    visited: set[int] = set()
    pending: list[tuple[dict, str]] = [(schema, path)]
    # The targets of local references. They are visited last, so a schema that the keywords reach
    # keeps its own path, and a schema that only a reference reaches gets the path of that reference.
    referenced: list[tuple[dict, str]] = []
    while pending or referenced:
        current, current_path = pending.pop() if pending else referenced.pop(0)
        if id(current) in visited:
            continue
        visited.add(id(current))
        target = _resolve(current, schema)
        if target is not current and isinstance(target, dict):
            referenced.append((target, current_path))
        for keyword in _UNION_KEYWORDS:
            branches = current.get(keyword)
            if isinstance(branches, list):
                problem = _union_problem(branches, f"{current_path}.{keyword}", schema)
                if problem is not None:
                    problems.append(problem)
        nested = [(sub, f"{current_path}{suffix}") for sub, suffix in _subschemas(current) if isinstance(sub, dict)]
        pending.extend(reversed(nested))
    return problems
