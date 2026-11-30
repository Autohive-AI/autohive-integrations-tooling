"""The check on a name that is a file in one branch of a union and an object in another."""

import json
import shutil
from pathlib import Path

import pytest

from hiveup.checks.file_unions import FILE_SCHEMA_ID, file_union_problems
from hiveup.cli import run_validation

EXAMPLES = Path(__file__).parent / "examples"
FILE_REF = {"$ref": FILE_SCHEMA_ID}
RECORD = {"type": "object", "required": ["content"], "properties": {"content": {"type": "string"}}}
UNIONS = pytest.mark.parametrize("union", ["anyOf", "oneOf"])


def problems(schema: dict, *, is_input: bool = False) -> list[str]:
    return file_union_problems(schema, "input_schema" if is_input else "output_schema", is_input=is_input)


def branch(kind: dict | None, doc: object, *, required: tuple[str, ...] = ("kind", "doc")) -> dict:
    properties = {"doc": doc} if kind is None else {"kind": kind, "doc": doc}
    return {"properties": properties, "required": list(required)}


def upload_or_record(union: str, upload_kind: dict | None, record_kind: dict | None, **options) -> dict:
    return {"type": "object", union: [branch(upload_kind, FILE_REF, **options), branch(record_kind, RECORD, **options)]}


# ── Branches that are told apart ─────────────────────────────────────────────


@UNIONS
def test_branches_with_a_required_constant_are_accepted(union: str) -> None:
    schema = upload_or_record(union, {"const": "upload"}, {"const": "record"})

    assert problems(schema) == []
    assert problems(schema, is_input=True) == []


@UNIONS
def test_branches_with_required_enums_that_share_no_value_are_accepted(union: str) -> None:
    schema = upload_or_record(union, {"enum": ["upload", "scan"]}, {"enum": ["record", "note"]})

    assert problems(schema) == []


def test_a_constant_against_an_enum_without_that_value_is_accepted() -> None:
    assert problems(upload_or_record("oneOf", {"const": "upload"}, {"enum": ["record", "note"]})) == []


def test_a_constant_that_is_required_in_one_branch_only_is_accepted() -> None:
    schema = {
        "oneOf": [
            branch({"const": "upload"}, FILE_REF, required=("kind", "doc")),
            branch({"const": "record"}, RECORD, required=("doc",)),
        ]
    }

    assert problems(schema) == []


def test_a_constant_in_all_of_and_behind_a_local_reference_is_accepted() -> None:
    schema = {
        "definitions": {
            "upload": {"allOf": [{"properties": {"kind": {"const": "upload"}}}, {"required": ["kind"]}]},
            "record_kind": {"const": "record"},
        },
        "oneOf": [
            {"allOf": [{"$ref": "#/definitions/upload"}, {"properties": {"doc": FILE_REF}}]},
            {"properties": {"kind": {"$ref": "#/definitions/record_kind"}, "doc": RECORD}},
        ],
    }

    assert problems(schema) == []


# ── Branches that nothing tells apart ────────────────────────────────────────


@UNIONS
def test_branches_that_differ_only_by_a_pattern_are_an_error(union: str) -> None:
    schema = upload_or_record(
        union, {"type": "string", "pattern": "^upload$"}, {"type": "string", "pattern": "^record$"}
    )

    found = problems(schema)

    assert len(found) == 1
    assert found[0].startswith(
        f"output_schema.{union}: 'doc' is a file in branch 0 and can be an object in branch 1, "
        "and nothing tells the two branches apart. A returned object there that has a 'name' is handled as a file."
    )
    assert found[0].endswith(
        "Give each branch a required property with a different 'const' or 'enum' value, "
        "or put the file and the object under different property names"
    )


def test_an_input_union_is_reported_with_its_path() -> None:
    schema = {"type": "object", "properties": {"source": upload_or_record("anyOf", None, None)}}

    found = problems(schema, is_input=True)

    assert len(found) == 1
    assert found[0].startswith("input_schema.properties.source.anyOf: 'doc' is a file in branch 0")
    assert "An object there that has a 'name' is handled as a file." in found[0]


@pytest.mark.parametrize(
    ("upload_kind", "record_kind"),
    [
        pytest.param(None, None, id="no property to tell them apart"),
        pytest.param({"const": "upload"}, {"type": "string"}, id="constant in the file branch only"),
        pytest.param({"type": "string"}, {"const": "record"}, id="constant in the other branch only"),
        pytest.param({"enum": ["upload", "both"]}, {"enum": ["record", "both"]}, id="enums that share a value"),
        pytest.param({"const": "same"}, {"const": "same"}, id="the same constant"),
        pytest.param({"type": "string"}, {"type": "integer"}, id="different types"),
        pytest.param({"not": {"const": "record"}}, {"const": "record"}, id="a keyword that is not read"),
    ],
)
def test_branches_without_different_constants_are_an_error(upload_kind: dict | None, record_kind: dict | None) -> None:
    assert len(problems(upload_or_record("oneOf", upload_kind, record_kind))) == 1


def test_a_constant_that_no_branch_requires_is_an_error() -> None:
    schema = upload_or_record("oneOf", {"const": "upload"}, {"const": "record"}, required=("doc",))

    assert len(problems(schema)) == 1


def test_text_that_reads_as_the_same_number_is_the_same_value_in_an_input_only() -> None:
    schema = upload_or_record("anyOf", {"const": 3}, {"const": "3"})

    assert problems(schema) == []
    assert len(problems(schema, is_input=True)) == 1


def test_each_pair_of_branches_is_reported() -> None:
    schema = {
        "oneOf": [
            branch({"const": "upload"}, FILE_REF),
            branch({"const": "record"}, RECORD),
            branch(None, {"type": "object"}, required=("doc",)),
            branch({"pattern": "^scan$"}, FILE_REF),
        ]
    }

    found = problems(schema)

    assert [message.split(", and nothing")[0] for message in found] == [
        "output_schema.oneOf: 'doc' is a file in branch 0 and can be an object in branch 2",
        "output_schema.oneOf: 'doc' is a file in branch 3 and can be an object in branch 1",
        "output_schema.oneOf: 'doc' is a file in branch 3 and can be an object in branch 2",
    ]


# ── What the other branch declares at the position of the file ───────────────


@pytest.mark.parametrize(
    "other",
    [
        pytest.param({"type": "string"}, id="string"),
        pytest.param({"type": "null"}, id="null"),
        pytest.param({"type": ["string", "null"]}, id="string or null"),
        pytest.param({"type": "array", "items": {"type": "string"}}, id="array"),
        pytest.param({"const": "none"}, id="constant that is not an object"),
        pytest.param({"enum": ["none", 0]}, id="enum without an object"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "null"}]}, id="union without an object"),
        pytest.param({"allOf": [{"type": "string"}, {"maxLength": 5}]}, id="string in allOf"),
        pytest.param(FILE_REF, id="file"),
        pytest.param({"anyOf": [FILE_REF, {"type": "null"}]}, id="file or null"),
        pytest.param(False, id="nothing"),
    ],
)
def test_a_position_that_cannot_be_an_ordinary_object_in_the_other_branch_is_accepted(other: object) -> None:
    schema = {"anyOf": [branch(None, FILE_REF, required=("doc",)), branch(None, other, required=("doc",))]}

    assert problems(schema) == []
    assert problems(schema, is_input=True) == []


@pytest.mark.parametrize(
    "other",
    [
        pytest.param({"type": "object"}, id="object"),
        pytest.param({}, id="any value"),
        pytest.param(True, id="true"),
        pytest.param({"type": ["object", "null"]}, id="object or null"),
        pytest.param({"description": "A record", "properties": {"content": {"type": "string"}}}, id="no type"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "object"}]}, id="union with an object"),
        pytest.param({"$ref": "#/definitions/record"}, id="local reference to an object"),
        pytest.param({"$ref": "https://example.com/record.json"}, id="reference to another document"),
    ],
)
def test_a_position_that_can_be_an_object_in_the_other_branch_is_an_error(other: object) -> None:
    schema = {
        "definitions": {"record": RECORD},
        "anyOf": [branch(None, FILE_REF, required=("doc",)), branch(None, other, required=("doc",))],
    }

    assert len(problems(schema)) == 1


def test_a_file_where_the_other_branch_has_an_object_that_holds_a_file_is_reported_once() -> None:
    holds_a_file = {"properties": {"result": {"properties": {"doc": FILE_REF}}}}
    is_a_file = {"properties": {"result": FILE_REF}}

    found = problems({"anyOf": [holds_a_file, is_a_file]})

    assert [message.split(", and nothing")[0] for message in found] == [
        "output_schema.anyOf: 'result' is a file in branch 1 and can be an object in branch 0"
    ]


def test_a_branch_that_does_not_declare_the_name_is_accepted() -> None:
    schema = {
        "anyOf": [
            {"properties": {"doc": FILE_REF}, "required": ["doc"]},
            {"properties": {"text": {"type": "string"}}, "required": ["text"]},
        ]
    }

    assert problems(schema) == []


# ── Where the file is ────────────────────────────────────────────────────────


@UNIONS
def test_a_file_or_an_object_at_one_position_is_an_error(union: str) -> None:
    schema = {"type": "object", "properties": {"doc": {union: [FILE_REF, RECORD]}}}

    found = problems(schema)

    assert found == [
        f"output_schema.properties.doc.{union}: branch 0 is a file and branch 1 can be an object. "
        "A returned object there that has a 'name' is handled as a file. "
        "Put the file and the object under different property names"
    ]


@pytest.mark.parametrize(
    "other",
    [{"type": "null"}, {"type": "string"}, {"type": "array", "items": FILE_REF}, FILE_REF],
    ids=["null", "string", "array of files", "file"],
)
def test_a_file_or_a_value_that_is_not_an_object_at_one_position_is_accepted(other: dict) -> None:
    schema = {"type": "object", "properties": {"doc": {"anyOf": [other, FILE_REF]}}}

    assert problems(schema) == []
    assert problems(schema, is_input=True) == []


def test_files_in_the_items_of_an_array_are_compared_with_the_items_of_the_other_branch() -> None:
    def attachments(items: dict) -> dict:
        return {"properties": {"attachments": {"type": "array", "items": items}}}

    assert problems({"anyOf": [attachments(FILE_REF), attachments({"type": "string"})]}) == []
    assert problems({"anyOf": [attachments({"anyOf": [FILE_REF, {"type": "null"}]}), attachments(FILE_REF)]}) == []

    found = problems({"anyOf": [attachments(FILE_REF), attachments(RECORD)]})

    assert len(found) == 1
    assert found[0].startswith("output_schema.anyOf: 'attachments[]' is a file in branch 0")


def test_a_file_deeper_in_a_branch_is_found_with_its_whole_position() -> None:
    def result(kind: dict, doc: object) -> dict:
        return {"properties": {"kind": kind, "result": {"type": "object", "properties": {"doc": doc}}}}

    constants = {"oneOf": [result({"const": "upload"}, FILE_REF), result({"const": "record"}, RECORD)]}
    no_constants = {"oneOf": [result({"type": "string"}, FILE_REF), result({"type": "string"}, RECORD)]}

    assert [message.split(" is a file")[0] for message in problems(constants)] == ["output_schema.oneOf: 'result.doc'"]
    assert problems({**constants, "required": ["kind"]}) == []
    assert [message.split(" is a file")[0] for message in problems({**no_constants, "required": ["kind"]})] == [
        "output_schema.oneOf: 'result.doc'"
    ]


def test_a_constant_that_is_required_beside_the_union_tells_the_branches_apart() -> None:
    schema = upload_or_record("oneOf", {"const": "upload"}, {"const": "record"}, required=("doc",))

    assert len(problems(schema)) == 1
    assert problems({**schema, "required": ["kind"]}) == []
    assert len(problems({**schema, "required": ["doc"]})) == 1


def test_a_constant_deeper_in_the_branches_does_not_tell_them_apart() -> None:
    def nested(kind: str, doc: object) -> dict:
        meta = {"type": "object", "properties": {"kind": {"const": kind}}, "required": ["kind"]}
        return {"properties": {"meta": meta, "doc": doc}, "required": ["meta", "doc"]}

    assert len(problems({"oneOf": [nested("upload", FILE_REF), nested("record", RECORD)]})) == 1


@pytest.mark.parametrize(
    ("file_side", "other_side", "position"),
    [
        pytest.param(
            {"properties": {"attachments": {"type": "array", "items": FILE_REF}}},
            {"properties": {"attachments": {"type": "array"}}},
            "attachments[]",
            id="array without items",
        ),
        pytest.param(
            {"properties": {"attachments": {"type": "array", "items": FILE_REF}}},
            {"properties": {"attachments": {}}},
            "attachments[]",
            id="any value where the array is",
        ),
        pytest.param(
            {"properties": {"result": {"properties": {"doc": FILE_REF}}}},
            {"properties": {"result": {"type": "object"}}},
            "result.doc",
            id="object without that property",
        ),
        pytest.param(
            {"properties": {"result": {"properties": {"doc": FILE_REF}}}},
            {"properties": {"result": True}},
            "result.doc",
            id="true where the object is",
        ),
        pytest.param(
            {"properties": {"result": {"properties": {"doc": FILE_REF}}}},
            {"properties": {"result": {"allOf": [{"type": "object"}, {"properties": {"other": {}}}]}}},
            "result.doc",
            id="allOf that leaves the property open",
        ),
        pytest.param({"type": "array", "items": FILE_REF}, {"type": "array"}, "items", id="arrays as the branches"),
        pytest.param({"type": "array", "items": FILE_REF}, {}, "items", id="an array or any value"),
    ],
)
def test_a_position_that_the_other_branch_leaves_open_is_an_error(
    file_side: dict, other_side: dict, position: str
) -> None:
    found = problems({"anyOf": [file_side, other_side]})

    assert [message.split(" is a file")[0] for message in found] == [f"output_schema.anyOf: '{position}'"]


@pytest.mark.parametrize(
    ("file_side", "other_side"),
    [
        pytest.param(
            {"properties": {"attachments": {"type": "array", "items": FILE_REF}}},
            {"properties": {"attachments": {"type": "string"}}},
            id="string where the array is",
        ),
        pytest.param(
            {"properties": {"result": {"properties": {"doc": FILE_REF}}}},
            {"properties": {"result": {"type": ["string", "null"]}}},
            id="string or null where the object is",
        ),
        pytest.param(
            {"properties": {"result": {"properties": {"doc": FILE_REF}}}},
            {"properties": {"result": {"type": "object", "allOf": [{"properties": {"doc": {"type": "string"}}}]}}},
            id="property declared in allOf",
        ),
        pytest.param({"type": "array", "items": FILE_REF}, {"type": "null"}, id="an array or null"),
        pytest.param({"type": "array", "items": FILE_REF}, {"type": "array", "items": False}, id="an empty array"),
        pytest.param({"properties": {"doc": FILE_REF}}, {}, id="any value as the other branch"),
        pytest.param({"properties": {"doc": FILE_REF}}, True, id="true as the other branch"),
        pytest.param({"properties": {"doc": FILE_REF}}, {"type": "object"}, id="object that does not declare the name"),
    ],
)
def test_a_position_that_cannot_hold_an_object_in_the_other_branch_is_accepted(
    file_side: dict, other_side: object
) -> None:
    assert problems({"anyOf": [file_side, other_side]}) == []


def test_a_file_in_all_of_or_behind_a_local_reference_is_found() -> None:
    schema = {
        "definitions": {"upload": {"properties": {"doc": FILE_REF}}},
        "anyOf": [
            {"allOf": [{"$ref": "#/definitions/upload"}, {"required": ["doc"]}]},
            {"properties": {"doc": RECORD}},
        ],
    }

    found = problems(schema)

    assert [message.split(" is a file")[0] for message in found] == ["output_schema.anyOf: 'doc'"]


def test_a_union_anywhere_in_the_schema_is_checked() -> None:
    union = {"anyOf": [FILE_REF, RECORD]}
    schema = {
        "type": "object",
        "definitions": {"entry": {"type": "object", "properties": {"doc": union}}},
        "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {"doc": union}}},
            "entry": {"$ref": "#/definitions/entry"},
        },
    }

    assert [message.split(": ")[0] for message in problems(schema)] == [
        "output_schema.definitions.entry.properties.doc.anyOf",
        "output_schema.properties.rows.items.properties.doc.anyOf",
    ]


def test_a_union_in_all_of_is_checked_but_all_of_itself_is_not_a_union() -> None:
    assert problems({"allOf": [{"properties": {"doc": FILE_REF}}, {"properties": {"doc": RECORD}}]}) == []
    assert len(problems({"allOf": [{"anyOf": [FILE_REF, RECORD]}]})) == 1


# ── Schemas that the check must leave alone ──────────────────────────────────


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(None, id="no schema"),
        pytest.param({"type": "object", "properties": {"file": FILE_REF}}, id="file with no union"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "object"}]}, id="union with no file"),
        pytest.param({"anyOf": "not a list", "oneOf": [None, 3]}, id="union that is not a list of schemas"),
        pytest.param({"default": {"anyOf": [FILE_REF, RECORD]}}, id="union in a default value"),
        pytest.param({"examples": [{"anyOf": [FILE_REF, RECORD]}]}, id="union in an example"),
        pytest.param({"enum": [{"anyOf": [FILE_REF, RECORD]}]}, id="union in an enum value"),
        pytest.param(
            {"anyOf": [{"$ref": "#/missing"}, {"$ref": "#anchor"}, RECORD]}, id="references that do not resolve"
        ),
    ],
)
def test_other_schemas_have_no_problem(schema: object) -> None:
    assert problems(schema) == []
    assert problems(schema, is_input=True) == []


def test_a_schema_that_refers_to_itself_ends() -> None:
    schema = {
        "definitions": {
            "node": {
                "type": "object",
                "properties": {
                    "doc": {"anyOf": [FILE_REF, {"type": "null"}]},
                    "children": {"type": "array", "items": {"$ref": "#/definitions/node"}},
                    "self": {"$ref": "#/definitions/loop"},
                },
            },
            "loop": {"$ref": "#/definitions/loop"},
        },
        "anyOf": [{"$ref": "#/definitions/node"}, {"$ref": "#"}, {"type": "null"}],
    }

    assert problems(schema) == []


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


def test_structure_fails_a_union_whose_branches_disagree_about_a_file(tmp_path: Path) -> None:
    pattern_union = upload_or_record(
        "oneOf", {"type": "string", "pattern": "^upload$"}, {"type": "string", "pattern": "^record$"}
    )
    path = integration(
        tmp_path,
        {"type": "object", "properties": {"source": pattern_union}},
        pattern_union,
    )

    status, messages = structure_messages(path)

    found = [(severity, message.split(": ")[0]) for severity, message in messages if "is a file in branch" in message]
    assert status == "failed"
    assert found == [
        ("error", "Action 'get_data' input_schema.properties.source.oneOf"),
        ("error", "Action 'get_data' output_schema.oneOf"),
    ]


def test_structure_accepts_a_union_whose_branches_are_told_apart(tmp_path: Path) -> None:
    constant_union = upload_or_record("oneOf", {"const": "upload"}, {"const": "record"})
    path = integration(
        tmp_path,
        {"type": "object", "properties": {"source": constant_union}},
        constant_union,
    )

    status, messages = structure_messages(path)

    assert status != "failed", messages
    assert not [message for _, message in messages if "branch" in message]
