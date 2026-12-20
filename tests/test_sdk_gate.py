import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import hiveup.cli as cli
from hiveup.checks.static import check_json
from hiveup.cli import _emit_github_annotations, _write_github_outputs, app, run_validation
from hiveup.core.results import CheckResult, SkippedIntegration, ValidationReport
from hiveup.core.sdk_gate import gate_skip_reason
from hiveup.render.console import render_report
from hiveup.render.markdown import render_markdown
from hiveup.sdk_requirement import declared_sdk_major


@pytest.mark.parametrize(
    ("content", "major"),
    [
        ("autohive-integrations-sdk~=1.0.2\n", 1),
        ("autohive-integrations-sdk~=2.1.0\n", 2),
        ("Autohive_Integrations.SDK == 2.0.1  # pinned\n", 2),
        ("autohive-integrations-sdk~=3.0.0\n", 3),
        ("autohive-integrations-sdk~=3.0.0rc1\n", 3),
        ("autohive-integrations-sdk==3.0.0.dev0\n", 3),
        ("autohive-integrations-sdk~=4.0\n", 4),
        # The policy (a ~= or == pin, a minimum version) is not checked here, only the major version.
        ("autohive-integrations-sdk>=2.0\n", 2),
        ("autohive-integrations-sdk==0.1.2\n", 0),
        ("autohive-integrations-sdk>=2.0,<4\nautohive-integrations-sdk~=3.0\n", 3),
        ("requests==2.32.0\n-r other.txt\nautohive-integrations-sdk~=2.0.1 --hash=sha256:abc\n", 2),
        # No version that names a major.
        ("requests==2.32.0\n", None),
        ("autohive-integrations-sdk\n", None),
        ("autohive-integrations-sdk<3\n", None),
        ("autohive-integrations-sdk==3.*\n", None),
        ("autohive-integrations-sdk~=\n", None),
        ("", None),
    ],
)
def test_declared_sdk_major(tmp_path: Path, content: str, major: int | None) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(content, encoding="utf-8")

    assert declared_sdk_major(requirements) == major


def test_declared_sdk_major_is_none_for_a_missing_or_undecodable_file(tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.txt"
    assert declared_sdk_major(requirements) is None

    requirements.write_text("autohive-integrations-sdk==0.1.2\n", encoding="utf-16")
    assert declared_sdk_major(requirements) is None


@pytest.mark.parametrize(
    ("content", "validated_here"),
    [
        ("autohive-integrations-sdk~=1.0.2\n", False),
        ("autohive-integrations-sdk~=2.1.0\n", False),
        # HiveUp 2 validates a pin below the SDK minimum and reports the policy error itself.
        ("autohive-integrations-sdk==0.1.2\n", False),
        ("autohive-integrations-sdk>=2.0\n", False),
        ("autohive-integrations-sdk~=3.0.0rc1\n", True),
        ("autohive-integrations-sdk~=3.0\n", True),
        ("autohive-integrations-sdk~=4.0\n", True),
        # HiveUp 3 validates a requirements.txt without an SDK version and reports the error itself.
        ("requests==2.32.0\n", True),
        ("autohive-integrations-sdk<3\n", True),
        (None, True),
    ],
)
def test_hiveup_3_validates_sdk_3_or_later_and_unreadable_requirements(
    tmp_path: Path, content: str | None, validated_here: bool
) -> None:
    if content is not None:
        (tmp_path / "requirements.txt").write_text(content, encoding="utf-8")

    reason = gate_skip_reason(tmp_path)

    assert (reason is None) is validated_here
    if reason is not None:
        assert "HiveUp 2 validates it" in reason


def _integration(root: Path, name: str, requirements: str | None) -> Path:
    path = root / name
    path.mkdir()
    (path / "config.json").write_text("{}", encoding="utf-8")
    if requirements is not None:
        (path / "requirements.txt").write_text(requirements, encoding="utf-8")
    return path


@pytest.fixture
def mixed_repo(tmp_path: Path, monkeypatch) -> Path:
    _integration(tmp_path, "legacy", "autohive-integrations-sdk~=1.0.2\n")
    _integration(tmp_path, "current", "autohive-integrations-sdk~=2.1.0\n")
    _integration(tmp_path, "next", "autohive-integrations-sdk~=3.0.0rc1\n")
    _integration(tmp_path, "unpinned", None)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_run_validation_without_the_gate_validates_every_integration(mixed_repo: Path) -> None:
    report = run_validation(sorted(mixed_repo.iterdir()), only={"json"})

    assert report.directories == ["current", "legacy", "next", "unpinned"]
    assert report.skipped == []


def test_run_validation_with_the_gate_skips_integrations_for_hiveup_2(mixed_repo: Path) -> None:
    report = run_validation(sorted(mixed_repo.iterdir()), only={"json"}, sdk_gate=True)

    assert report.directories == ["next", "unpinned"]
    assert [result.integration for result in report.results] == ["next", "unpinned"]
    assert [skipped.integration for skipped in report.skipped] == ["current", "legacy"]
    assert "SDK 2" in report.skipped[0].reason
    assert "SDK 1" in report.skipped[1].reason
    assert report.exit_code() == 0


def test_validate_never_skips_an_integration(mixed_repo: Path, monkeypatch) -> None:
    monkeypatch.setattr("hiveup.cli.available_checks", lambda **kwargs: {"json": check_json})

    result = CliRunner().invoke(app, ["validate", "legacy", "current", "--json"])

    payload = json.loads(result.output[result.output.index("{") :])
    assert payload["skipped"] == []
    assert {entry["integration"] for entry in payload["results"]} == {"legacy", "current"}


def test_ci_reports_skips_and_writes_no_comment_when_everything_is_skipped(mixed_repo: Path) -> None:
    comment = mixed_repo / "comment.md"
    outputs = mixed_repo / "outputs"

    result = CliRunner().invoke(
        app,
        ["ci", "legacy", "current", "--github-annotations"]
        + ["--comment-file", str(comment), "--output-file", str(outputs)],
    )

    assert result.exit_code == 0, result.output
    assert not comment.exists()
    assert "::notice::Skipped legacy: requirements.txt asks for SDK 1 — HiveUp 2 validates it" in result.output
    assert "No integrations to validate." in result.output
    output_text = outputs.read_text()
    assert "directories<<EOF_directories\n\nEOF_directories" in output_text
    assert "skipped_directories<<EOF_skipped_directories\nlegacy current\n" in output_text
    assert "comment_path<<EOF_comment_path\n\nEOF_comment_path" in output_text


def test_ci_lists_skips_in_the_comment_when_other_integrations_are_validated(mixed_repo: Path, monkeypatch) -> None:
    # Run only the JSON check: the full CI profile builds environments and calls pip-audit.
    monkeypatch.setattr(cli, "available_checks", lambda **kwargs: {"json": check_json})
    comment = mixed_repo / "comment.md"

    result = CliRunner().invoke(
        app,
        ["ci", "current", "next", "unpinned", "--comment-file", str(comment), "--json"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output[result.output.index("{") :])
    assert [skipped["integration"] for skipped in payload["skipped"]] == ["current"]
    assert {entry["integration"] for entry in payload["results"]} == {"next", "unpinned"}
    markdown = comment.read_text()
    assert "**Changed directories:** `next unpinned`" in markdown
    assert "**Skipped:** `current` — requirements.txt asks for SDK 2 — HiveUp 2 validates it" in markdown


def test_skips_render_in_console_markdown_outputs_and_annotations(tmp_path: Path, capsys) -> None:
    report = ValidationReport(
        [CheckResult("json", "current", "passed")],
        directories=["current"],
        skipped=[SkippedIntegration("next", "requirements.txt asks for SDK 3 — HiveUp 3 validates it")],
    )

    render_report(report)
    _emit_github_annotations(report)
    console = capsys.readouterr().out
    assert "⏭️ next: requirements.txt asks for SDK 3 — HiveUp 3 validates it" in console
    assert "::notice::Skipped next: requirements.txt asks for SDK 3 — HiveUp 3 validates it" in console

    assert "**Skipped:** `next`" in render_markdown(report, dirs="current")

    outputs = tmp_path / "outputs"
    _write_github_outputs(outputs, report, comment_file=None, dirs="current")
    assert "skipped_directories<<EOF_skipped_directories\nnext\n" in outputs.read_text()
    assert report.to_dict()["skipped"] == [
        {"integration": "next", "reason": "requirements.txt asks for SDK 3 — HiveUp 3 validates it"}
    ]
