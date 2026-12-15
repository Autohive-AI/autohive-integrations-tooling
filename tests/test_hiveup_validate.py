import sys
import json
import os
import re
import shutil
import struct
import subprocess
import tomllib
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import hiveup.cli as cli  # noqa: E402
from hiveup.cli import _emit_github_annotations, _report_dirs, _write_github_outputs, app, run_validation  # noqa: E402
from hiveup import __version__  # noqa: E402
from hiveup.checks.readme import check_readme  # noqa: E402
from hiveup.checks.static import _legacy_check, check_security, check_syntax  # noqa: E402
from hiveup.checks.structure import (  # noqa: E402
    ENTRY_POINT_IDENTIFIER_MESSAGE,
    RESERVED_ENTRY_POINT_MESSAGE,
    ROOT_ENTRY_POINT_MESSAGE,
    arrays_without_items,
    get_integration_folders,
    validate as validate_structure,
)
from hiveup.checks.tests import get_integration_dirs, parse_results, print_table  # noqa: E402
from hiveup.core.discovery import changed_integrations, discover_integrations  # noqa: E402
from hiveup.core.results import CheckMessage, CheckResult, ValidationReport  # noqa: E402
from hiveup.packaging import (  # noqa: E402
    TARGET_PLATFORMS,
    TARGET_PYTHON_VERSION,
    PackageBuildError,
    build_package,
    install_dependencies,
    write_package_zip,
)
from hiveup.render.console import render_report  # noqa: E402
from hiveup.render.markdown import render_markdown  # noqa: E402


EXAMPLES = Path(__file__).resolve().parent / "examples"
ROOT = Path(__file__).resolve().parents[1]


def test_package_identity_and_version_have_one_source_of_truth() -> None:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert metadata["project"]["name"] == "hiveup"
    assert metadata["project"]["dynamic"] == ["version"]
    assert "version" not in metadata["project"]
    assert metadata["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "hiveup.__version__"}
    assert __version__ == "2.5.5"


def test_action_passes_expression_inputs_via_environment_without_shell_evaluation(tmp_path: Path) -> None:
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    install_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Install hiveup")
    ci_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Run hiveup CI validation")
    assert "${{ github.action_path }}" not in install_step["run"]
    assert "${{ inputs." not in ci_step["run"]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    captured = tmp_path / "arguments.json"
    fake_hiveup = bin_dir / "hiveup"
    fake_hiveup.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "open(os.environ['CAPTURED_ARGS'], 'w').write(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_hiveup.chmod(0o755)
    injected = tmp_path / "injected"
    environment = os.environ.copy()
    environment.update(
        CAPTURED_ARGS=str(captured),
        GITHUB_OUTPUT=str(tmp_path / "github-output"),
        HIVEUP_BASE_REF=f'main"; touch {injected}; #',
        HIVEUP_COMMIT="abc123",
        HIVEUP_DIRECTORIES=f"safe;touch {injected} 'quoted path' $(touch {injected}) *.py",
        HIVEUP_RUNNER_TEMP=str(tmp_path),
        PATH=f"{bin_dir}{os.pathsep}{environment['PATH']}",
    )

    bash = os.environ.get("HIVEUP_TEST_BASH") or shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is not available")
    try:
        probe = subprocess.run([bash, "-c", "exit 0"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"Bash is not usable: {exc}")
    if probe.returncode != 0:
        pytest.skip("Bash is not usable")

    result = subprocess.run([bash, "-c", ci_step["run"]], env=environment, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert not injected.exists()
    arguments = json.loads(captured.read_text(encoding="utf-8"))
    assert arguments[:4] == ["ci", "--base-ref", environment["HIVEUP_BASE_REF"], "safe;touch"]
    assert "$(touch" in arguments
    assert "*.py" in arguments
    assert "--sdk-gate" not in arguments


@pytest.mark.parametrize(
    ("value", "returncode", "gated"),
    [("true", 0, True), ("false", 0, False), ("", 0, False), ("yes", 1, False)],
)
def test_action_passes_sdk_gate_only_when_enabled(tmp_path: Path, value: str, returncode: int, gated: bool) -> None:
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["sdk_gate"]["default"] == "false"
    ci_step = next(step for step in action["runs"]["steps"] if step.get("name") == "Run hiveup CI validation")
    assert ci_step["env"]["HIVEUP_SDK_GATE"] == "${{ inputs.sdk_gate }}"

    bash = os.environ.get("HIVEUP_TEST_BASH") or shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is not available")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    captured = tmp_path / "arguments.json"
    fake_hiveup = bin_dir / "hiveup"
    fake_hiveup.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "open(os.environ['CAPTURED_ARGS'], 'w').write(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    fake_hiveup.chmod(0o755)
    environment = os.environ.copy()
    environment.update(
        CAPTURED_ARGS=str(captured),
        GITHUB_OUTPUT=str(tmp_path / "github-output"),
        HIVEUP_BASE_REF="origin/master",
        HIVEUP_COMMIT="abc123",
        HIVEUP_DIRECTORIES="",
        HIVEUP_RUNNER_TEMP=str(tmp_path),
        HIVEUP_SDK_GATE=value,
        PATH=f"{bin_dir}{os.pathsep}{environment['PATH']}",
    )

    result = subprocess.run([bash, "-c", ci_step["run"]], env=environment, capture_output=True, text=True)

    assert result.returncode == returncode, result.stderr
    if returncode:
        assert "sdk_gate must be 'true' or 'false'" in result.stdout
        assert not captured.exists()
    else:
        assert ("--sdk-gate" in json.loads(captured.read_text(encoding="utf-8"))) is gated


def test_validate_static_checks_pass_good_integration() -> None:
    report = run_validation(
        [EXAMPLES / "good-integration"],
        only={"syntax", "imports", "json", "sync", "fetch"},
    )

    assert report.exit_code() == 0
    assert {(result.check, result.status) for result in report.results} == {
        ("syntax", "passed"),
        ("imports", "passed"),
        ("json", "passed"),
        ("sync", "passed"),
        ("fetch", "passed"),
    }


def test_syntax_check_does_not_write_bytecode(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")

    report = check_syntax(integration)

    assert report.status == "passed"
    assert not (integration / "__pycache__").exists()
    assert not list(integration.rglob("*.pyc"))


def test_syntax_check_honors_python_encoding_cookie(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_bytes(b"# -*- coding: latin-1 -*-\nVALUE = 'caf\xe9'\n")

    report = check_syntax(integration)

    assert report.status == "passed"
    assert not list(integration.rglob("*.pyc"))


def test_syntax_check_reports_unreadable_source_as_processing_error(tmp_path: Path, monkeypatch) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    locked = integration / "locked.py"
    locked.touch()
    read_bytes = Path.read_bytes

    def deny_locked_file(path: Path) -> bytes:
        if path == locked:
            raise PermissionError(13, "Permission denied", str(path))
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", deny_locked_file)

    report = check_syntax(integration)

    assert report.status == "error"
    assert report.messages[0].file is not None and report.messages[0].file.endswith("locked.py")
    assert "Could not read Python source: [Errno 13] Permission denied" in report.messages[0].message


def test_validate_reports_config_sync_failures() -> None:
    report = run_validation([EXAMPLES / "config-mismatch"], only={"sync"})

    assert report.exit_code() == 1
    assert report.results[0].check == "sync"
    assert report.results[0].status == "failed"
    assert any("defined in config.json" in message.message for message in report.results[0].messages)


def test_legacy_check_exception_is_processing_error_and_validation_continues(tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "broken.py").write_text("VALUE = 1\n", encoding="utf-8")
    (broken / "config.json").write_text(
        json.dumps({"entry_point": "broken.py", "actions": []}),
        encoding="utf-8",
    )

    report = run_validation([broken, EXAMPLES / "good-integration"], only={"sync"})

    assert report.exit_code() == 2
    assert [(result.integration, result.status) for result in report.results] == [
        ("broken", "error"),
        ("good-integration", "passed"),
    ]
    assert report.results[0].messages[0].message == "'list' object has no attribute 'items'"


def test_validate_rejects_unknown_check() -> None:
    report = run_validation([EXAMPLES / "good-integration"], only={"not-a-check"})

    assert report.exit_code() == 2
    assert report.results[0].check == "selection"
    assert "Unknown check" in report.results[0].messages[0].message


def test_explicit_missing_directory_is_processing_error(tmp_path: Path) -> None:
    report = run_validation([tmp_path / "missing-integration"], only={"structure"})

    assert report.exit_code() == 2
    assert report.results[0].check == "discovery"
    assert "does not exist" in report.results[0].messages[0].message


def test_explicit_skipped_directory_is_validated_instead_of_silently_dropped(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()

    report = run_validation([docs], only={"structure"})

    assert report.exit_code() == 1
    assert len(report.results) == 1
    assert report.results[0].integration == "docs"
    assert report.results[0].status == "failed"
    assert any("Missing required file: config.json" in message.message for message in report.results[0].messages)


def test_discovery_includes_candidate_dir_missing_config(tmp_path: Path) -> None:
    candidate = tmp_path / "new-integration"
    candidate.mkdir()
    (candidate / "main.py").write_text("print('hello')\n", encoding="utf-8")

    assert discover_integrations(tmp_path) == [candidate.resolve()]


def test_discovery_scans_children_when_repository_root_has_python_files(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text("ROOT_FIXTURE = True\n", encoding="utf-8")
    (tmp_path / "setup.py").write_text("# Repository tooling\n", encoding="utf-8")
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()
    (alpha / "config.json").write_text("{}\n", encoding="utf-8")
    (beta / "config.json").write_text("{}\n", encoding="utf-8")

    assert discover_integrations(tmp_path) == [alpha.resolve(), beta.resolve()]


def test_discovery_selects_root_when_it_has_integration_config(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text("{}\n", encoding="utf-8")
    child = tmp_path / "nested"
    child.mkdir()
    (child / "config.json").write_text("{}\n", encoding="utf-8")

    assert discover_integrations(tmp_path) == [tmp_path.resolve()]


def test_discovery_entry_points_share_ignored_directories_and_candidate_rules(
    tmp_path: Path, monkeypatch
) -> None:
    ignored = tmp_path / "docs"
    candidate = tmp_path / "candidate"
    configured = tmp_path / "configured"
    for directory in (ignored, candidate, configured):
        directory.mkdir()
    (ignored / "config.json").write_text("{}\n", encoding="utf-8")
    (candidate / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    (configured / "config.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert discover_integrations(tmp_path) == [candidate.resolve(), configured.resolve()]
    assert get_integration_folders(tmp_path) == [candidate, configured]
    assert get_integration_dirs([]) == [Path("configured")]


def test_changed_discovery_includes_new_top_level_dir_without_config(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True)
    base_ref = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    candidate = tmp_path / "new-integration"
    candidate.mkdir()
    (candidate / "main.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "add", "new-integration/main.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add integration"], cwd=tmp_path, check=True)

    assert changed_integrations(tmp_path, base_ref) == [candidate.resolve()]


def test_changed_discovery_ignores_changes_made_only_on_base_branch(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "config.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-q", "-c", "feature"], cwd=tmp_path, check=True)
    feature = tmp_path / "feature-integration"
    feature.mkdir()
    (feature / "config.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feature change"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-q", "main"], cwd=tmp_path, check=True)
    (shared / "config.json").write_text('{"base": true}\n', encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base-only change"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-q", "feature"], cwd=tmp_path, check=True)

    assert changed_integrations(tmp_path, "main") == [feature.resolve()]


def test_readme_check_ignores_readme_change_made_only_on_base_branch(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-q", "-c", "feature"], cwd=tmp_path, check=True)
    integration = tmp_path / "new-integration"
    integration.mkdir()
    (integration / "config.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add integration"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-q", "main"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("base branch update\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "update readme on base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-q", "feature"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)

    exit_code = check_readme("main", ["new-integration"])

    assert exit_code == 1
    assert "README.md was NOT updated" in capsys.readouterr().out


def test_import_check_does_not_execute_local_package_init(tmp_path: Path) -> None:
    integration = tmp_path / "side-effect-integration"
    package = integration / "provider"
    package.mkdir(parents=True)
    marker = tmp_path / "import-side-effect"
    (package / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )
    (package / "client.py").write_text("VALUE = 1\n", encoding="utf-8")
    (integration / "main.py").write_text("import provider.client\n", encoding="utf-8")

    report = run_validation([integration], only={"imports"})

    assert report.exit_code() == 0
    assert not marker.exists()


def test_import_processing_error_uses_exit_code_2(tmp_path: Path) -> None:
    integration = tmp_path / "bad-python"
    integration.mkdir()
    (integration / "main.py").write_text("import os\nif True print('bad')\n", encoding="utf-8")

    report = run_validation([integration], only={"imports"})

    assert report.exit_code() == 2
    assert report.results[0].status == "error"


def test_ruff_config_is_bundled_package_data() -> None:
    from hiveup.checks.static import RUFF_CONFIG

    assert RUFF_CONFIG.is_file()
    assert RUFF_CONFIG.parent.name == "data"


def test_validate_json_output_is_valid_json() -> None:
    report = run_validation([EXAMPLES / "good-integration"], only={"json"})

    encoded = json.dumps(report.to_dict())

    assert json.loads(encoded)["exit_code"] == 0


def test_console_renders_raw_unit_test_failure_output(capsys) -> None:
    report = ValidationReport(
        [
            CheckResult(
                check="tests",
                integration="demo",
                status="failed",
                messages=[CheckMessage("error", "Unit tests failed", fix_hint="Run: hiveup test demo")],
                raw_output="FAILED tests/test_demo_unit.py::test_demo\nAssertionError: expected 2, got 1",
            )
        ]
    )

    render_report(report)

    output = capsys.readouterr().out
    assert "FAILED tests/test_demo_unit.py::test_demo" in output
    assert "AssertionError: expected 2, got 1" in output


def test_markdown_renders_pre_hiveup_plain_text_check_output() -> None:
    report = ValidationReport(
        [
            CheckResult(
                check="structure",
                integration="github",
                status="warning",
                messages=[CheckMessage("warning", "SDK version is deprecated")],
            ),
            CheckResult(check="syntax", integration="github", status="passed", duration_s=0.01),
            CheckResult(
                check="format",
                integration="github",
                status="passed",
                duration_s=0.02,
                raw_output="\x1b[32m11 files already formatted\x1b[0m",
            ),
            CheckResult(
                check="security",
                integration="github",
                status="passed",
                raw_output=(
                    "[tester]\tWARNING\tnosec encountered (B105), but no failed test on file "
                    "/home/runner/work/autohive-integrations/autohive-integrations/github/tests/conftest.py:17\n"
                    "[tester]\tWARNING\tnosec encountered (B105), but no failed test on file "
                    "/home/runner/work/autohive-integrations/autohive-integrations/github/tests/conftest.py:18"
                ),
            ),
            CheckResult(
                check="sync",
                integration="github",
                status="warning",
                messages=[CheckMessage("warning", "⚠️ SDK input drift is historic")],
                raw_output="⚠️ SDK input drift is historic",
            ),
        ]
    )

    output = render_markdown(report)

    assert "<details><summary>⚠️ Structure Check output</summary>\n\n```text" in output
    assert "Warnings (1):\n  ⚠️ SDK version is deprecated" in output
    assert "⚠️ Validation passed with warnings - please review" in output
    assert "<details><summary>⚠️ Code Check output</summary>\n\n```text" in output
    assert "Checking: github" in output
    assert "🐍 Checking Python syntax...\n   ✅ Syntax OK" in output
    assert "🎨 Checking formatting with ruff...\n   ✅ Formatting OK" in output
    assert "🔒 Scanning for security issues with bandit...\n   ✅ Security OK\n   Warnings:" in output
    assert "⚠️ nosec encountered (B105) in github/tests/conftest.py:17" in output
    assert "⚠️ nosec encountered (B105) in github/tests/conftest.py:18" in output
    assert "/home/runner/work" not in output
    assert "🔗 Checking config-code sync..." in output
    assert "   ⚠️ SDK input drift is historic" in output
    assert "   ✅ Config-code sync OK" in output
    assert "✅ CODE CHECK PASSED" in output
    assert "#### Results" not in output
    assert "<summary>📋" not in output
    assert "11 files already formatted" not in output
    assert "\x1b" not in output


def test_markdown_summarizes_tests_and_includes_failure_detail() -> None:
    report = ValidationReport(
        [
            CheckResult(
                check="tests",
                integration="github",
                status="failed",
                duration_s=0.88,
                messages=[CheckMessage("error", "Unit tests failed")],
                raw_output=(
                    "FAILED tests/test_github_unit.py::test_demo\n"
                    "TOTAL  745  91  88%\n"
                    "103 passed, 1 failed in 0.88s"
                ),
            )
        ]
    )

    output = render_markdown(report)

    assert "<details><summary>❌ Tests Check output</summary>" in output
    assert re.search(r"github\s+103/104\s+88%\s+❌ Failed", output)
    assert "github — failure detail" in output
    assert "FAILED tests/test_github_unit.py::test_demo" in output
    assert "❌ Tests failed: github" in output


@pytest.mark.parametrize(
    ("total", "duration", "subtests"),
    [
        ("TOTAL 31 7 77%", "0.27s", ""),
        ("TOTAL 31 7 12 3 73.91%", "60.05s (0:01:00)", ""),
        (
            "TOTAL 31 7 12 3 73.91%",
            "86400.05s (1 day, 0:00:00)",
            ", 3 subtests passed, 1 subtests failed, 2 subtests skipped",
        ),
    ],
)
def test_console_and_markdown_share_pytest_counts_and_coverage(
    total: str, duration: str, subtests: str, capsys
) -> None:
    raw = (
        f"Captured stdout: 999 passed, 888 failed\n\x1b[33m{total}\x1b[0m\n"
        f"=== 2 failed, 13 passed{subtests} in {duration} ===\n"
        "17 passed validation checks\n23 failed connection attempts\n1 warning was noted\n"
    )
    passed, failed, coverage = parse_results(raw)
    assert (passed, failed, coverage) == (13, 2, total.split()[-1])

    print_table([("demo", f"{passed}/{passed + failed}", coverage, "❌ Failed", "fail")], {"demo": raw})
    console = capsys.readouterr().out
    markdown = render_markdown(ValidationReport([CheckResult("tests", "demo", "failed", raw_output=raw)]))
    for output in (console, markdown):
        assert re.search(r"demo\s+13/15\s+" + re.escape(coverage) + r"\s+❌ Failed", output)
        assert "demo — failure detail" in output


def test_test_tables_align_all_statuses_by_displayed_width(capsys) -> None:
    statuses = ["passed", "warning", "failed", "error", "skipped"]
    labels = ["✅ Passed", "⚠️ Warning", "❌ Failed", "💥 Error", "⏭️ Skipped"]
    names = ["界", "é", "short", "long-integration-name", "last"]
    results = [
        CheckResult("tests", name, status, raw_output="1 passed in 0.01s") for name, status in zip(names, statuses)
    ]
    rows = [
        (name, "1/1", "n/a", label, "fail" if status in {"failed", "error"} else "pass")
        for name, status, label in zip(names, statuses, labels)
    ]
    print_table(rows, {})
    console = capsys.readouterr().out
    markdown = render_markdown(ValidationReport(results))

    # Independent widths for the exact glyphs used here: CJK/emoji occupy two cells;
    # the combining accent occupies none, and the two variation-selector pairs two.
    def displayed_width(value: str) -> int:
        for glyph, replacement in [("界", "XX"), ("é", "e"), ("✅", "XX"), ("❌", "XX"), ("💥", "XX")]:
            value = value.replace(glyph, replacement)
        return len(value)

    tables = []
    for output in (console, markdown):
        lines = output.splitlines()
        start = next(index for index, line in enumerate(lines) if line.startswith("Integration"))
        table = lines[start : start + len(results) + 4]
        assert len({displayed_width(line) for line in table}) == 1
        tables.append(table)
    assert tables[0] == tables[1]

    render_report(ValidationReport(results))
    summary = capsys.readouterr().out.split("Details")[0]
    time_columns = [displayed_width(line[: line.index("0.00s")]) for line in summary.splitlines() if "0.00s" in line]
    assert len(set(time_columns)) == 1


@pytest.mark.parametrize(("status", "exit_code"), [("warning", 0), ("error", 2), ("skipped", 0), ("failed", 1)])
@pytest.mark.parametrize("mixed", [False, True])
def test_ci_writes_reports_with_unavailable_test_counts(
    status: str, exit_code: int, mixed: bool, tmp_path: Path, monkeypatch, capsys
) -> None:
    results = [CheckResult("tests", "uncounted", status, messages=[CheckMessage("info", "No counts available")])]
    if mixed:
        results.append(CheckResult("tests", "counted", "passed", raw_output="2 passed in 0.01s"))
    report = ValidationReport(results)
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: report)
    comment = tmp_path / "comment.md"
    outputs = tmp_path / "outputs"
    result = CliRunner().invoke(app, ["ci", "uncounted", "--comment-file", str(comment), "--output-file", str(outputs)])
    assert result.exit_code == exit_code, result.output
    markdown = comment.read_text()
    assert "uncounted" in markdown
    assert re.search(r"Total\s+" + ("2/2" if mixed else "n/a") + r"\s+", markdown)
    assert "tests_output<<" in outputs.read_text()
    print_table([("uncounted", "n/a", "n/a", "⚠️ Warning", "pass")], {})
    assert re.search(r"Total\s+n/a\s+", capsys.readouterr().out)


def test_test_totals_include_each_counted_integration_once(capsys) -> None:
    results = [
        CheckResult("tests", "alpha", "passed", raw_output="1 passed in 0.01s"),
        CheckResult("tests", "beta", "failed", raw_output="3 failed, 1 passed in 0.01s"),
        CheckResult("tests", "gamma", "passed", raw_output="1 passed in 0.01s"),
        CheckResult("tests", "uncounted", "warning"),
    ]
    print_table(
        [
            ("alpha", "1/1", "n/a", "✅ Passed", "pass"),
            ("beta", "1/4", "n/a", "❌ Failed", "fail"),
            ("gamma", "1/1", "n/a", "✅ Passed", "pass"),
            ("uncounted", "n/a", "n/a", "⚠️ Warning", "pass"),
        ],
        {},
    )
    for output in (capsys.readouterr().out, render_markdown(ValidationReport(results))):
        assert re.search(r"^Total\s+3/6\s+❌ Some failed\s*$", output, re.MULTILINE)


@pytest.mark.parametrize("backticks", [0, 3, 4, 5, 12])
def test_markdown_fences_exceed_every_backtick_run(backticks: int) -> None:
    body = "prefix\n" + "`" * backticks + "\nsuffix"
    output = render_markdown(ValidationReport([CheckResult("readme", "demo", "passed", raw_output=body)]))
    section = output.split("README Check output</summary>\n\n", 1)[1].split("</details>", 1)[0]
    opening, *_, closing, blank = section.splitlines()
    assert opening == "`" * max(3, backticks + 1) + "text"
    assert closing == opening.removesuffix("text")
    assert blank == ""
    assert body in section


@pytest.mark.parametrize("check", ["readme", "version"])
def test_markdown_attributes_each_legacy_block_only_for_multiple_integrations(check: str) -> None:
    first = CheckResult(check, "alpha", "passed", raw_output="First raw result")
    second = CheckResult(check, "beta", "skipped")
    third = CheckResult(check, "gamma", "passed")
    single = render_markdown(ValidationReport([first]))
    multiple = render_markdown(ValidationReport([first, second, third]))
    assert "Integration: alpha" not in single
    assert "Integration: alpha\nFirst raw result" in multiple
    assert "Integration: beta\nSkipped." in multiple
    assert "Integration: gamma\nPassed." in multiple


def test_markdown_preserves_per_integration_code_warnings_and_failures() -> None:
    report = ValidationReport(
        [
            CheckResult("sync", "alpha", "warning", messages=[CheckMessage("warning", "alpha warning")]),
            CheckResult("syntax", "alpha", "passed"),
            CheckResult(
                "lint", "beta", "failed", messages=[CheckMessage("error", "beta failure")], raw_output="beta detail"
            ),
            CheckResult("format", "gamma", "passed"),
        ]
    )
    output = render_markdown(report)
    assert "| Code | ❌ Failed |" in output
    alpha, beta, gamma = output.split("Checking: ")[1:]
    assert "alpha warning" in alpha and "CODE CHECK PASSED" in alpha
    assert "beta failure" not in alpha
    assert "beta failure" in beta and "beta detail" in beta and "CODE CHECK FAILED" in beta
    assert "alpha warning" not in beta
    assert "CODE CHECK PASSED" in gamma and "CODE CHECK FAILED" not in gamma


@pytest.mark.parametrize(
    ("message", "raw"),
    [
        ("invalid action", "invalid action"),
        ("invalid action", "  invalid action  "),
        ("invalid action", "\x1b[31minvalid action\x1b[0m"),
        (" \x1b[31minvalid action\x1b[0m ", "  invalid action\t"),
    ],
)
def test_diagnostic_duplicates_match_across_markdown_action_and_console(
    message: str, raw: str, tmp_path: Path, capsys
) -> None:
    result = CheckResult(
        "sync",
        "demo",
        "failed",
        messages=[CheckMessage("error", message)],
        raw_output=raw + "\ninvalid action has different details",
    )
    report = ValidationReport([result])
    output_file = tmp_path / "outputs"
    _write_github_outputs(output_file, report, comment_file=None, dirs="demo")
    render_report(report)
    for output in (render_markdown(report), output_file.read_text(), capsys.readouterr().out):
        assert output.count("invalid action") == 2
        assert "invalid action has different details" in output
    assert report.to_dict()["results"][0]["raw_output"] == raw + "\ninvalid action has different details"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("/home/runner/work/repo/repo/shared/helper.py", "shared/helper.py"),
        ("/tmp/test/demo/tests/test_demo_unit.py", "demo/tests/test_demo_unit.py"),
        ("C:\\venv\\Lib\\site-packages\\vendor\\helper.py", "vendor/helper.py"),
        ("C:\\Users\\developer\\unknown\\helper.py", "helper.py"),
        ("/private/unknown/helper.py", "helper.py"),
        ("//server/private/unknown/helper.py", "helper.py"),
        ("relative/helper.py", "relative/helper.py"),
    ],
)
@pytest.mark.parametrize("header", ["warnings summary", "warnings summary (final)"])
def test_warning_sources_are_portable(source: str, expected: str, header: str, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_WORKSPACE", "/home/runner/work/repo/repo")
    raw = (
        f"=== {header} ===\ndemo/tests/test_demo_unit.py::test_warns\n"
        f"  {source}:17: UserWarning: distinct warning\n-- Docs: warnings\n1 passed in 0.01s"
    )
    output = render_markdown(ValidationReport([CheckResult("tests", "demo", "passed", raw_output=raw)]))
    assert f"Source: {expected}:17" in output
    if source != expected:
        assert source not in output
    assert "Affected tests:" in output


def test_unknown_warning_paths_do_not_collapse_distinct_sources() -> None:
    raw = "=== warnings summary ===\n"
    for directory in ("one", "two"):
        raw += f"  /unknown/{directory}/helper.py:7: UserWarning: identical message\n\n"
    raw += "-- Docs: warnings\n2 passed in 0.01s"
    output = render_markdown(ValidationReport([CheckResult("tests", "demo", "passed", raw_output=raw)]))
    assert output.count("UserWarning — 1 occurrence") == 2
    assert "2 occurrences" not in output
    assert "/unknown/" not in output


@pytest.mark.parametrize(
    ("locations", "count"),
    [
        (["demo/tests/test_demo_unit.py: 12 warnings"], 12),
        (["demo/tests/test_demo_unit.py: 10 warnings", "other.py: 1 warning"], 11),
        (["conftest.py:7", "conftest.py:7"], 2),
    ],
)
def test_markdown_counts_pytest_locations_without_inventing_affected_tests(locations: list[str], count: int) -> None:
    raw = (
        "=== warnings summary ===\n"
        + "\n".join(locations)
        + "\n  /tmp/demo/helper.py:5: UserWarning: repeated warning\n\n"
        "conftest.py:9\n"
        "  /tmp/demo/conftest.py:9: UserWarning: unrelated warning\n\n"
        f"-- Docs: warnings\n1 passed, {count + 1} warnings in 0.01s"
    )

    report = ValidationReport([CheckResult("tests", "demo", "passed", raw_output=raw)])
    output = render_markdown(report)

    assert f"UserWarning — {count} occurrences" in output
    assert output.count("UserWarning — 1 occurrence") == 1
    assert "Affected tests:" not in output
    assert report.exit_code() == 0


@pytest.mark.parametrize("nodeid", ["demo/tests/test_demo_unit.py::test_warns", "demo/tests/test_demo_unit.py"])
def test_markdown_keeps_both_regular_and_final_pytest_warning_sections(nodeid: str) -> None:
    raw = (
        "=== warnings summary ===\n"
        f"{nodeid}\n"
        "  /tmp/demo/tests/test_demo_unit.py:5: UserWarning: ordinary test warning\n\n"
        "-- Docs: warnings\n"
        "=== warnings summary (final) ===\n"
        "conftest.py:7\n"
        "  /tmp/demo/conftest.py:7: UserWarning: late terminal warning\n\n"
        "-- Docs: warnings\n1 passed, 2 warnings in 0.01s"
    )
    output = render_markdown(ValidationReport([CheckResult("tests", "demo", "passed", raw_output=raw)]))
    assert output.count("ordinary test warning") == 1
    assert output.count("late terminal warning") == 1
    assert output.count("UserWarning — 1 occurrence") == 2
    assert output.count("Affected tests:") == 1
    assert "Source: demo/conftest.py:7" in output
    assert f"- {nodeid}" in output
    assert "- conftest.py:7" not in output


def test_markdown_test_failure_summary_only_names_failed_integrations_and_strips_ansi() -> None:
    report = ValidationReport(
        [
            CheckResult(
                check="tests",
                integration="passing",
                status="passed",
                raw_output="1 passed in 0.01s",
            ),
            CheckResult(
                check="tests",
                integration="failing",
                status="failed",
                raw_output=(
                    "\x1b[31mFAILED tests/test_demo.py::test_demo\x1b[0m\n"
                    "\x1b[33mTOTAL  10  1  90%\x1b[0m\n"
                    "1 failed in 0.01s"
                ),
            ),
        ]
    )

    output = render_markdown(report)

    assert "❌ Tests failed: failing" in output
    assert "❌ Tests failed: passing" not in output
    assert "FAILED tests/test_demo.py::test_demo" in output
    assert re.search(r"failing\s+0/1\s+90%\s+❌ Failed", output)
    assert "\x1b" not in output


def test_markdown_groups_successful_pytest_warnings_without_raw_test_noise() -> None:
    affected_tests = "\n".join(
        f"gmail/tests/test_gmail_unit.py::TestEmail::test_html_{index}" for index in range(1, 8)
    )
    report = ValidationReport(
        [
            CheckResult(
                check="tests",
                integration="gmail",
                status="passed",
                raw_output=(
                    "........................................................................ [ 65%]\n"
                    "=============================== warnings summary ===============================\n"
                    f"{affected_tests}\n"
                    "  /home/runner/.cache/hiveup/envs/example/lib/python3.13/site-packages/bleach/sanitizer.py:166: "
                    "NoCssSanitizerWarning: 'style' attribute specified, but css_sanitizer not set.\n"
                    "    warnings.warn(\n\n"
                    "-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n"
                    "TOTAL  626  64  90%\n"
                    "110 passed, 7 warnings in 0.94s"
                ),
            )
        ]
    )

    output = render_markdown(report)

    assert re.search(r"gmail\s+110/110\s+90%\s+✅ Passed", output)
    assert "Warnings:\n  gmail:" in output
    assert "⚠️ NoCssSanitizerWarning — 7 occurrences" in output
    assert "'style' attribute specified, but css_sanitizer not set." in output
    assert "Source: bleach/sanitizer.py:166" in output
    assert "Affected tests: 7" in output
    assert "[ 65%]" not in output
    assert "warnings.warn(" not in output


def test_markdown_keeps_test_attribution_for_each_warning_in_a_pytest_block() -> None:
    test_id = "demo/tests/test_demo_unit.py::test_warns"
    report = ValidationReport(
        [
            CheckResult(
                check="tests",
                integration="demo",
                status="passed",
                raw_output=(
                    "=============================== warnings summary ===============================\n"
                    f"{test_id}\n"
                    "  /tmp/first.py:10: FirstWarning: first warning\n"
                    "  /tmp/second.py:20: SecondWarning: second warning\n\n"
                    "  /tmp/collection.py:30: CollectionWarning: collection warning\n"
                    "-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n"
                    "1 passed, 3 warnings in 0.01s"
                ),
            )
        ]
    )

    output = render_markdown(report)

    assert output.count(f"- {test_id}") == 2
    assert "⚠️ CollectionWarning — 1 occurrence" in output
    assert output.count("Affected tests:") == 2


def test_markdown_includes_raw_output_for_message_free_code_warning() -> None:
    report = ValidationReport(
        [
            CheckResult(
                check="sync",
                integration="demo",
                status="warning",
                raw_output="Warning details emitted only by the checker",
            )
        ]
    )

    output = render_markdown(report)

    assert "🔗 Checking config-code sync..." in output
    assert "Warning details emitted only by the checker" in output


def test_git_based_checks_work_outside_repo_cwd(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Integrations\n", encoding="utf-8")
    integration = repo / "demo"
    integration.mkdir()
    (integration / "config.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "version": "1.0.0",
                "description": "Demo",
                "entry_point": "demo.py",
                "actions": {},
            }
        ),
        encoding="utf-8",
    )
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base_ref = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    config = json.loads((integration / "config.json").read_text(encoding="utf-8"))
    config["version"] = "1.0.1"
    (integration / "config.json").write_text(json.dumps(config), encoding="utf-8")
    subprocess.run(["git", "add", "demo/config.json"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "bump"], cwd=repo, check=True)

    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    report = run_validation([integration], base_ref=base_ref, only={"readme", "version"})

    assert report.exit_code() == 0
    assert {(result.check, result.status) for result in report.results} == {
        ("readme", "passed"),
        ("version", "passed"),
    }


def test_successful_legacy_check_only_reports_actual_warnings(tmp_path: Path) -> None:
    def legacy_output() -> int:
        print("✅ CHECK PASSED")
        print("⚠️ consider a larger version bump")
        return 0

    result = _legacy_check("version", tmp_path, legacy_output)

    assert result.status == "warning"
    assert [message.message for message in result.messages] == ["⚠️ consider a larger version bump"]
    assert "✅ CHECK PASSED" in result.raw_output


@pytest.mark.parametrize("returncode", [0, 1, 2])
def test_security_check_deduplicates_bandit_nosec_warnings_on_every_surface(
    tmp_path: Path, monkeypatch, capsys, returncode: int
) -> None:
    duplicate_warning = "[tester]\tWARNING\tnosec encountered (B105), but no failed test on file demo.py:23"
    distinct_warning = "[tester]\tWARNING\tnosec encountered (B106), but no failed test on file demo.py:24"
    output = "\n".join([duplicate_warning, distinct_warning, duplicate_warning, distinct_warning])
    monkeypatch.setattr(
        "hiveup.checks.static.subprocess.run",
        lambda *args, **kwargs: Mock(returncode=returncode, stdout="", stderr=output),
    )

    result = check_security(tmp_path)

    assert result.status == {0: "passed", 1: "failed", 2: "error"}[returncode]
    assert result.raw_output.splitlines() == [duplicate_warning, distinct_warning]
    report = ValidationReport([result])
    render_report(report)
    output_file = tmp_path / "outputs"
    _write_github_outputs(output_file, report, comment_file=None, dirs=result.integration)
    for rendered in (
        capsys.readouterr().out,
        render_markdown(report),
        output_file.read_text(),
        report.to_dict()["results"][0]["raw_output"],
        *[message["message"] for message in report.to_dict()["results"][0]["messages"]],
    ):
        assert rendered.count("nosec encountered (B105)") == 1
        assert rendered.count("nosec encountered (B106)") == 1


def test_failed_legacy_check_preserves_diagnostic_severity(tmp_path: Path) -> None:
    def legacy_output() -> int:
        print("Checking configuration")
        print("⚠️ optional metadata is missing")
        print("❌ action is not defined in config.json")
        return 1

    result = _legacy_check("sync", tmp_path, legacy_output)

    assert result.status == "failed"
    assert [(message.severity, message.message) for message in result.messages] == [
        ("warning", "⚠️ optional metadata is missing"),
        ("error", "❌ action is not defined in config.json"),
    ]
    assert "Checking configuration" in result.raw_output


def test_failed_legacy_check_without_error_marker_adds_error(tmp_path: Path) -> None:
    def legacy_output() -> int:
        print("Unable to complete check")
        return 2

    result = _legacy_check("version", tmp_path, legacy_output)

    assert result.status == "error"
    assert [(message.severity, message.message) for message in result.messages] == [
        ("error", "Legacy version check exited with status 2")
    ]
    assert result.raw_output == "Unable to complete check"


def test_existing_integration_without_canonical_unit_tests_warns_with_base_ref(tmp_path: Path) -> None:
    integration, base_ref = _git_integration_without_canonical_tests(tmp_path, existing=True)

    report = run_validation([integration], base_ref=base_ref, only={"structure"})

    assert report.exit_code() == 0
    assert report.results[0].status == "warning"
    assert any("Missing unit test file" in message.message for message in report.results[0].messages)


def test_new_integration_without_canonical_unit_tests_fails_with_base_ref(tmp_path: Path) -> None:
    integration, base_ref = _git_integration_without_canonical_tests(tmp_path, existing=False)

    report = run_validation([integration], base_ref=base_ref, only={"structure"})

    assert report.exit_code() == 1
    assert report.results[0].status == "failed"
    assert any("Missing unit test file" in message.message for message in report.results[0].messages)


def test_integration_without_canonical_unit_tests_warns_without_base_ref(tmp_path: Path) -> None:
    integration, _ = _git_integration_without_canonical_tests(tmp_path, existing=True)

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert report.results[0].status == "warning"
    assert any("Missing unit test file" in message.message for message in report.results[0].messages)


def test_structure_reports_unresolvable_base_ref_as_processing_error(tmp_path: Path) -> None:
    integration, _ = _git_integration_without_canonical_tests(tmp_path, existing=True)

    report = run_validation([integration], base_ref="does-not-exist", only={"structure"})

    assert report.exit_code() == 2
    assert report.results[0].status == "error"
    assert report.results[0].messages[0].message == (
        "base-ref 'does-not-exist' not resolvable — check fetch-depth or ref name"
    )


def test_legacy_structure_cli_warns_for_noncanonical_unit_test_name(tmp_path: Path, capsys) -> None:
    integration, _ = _git_integration_without_canonical_tests(tmp_path, existing=True)

    exit_code = validate_structure([str(integration)])

    assert exit_code == 0
    assert "Missing unit test file: tests/test_*_unit.py" in capsys.readouterr().out


def test_github_outputs_include_legacy_action_keys(tmp_path: Path) -> None:
    report = run_validation([EXAMPLES / "good-integration"], only={"structure", "json"})
    output_file = tmp_path / "github-output.txt"

    _write_github_outputs(output_file, report, comment_file=tmp_path / "comment.md", dirs="good-integration")
    output = output_file.read_text(encoding="utf-8")

    assert "directories<<EOF_directories\ngood-integration" in output
    assert "structure_result<<EOF_structure_result\nsuccess" in output
    assert "code_result<<EOF_code_result\nsuccess" in output
    assert "tests_result<<EOF_tests_result\nskipped" in output
    assert "readme_result<<EOF_readme_result\nskipped" in output
    assert "version_result<<EOF_version_result\nskipped" in output
    assert "comment_path<<EOF_comment_path" in output


def test_github_outputs_do_not_repeat_structured_messages_from_raw_output(tmp_path: Path) -> None:
    warning = "⚠️ Existing integration has config-code input drift"
    report = ValidationReport(
        [
            CheckResult(
                check="sync",
                integration="gmail",
                status="warning",
                messages=[CheckMessage("warning", warning)],
                raw_output=f"Checking config-code sync...\n{warning}",
            )
        ]
    )
    output_file = tmp_path / "github-output.txt"

    _write_github_outputs(output_file, report, comment_file=tmp_path / "comment.md", dirs="gmail")
    output = output_file.read_text(encoding="utf-8")

    assert output.count(warning) == 1
    assert "Checking config-code sync..." in output


def test_github_outputs_report_run_errors_in_every_group(tmp_path: Path) -> None:
    report = ValidationReport(
        [
            CheckResult(
                check="discovery",
                integration=str(tmp_path),
                status="error",
                messages=[CheckMessage("error", "Integration directory does not exist: missing")],
            )
        ]
    )
    output_file = tmp_path / "github-output.txt"

    _write_github_outputs(output_file, report, comment_file=tmp_path / "comment.md", dirs="")
    output = output_file.read_text(encoding="utf-8")

    for group in ("structure", "code", "tests", "readme", "version"):
        assert f"{group}_result<<EOF_{group}_result\nfailure" in output
        assert f"{group}_output<<EOF_{group}_output" in output
    assert output.count("Integration directory does not exist: missing") == 5


def test_ci_writes_failure_comment_and_outputs_when_discovery_fails(tmp_path: Path) -> None:
    comment_file = tmp_path / "comment.md"
    output_file = tmp_path / "github-output.txt"

    result = CliRunner().invoke(
        app,
        [
            "ci",
            str(tmp_path / "missing"),
            "--comment-file",
            str(comment_file),
            "--output-file",
            str(output_file),
        ],
    )

    assert result.exit_code == 2
    assert comment_file.is_file()
    comment = comment_file.read_text(encoding="utf-8")
    assert "❌ Failed" in comment
    assert "Integration directory does not exist" in comment
    output = output_file.read_text(encoding="utf-8")
    assert f"comment_path<<EOF_comment_path\n{comment_file}" in output
    assert "structure_result<<EOF_structure_result\nfailure" in output


def test_ci_uses_explicit_pull_request_head_for_comment_metadata(tmp_path: Path, monkeypatch) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    comment_file = tmp_path / "comment.md"
    report = ValidationReport(
        [CheckResult(check="json", integration="demo", status="passed")],
        directories=[str(integration)],
    )
    rendered = {}
    requested_refs = []
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: report)

    def commit_subject(ref: str = "HEAD") -> str:
        requested_refs.append(ref)
        return "pull request head subject"

    def render(report, *, commit: str, commit_msg: str, dirs: str) -> str:
        rendered.update(commit=commit, commit_msg=commit_msg, dirs=dirs)
        return "comment"

    monkeypatch.setattr(cli, "_git_commit_subject", commit_subject)
    monkeypatch.setattr(cli, "render_markdown", render)
    monkeypatch.setenv("GITHUB_SHA", "synthetic-merge-sha")

    result = CliRunner().invoke(
        app,
        ["ci", str(integration), "--commit", "pull-request-head-sha", "--comment-file", str(comment_file)],
    )

    assert result.exit_code == 0
    assert requested_refs == ["pull-request-head-sha"]
    assert rendered == {
        "commit": "pull-request-head-sha",
        "commit_msg": "pull request head subject",
        "dirs": str(integration),
    }


def test_ci_leaves_comment_path_empty_when_no_comment_was_written(tmp_path: Path, monkeypatch) -> None:
    comment_file = tmp_path / "comment.md"
    output_file = tmp_path / "github-output.txt"
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: ValidationReport([]))

    result = CliRunner().invoke(
        app,
        [
            "ci",
            "--base-ref",
            "HEAD",
            "--comment-file",
            str(comment_file),
            "--output-file",
            str(output_file),
        ],
    )

    assert result.exit_code == 0
    assert not comment_file.exists()
    output = output_file.read_text(encoding="utf-8")
    assert "comment_path<<EOF_comment_path\n\nEOF_comment_path" in output
    assert str(comment_file) not in output
    for group in ("structure", "code", "tests", "readme", "version"):
        assert f"{group}_result<<EOF_{group}_result\nskipped" in output


def test_github_directories_output_preserves_distinct_repository_paths(tmp_path: Path, monkeypatch) -> None:
    first = tmp_path / "foo" / "shared"
    second = tmp_path / "bar" / "shared"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    report = run_validation([Path("foo/shared"), Path("bar/shared")], only={"json"})

    assert [result.integration for result in report.results] == ["shared", "shared"]
    assert _report_dirs(report) == "foo/shared bar/shared"


def test_github_annotations_include_validation_failures(capsys) -> None:
    report = run_validation([EXAMPLES / "bad-icon"], only={"structure"})

    _emit_github_annotations(report)

    output = capsys.readouterr().out
    assert "::error ::icon.png must be 512x512 pixels" in output


@pytest.mark.parametrize(
    ("specifier", "warns"),
    [
        ("~=1.0.2", True),
        ("~=1.1.1", True),
        ("~=2.0", True),
        ("~=2.0.1", True),
        ("~=2.1.0", False),
        ("~=2.1.7", False),
        ("~=2.2.0", False),
        ("~=2.0,>=2.1.0", False),
    ],
)
def test_structure_recommends_sdk_210_without_failing(tmp_path: Path, specifier: str, warns: bool) -> None:
    integration = _integration_with_entry_point(tmp_path / "sdk-version", "demo.py")
    (integration / "requirements.txt").write_text(f"autohive-integrations-sdk{specifier}\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["check", "structure", str(integration), "--json"])

    assert result.exit_code == 0, result.output
    messages = json.loads(result.output)["results"][0]["messages"]
    sdk_warnings = [message for message in messages if "below the recommended 2.1.0" in message["message"]]
    assert bool(sdk_warnings) is warns
    if warns:
        assert sdk_warnings[0]["severity"] == "warning"
        assert "upgrade to autohive-integrations-sdk~=2.1.0 or later" in sdk_warnings[0]["message"]


def test_ci_reports_sdk_advisory_in_annotations_comments_and_outputs(tmp_path: Path, monkeypatch) -> None:
    integration = _integration_with_entry_point(tmp_path / "old-sdk", "demo.py")
    comment_file = tmp_path / "comment.md"
    output_file = tmp_path / "github-output.txt"
    # Exercise the real structure check and CI reporting without running unrelated dependency checks.
    checks = cli.available_checks()
    monkeypatch.setattr(cli, "available_checks", lambda **kwargs: {"structure": checks["structure"]})

    result = CliRunner().invoke(
        app,
        [
            "ci",
            str(integration),
            "--github-annotations",
            "--comment-file",
            str(comment_file),
            "--output-file",
            str(output_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "::warning ::SDK requirement allows version 2.0.1, below the recommended 2.1.0" in result.output
    comment = comment_file.read_text(encoding="utf-8")
    assert "| Structure | ⚠️ Passed with warnings |" in comment
    assert "upgrade to autohive-integrations-sdk~=2.1.0 or later" in comment
    assert "structure_result<<EOF_structure_result\nsuccess\n" in output_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("specifier", ["~=2.0.1", "~=2.1.0"])
@pytest.mark.parametrize("skip_validate", [False, True])
@pytest.mark.parametrize("github_actions", [False, True])
def test_package_reports_sdk_advisory_even_when_validation_is_skipped(
    tmp_path: Path, monkeypatch, specifier: str, skip_validate: bool, github_actions: bool
) -> None:
    integration = _integration_with_entry_point(tmp_path / "sdk-package", "demo.py")
    (integration / "requirements.txt").write_text(f"autohive-integrations-sdk{specifier}\n", encoding="utf-8")
    package = tmp_path / "sdk-package.zip"
    # Keep the real validator and ZIP builder; avoid external dependency installation and checks.
    checks = cli.available_checks()
    monkeypatch.setattr(cli, "available_checks", lambda **kwargs: {"structure": checks["structure"]})
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *_args: None)
    monkeypatch.setenv("GITHUB_ACTIONS", "true" if github_actions else "false")
    args = ["package", str(integration), "--output", str(package)]
    if skip_validate:
        args.append("--skip-validate")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(package) as archive:
        assert {"config.json", "demo.py", "icon.png"} <= set(archive.namelist())
    warns = specifier == "~=2.0.1"
    assert ("below the recommended 2.1.0" in result.output) is warns
    assert ("::warning file=" in result.output) is (warns and github_actions)


def test_structure_accepts_512_pixel_jpg_and_jpeg_icons(tmp_path: Path) -> None:
    for extension in ("jpg", "jpeg"):
        integration = tmp_path / f"good-{extension}-integration"
        shutil.copytree(EXAMPLES / "good-integration", integration)
        (integration / "icon.png").unlink()
        (integration / f"icon.{extension}").write_bytes(_jpeg_with_dimensions(512, 512))

        report = run_validation([integration], only={"structure"})

        assert report.exit_code() == 0
        assert not any("icon" in message.message.lower() for message in report.results[0].messages)


@pytest.mark.parametrize("properties", [{}, []])
def test_structure_rejects_custom_auth_without_fields(tmp_path: Path, properties) -> None:
    integration = tmp_path / "empty-custom-auth"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["auth"]["fields"]["properties"] = properties
    config["auth"]["fields"].pop("required", None)
    config_path.write_text(json.dumps(config), encoding="utf-8")

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        "Custom auth must define at least one field in 'fields.properties'" in message.message
        for message in report.results[0].messages
    )


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf", "allOf"])
@pytest.mark.parametrize("branches", [[{"required": ["owner_id"]}, {"required": ["owner_name"]}], []])
def test_structure_rejects_root_input_schema_combinators(tmp_path: Path, keyword: str, branches) -> None:
    integration = tmp_path / "root-combinator"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["actions"]["search_companies_by_owner_name"] = {
        "input_schema": {
            "type": "object",
            "properties": {"owner_id": {"type": "string"}, "owner_name": {"type": "string"}},
            keyword: branches,
        }
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    result = CliRunner().invoke(app, ["check", "structure", str(integration), "--json"])

    assert result.exit_code == 1
    assert f"actions.search_companies_by_owner_name.input_schema.{keyword}" in result.output
    assert "not supported at the top level by Claude" in result.output
    assert "validate cross-field requirements in the action handler" in result.output


def test_legacy_structure_reports_all_root_input_schema_combinators(tmp_path: Path, capsys) -> None:
    integration = tmp_path / "multiple-combinators"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    for action_name in ("get_data", "search_companies"):
        config["actions"][action_name] = {
            "input_schema": {"type": "object", "anyOf": [{}], "oneOf": [{}], "allOf": [{}]}
        }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    assert validate_structure([str(integration)]) == 1

    output = capsys.readouterr().out
    for action_name in ("get_data", "search_companies"):
        for keyword in ("anyOf", "oneOf", "allOf"):
            assert f"actions.{action_name}.input_schema.{keyword}" in output


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf", "allOf"])
def test_structure_allows_nested_and_output_schema_combinators(tmp_path: Path, keyword: str) -> None:
    integration = tmp_path / "allowed-combinators"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    action = config["actions"]["get_data"]
    action["input_schema"]["properties"]["limit"] = {keyword: [{"type": "integer"}]}
    action["input_schema"]["properties"][keyword] = {"type": "string"}
    action["output_schema"][keyword] = [{"required": ["result"]}]
    config_path.write_text(json.dumps(config), encoding="utf-8")

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0


def test_structure_accepts_integration_without_auth(tmp_path: Path) -> None:
    integration = tmp_path / "no-auth"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    del config["auth"]
    config_path.write_text(json.dumps(config), encoding="utf-8")

    report = run_validation([integration], only={"structure"})

    assert not any("auth" in message.message.lower() for message in report.results[0].messages)


def _integration_with_get_data_schemas(tmp_path: Path, input_schema: dict, output_schema: dict | None = None) -> Path:
    integration = tmp_path / "array-schemas"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["actions"]["get_data"]["input_schema"] = input_schema
    if output_schema is not None:
        config["actions"]["get_data"]["output_schema"] = output_schema
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return integration


def test_structure_rejects_input_array_without_items(tmp_path: Path) -> None:
    integration = _integration_with_get_data_schemas(
        tmp_path,
        {"type": "object", "properties": {"tags": {"type": "array", "description": "Tags"}}},
    )

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        message.message == "Action 'get_data' input_schema.properties.tags is an array without 'items'"
        for message in report.results[0].messages
    )


def test_structure_accepts_input_array_with_items_and_ignores_output_arrays(tmp_path: Path) -> None:
    integration = _integration_with_get_data_schemas(
        tmp_path,
        {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}},
        {"type": "object", "properties": {"results": {"type": "array"}}},
    )

    report = run_validation([integration], only={"structure"})

    assert not any("without 'items'" in message.message for message in report.results[0].messages)


def test_arrays_without_items_reports_nested_and_nullable_arrays() -> None:
    schema = {
        "type": "object",
        "properties": {
            "filters": {
                "type": "object",
                "properties": {"ids": {"type": ["array", "null"]}},
            },
            "matrix": {"type": "array", "items": {"type": "array"}},
            "choice": {"anyOf": [{"type": "array"}, {"type": "string"}]},
            "tuple": {"type": "array", "prefixItems": [{"type": "string"}]},
        },
    }

    assert arrays_without_items(schema, "input_schema") == [
        "input_schema.properties.filters.properties.ids",
        "input_schema.properties.matrix.items",
        "input_schema.properties.choice.anyOf[0]",
    ]


def test_arrays_without_items_ignores_schema_shaped_values() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "object",
                "default": {"type": "array"},
                "examples": [{"type": "array"}],
            }
        },
    }

    assert arrays_without_items(schema, "input_schema") == []


@pytest.mark.parametrize("name", ["default", "enum", "const", "examples", "example"])
def test_arrays_without_items_checks_properties_named_like_value_keywords(name: str) -> None:
    schema = {"type": "object", "properties": {name: {"type": "array"}}}

    assert arrays_without_items(schema, "input_schema") == [f"input_schema.properties.{name}"]


def test_structure_rejects_input_array_named_default_without_items(tmp_path: Path) -> None:
    integration = _integration_with_get_data_schemas(
        tmp_path,
        {"type": "object", "properties": {"default": {"type": "array"}}},
    )

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        message.message == "Action 'get_data' input_schema.properties.default is an array without 'items'"
        for message in report.results[0].messages
    )


def test_arrays_without_items_ignores_non_schema_maps() -> None:
    schema = {
        "type": "object",
        "properties": {"type": {"type": "string"}, "array": {"type": "string"}},
        "dependentRequired": {"type": ["array"]},
    }

    assert arrays_without_items(schema, "input_schema") == []


def test_arrays_without_items_walks_tuple_items_and_definitions() -> None:
    schema = {
        "type": "object",
        "properties": {"pair": {"type": "array", "items": [{"type": "string"}, {"type": "array"}]}},
        "$defs": {"tags": {"type": "array"}},
    }

    assert arrays_without_items(schema, "input_schema") == [
        "input_schema.properties.pair.items[1]",
        "input_schema.$defs.tags",
    ]


def test_arrays_without_items_walks_content_schema() -> None:
    schema = {
        "type": "object",
        "properties": {
            "payload": {
                "type": "string",
                "contentMediaType": "application/json",
                "contentSchema": {"type": "array"},
            }
        },
    }

    assert arrays_without_items(schema, "input_schema") == ["input_schema.properties.payload.contentSchema"]


def test_arrays_without_items_ignores_lists_under_single_schema_keywords() -> None:
    schema = {"type": "object", "not": [{"type": "array"}], "additionalProperties": [{"type": "array"}]}

    assert arrays_without_items(schema, "input_schema") == []


def test_structure_rejects_unsupported_icon_format(tmp_path: Path) -> None:
    integration = tmp_path / "svg-icon-integration"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    (integration / "icon.png").rename(integration / "icon.svg")

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert report.results[0].messages[0].message == (
        "Missing required file: icon.png, icon.jpg, or icon.jpeg (Integration icon)"
    )


def test_structure_rejects_wrong_sized_jpeg_icon(tmp_path: Path) -> None:
    integration = tmp_path / "wrong-sized-icon-integration"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    (integration / "icon.png").unlink()
    (integration / "icon.jpg").write_bytes(_jpeg_with_dimensions(256, 512))

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        "icon.jpg must be 512x512 pixels (found 256x512)" in message.message
        for message in report.results[0].messages
    )


def test_structure_rejects_invalid_jpeg_icon(tmp_path: Path) -> None:
    integration = tmp_path / "invalid-jpeg-integration"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    (integration / "icon.png").unlink()
    (integration / "icon.jpeg").write_bytes(b"not a jpeg")

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        "Could not read icon.jpeg: not a valid JPEG file" in message.message
        for message in report.results[0].messages
    )


@pytest.mark.parametrize("filename", ["config.json", "good_integration.py", "icon.png"])
def test_structure_rejects_symlinked_deployment_files(
    tmp_path: Path, filename: str, require_symlink_support
) -> None:
    integration = tmp_path / "symlinked-deployment-file"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    deployment_file = integration / filename
    external = tmp_path / f"external-{filename.replace('.', '-')}"
    external.write_bytes(deployment_file.read_bytes())
    deployment_file.unlink()
    deployment_file.symlink_to(external)

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any("regular, non-symlink file" in message.message for message in report.results[0].messages)


@pytest.mark.parametrize("relative", [Path("vendor"), Path("actions/vendor")])
def test_structure_rejects_symlinked_package_directories(
    tmp_path: Path, relative: Path, require_symlink_support
) -> None:
    integration = tmp_path / "symlinked-package-directory"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    external = tmp_path / "external_pkg"
    external.mkdir()
    (external / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    symlink = integration / relative
    symlink.parent.mkdir(parents=True, exist_ok=True)
    symlink.symlink_to(external, target_is_directory=True)

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(relative.as_posix() in message.message for message in report.results[0].messages)


def test_package_rejects_multiple_supported_icons(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    for name in ("icon.png", "icon.jpg", "icon.jpeg", "icon.svg", "icon.webp"):
        (integration / name).touch()
    package = tmp_path / "demo.zip"

    with pytest.raises(PackageBuildError, match="Exactly one integration icon is required"):
        write_package_zip(integration, package, None)


def test_structure_rejects_multiple_supported_icons(tmp_path: Path) -> None:
    integration = tmp_path / "multiple-icons"
    shutil.copytree(EXAMPLES / "good-integration", integration)
    (integration / "icon.jpeg").write_bytes(b"not a jpeg")

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        message.message == "Exactly one integration icon is required; found: icon.jpeg, icon.png"
        for message in report.results[0].messages
    )


def test_package_writes_root_layout_and_excludes_development_files(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    included = {
        "config.json": "{}",
        "requirements.txt": "example==1.0",
        "README.md": "# Demo",
        "demo.py": "VALUE = 1",
        "actions/get_data.py": "VALUE = 2",
        "assets/schema.json": "{}",
        "icon.png": "png",
    }
    for name, content in included.items():
        path = integration / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for name in (
        "tests/test_demo.py",
        ".env",
        ".env.local",
        ".git/config",
        ".venv/lib/module.py",
        "__pycache__/demo.pyc",
        "dependencies/local.py",
        "dist/generated.py",
        "icon.svg",
        "icon.webp",
        ".coverage",
        "old-package.zip",
    ):
        path = integration / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("excluded", encoding="utf-8")
    dependencies = tmp_path / "staged-dependencies"
    (dependencies / "example").mkdir(parents=True)
    (dependencies / "example" / "__init__.py").write_text("", encoding="utf-8")
    package = integration / "demo.zip"

    write_package_zip(integration, package, dependencies)

    with zipfile.ZipFile(package) as archive:
        assert set(archive.namelist()) == {
            *(set(included) - {"README.md", "requirements.txt"}),
            "dependencies/example/__init__.py",
        }


def test_package_keeps_nested_package_and_asset_directories_named_build(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    included = {
        "demo.py": "from pkg.build.helper import VALUE\n",
        "pkg/__init__.py": "",
        "pkg/build/__init__.py": "",
        "pkg/build/helper.py": "VALUE = 1\n",
        "assets/build/schema.json": "{}",
    }
    for name, content in included.items():
        path = integration / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    package = tmp_path / "demo.zip"
    write_package_zip(integration, package, None)

    with zipfile.ZipFile(package) as archive:
        assert set(archive.namelist()) == set(included)


def test_package_omits_excluded_files_below_asset_directories(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    assets = integration / "assets"
    assets.mkdir(parents=True)
    (assets / "schema.json").write_text("{}\n", encoding="utf-8")
    (assets / "runtime.zip").write_bytes(b"archive")
    (assets / "cache.pyc").write_bytes(b"bytecode")
    (assets / "requirements.txt").write_text("secret-package\n", encoding="utf-8")
    package = tmp_path / "demo.zip"

    write_package_zip(integration, package, None)

    with zipfile.ZipFile(package) as archive:
        assert archive.namelist() == ["assets/schema.json"]


def test_package_uses_expanded_dependencies_without_triggering_container_reinstall(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "requirements.txt").write_text("example==1.0\n", encoding="utf-8")
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    dependencies = tmp_path / "staged-dependencies"
    package_module = dependencies / "example" / "__init__.py"
    package_module.parent.mkdir(parents=True)
    package_module.write_text("VERSION = '1.0'\n", encoding="utf-8")
    metadata = dependencies / "example-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text("Name: example\nVersion: 1.0\n", encoding="utf-8")
    package = tmp_path / "demo.zip"

    write_package_zip(integration, package, dependencies)

    with zipfile.ZipFile(package) as archive:
        names = set(archive.namelist())
    assert "requirements.txt" not in names
    assert "dependencies/example/__init__.py" in names
    assert "dependencies/example-1.0.dist-info/METADATA" in names


def test_package_allowlist_excludes_unrelated_credentials_and_private_files(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    included = {
        "config.json": "{}",
        "demo.py": "VALUE = 1",
        "icon.png": "png",
        "assets/schema.json": "{}",
        "fonts/font.ttf": "font",
    }
    excluded = {
        ".ENV": "SECRET=1",
        ".envrc": "export SECRET=1",
        ".npmrc": "//registry:_authToken=secret",
        "client-secret.pem": "private key",
        "credentials.json": "{}",
        "README.md": "private notes",
        "misc/private.txt": "secret",
        "assets/.credentials.json": "{}",
        ".private/helper.py": "SECRET = 'value'",
    }
    for name, content in {**included, **excluded}.items():
        path = integration / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    package = tmp_path / "demo.zip"

    write_package_zip(integration, package, None)

    with zipfile.ZipFile(package) as archive:
        assert set(archive.namelist()) == set(included)


def test_package_rejects_symlinked_helper_module(tmp_path: Path, require_symlink_support) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_text("import helper\n", encoding="utf-8")
    external = tmp_path / "external.py"
    external.write_text("VALUE = 1\n", encoding="utf-8")
    (integration / "helper.py").symlink_to(external)

    with pytest.raises(PackageBuildError, match="helper.py"):
        write_package_zip(integration, tmp_path / "demo.zip", None)


@pytest.mark.parametrize("relative", [Path("vendor"), Path("actions/vendor")])
def test_package_rejects_symlinked_package_directories(
    tmp_path: Path, relative: Path, require_symlink_support
) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_text("import vendor.helper\n", encoding="utf-8")
    external = tmp_path / "external_pkg"
    external.mkdir()
    (external / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    symlink = integration / relative
    symlink.parent.mkdir(parents=True, exist_ok=True)
    symlink.symlink_to(external, target_is_directory=True)

    with pytest.raises(PackageBuildError, match=relative.as_posix()):
        write_package_zip(integration, tmp_path / "demo.zip", None)


def test_package_excludes_root_git_worktree_metadata(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (integration / ".git").write_text("gitdir: /Users/alice/project/.git/worktrees/demo\n", encoding="utf-8")
    package = tmp_path / "demo.zip"

    write_package_zip(integration, package, None)

    with zipfile.ZipFile(package) as archive:
        assert archive.namelist() == ["demo.py"]


def test_package_is_reproducible_across_source_metadata_changes(tmp_path: Path) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    source = integration / "demo.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    dependencies = tmp_path / "staged-dependencies"
    dependency = dependencies / "example" / "__init__.py"
    dependency.parent.mkdir(parents=True)
    dependency.write_text("VERSION = '1.0'\n", encoding="utf-8")
    bytecode = dependencies / "example" / "__pycache__" / "__init__.pyc"
    bytecode.parent.mkdir()
    bytecode.write_bytes(b"host-specific bytecode")
    first = tmp_path / "first.zip"
    second = tmp_path / "second.zip"

    write_package_zip(integration, first, dependencies)
    os.chmod(source, 0o755)
    os.chmod(dependency, 0o700)
    os.utime(source, (2_000_000_000, 2_000_000_000))
    os.utime(dependency, (2_000_000_000, 2_000_000_000))
    write_package_zip(integration, second, dependencies)

    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert archive.namelist() == ["demo.py", "dependencies/example/__init__.py"]
        for info in archive.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.external_attr >> 16 == 0o100644


def test_package_preserves_existing_archive_when_write_fails(tmp_path: Path, monkeypatch) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    package = tmp_path / "demo.zip"
    package.write_bytes(b"existing release archive")

    def fail_write(*args, **kwargs) -> None:
        raise OSError("forced write failure")

    monkeypatch.setattr("hiveup.packaging._write_file", fail_write)

    try:
        write_package_zip(integration, package, None)
    except PackageBuildError as exc:
        assert "forced write failure" in str(exc)
    else:
        raise AssertionError("Expected package write to fail")

    assert package.read_bytes() == b"existing release archive"
    assert list(tmp_path.glob(".demo.zip.*.tmp")) == []


def test_structure_rejects_reserved_entry_point_basenames(tmp_path: Path) -> None:
    for index, entry_point in enumerate(("main.py", "MAIN.PY", "source/main.py")):
        integration = _integration_with_entry_point(tmp_path / f"reserved-{index}", entry_point)

        report = run_validation([integration], only={"structure"})

        assert report.results[0].status == "failed"
        assert any(message.message == RESERVED_ENTRY_POINT_MESSAGE for message in report.results[0].messages)


def test_structure_accepts_non_reserved_entry_point_name(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "domain-main", "domain_main.py")

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert not any(message.message == RESERVED_ENTRY_POINT_MESSAGE for message in report.results[0].messages)


def test_structure_rejects_nested_entry_point(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "nested-entry-point", "source/domain_main.py")

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(message.message == ROOT_ENTRY_POINT_MESSAGE for message in report.results[0].messages)


def test_structure_rejects_non_identifier_entry_point_stems(tmp_path: Path) -> None:
    for index, entry_point in enumerate(("my-api.py", "class.py")):
        integration = _integration_with_entry_point(tmp_path / f"invalid-identifier-{index}", entry_point)

        report = run_validation([integration], only={"structure"})

        assert report.results[0].status == "failed"
        assert any(message.message == ENTRY_POINT_IDENTIFIER_MESSAGE for message in report.results[0].messages)
        assert not any("must define" in message.message for message in report.results[0].messages)


@pytest.mark.parametrize(
    ("package", "vendor_import", "requirement"),
    [
        ("supadata", "from supadata import Supadata", "supadata"),
        ("supadata", "import supadata as vendor", "SUPADATA~=1.0"),
        ("supadata", "from supadata.client import Supadata", "supadata[client]>=1.0 # vendor client"),
        ("supadata", "import supadata.client", "supadata; python_version >= '3.13'"),
        ("supadata", "import supadata", "supadata @ https://example.invalid/supadata.whl"),
        ("supadata", "import supadata", "supadata \\\n  >=1.0"),
        ("supadata", "import supadata", "supadata==1.0 --hash=sha256:abc"),
        ("vendor_client", "import vendor_client", "vendor-client>=1.0"),
    ],
)
def test_structure_allows_missing_init_for_declared_vendor_package_collision(
    tmp_path: Path, package: str, vendor_import: str, requirement: str
) -> None:
    integration = _integration_with_entry_point(tmp_path / package, "demo.py")
    (integration / "__init__.py").unlink()
    (integration / "requirements.txt").write_text(
        f"autohive-integrations-sdk~=2.1.0\n{requirement}\n", encoding="utf-8"
    )
    entry_point = integration / "demo.py"
    marker = tmp_path / "executed"
    entry_point.write_text(
        entry_point.read_text(encoding="utf-8") + f"\n{vendor_import}\nPath({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert not any("Missing __init__.py" in message.message for message in report.results[0].messages)
    assert not marker.exists()


@pytest.mark.parametrize("bom_file", ["requirements.txt", "demo.py"])
def test_structure_recognizes_bom_prefixed_vendor_collision(tmp_path: Path, bom_file: str) -> None:
    integration = _integration_with_entry_point(tmp_path / "supadata", "demo.py")
    (integration / "__init__.py").unlink()
    (integration / "requirements.txt").write_text("supadata\nautohive-integrations-sdk~=2.1.0\n", encoding="utf-8")
    entry_point = integration / "demo.py"
    entry_point.write_text(
        entry_point.read_text(encoding="utf-8") + "\nfrom supadata import Supadata\n", encoding="utf-8"
    )
    target = integration / bom_file
    target.write_bytes(b"\xef\xbb\xbf" + target.read_bytes())

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert not any("Missing __init__.py" in message.message for message in report.results[0].messages)


@pytest.mark.parametrize(
    ("folder", "source", "requirement"),
    [
        ("ordinary", "import supadata", "supadata"),
        ("supadata", "", "supadata"),
        ("supadata", "# from supadata import Supadata", "supadata"),
        ("supadata", "'from supadata import Supadata'", "supadata"),
        ("supadata", "from .supadata import Supadata", "supadata"),
        ("supadata", "import unrelated as supadata", "supadata"),
        ("supadata", "from supadata_extra import Supadata", "supadata"),
        ("supadata", "import supadata", ""),
        ("supadata", "import supadata", "# supadata"),
        ("supadata", "import supadata", "supadata-client"),
        ("supadata", "import supadata", "supadata>>1.0"),
        ("supadata", "import supadata", "--only-binary \\\nsupadata"),
        ("supadata", "import supadata", "-r \\\nsupadata"),
        ("supadata", "import supadata", "-c \\\nsupadata"),
    ],
)
def test_structure_preserves_ordinary_missing_init_warning(
    tmp_path: Path, folder: str, source: str, requirement: str
) -> None:
    integration = _integration_with_entry_point(tmp_path / folder, "demo.py")
    (integration / "__init__.py").unlink()
    (integration / "requirements.txt").write_text(
        f"autohive-integrations-sdk~=2.1.0\n{requirement}\n", encoding="utf-8"
    )
    entry_point = integration / "demo.py"
    entry_point.write_text(entry_point.read_text(encoding="utf-8") + f"\n{source}\n", encoding="utf-8")

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    warnings = [message for message in report.results[0].messages if "Missing __init__.py" in message.message]
    assert len(warnings) == 1
    assert warnings[0].severity == "warning"


@pytest.mark.parametrize("directory", ["tests", "dependencies", ".venv"])
def test_structure_missing_init_ignores_vendor_imports_in_development_files(tmp_path: Path, directory: str) -> None:
    integration = _integration_with_entry_point(tmp_path / "supadata", "demo.py")
    (integration / "__init__.py").unlink()
    (integration / "requirements.txt").write_text("autohive-integrations-sdk~=2.1.0\nsupadata\n", encoding="utf-8")
    development = integration / directory
    development.mkdir(exist_ok=True)
    (development / "vendor_import.py").write_text("from supadata import Supadata\n", encoding="utf-8")

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert any("Missing __init__.py" in message.message for message in report.results[0].messages)


def test_structure_allows_missing_init_for_modular_integration(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "modular", "demo.py")
    (integration / "__init__.py").unlink()
    (integration / "actions").mkdir()

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert not any("Missing __init__.py" in message.message for message in report.results[0].messages)


@pytest.mark.parametrize(
    ("sdk_import", "loader"),
    [
        ("from autohive_integrations_sdk import Integration", "Integration"),
        ("from autohive_integrations_sdk import Integration as SDKRuntime", "SDKRuntime"),
        ("import autohive_integrations_sdk as sdk", "sdk.Integration"),
    ],
)
@pytest.mark.parametrize("arguments", ["", "'config.json'", "Path(__file__).with_name('config.json')"])
def test_structure_accepts_sdk_load_aliases_without_redundant_warning(
    tmp_path: Path, sdk_import: str, loader: str, arguments: str
) -> None:
    integration = _integration_with_entry_point(tmp_path / "load-alias", "demo.py")
    (integration / "demo.py").write_text(
        f"from pathlib import Path\n{sdk_import}\n"
        "from autohive_integrations_sdk import ActionHandler\n"
        f"demo = {loader}.load({arguments})\n",
        encoding="utf-8",
    )

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert not any("Integration.load" in message.message for message in report.results[0].messages)


@pytest.mark.parametrize(
    "source",
    [
        "# demo = Integration.load()\n",
        "'demo = Integration.load()'\n",
        "app = SDKRuntime.load()\n",
        "def factory():\n    demo = SDKRuntime.load()\n",
        "if True:\n    demo = SDKRuntime.load()\n",
        "demo = object()\n",
    ],
)
def test_structure_rejects_missing_module_scope_export_despite_load_text(tmp_path: Path, source: str) -> None:
    integration = _integration_with_entry_point(tmp_path / "missing-export", "demo.py")
    (integration / "demo.py").write_text(
        "from autohive_integrations_sdk import Integration as SDKRuntime, ActionHandler\n" + source,
        encoding="utf-8",
    )
    (integration / "helper.py").write_text(
        "from autohive_integrations_sdk import Integration\ndemo = Integration.load()\n", encoding="utf-8"
    )

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 1
    assert any(
        message.message == "entry point demo.py must define 'demo = Integration.load(...)' at module scope"
        for message in report.results[0].messages
    )


@pytest.mark.parametrize("interface", ["check", "validate", "ci", "compatibility-script"])
@pytest.mark.parametrize("valid_export", [True, False])
def test_structure_rules_apply_to_all_entry_points_without_cwd_assumptions(
    tmp_path: Path, monkeypatch, interface: str, valid_export: bool
) -> None:
    integration = _integration_with_entry_point(tmp_path / "supadata", "demo.py")
    (integration / "__init__.py").unlink()
    (integration / "requirements.txt").write_text("autohive-integrations-sdk~=2.1.0\nsupadata\n", encoding="utf-8")
    export = "demo = SDKRuntime.load()" if valid_export else "# demo = Integration.load()"
    (integration / "demo.py").write_text(
        "from autohive_integrations_sdk import Integration as SDKRuntime, ActionHandler\n"
        f"from supadata import Supadata\n{export}\n",
        encoding="utf-8",
    )
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    # Keep the canonical structure check; CI's other checks install dependencies.
    structure_check = cli.available_checks()["structure"]
    monkeypatch.setattr(cli, "available_checks", lambda **kwargs: {"structure": structure_check})

    if interface == "compatibility-script":
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "validate_integration.py"), str(integration)],
            cwd=unrelated,
            capture_output=True,
            text=True,
            timeout=30,
        )
        exit_code, output = result.returncode, result.stdout + result.stderr
    else:
        arguments = [interface]
        if interface == "check":
            arguments.append("structure")
        result = CliRunner().invoke(app, [*arguments, str(integration), "--json"])
        exit_code, output = result.exit_code, result.output

    assert exit_code == (0 if valid_export else 1), output
    assert "Missing __init__.py" not in output
    assert "Integration should use" not in output
    assert ("must define" in output) is not valid_export


def test_structure_requires_named_integration_load_export(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "wrong-export", "demo.py")
    entry_point = integration / "demo.py"
    entry_point.write_text(
        entry_point.read_text(encoding="utf-8").replace("demo =", "app ="),
        encoding="utf-8",
    )

    report = run_validation([integration], only={"structure"})

    assert report.results[0].status == "failed"
    assert any(
        message.message == "entry point demo.py must define 'demo = Integration.load(...)' at module scope"
        for message in report.results[0].messages
    )


def test_structure_entry_point_export_check_does_not_execute_code(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "safe-static-check", "demo.py")
    entry_point = integration / "demo.py"
    marker = tmp_path / "executed"
    entry_point.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n"
        "from autohive_integrations_sdk import Integration as RuntimeIntegration\n"
        "demo = RuntimeIntegration.load(Path(__file__).with_name('config.json'))\n",
        encoding="utf-8",
    )

    report = run_validation([integration], only={"structure"})

    assert report.exit_code() == 0
    assert not marker.exists()


def test_package_reports_malformed_config_when_validation_is_skipped(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "malformed-config", "demo.py")
    (integration / "config.json").write_text("{", encoding="utf-8")

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert "Could not read config.json:" in result.output
    assert result.exception is not None
    assert not isinstance(result.exception, json.JSONDecodeError)


@pytest.mark.parametrize("config", [[], None, "text"])
def test_package_rejects_non_object_config_when_validation_is_skipped(tmp_path: Path, config: object) -> None:
    integration = _integration_with_entry_point(tmp_path / "non-object-config", "demo.py")
    (integration / "config.json").write_text(json.dumps(config), encoding="utf-8")

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert "config.json must contain a JSON object" in result.output
    assert not isinstance(result.exception, AttributeError)


def test_package_rejects_reserved_entry_point_when_validation_is_skipped(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "reserved-package", "main.py")

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert RESERVED_ENTRY_POINT_MESSAGE in result.output


def test_package_rejects_nested_entry_point_when_validation_is_skipped(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "nested-package", "source/demo.py")

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert ROOT_ENTRY_POINT_MESSAGE in result.output


def test_package_rejects_non_identifier_entry_point_when_validation_is_skipped(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "invalid-identifier-package", "my-api.py")

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert ENTRY_POINT_IDENTIFIER_MESSAGE in result.output


def test_package_rejects_missing_entry_point_when_validation_is_skipped(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "missing-entry-package", "demo.py")
    (integration / "demo.py").unlink()

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert "entry_point must be a regular, non-symlink file" in result.output


@pytest.mark.parametrize("filename", ["config.json", "requirements.txt", "icon.png", "demo.py"])
def test_package_output_cannot_overwrite_integration_source(
    tmp_path: Path, monkeypatch, filename: str
) -> None:
    integration = _integration_with_entry_point(tmp_path / "protected-package-output", "demo.py")
    original = (integration / filename).read_bytes()
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(
        app,
        ["package", str(integration), "--skip-validate", "--output", str(integration / filename)],
    )

    assert result.exit_code == 2
    assert "Package output must use a .zip extension" in result.output
    assert (integration / filename).read_bytes() == original


def test_package_allows_zip_output_inside_integration(tmp_path: Path, monkeypatch) -> None:
    integration = _integration_with_entry_point(tmp_path / "internal-package-output", "demo.py")
    package = integration / "release.zip"
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(
        app,
        ["package", str(integration), "--skip-validate", "--output", str(package)],
    )

    assert result.exit_code == 0
    with zipfile.ZipFile(package) as archive:
        assert "release.zip" not in archive.namelist()


@pytest.mark.parametrize("value", ["../1.0.0", 1])
def test_default_package_output_rejects_unsafe_config_version(tmp_path: Path, monkeypatch, value: object) -> None:
    integration = _integration_with_entry_point(tmp_path / "unsafe-default-output", "demo.py")
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["version"] = value
    config_path.write_text(json.dumps(config), encoding="utf-8")
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert "config.version must be a filename-safe value" in result.output
    assert list(tmp_path.rglob("*.zip")) == []


def test_default_package_output_rejects_non_string_config_name(tmp_path: Path, monkeypatch) -> None:
    integration = _integration_with_entry_point(tmp_path / "non-string-name", "demo.py")
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["name"] = 1
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert "config.name must be a string" in result.output
    assert list(tmp_path.rglob("*.zip")) == []


@pytest.mark.parametrize(
    ("name", "filename"),
    [
        ("Google Sheets", "Google-Sheets-1.0.0.zip"),
        ("Supadata - Transcribe", "Supadata-Transcribe-1.0.0.zip"),
        ("Café & Bar (Beta)", "Caf-Bar-Beta-1.0.0.zip"),
        ("../escaped", "escaped-1.0.0.zip"),
        ("nested/escaped", "nested-escaped-1.0.0.zip"),
        ("nested\\escaped", "nested-escaped-1.0.0.zip"),
        ("..", "slug-default-output-1.0.0.zip"),
        ("日本語", "slug-default-output-1.0.0.zip"),
    ],
)
def test_default_package_output_slugifies_config_name(
    tmp_path: Path, monkeypatch, name: str, filename: str
) -> None:
    integration = _integration_with_entry_point(tmp_path / "slug-default-output", "demo.py")
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["name"] = name
    config["version"] = "1.0.0"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 0, result.output
    assert [path.relative_to(tmp_path) for path in tmp_path.rglob("*.zip")] == [Path("working") / filename]


@pytest.mark.parametrize("name", ["demo", "demo_", "demo.", "demo-", "demo--api", "Demo.API_v2"])
def test_default_package_output_preserves_filename_safe_config_name(tmp_path: Path, monkeypatch, name: str) -> None:
    integration = _integration_with_entry_point(tmp_path / "safe-name-output", "demo.py")
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["name"] = name
    config["version"] = "1.0.0"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 0, result.output
    assert [path.name for path in working.glob("*.zip")] == [f"{name}-1.0.0.zip"]


def test_default_package_output_keeps_distinct_safe_names_apart(tmp_path: Path, monkeypatch) -> None:
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)
    for name in ("demo", "demo_"):
        integration = _integration_with_entry_point(tmp_path / f"integration{name}", "demo.py")
        config_path = integration / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["name"] = name
        config["version"] = "1.0.0"
        config_path.write_text(json.dumps(config), encoding="utf-8")

        result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

        assert result.exit_code == 0, result.output

    assert sorted(path.name for path in working.glob("*.zip")) == ["demo-1.0.0.zip", "demo_-1.0.0.zip"]
    for name in ("demo", "demo_"):
        with zipfile.ZipFile(working / f"{name}-1.0.0.zip") as archive:
            assert json.loads(archive.read("config.json"))["name"] == name


def test_default_package_output_keeps_absolute_config_name_in_working_directory(tmp_path: Path, monkeypatch) -> None:
    integration = _integration_with_entry_point(tmp_path / "absolute-default-output", "demo.py")
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["name"] = str(tmp_path / "escaped")
    config_path.write_text(json.dumps(config), encoding="utf-8")
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 0, result.output
    packages = list(tmp_path.rglob("*.zip"))
    assert len(packages) == 1
    assert packages[0].parent == working


def test_default_package_output_uses_safe_config_components(tmp_path: Path, monkeypatch) -> None:
    integration = _integration_with_entry_point(tmp_path / "safe-default-output", "demo.py")
    config_path = integration / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["name"] = "demo_integration"
    config["version"] = "1.2.3-beta.1"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 0
    assert (tmp_path / "demo_integration-1.2.3-beta.1.zip").is_file()


@pytest.mark.parametrize("filename", ["config.json", "demo.py", "icon.png"])
def test_build_package_rejects_symlinked_deployment_files(
    tmp_path: Path, monkeypatch, filename: str, require_symlink_support
) -> None:
    integration = _integration_with_entry_point(tmp_path / f"symlink-package-{filename}", "demo.py")
    deployment_file = integration / filename
    external = tmp_path / f"external-package-{filename.replace('.', '-')}"
    external.write_bytes(deployment_file.read_bytes())
    deployment_file.unlink()
    deployment_file.symlink_to(external)
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *args: None)

    with pytest.raises(PackageBuildError, match="regular, non-symlink"):
        build_package(integration, tmp_path / "package.zip")


def test_package_dependencies_target_deployment_runtime(tmp_path: Path, monkeypatch) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("example==1.0\n", encoding="utf-8")
    target = tmp_path / "dependencies"
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr("hiveup.packaging.subprocess.run", run)

    install_dependencies(requirements, target)

    run.assert_called_once_with(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-r",
            str(requirements),
            *(argument for platform in TARGET_PLATFORMS for argument in ("--platform", platform)),
            "--python-version",
            TARGET_PYTHON_VERSION,
            "--implementation",
            "cp",
            "--abi",
            "cp313",
            "--only-binary=:all:",
            "--target",
            str(target),
            "-q",
        ],
        capture_output=True,
        text=True,
    )


def test_package_dependency_error_explains_wheel_contract(tmp_path: Path, monkeypatch) -> None:
    requirements = tmp_path / "requirements.txt"
    target = tmp_path / "dependencies"
    monkeypatch.setattr(
        "hiveup.packaging.subprocess.run",
        Mock(return_value=subprocess.CompletedProcess([], 1, "", "No matching distribution found")),
    )

    try:
        install_dependencies(requirements, target)
    except PackageBuildError as exc:
        message = str(exc)
    else:
        raise AssertionError("Expected dependency installation to fail")

    assert f"CPython {TARGET_PYTHON_VERSION}" in message
    assert "Amazon Linux 2023 (x86-64, glibc 2.34)" in message
    assert "must provide compatible wheels" in message
    assert "No matching distribution found" in message


def test_package_requires_requirements_even_when_validation_is_skipped(tmp_path: Path) -> None:
    integration = _integration_with_entry_point(tmp_path / "missing-requirements", "demo.py")
    (integration / "requirements.txt").unlink()

    result = CliRunner().invoke(app, ["package", str(integration), "--skip-validate"])

    assert result.exit_code == 2
    assert "requirements.txt not found" in result.output


def test_doctor_handles_successful_version_command_without_output(monkeypatch) -> None:
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 0, "", "")),
    )

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 0
    assert "ruff: unknown" in result.output
    assert "bandit: unknown" in result.output
    assert "pip-audit: unknown" in result.output


def test_build_package_replaces_output_without_mutating_integration(tmp_path: Path, monkeypatch) -> None:
    integration = tmp_path / "demo"
    integration.mkdir()
    (integration / "config.json").write_text('{"entry_point": "demo.py"}\n', encoding="utf-8")
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (integration / "icon.png").write_bytes(b"png")
    (integration / "requirements.txt").write_text("autohive-integrations-sdk~=2.0.1\n", encoding="utf-8")
    owned_dependencies = integration / "dependencies"
    owned_dependencies.mkdir()
    owned_file = owned_dependencies / "keep.txt"
    owned_file.write_text("developer-owned", encoding="utf-8")
    package = tmp_path / "demo.zip"
    package.write_bytes(b"old archive")

    def stage_dependencies(requirements: Path, target: Path) -> None:
        assert requirements == integration / "requirements.txt"
        (target / "pure_python").mkdir(parents=True)
        (target / "pure_python" / "__init__.py").write_text("", encoding="utf-8")
        (target / "native_extension.so").write_bytes(b"native wheel content")

    monkeypatch.setattr("hiveup.packaging.install_dependencies", stage_dependencies)

    build_package(integration, package)

    assert owned_file.read_text(encoding="utf-8") == "developer-owned"
    assert set(integration.iterdir()) == {
        integration / "config.json",
        integration / "requirements.txt",
        integration / "demo.py",
        integration / "icon.png",
        owned_dependencies,
    }
    with zipfile.ZipFile(package) as archive:
        assert set(archive.namelist()) == {
            "config.json",
            "demo.py",
            "icon.png",
            "dependencies/native_extension.so",
            "dependencies/pure_python/__init__.py",
        }


def _git_integration_without_canonical_tests(tmp_path: Path, *, existing: bool) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Integrations\n", encoding="utf-8")
    integration = repo / "good-integration"

    if existing:
        shutil.copytree(EXAMPLES / "good-integration", integration)
        (integration / "tests" / "test_good_integration_unit.py").unlink()

    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    base_ref = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    if not existing:
        shutil.copytree(EXAMPLES / "good-integration", integration)
        (integration / "tests" / "test_good_integration_unit.py").unlink()
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add integration"], cwd=repo, check=True)

    return integration, base_ref


def _jpeg_with_dimensions(width: int, height: int) -> bytes:
    frame = b"\x08" + struct.pack(">HH", height, width) + b"\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(frame) + 2) + frame + b"\xff\xd9"


def _integration_with_entry_point(path: Path, entry_point: str) -> Path:
    shutil.copytree(EXAMPLES / "good-integration", path)
    original = path / "good_integration.py"
    replacement = path / entry_point
    replacement.parent.mkdir(parents=True, exist_ok=True)
    original.rename(replacement)
    replacement.write_text(
        replacement.read_text(encoding="utf-8").replace("good_integration", replacement.stem),
        encoding="utf-8",
    )
    config_path = path / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["entry_point"] = entry_point
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return path
