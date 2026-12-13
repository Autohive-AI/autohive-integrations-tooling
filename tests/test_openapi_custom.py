"""Offline regeneration, isolation and SDK tests for custom Python actions."""

import json
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest
from autohive_integrations_sdk import ResultType

from hiveup.openapi import GenerationError, generate
from hiveup.openapi.generator import load_document
from hiveup.openapi.provenance import annotate_changes
from hiveup.packaging import write_package_zip
from test_openapi_generator import EXAMPLES, context, load_generated

pytestmark = pytest.mark.unit


@pytest.fixture
def recipe(tmp_path):
    root = shutil.copytree(EXAMPLES / "custom", tmp_path / "recipe")
    return load_document(root / "workflow.yaml")


def build(workflow, out, name="billing-demo"):
    return generate(load_document(EXAMPLES / "customers.openapi.yaml"), name, out, workflow)


def contents(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def run_tests(out):
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q", "-m", "unit", "-o", "asyncio_mode=auto"],
        cwd=out,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_mixed_build_repeatable_and_packaged(recipe, tmp_path):
    root = recipe.source_path.parent
    original = contents(root)
    out = tmp_path / "first"
    config = build(recipe, out)
    assert set(config["actions"]) == {"search_customers", "total_invoices"}
    assert "python" not in config["actions"]["total_invoices"]
    build(recipe, tmp_path / "second")
    files = contents(out)
    assert files == contents(tmp_path / "second")
    assert files["custom_actions/total_invoices.py"] == original["handlers/total_invoices.py"]
    assert files["tests/test_custom_total_invoices_1_unit.py"] == original["tests/test_total_invoices.py"]
    assert annotate_changes(out, check=True) == []
    manifest = json.loads(files[".hiveup-openapi.json"])
    record = manifest["custom_actions"]["total_invoices"]
    assert record["sources"]["custom_actions/total_invoices.py"]["path"] == "handlers/total_invoices.py"
    archive = tmp_path / "billing.zip"
    write_package_zip(out, archive, None)
    with ZipFile(archive) as package:
        assert package.read("custom_actions/total_invoices.py") == original["handlers/total_invoices.py"]
        assert not any(name.startswith("tests/") for name in package.namelist())
    run_tests(out)
    assert contents(root) == original


@pytest.mark.asyncio
async def test_rebuild_isolated_handlers_and_output_validation(recipe, tmp_path):
    del recipe["actions"]["search_customers"]
    first = tmp_path / "first"
    second = tmp_path / "second"
    build(recipe, first, "first-api")
    handler = recipe.source_path.parent / "handlers/total_invoices.py"
    handler.write_text(handler.read_text().replace('data={"totals": totals}', 'data={"totals": "invalid"}'))
    build(recipe, second, "second-api")
    _, a = load_generated(first)
    _, b = load_generated(second)
    args = {"invoices": [{"currency": "USD", "amount": 9}]}
    assert (await b.execute_action("total_invoices", args, context())).type == ResultType.VALIDATION_ERROR
    assert (await a.execute_action("total_invoices", args, context())).result.data == {"totals": {"USD": 9}}
    assert (await a.execute_action("total_invoices", {}, context())).type == ResultType.VALIDATION_ERROR
    run_tests(first)


def test_generation_does_not_execute_recipe_and_edits_are_tracked(recipe, tmp_path):
    path = recipe.source_path.parent / "handlers/total_invoices.py"
    path.write_text("raise RuntimeError('must never run at build time')\n" + path.read_text())
    out = tmp_path / "out"
    build(recipe, out)
    copied = out / "custom_actions/total_invoices.py"
    copied.write_text("# edited\n" + copied.read_text())
    with pytest.raises(GenerationError, match="annotations"):
        annotate_changes(out, check=True)
    annotate_changes(out)
    annotate_changes(out, check=True)
    assert "custom_actions/total_invoices.py" in (out / "billing_demo.py").read_text()
    with pytest.raises(GenerationError, match="already exists"):
        build(recipe, out)
    assert "Modified after initial generation" in copied.read_text()
    assert "# edited" in copied.read_text()
    build(recipe, tmp_path / "fresh")
    assert (tmp_path / "fresh/custom_actions/total_invoices.py").read_bytes() == path.read_bytes()


def test_custom_override_precedes_unsupported_operation(recipe, tmp_path):
    spec = load_document(EXAMPLES / "customers.openapi.yaml")
    spec["paths"]["/totals"] = {"get": {"operationId": "totalInvoices", "deprecated": True}}
    recipe["endpoint_filters"] = {}
    config = generate(spec, "billing-demo", tmp_path / "out", recipe)
    assert "total_invoices" in config["actions"]
    del recipe["actions"]["total_invoices"]
    with pytest.raises(GenerationError, match="Deprecated"):
        generate(spec, "billing-demo", tmp_path / "invalid", recipe)
    del recipe["endpoint_filters"]
    build(recipe, tmp_path / "fresh")
    assert not (tmp_path / "fresh/custom_actions").exists()


@pytest.mark.parametrize(
    "key,value",
    [
        ("file", "../outside.py"),
        ("file", "C:/outside.py"),
        ("file", "/tmp/handler.py"),
        ("file", "unknown.py"),
        ("handler", "UnknownHandler"),
        ("handler", "invalid-name"),
        ("contract", "workflow.yaml"),
        ("tests", []),
        ("tests", ["tests/test_total_invoices.py"] * 2),
        ("tests", ["../external.py"]),
        ("tests", ["handlers/total_invoices.py"]),
    ],
)
def test_bad_custom_settings_fail_before_output(recipe, tmp_path, key, value):
    recipe["actions"]["total_invoices"]["python"][key] = value
    with pytest.raises(GenerationError):
        build(recipe, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "old,new",
    [
        ("async def execute", "def execute"),
        ("inputs, context", "inputs"),
        ("ActionHandler):", "object):"),
        ("class TotalInvoices", "bad syntax"),
        ("from autohive_integrations_sdk", "from .other"),
    ],
)
def test_invalid_handler(recipe, tmp_path, old, new):
    path = recipe.source_path.parent / "handlers/total_invoices.py"
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(GenerationError):
        build(recipe, tmp_path / "out")


def test_contract_and_action_forms(recipe, tmp_path):
    recipe["actions"]["total_invoices"]["operation"] = "searchCustomers"
    with pytest.raises(GenerationError, match="cannot mix"):
        build(recipe, tmp_path / "out")
    del recipe["actions"]["total_invoices"]["operation"]
    contract = recipe.source_path.parent / "contracts/total_invoices.yaml"
    contract.write_text("input_schema: {type: object}\noutput_schema: {type: integer}")
    with pytest.raises(GenerationError, match="output_schema"):
        build(recipe, tmp_path / "out")
    with pytest.raises(GenerationError, match="load_document"):
        build(dict(recipe), tmp_path / "out")
