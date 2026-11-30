"""The check on a name that is a file in one branch of a union and an object in another.

An action declares a file field with a reference to the SDK's file schema. A schema can put that
reference in one branch of ``anyOf`` or ``oneOf``, and an ordinary object under the same name in
another branch:

    {"oneOf": [
        {"properties": {"kind": {"const": "upload"}, "doc": <file reference>}, "required": ["kind", "doc"]},
        {"properties": {"kind": {"const": "record"}, "doc": {"type": "object"}}, "required": ["kind", "doc"]}
    ]}

The platform does not validate a value against the schema. It decides which branches apply from a
small set of keywords, and it reads an object that has a ``name`` as a file. So an ordinary object
can be handled as a file when nothing that the platform reads rules the file branch out.

The check reports a pair of branches when all of these are true:

- One branch declares the file reference at a position: the branch itself, a property, the items
  of an array, or a position deeper in those.
- The other branch declares the same name, and an object that is not a file can be at that
  position. Its schema there is not the file reference and an object can satisfy it, or the branch
  leaves the position open, for example with an array that has no ``items``. A position that can
  only be a string, a number or null is not reported, because a file is never one of those in a
  result, and the platform keeps a string that is not a file.
- No property tells the two branches apart. A property does that when it is in ``required`` in at
  least one of the two branches or beside the union, and each branch limits it with ``const`` or
  ``enum`` to values that the other branch does not have.

Other keywords, such as ``pattern``, ``format`` or ``not``, do not tell branches apart, because the
platform does not read them for this decision.
"""

from __future__ import annotations

import json
from typing import Iterator

# The reference that declares a file field.
FILE_SCHEMA_ID = "https://cdn.autohive.com/schemas/sdk/file/v1.json"

_UNION_KEYWORDS = ("anyOf", "oneOf")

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

# What a schema says about one position below it.
_NOT_DECLARED = "not declared"
_FILE = "file"
_NOT_OBJECT = "not an object"
_OBJECT = "object"

# One step from a schema to a position below it: the name of a property, or the items of an array.
_ITEMS = ("items",)
_Step = tuple[str, ...]
_Path = tuple[_Step, ...]


def _property(name: str) -> _Step:
    return ("properties", name)


def _is_file_reference(schema: object) -> bool:
    return isinstance(schema, dict) and schema.get("$ref") == FILE_SCHEMA_ID


def _resolve(schema: object, root: dict) -> object:
    """Follow references into the same schema. A reference that cannot be followed is kept."""
    followed: set[str] = set()
    while isinstance(schema, dict):
        reference = schema.get("$ref")
        if not isinstance(reference, str) or reference in followed:
            break
        if reference != "#" and not reference.startswith("#/"):
            break
        followed.add(reference)
        target: object = root
        for token in reference[2:].split("/") if reference != "#" else []:
            token = token.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or token not in target:
                return schema
            target = target[token]
        schema = target
    return schema


def _combine_all(states: list[str]) -> str:
    """The state of a position when every one of these schemas applies to it."""
    for state in (_FILE, _NOT_OBJECT, _OBJECT):
        if state in states:
            return state
    return _NOT_DECLARED


def _combine_any(states: list[str]) -> str:
    """The state of a position when one of these schemas applies to it."""
    for state in (_OBJECT, _FILE, _NOT_DECLARED):
        if state in states:
            return state
    return _NOT_OBJECT


def _allows(schema: dict, json_type: str) -> bool:
    """Whether an object or an array can satisfy the keywords of this schema itself."""
    python_type = dict if json_type == "object" else list
    schema_type = schema.get("type")
    if isinstance(schema_type, str) and schema_type != json_type:
        return False
    if isinstance(schema_type, list) and json_type not in schema_type:
        return False
    if "const" in schema and not isinstance(schema["const"], python_type):
        return False
    if isinstance(schema.get("enum"), list):
        return any(isinstance(value, python_type) for value in schema["enum"])
    return True


def _state_at(
    schema: object, path: _Path, root: dict, open_schemas: frozenset[tuple[int, int]], *, at_branch: bool = True
) -> str:
    """Return what ``schema`` says about the position that ``path`` leads to.

    ``at_branch`` is true while the schema applies to the value of the branch itself. A property
    name that the branch does not declare there is not declared. Below that, a position without
    a schema is open: any value can be there, and so can an object.
    """
    schema = _resolve(schema, root)
    if _is_file_reference(schema):
        return _FILE
    if schema is False:
        return _NOT_OBJECT
    undeclared_name = bool(path) and at_branch and path[0] != _ITEMS
    if schema is True:
        return _NOT_DECLARED if undeclared_name else _OBJECT
    if not isinstance(schema, dict):
        return _NOT_DECLARED

    marker = (id(schema), len(path))
    if marker in open_schemas:
        return _NOT_DECLARED
    open_schemas = open_schemas | {marker}

    states: list[str] = []
    if not path:
        states.append(_OBJECT if _allows(schema, "object") else _NOT_OBJECT)
    else:
        step, rest = path[0], path[1:]
        if step == _ITEMS:
            child = schema.get("items")
            declared = isinstance(child, (dict, bool))
        else:
            properties = schema.get("properties")
            declared = isinstance(properties, dict) and step[1] in properties
            child = properties[step[1]] if declared else None
        if not _allows(schema, "array" if step == _ITEMS else "object"):
            # The value here cannot hold the position at all.
            states.append(_NOT_OBJECT)
        elif declared:
            states.append(_state_at(child, rest, root, open_schemas, at_branch=False))
        elif not undeclared_name:
            states.append(_OBJECT)

    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        states.extend(_state_at(part, path, root, open_schemas, at_branch=at_branch) for part in all_of)
    for keyword in _UNION_KEYWORDS:
        branches = schema.get(keyword)
        if isinstance(branches, list) and branches:
            alternatives = [_state_at(branch, path, root, open_schemas, at_branch=at_branch) for branch in branches]
            states.append(_combine_any(alternatives))
    return _combine_all(states)


def _file_paths(schema: object, root: dict, open_schemas: frozenset[int]) -> Iterator[_Path]:
    """Yield each position at or below ``schema`` that it declares with the file reference."""
    schema = _resolve(schema, root)
    if _is_file_reference(schema):
        yield ()
        return
    if not isinstance(schema, dict) or id(schema) in open_schemas:
        return
    open_schemas = open_schemas | {id(schema)}

    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, child in properties.items():
            for path in _file_paths(child, root, open_schemas):
                yield (_property(name), *path)
    if isinstance(schema.get("items"), dict):
        for path in _file_paths(schema["items"], root, open_schemas):
            yield (_ITEMS, *path)
    for keyword in ("allOf", *_UNION_KEYWORDS):
        parts = schema.get(keyword)
        if isinstance(parts, list):
            for part in parts:
                yield from _file_paths(part, root, open_schemas)


def _parts(schema: object, root: dict) -> list[dict]:
    """Return a schema and the schemas in its ``allOf``, which all apply to the same value."""
    found: list[dict] = []
    seen: set[int] = set()
    pending = [schema]
    while pending:
        part = _resolve(pending.pop(), root)
        if not isinstance(part, dict) or id(part) in seen:
            continue
        seen.add(id(part))
        found.append(part)
        if isinstance(part.get("allOf"), list):
            pending.extend(part["allOf"])
    return found


def _comparable(value: object, *, is_input: bool) -> tuple[str, object]:
    """Return a key that is equal for two values that the platform does not tell apart.

    In an input, the platform accepts text that reads as a number or a boolean where the schema
    asks for one. So the text "3" and the number 3 are the same value there.
    """
    if is_input and isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "false"):
            return "boolean", text == "true"
        try:
            return "number", float(text)
        except ValueError:
            pass
    if isinstance(value, bool):
        return "boolean", value
    if isinstance(value, (int, float)):
        return "number", float(value)
    return "json", json.dumps(value, sort_keys=True)


def _allowed_values(branch_parts: list[dict], name: str, root: dict, *, is_input: bool) -> set | None:
    """Return the values that ``const`` and ``enum`` allow for a property, or None when there is no limit."""
    allowed: set | None = None
    for part in branch_parts:
        properties = part.get("properties")
        if not isinstance(properties, dict) or name not in properties:
            continue
        for property_part in _parts(properties[name], root):
            limits = []
            if "const" in property_part:
                limits.append([property_part["const"]])
            if isinstance(property_part.get("enum"), list):
                limits.append(property_part["enum"])
            for limit in limits:
                values = {_comparable(value, is_input=is_input) for value in limit}
                allowed = values if allowed is None else allowed & values
    return allowed


def _required_names(schema: dict) -> set[str]:
    required = schema.get("required")
    return {name for name in required if isinstance(name, str)} if isinstance(required, list) else set()


def _told_apart(
    file_branch: object, other_branch: object, root: dict, required_beside_union: set[str], *, is_input: bool
) -> bool:
    """Return whether a required property with different allowed values tells two branches apart."""
    file_parts = _parts(file_branch, root)
    other_parts = _parts(other_branch, root)

    required = set(required_beside_union)
    names: set[str] = set()
    for part in (*file_parts, *other_parts):
        required.update(_required_names(part))
        if isinstance(part.get("properties"), dict):
            names.update(part["properties"])

    for name in sorted(required & names):
        file_values = _allowed_values(file_parts, name, root, is_input=is_input)
        other_values = _allowed_values(other_parts, name, root, is_input=is_input)
        if file_values is not None and other_values is not None and not file_values & other_values:
            return True
    return False


def _position_text(path: _Path) -> str:
    text = ""
    for step in path:
        if step == _ITEMS:
            text += "[]" if text else "items"
        else:
            text += f".{step[1]}" if text else step[1]
    return text


def _union_problems(schema: dict, path: str, root: dict, *, is_input: bool) -> list[str]:
    problems: list[str] = []
    value_name = "An object" if is_input else "A returned object"
    file_form = f"{value_name} there that has a 'name' is handled as a file"
    required_beside_union = _required_names(schema)
    for keyword in _UNION_KEYWORDS:
        branches = schema.get(keyword)
        if not isinstance(branches, list):
            continue
        for file_index, file_branch in enumerate(branches):
            for file_path in dict.fromkeys(_file_paths(file_branch, root, frozenset())):
                for other_index, other_branch in enumerate(branches):
                    if other_index == file_index:
                        continue
                    if _state_at(other_branch, file_path, root, frozenset()) != _OBJECT:
                        continue
                    if not file_path:
                        problems.append(
                            f"{path}.{keyword}: branch {file_index} is a file and branch {other_index} can be an "
                            f"object. {file_form}. "
                            "Put the file and the object under different property names"
                        )
                    elif not _told_apart(file_branch, other_branch, root, required_beside_union, is_input=is_input):
                        problems.append(
                            f"{path}.{keyword}: '{_position_text(file_path)}' is a file in branch {file_index} and "
                            f"can be an object in branch {other_index}, and nothing tells the two branches apart. "
                            f"{file_form}. "
                            "Give each branch a required property with a different 'const' or 'enum' value, "
                            "or put the file and the object under different property names"
                        )
    return problems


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


def file_union_problems(schema: object, path: str, *, is_input: bool) -> list[str]:
    """Return a message for each union in an action schema whose branches disagree about a file.

    ``path`` is the name of the schema, for example ``output_schema``. See the module text for the
    rule.
    """
    if not isinstance(schema, dict):
        return []

    problems: list[str] = []
    pending: list[tuple[dict, str]] = [(schema, path)]
    while pending:
        current, current_path = pending.pop()
        problems.extend(_union_problems(current, current_path, schema, is_input=is_input))
        nested = [(sub, f"{current_path}{suffix}") for sub, suffix in _subschemas(current) if isinstance(sub, dict)]
        pending.extend(reversed(nested))
    return problems
