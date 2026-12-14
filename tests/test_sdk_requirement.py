import json
from pathlib import Path

import pytest

from hiveup.checks.structure import IntegrationValidator
from hiveup.packaging import PackageBuildError, build_package
from hiveup.sdk_requirement import MINIMUM_SDK_VERSION, SdkRequirementError, read_sdk_requirement


@pytest.mark.parametrize(
    "requirement",
    [
        "autohive-integrations-sdk~=1.0.2",
        "autohive_integrations_sdk==1.0.2",
        "Autohive.Integrations.SDK~=1.0.2",
        "autohive-integrations-sdk~=2.0.1",
        "autohive-integrations-sdk~=2.0",
        "autohive-integrations-sdk~=2.0.1,!=2.0.2",
        "autohive-integrations-sdk~=2.0.1,>=2",
        "autohive-integrations-sdk~=2.0.1,>=2.0.2rc1",
        "autohive-integrations-sdk~=2.0.1,>=2.0.2",
        "autohive-integrations-sdk ~= 2.0.1",
        "autohive-integrations-sdk~=2.0.1 --hash=sha256:abc",
        "autohive-integrations-sdk~=2.0.1  # pinned to the 2.0 line",
    ],
)
def test_read_sdk_requirement_accepts_supported_lower_bounds(tmp_path: Path, requirement: str) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(f"requests==2.32.0\n{requirement}\n", encoding="utf-8")

    parsed = read_sdk_requirement(requirements)

    assert parsed.version >= MINIMUM_SDK_VERSION


@pytest.mark.parametrize(
    ("requirement", "message"),
    [
        ("requests==2.32.0", "must include autohive-integrations-sdk~=1.0.2 or later"),
        ("autohive-integrations-sdk", "must declare a stable minimum version"),
        ("autohive-integrations-sdk<=2.0.1", "must declare a stable minimum version"),
        ("autohive-integrations-sdk~=1.0.1", "allows an SDK below the required minimum 1.0.2"),
        ("autohive-integrations-sdk>=1.0", "allows an SDK below the required minimum 1.0.2"),
        ("autohive-integrations-sdk>=1.0.2rc1", "must include a stable ~= or == pin"),
        ("autohive-integrations-sdk>=3.0.0.dev0", "must include a stable ~= or == pin"),
        ("autohive-integrations-sdk==2.1.0.post1", "must declare a stable minimum version"),
        ("autohive-integrations-sdk==3.0.0rc1.post1", "must declare a stable minimum version"),
        ("autohive-integrations-sdk==3.0.0rc1+local", "must declare a stable minimum version"),
        ("autohive-integrations-sdk==1.0.1rc1", "allows an SDK below the required minimum 1.0.2"),
        ("autohive-integrations-sdk>=2.0.1", r"autohive-integrations-sdk>=2\.0\.1.*must include a stable ~= or == pin"),
        ("autohive-integrations-sdk>2.0.1", "must include a stable ~= or == pin"),
        ("Autohive.Integrations.SDK>=1.0.2", r"Pin the SDK with ~=1\.0\.2"),
        (
            "autohive-integrations-sdk>=2.0.1,<3",
            r"autohive-integrations-sdk<3,>=2\.0\.1.*must include a stable ~= or == pin",
        ),
        ("autohive-integrations-sdk>=2.0.1,==2.0.1.post1", "must include a stable ~= or == pin"),
        # The pin after --config-settings is an option value, not a version specifier.
        ("autohive-integrations-sdk>=2.0.1 --config-settings=example=~=2.0.1", "must include a stable ~= or == pin"),
        ("autohive-integrations-sdk>=2.0.1 # ~=2.0.1", "must include a stable ~= or == pin"),
        ("autohive-integrations-sdk~=", "Could not parse the autohive-integrations-sdk requirement"),
    ],
)
def test_read_sdk_requirement_rejects_missing_or_unsupported_lower_bounds(
    tmp_path: Path,
    requirement: str,
    message: str,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(f"{requirement}\n", encoding="utf-8")

    with pytest.raises(SdkRequirementError, match=message):
        read_sdk_requirement(requirements)


@pytest.mark.parametrize(
    ("requirement", "version_text"),
    [
        ("autohive-integrations-sdk==3.0.0rc1", "3.0.0rc1"),
        ("autohive-integrations-sdk~=3.0.0rc1", "3.0.0rc1"),
        ("autohive-integrations-sdk~=3.0.0RC2", "3.0.0RC2"),
        ("autohive-integrations-sdk>=2.0.1,==3.0.0rc1", "3.0.0rc1"),
        ("autohive-integrations-sdk==3.0.0.dev0", "3.0.0.dev0"),
        ("autohive-integrations-sdk~=3.0.0.dev0", "3.0.0.dev0"),
        ("autohive-integrations-sdk==3.0.0a1", "3.0.0a1"),
        ("autohive-integrations-sdk~=3.0.0b1", "3.0.0b1"),
        ("autohive-integrations-sdk==3.0.0rc1.dev1", "3.0.0rc1.dev1"),
        # Pip reads these as 3.0.0rc1 and 3.0.0b2, and writes that form in the installed package.
        ("autohive-integrations-sdk==3.0.0-rc1", "3.0.0-rc1"),
        ("autohive-integrations-sdk==3.0.0.rc1", "3.0.0.rc1"),
        ("autohive-integrations-sdk==3.0.0beta2", "3.0.0beta2"),
    ],
)
def test_read_sdk_requirement_reads_a_pre_release_as_the_release_it_comes_before(
    tmp_path: Path, requirement: str, version_text: str
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(f"{requirement}\n", encoding="utf-8")

    parsed = read_sdk_requirement(requirements)

    assert parsed.version == (3, 0, 0)
    assert parsed.version_text == version_text


def test_read_sdk_requirement_accepts_a_pre_release_pin_next_to_a_stable_lower_bound(tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("autohive-integrations-sdk>=2.0.1,==2.0.1rc1\n", encoding="utf-8")

    assert read_sdk_requirement(requirements).version == (2, 0, 1)


def test_read_sdk_requirement_rejects_environment_marker(tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(
        "autohive-integrations-sdk~=1.0.2; python_version >= '3.13'\n",
        encoding="utf-8",
    )

    with pytest.raises(SdkRequirementError, match="must not use an environment marker"):
        read_sdk_requirement(requirements)


@pytest.mark.parametrize(
    "second_requirement",
    ["autohive-integrations-sdk~=1.0.1", "autohive-integrations-sdk", "autohive-integrations-sdk>=2.0.1"],
)
def test_read_sdk_requirement_validates_every_declaration(
    tmp_path: Path,
    second_requirement: str,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(
        f"autohive-integrations-sdk~=2.0.1\n{second_requirement}\n",
        encoding="utf-8",
    )

    with pytest.raises(SdkRequirementError):
        read_sdk_requirement(requirements)


def test_build_package_enforces_sdk_floor_when_other_validation_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = _integration(tmp_path, "autohive-integrations-sdk~=1.0.1")
    install_called = False

    def install_dependencies(*_args) -> None:
        nonlocal install_called
        install_called = True

    monkeypatch.setattr("hiveup.packaging.install_dependencies", install_dependencies)

    with pytest.raises(PackageBuildError, match="required minimum 1.0.2"):
        build_package(integration, tmp_path / "demo.zip")

    assert install_called is False
    assert not (tmp_path / "demo.zip").exists()


def test_build_package_accepts_a_release_candidate_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = _integration(tmp_path, "autohive-integrations-sdk~=3.0.0rc1")
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *_args: None)

    warnings = build_package(integration, tmp_path / "demo.zip")

    assert warnings == []
    assert (tmp_path / "demo.zip").exists()


def test_build_package_rejects_an_open_sdk_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = _integration(tmp_path, "autohive-integrations-sdk>=2.0.1")
    monkeypatch.setattr("hiveup.packaging.install_dependencies", lambda *_args: None)

    with pytest.raises(PackageBuildError, match="must include a stable ~= or == pin"):
        build_package(integration, tmp_path / "demo.zip")

    assert not (tmp_path / "demo.zip").exists()


@pytest.mark.parametrize(
    "content",
    [
        "autohive-integrations-sdk>=2.0.1,\\\n~=2.0.1\n",
        "autohive-integrations-sdk \\\n  ~=2.0.1\n",
    ],
)
def test_read_sdk_requirement_joins_continued_lines(tmp_path: Path, content: str) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(content, encoding="utf-8")

    parsed = read_sdk_requirement(requirements)

    assert parsed.version == (2, 0, 1)


def test_read_sdk_requirement_ignores_other_requirements_and_options(tmp_path: Path) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(
        "--index-url https://example.com/simple\n"
        "-r base.txt\n"
        "./local-package\n"
        "requests>=2  # comment\n"
        "autohive-integrations-sdk~=2.0.1\n",
        encoding="utf-8",
    )

    parsed = read_sdk_requirement(requirements)

    assert parsed.version_text == "2.0.1"
    assert parsed.exact_pin is None


@pytest.mark.parametrize(
    ("requirement", "exact_pin"),
    [
        ("autohive-integrations-sdk>=2.0.1,==2.0.1", "==2.0.1"),
        ("autohive-integrations-sdk==2.0.1,>=2.0.1", "==2.0.1"),
        ("autohive-integrations-sdk~=2.0.1,==2.0.1", "==2.0.1"),
        ("autohive-integrations-sdk~=2.0.1,\\\n==2.0.1", "==2.0.1"),
    ],
)
def test_read_sdk_requirement_finds_an_exact_pin_in_any_position(
    tmp_path: Path, requirement: str, exact_pin: str
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(f"{requirement}\n", encoding="utf-8")

    assert read_sdk_requirement(requirements).exact_pin == exact_pin


@pytest.mark.parametrize("requirement", ["autohive-integrations-sdk==2.1.0", "autohive-integrations-sdk===2.1.0"])
def test_structure_check_warns_about_an_exact_sdk_pin(tmp_path: Path, requirement: str) -> None:
    validator = IntegrationValidator(_integration(tmp_path, requirement))

    validator._check_requirements_txt()

    assert validator.errors == []
    assert [warning.message for warning in validator.warnings] == [
        f"{requirement} pins one exact version — use autohive-integrations-sdk~=2.1.0 so patch releases are installed"
    ]


def test_structure_check_accepts_a_compatible_sdk_pin_without_warnings(tmp_path: Path) -> None:
    validator = IntegrationValidator(_integration(tmp_path, "autohive-integrations-sdk~=2.1.0"))

    validator._check_requirements_txt()

    assert validator.errors == []
    assert validator.warnings == []


@pytest.mark.parametrize(
    "requirement",
    [
        "autohive-integrations-sdk>=2.1.0,==2.1.0",
        "autohive-integrations-sdk==2.1.0,>=2.1.0",
        "autohive-integrations-sdk~=2.1.0,==2.1.0",
    ],
)
def test_structure_check_warns_about_an_exact_pin_in_any_position(tmp_path: Path, requirement: str) -> None:
    validator = IntegrationValidator(_integration(tmp_path, requirement))

    validator._check_requirements_txt()

    assert validator.errors == []
    assert [warning.message for warning in validator.warnings] == [
        "autohive-integrations-sdk==2.1.0 pins one exact version — "
        "use autohive-integrations-sdk~=2.1.0 so patch releases are installed"
    ]


@pytest.mark.parametrize(
    "requirement",
    [
        "autohive-integrations-sdk~=3.0.0",
        "autohive-integrations-sdk~=3.0.0rc1",
        "autohive-integrations-sdk~=3.0.0.dev0",
        "autohive-integrations-sdk~=3.1",
    ],
)
def test_structure_check_accepts_an_sdk_3_pin_without_warnings(tmp_path: Path, requirement: str) -> None:
    validator = IntegrationValidator(_integration(tmp_path, requirement))

    validator._check_requirements_txt()

    assert validator.errors == []
    assert validator.warnings == []


def test_structure_check_suggests_a_compatible_pin_that_keeps_the_release_candidate(tmp_path: Path) -> None:
    validator = IntegrationValidator(_integration(tmp_path, "autohive-integrations-sdk==3.0.0rc1"))

    validator._check_requirements_txt()

    assert validator.errors == []
    assert [warning.message for warning in validator.warnings] == [
        "autohive-integrations-sdk==3.0.0rc1 pins one exact version — "
        "use autohive-integrations-sdk~=3.0.0rc1 so patch releases are installed"
    ]


def test_structure_check_warns_about_an_unknown_sdk_major_version(tmp_path: Path) -> None:
    validator = IntegrationValidator(_integration(tmp_path, "autohive-integrations-sdk~=4.0.0"))

    validator._check_requirements_txt()

    assert validator.errors == []
    assert [warning.message for warning in validator.warnings] == [
        "Unknown SDK major version 4 in requirements.txt — expected major version 1, 2, 3"
    ]


def test_structure_check_suggests_a_compatible_pin_for_an_older_exact_version(tmp_path: Path) -> None:
    validator = IntegrationValidator(_integration(tmp_path, "autohive-integrations-sdk==2.0.0"))

    validator._check_requirements_txt()

    assert "upgrade to autohive-integrations-sdk~=2.1.0 or later" in validator.warnings[1].message


def _integration(root: Path, sdk_requirement: str) -> Path:
    integration = root / "demo"
    integration.mkdir()
    (integration / "config.json").write_text(
        json.dumps({"name": "Demo", "version": "1.0.0", "entry_point": "demo.py"}),
        encoding="utf-8",
    )
    (integration / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (integration / "icon.png").write_bytes(b"png")
    (integration / "requirements.txt").write_text(f"{sdk_requirement}\n", encoding="utf-8")
    return integration
