"""Optional modules may be omitted without changing other integrations or source installs."""

import json
import zipfile
from pathlib import Path

import pytest

from hiveup.packaging import PACKAGE_OPTIONS_FILE, PackageBuildError, write_package_zip


@pytest.fixture
def package_tree(tmp_path: Path):
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    dependencies = tmp_path / "dependencies"
    for name in (
        "sqlglot/__init__.py",
        "sqlglot/parser.py",
        "sqlglot/executor/__init__.py",
        "sqlglot/executor/context.py",
        "sqlglot/executor_extra.py",
        "sqlglot/optimizer/__init__.py",
        "sqlglot-30.25.0.dist-info/METADATA",
        "other/__init__.py",
    ):
        path = dependencies / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# unchanged\n", encoding="utf-8")
    return integration, dependencies, tmp_path / "demo.zip"


def test_exclusion_removes_only_selected_submodule_and_preserves_installed_files(package_tree):
    integration, dependencies, output = package_tree
    (integration / PACKAGE_OPTIONS_FILE).write_text(
        json.dumps({"exclude_dependencies": ["sqlglot/executor"]}), encoding="utf-8"
    )
    write_package_zip(integration, output, dependencies)
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        assert not any(name.startswith("dependencies/sqlglot/executor/") for name in names)
        assert "dependencies/sqlglot/parser.py" in names
        assert "dependencies/sqlglot/executor_extra.py" in names
        assert "dependencies/sqlglot/optimizer/__init__.py" in names
        assert "dependencies/sqlglot-30.25.0.dist-info/METADATA" in names
        assert "dependencies/other/__init__.py" in names
        assert PACKAGE_OPTIONS_FILE not in names
        assert archive.read("demo.py") == (integration / "demo.py").read_bytes()
    assert (dependencies / "sqlglot/executor/context.py").read_text(encoding="utf-8") == "# unchanged\n"

    other_integration = integration.parent / "other-integration"
    other_integration.mkdir()
    write_package_zip(other_integration, output, dependencies)
    with zipfile.ZipFile(output) as archive:
        assert "dependencies/sqlglot/executor/context.py" in archive.namelist()


def test_exact_file_exclusion_keeps_sibling_files(package_tree):
    integration, dependencies, output = package_tree
    (integration / PACKAGE_OPTIONS_FILE).write_text(
        json.dumps({"exclude_dependencies": ["sqlglot/executor/context.py"]}), encoding="utf-8"
    )
    write_package_zip(integration, output, dependencies)
    with zipfile.ZipFile(output) as archive:
        assert "dependencies/sqlglot/executor/context.py" not in archive.namelist()
        assert "dependencies/sqlglot/executor/__init__.py" in archive.namelist()


@pytest.mark.parametrize(
    "options",
    [
        [],
        {},
        {"exclude_dependencies": "sqlglot/executor"},
        {"exclude_dependencies": [None]},
        {"exclude_dependencies": ["sqlglot"]},
        {"exclude_dependencies": ["../sqlglot/executor"]},
        {"exclude_dependencies": ["/sqlglot/executor"]},
        {"exclude_dependencies": ["C:/sqlglot/executor"]},
        {"exclude_dependencies": ["sqlglot\\executor"]},
        {"exclude_dependencies": ["sqlglot//executor"]},
        {"exclude_dependencies": ["sqlglot/./executor"]},
        {"exclude_dependencies": ["sqlglot/*"]},
        {"exclude_dependencies": ["sqlglot/executor/.."]},
        {"exclude_dependencies": ["sqlglot/executor/"]},
        {"exclude_dependencies": ["sqlglot-30.25.0.dist-info/METADATA"]},
        {"exclude_dependencies": [], "unknown": True},
    ],
)
def test_invalid_options_fail_without_overwriting_existing_zip(package_tree, options):
    integration, dependencies, output = package_tree
    output.write_bytes(b"previous build")
    (integration / PACKAGE_OPTIONS_FILE).write_text(json.dumps(options), encoding="utf-8")
    with pytest.raises(PackageBuildError):
        write_package_zip(integration, output, dependencies)
    assert output.read_bytes() == b"previous build"


@pytest.mark.parametrize("dependencies_present", [True, False])
def test_unmatched_exclusions_fail_closed(package_tree, dependencies_present):
    integration, dependencies, output = package_tree
    (integration / PACKAGE_OPTIONS_FILE).write_text(
        json.dumps({"exclude_dependencies": ["sqlglot/renamed_executor"]}), encoding="utf-8"
    )
    with pytest.raises(PackageBuildError, match="matched no packaged files"):
        write_package_zip(integration, output, dependencies if dependencies_present else None)
    assert not output.exists()


def test_invalid_json_fails_closed(package_tree):
    integration, dependencies, output = package_tree
    (integration / PACKAGE_OPTIONS_FILE).write_text("{", encoding="utf-8")
    with pytest.raises(PackageBuildError, match="Could not read"):
        write_package_zip(integration, output, dependencies)


def test_symlinked_options_are_rejected(package_tree, require_symlink_support):
    integration, dependencies, output = package_tree
    target = integration.parent / "options.json"
    target.write_text('{"exclude_dependencies": []}', encoding="utf-8")
    (integration / PACKAGE_OPTIONS_FILE).symlink_to(target)
    with pytest.raises(PackageBuildError, match="non-symlink"):
        write_package_zip(integration, output, dependencies)
