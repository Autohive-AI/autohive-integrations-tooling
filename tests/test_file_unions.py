"""The check on a file reference in a union."""

import json
import shutil
from pathlib import Path

import pytest

from hiveup.checks.file_unions import FILE_SCHEMA_ID, file_union_problems
from hiveup.cli import run_validation

EXAMPLES = Path(__file__).parent / "examples"
FILE_REF = {"$ref": FILE_SCHEMA_ID}
NULL = {"type": "null"}
STRING = {"type": "string"}
RECORD = {"type": "object", "required": ["content"], "properties": {"content": {"type": "string"}}}
UNIONS = pytest.mark.parametrize("union", ["anyOf", "oneOf"])


def problems(schema: object) -> list[str]:
    return file_union_problems(schema, "output_schema")


def at_a_property(union: dict) -> dict:
    return {"type": "object", "properties": {"doc": union}}


def upload_or_record(union: str, upload_kind: dict, record_kind: dict, record_doc: object = RECORD) -> dict:
    def branch(kind: dict, doc: object) -> dict:
        return {"properties": {"kind": kind, "doc": doc}, "required": ["kind", "doc"]}

    return {"type": "object", union: [branch(upload_kind, FILE_REF), branch(record_kind, record_doc)]}


# ── A file in a union that is accepted ───────────────────────────────────────


@UNIONS
@pytest.mark.parametrize(
    "branches",
    [
        pytest.param([FILE_REF, NULL], id="file or null"),
        pytest.param([NULL, FILE_REF], id="null or file"),
        pytest.param([FILE_REF, STRING], id="file or string"),
        pytest.param([FILE_REF, NULL, STRING], id="file, null or string"),
        pytest.param([FILE_REF, {"type": ["string", "null"]}], id="file or a string that can be null"),
        pytest.param([FILE_REF, {"type": "string", "format": "uri", "description": "A link"}], id="file or link"),
        pytest.param([{"$ref": FILE_SCHEMA_ID, "description": "The invoice"}, NULL], id="file with a description"),
        pytest.param([FILE_REF, FILE_REF], id="two files"),
    ],
)
def test_a_file_beside_null_or_string_branches_is_accepted(union: str, branches: list) -> None:
    assert problems(at_a_property({union: branches})) == []


def test_a_branch_that_is_a_local_reference_to_the_file_reference_is_accepted() -> None:
    schema = {
        "definitions": {"upload": FILE_REF, "nothing": NULL},
        "properties": {"doc": {"anyOf": [{"$ref": "#/definitions/upload"}, {"$ref": "#/definitions/nothing"}]}},
    }

    assert problems(schema) == []


def test_an_array_whose_items_are_a_file_or_null_is_accepted() -> None:
    schema = {"properties": {"attachments": {"type": "array", "items": {"anyOf": [FILE_REF, NULL]}}}}

    assert problems(schema) == []


# ── A file in a union that is an error ───────────────────────────────────────


@UNIONS
def test_the_message_names_the_union_and_the_branches(union: str) -> None:
    one = problems(at_a_property({union: [FILE_REF, RECORD]}))
    many = problems(at_a_property({union: [RECORD, FILE_REF, {}, {"type": "integer"}]}))

    assert one == [
        f"output_schema.properties.doc.{union} holds a file reference in a way that is not supported. "
        "In a union, a file can only be a branch that is the file reference itself, and each other branch "
        'must be {"type": "null"} or {"type": "string"}. Branch 1 is not one of those. '
        "Declare the file outside the union"
    ]
    assert len(many) == 1
    assert "Branches 0, 2 and 3 are not one of those." in many[0]


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(RECORD, id="object"),
        pytest.param({}, id="any value"),
        pytest.param(True, id="true"),
        pytest.param({"type": ["object", "null"]}, id="object or null"),
        pytest.param({"type": ["string", "integer"]}, id="string or integer"),
        pytest.param({"type": "integer"}, id="integer"),
        pytest.param({"type": []}, id="empty list of types"),
        pytest.param({"type": "array", "items": FILE_REF}, id="array of files"),
        pytest.param({"const": None}, id="constant with no type"),
        pytest.param({"anyOf": [NULL, STRING]}, id="union of null and string"),
        pytest.param({"$ref": "https://example.com/record.json"}, id="reference to another document"),
        pytest.param({"$ref": "#/definitions/missing"}, id="reference that does not resolve"),
    ],
)
def test_a_file_beside_a_branch_that_is_not_null_or_string_is_an_error(other: object) -> None:
    found = problems(at_a_property({"anyOf": [FILE_REF, other]}))

    assert len(found) == 1
    assert "Branch 1 is not one of those." in found[0]


@UNIONS
@pytest.mark.parametrize(
    ("upload_kind", "record_kind"),
    [
        pytest.param({"const": "upload"}, {"const": "record"}, id="told apart by a constant"),
        pytest.param({"enum": ["upload"]}, {"enum": ["record"]}, id="told apart by an enum"),
        pytest.param(
            {"type": "string", "pattern": "^upload$"}, {"type": "string", "pattern": "^record$"}, id="pattern"
        ),
    ],
)
def test_a_file_in_an_object_branch_is_an_error(union: str, upload_kind: dict, record_kind: dict) -> None:
    found = problems(upload_or_record(union, upload_kind, record_kind))

    assert len(found) == 1
    assert found[0].startswith(f"output_schema.{union} holds a file reference")
    assert "Branches 0 and 1 are not one of those." in found[0]


@pytest.mark.parametrize(
    "branches",
    [
        pytest.param(
            [{"properties": {"doc": FILE_REF}, "required": ["doc"]}, {"properties": {"doc": STRING}}],
            id="a string under the same name",
        ),
        pytest.param(
            [{"properties": {"doc": FILE_REF}, "required": ["doc"]}, {"properties": {"text": STRING}}],
            id="a branch that does not declare the name",
        ),
        pytest.param(
            [{"properties": {"doc": FILE_REF}}, NULL],
            id="an object with a file, or null",
        ),
        pytest.param(
            [{"type": "object", "additionalProperties": FILE_REF}, {"type": "object", "additionalProperties": RECORD}],
            id="a file as the value of each other property",
        ),
        pytest.param(
            [{"type": "array", "items": [FILE_REF]}, {"type": "array", "items": [RECORD]}],
            id="a file as one item of a list of item schemas",
        ),
        pytest.param(
            [{"type": "array", "items": FILE_REF}, {"type": "array", "items": STRING}],
            id="a file as the items of an array",
        ),
        pytest.param(
            [{"type": "object", "patternProperties": {"^doc": FILE_REF}}, NULL],
            id="a file under a pattern of names",
        ),
        pytest.param(
            [{"allOf": [{"properties": {"doc": FILE_REF}}]}, NULL],
            id="a file in allOf in a branch",
        ),
        pytest.param(
            [{"anyOf": [FILE_REF, NULL]}, STRING],
            id="a union with a file as a branch",
        ),
        pytest.param(
            [{"type": "string", "properties": {"doc": FILE_REF}}, NULL],
            id="a string branch that holds a file",
        ),
    ],
)
def test_a_file_anywhere_in_a_branch_is_an_error(branches: list) -> None:
    found = problems(at_a_property({"oneOf": branches}))

    assert len(found) == 1
    assert found[0].startswith("output_schema.properties.doc.oneOf holds a file reference")
    assert "Branch 0 is" in found[0] or "Branches 0 and 1 are" in found[0]


@pytest.mark.parametrize(
    ("upload_doc", "record_properties"),
    [
        pytest.param(FILE_REF, {"doc": STRING}, id="a string where the file is"),
        pytest.param(
            {"type": "object", "additionalProperties": FILE_REF},
            {"doc": {"type": "object", "additionalProperties": RECORD}},
            id="files as the values of an object",
        ),
        pytest.param(
            {"type": "array", "items": [FILE_REF]},
            {"doc": {"type": "array", "items": [RECORD]}},
            id="a file in a list of item schemas",
        ),
        pytest.param(FILE_REF, {"text": STRING}, id="a branch that does not declare the name"),
    ],
)
def test_branches_that_only_a_pattern_tells_apart_are_an_error(upload_doc: dict, record_properties: dict) -> None:
    def kind(pattern: str) -> dict:
        return {"type": "string", "pattern": pattern}

    upload = {"required": ["kind", "doc"], "properties": {"kind": kind("^upload$"), "doc": upload_doc}}
    record = {"required": ["kind", *record_properties], "properties": {"kind": kind("^record$"), **record_properties}}
    schema = {"type": "object", "properties": {"source": {"oneOf": [upload, record]}}}

    for path in ("input_schema", "output_schema"):
        found = file_union_problems(schema, path)

        assert len(found) == 1
        assert found[0].startswith(f"{path}.properties.source.oneOf holds a file reference")
        assert "Branches 0 and 1 are not one of those." in found[0]


def test_a_file_behind_a_local_reference_in_a_branch_is_an_error() -> None:
    schema = {
        "definitions": {"upload": {"type": "object", "properties": {"doc": FILE_REF}}},
        "anyOf": [{"$ref": "#/definitions/upload"}, NULL],
    }

    found = problems(schema)

    assert len(found) == 1
    assert found[0].startswith("output_schema.anyOf holds a file reference")
    assert "Branch 0 is not one of those." in found[0]


def test_a_file_behind_a_reference_to_an_array_member_is_an_error() -> None:
    def kind(pattern: str) -> dict:
        return {"type": "string", "pattern": pattern}

    upload = {
        "required": ["kind", "doc"],
        "properties": {"kind": kind("^upload$"), "doc": {"type": "object", "additionalProperties": FILE_REF}},
    }
    record = {
        "required": ["kind", "doc"],
        "properties": {"kind": kind("^record$"), "doc": {"type": "object", "additionalProperties": RECORD}},
    }
    schema = {
        "type": "object",
        "definitions": {"upload": {"allOf": [upload]}},
        "properties": {"source": {"oneOf": [{"$ref": "#/definitions/upload/allOf/0"}, record]}},
    }

    found = problems(schema)

    assert len(found) == 1
    assert found[0].startswith("output_schema.properties.source.oneOf holds a file reference")
    assert "Branches 0 and 1 are not one of those." in found[0]


@pytest.mark.parametrize(
    "reference",
    [
        "#/definitions/upload",
        "#/definitions/list/allOf/0",
        "#/definitions/list/allOf/00",
        "#/definitions/with~1slash",
        "#/definitions/with~0tilde",
        "#/definitions/with%20space",
        "#%2Fdefinitions%2Fupload",
    ],
)
def test_a_local_reference_is_followed_the_way_the_platform_follows_it(reference: str) -> None:
    upload = {"type": "object", "properties": {"doc": FILE_REF}}
    schema = {
        "definitions": {
            "upload": upload,
            "list": {"allOf": [upload]},
            "with/slash": upload,
            "with~tilde": upload,
            "with space": upload,
        },
        "anyOf": [{"$ref": reference}, NULL],
    }

    found = problems(schema)

    assert len(found) == 1
    assert "Branch 0 is not one of those." in found[0]


@pytest.mark.parametrize(
    "reference",
    [
        "#/definitions/missing",
        "#/definitions/list/allOf/1",
        "#/definitions/list/allOf/-1",
        "#/definitions/list/allOf/+0",
        "#/definitions/list/allOf/x",
        "#/definitions/list/allOf/٠",
        "#/definitions/list/allOf/",
        "#/definitions/upload/0",
        "#upload",
    ],
)
def test_a_reference_that_the_platform_does_not_follow_holds_no_file(reference: str) -> None:
    upload = {"type": "object", "properties": {"doc": FILE_REF}}
    schema = {
        "definitions": {"upload": upload, "list": {"allOf": [upload]}},
        "properties": {"doc": {"anyOf": [{"$ref": reference}, NULL]}},
    }

    assert problems(schema) == []


@pytest.mark.parametrize(
    ("holder", "reference"),
    [
        pytest.param("shared", "#/shared/source", id="outside the schema keywords"),
        pytest.param("definitions", "#/definitions/group/source", id="one level below definitions"),
    ],
)
def test_a_union_that_only_a_reference_reaches_is_checked(holder: str, reference: str) -> None:
    union = {"oneOf": [{"type": "object", "properties": {"doc": FILE_REF}}, RECORD]}
    target = {"source": union} if holder == "shared" else {"group": {"source": union}}
    schema = {holder: target, "properties": {"source": {"$ref": reference}, "again": {"$ref": reference}}}

    found = problems(schema)

    assert len(found) == 1
    assert found[0].startswith("output_schema.properties.source.oneOf holds a file reference")


def test_each_union_is_reported_once_with_its_own_path() -> None:
    def union() -> dict:
        return {"anyOf": [FILE_REF, RECORD]}

    schema = {
        "type": "object",
        "definitions": {"entry": {"type": "object", "properties": {"doc": union()}}},
        "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {"doc": union()}}},
            "entry": {"$ref": "#/definitions/entry"},
            "nested": {"oneOf": [{"properties": {"doc": {"anyOf": [FILE_REF, NULL]}}}, NULL]},
            "all": {"allOf": [union()]},
        },
    }

    assert [message.split(" holds ")[0] for message in problems(schema)] == [
        "output_schema.definitions.entry.properties.doc.anyOf",
        "output_schema.properties.rows.items.properties.doc.anyOf",
        "output_schema.properties.nested.oneOf",
        "output_schema.properties.all.allOf[0].anyOf",
    ]


# ── Schemas that the check must leave alone ──────────────────────────────────


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(None, id="no schema"),
        pytest.param({"type": "object", "properties": {"file": FILE_REF}}, id="file with no union"),
        pytest.param({"properties": {"files": {"type": "array", "items": FILE_REF}}}, id="array of files"),
        pytest.param({"allOf": [{"properties": {"doc": FILE_REF}}, {"required": ["doc"]}]}, id="file in allOf"),
        pytest.param({"anyOf": [STRING, RECORD, {"type": "array"}]}, id="union with no file"),
        pytest.param(upload_or_record("oneOf", {"const": "a"}, {"const": "b"}, FILE_REF)["oneOf"][1], id="one branch"),
        pytest.param(
            {"properties": {"doc": FILE_REF, "mode": {"oneOf": [{"const": "fast"}, RECORD]}}},
            id="union beside a file",
        ),
        pytest.param({"anyOf": "not a list", "oneOf": [None, 3]}, id="union that is not a list of schemas"),
        pytest.param({"default": {"anyOf": [FILE_REF, RECORD]}}, id="union in a default value"),
        pytest.param({"examples": [{"anyOf": [FILE_REF, RECORD]}]}, id="union in an example"),
        pytest.param({"enum": [{"anyOf": [FILE_REF, RECORD]}]}, id="union in an enum value"),
        pytest.param({"const": {"anyOf": [FILE_REF, RECORD]}}, id="union in a constant"),
    ],
)
def test_other_schemas_have_no_problem(schema: object) -> None:
    assert problems(schema) == []


def test_a_schema_that_refers_to_itself_ends() -> None:
    schema = {
        "definitions": {
            "node": {
                "type": "object",
                "properties": {
                    "doc": {"anyOf": [FILE_REF, NULL]},
                    "children": {"type": "array", "items": {"$ref": "#/definitions/node"}},
                    "self": {"$ref": "#/definitions/loop"},
                },
            },
            "loop": {"$ref": "#/definitions/loop"},
        },
        "anyOf": [{"$ref": "#/definitions/node"}, {"$ref": "#"}, NULL],
    }

    found = problems(schema)

    assert [message.split(" holds ")[0] for message in found] == ["output_schema.anyOf"]
    assert "Branches 0 and 1 are not one of those." in found[0]


# ── The structure check ──────────────────────────────────────────────────────


def integration(tmp_path: Path, input_schema: dict, output_schema: dict) -> Path:
    path = tmp_path / "good-integration"
    shutil.copytree(EXAMPLES / "good-integration", path)
    config_path = path / "config.json"
    config = json.loads(config_path.read_text())
    config["actions"]["get_data"]["input_schema"] = input_schema
    config["actions"]["get_data"]["output_schema"] = output_schema
    config_path.write_text(json.dumps(config, indent=2))
    return path


def structure_messages(path: Path) -> tuple[str, list[tuple[str, str]]]:
    result = run_validation([path], only={"structure"}).results[0]
    return result.status, [(message.severity, message.message) for message in result.messages]


def test_structure_fails_a_union_with_a_file_in_an_object_branch(tmp_path: Path) -> None:
    upload_or_text = upload_or_record(
        "oneOf", {"type": "string", "pattern": "^upload$"}, {"type": "string", "pattern": "^record$"}, STRING
    )
    path = integration(
        tmp_path,
        {"type": "object", "properties": {"source": upload_or_text}},
        upload_or_record("anyOf", {"const": "upload"}, {"const": "record"}),
    )

    status, messages = structure_messages(path)

    found = [(severity, message.split(" holds ")[0]) for severity, message in messages if "file reference" in message]
    assert status == "failed"
    assert found == [
        ("error", "Action 'get_data' input_schema.properties.source.oneOf"),
        ("error", "Action 'get_data' output_schema.anyOf"),
    ]


def test_structure_accepts_a_file_or_null_and_a_file_or_a_string(tmp_path: Path) -> None:
    path = integration(
        tmp_path,
        {"type": "object", "properties": {"source": {"anyOf": [FILE_REF, STRING]}}},
        {"type": "object", "properties": {"doc": {"oneOf": [FILE_REF, NULL]}}},
    )

    status, messages = structure_messages(path)

    assert status != "failed", messages
    assert not [message for _, message in messages if "file reference" in message]
