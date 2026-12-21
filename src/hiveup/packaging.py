"""Build deployment-compatible integration packages."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from hiveup.core.deployment import (
    is_deployment_source,
    is_excluded_development_path,
)
from hiveup.sdk_requirement import SdkRequirementError, read_sdk_requirement, sdk_requirement_warnings

# Lambda Python 3.13 uses AL2023/glibc 2.34. pip treats --platform tags
# literally, so include every compatible PEP 600 floor and legacy alias.
TARGET_PLATFORMS = tuple(f"manylinux_2_{minor}_x86_64" for minor in range(34, 4, -1)) + (
    "manylinux2014_x86_64",
    "manylinux2010_x86_64",
    "manylinux1_x86_64",
)
TARGET_PYTHON_VERSION = "3.13"
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
ZIP_FILE_MODE = 0o100644
PACKAGE_OPTIONS_FILE = ".hiveup-package.json"


class PackageBuildError(RuntimeError):
    """Raised when an integration package cannot be built."""


def build_package(directory: Path, package_path: Path) -> list[str]:
    """Write a deployable integration archive and return non-blocking SDK advisories."""

    _validate_package_output(directory, package_path)
    _validate_deployment_files(directory)
    requirements = directory / "requirements.txt"
    if not _is_regular_file(requirements):
        raise PackageBuildError(f"requirements.txt not found: {requirements}")
    try:
        requirement = read_sdk_requirement(requirements)
    except SdkRequirementError as exc:
        raise PackageBuildError(str(exc)) from exc

    with tempfile.TemporaryDirectory() as temporary_directory:
        dependencies = Path(temporary_directory) / "dependencies"
        install_dependencies(requirements, dependencies)
        write_package_zip(directory, package_path, dependencies if dependencies.exists() else None)

    return sdk_requirement_warnings(requirement)


def _validate_deployment_files(directory: Path) -> None:
    config_path = directory / "config.json"
    if not _is_regular_file(config_path):
        raise PackageBuildError(f"config.json must be a regular, non-symlink file: {config_path}")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise PackageBuildError(f"Could not read config.json: {exc}") from exc
    if not isinstance(config, dict):
        raise PackageBuildError("config.json must contain a JSON object")

    entry_point = config.get("entry_point")
    if not isinstance(entry_point, str) or not entry_point or Path(entry_point).name != entry_point:
        raise PackageBuildError("entry_point must name a Python file at the integration root")
    entry_path = directory / entry_point
    if not _is_regular_file(entry_path):
        raise PackageBuildError(f"entry_point must be a regular, non-symlink file: {entry_path}")

    icons = _root_icons(directory)
    if not icons:
        raise PackageBuildError("A regular, non-symlink icon.png, icon.jpg, or icon.jpeg is required")
    if len(icons) > 1:
        raise PackageBuildError(f"Exactly one integration icon is required; found: {_icon_names(icons)}")
    if not _is_regular_file(icons[0]):
        raise PackageBuildError(f"Integration icon must be a regular, non-symlink file: {icons[0]}")

    _reject_deployment_symlinks(directory)


def _is_regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _validate_package_output(directory: Path, package_path: Path) -> None:
    if package_path.suffix.casefold() != ".zip":
        raise PackageBuildError(f"Package output must use a .zip extension: {package_path}")

    output = package_path.resolve()
    protected = [directory / "requirements.txt"]
    protected.extend(
        path
        for path in directory.rglob("*")
        if path.is_file() and not path.is_symlink() and is_deployment_source(path.relative_to(directory))
    )
    if any(path.resolve() == output for path in protected):
        raise PackageBuildError(f"Package output cannot overwrite integration source: {package_path}")


def _root_icons(directory: Path) -> list[Path]:
    return sorted(path for path in directory.iterdir() if path.name.casefold() in {"icon.jpeg", "icon.jpg", "icon.png"})


def _icon_names(icons: list[Path]) -> str:
    return ", ".join(path.name for path in icons)


def _reject_deployment_symlinks(directory: Path) -> None:
    for path in directory.rglob("*"):
        relative = path.relative_to(directory)
        if is_excluded_development_path(relative):
            continue
        if path.is_symlink():
            raise PackageBuildError(f"Deployment source cannot be a symlink: {relative.as_posix()}")


def install_dependencies(requirements: Path, target: Path) -> None:
    """Resolve deployment wheels into fresh staging, honoring requirements constraints.

    build_package creates a new target for every invocation so repackaging can
    pick up newer compatible dependencies without reusing a previous install.
    Exact pins intentionally keep their specified versions.
    """

    command = [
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
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode == 0:
        return

    output = (result.stderr or result.stdout).strip()
    detail = f"\n{output}" if output else ""
    raise PackageBuildError(
        f"Could not install dependencies for CPython {TARGET_PYTHON_VERSION} on "
        "Amazon Linux 2023 (x86-64, glibc 2.34). "
        f"All dependencies must provide compatible wheels.{detail}"
    )


def write_package_zip(directory: Path, package_path: Path, dependencies: Path | None) -> None:
    """Write an integration and staged dependencies atomically to a deployment ZIP root."""

    _validate_package_output(directory, package_path)
    dependency_files = _dependency_files(directory, dependencies)
    package_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=package_path.parent,
        prefix=f".{package_path.name}.",
        suffix=".tmp",
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            temporary_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            package_files = [
                (path.relative_to(directory).as_posix(), path) for path in _package_files(directory, temporary_path)
            ]
            package_files.extend(dependency_files)
            for archive_name, path in sorted(package_files):
                _write_file(archive, path, archive_name)
        temporary_path.replace(package_path)
    except OSError as exc:
        raise PackageBuildError(f"Could not write package {package_path}: {exc}") from exc
    finally:
        temporary_path.unlink(missing_ok=True)


def _dependency_files(directory: Path, dependencies: Path | None) -> list[tuple[str, Path]]:
    """Exclude explicitly reviewed optional dependency submodules from this ZIP only."""
    options_path = directory / PACKAGE_OPTIONS_FILE
    exclusions: list[str] = []
    if options_path.exists() or options_path.is_symlink():
        if not _is_regular_file(options_path):
            raise PackageBuildError(f"{PACKAGE_OPTIONS_FILE} must be a regular, non-symlink file")
        try:
            options = json.loads(options_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise PackageBuildError(f"Could not read {PACKAGE_OPTIONS_FILE}: {exc}") from exc
        if not isinstance(options, dict) or set(options) != {"exclude_dependencies"}:
            raise PackageBuildError(f"{PACKAGE_OPTIONS_FILE} must contain only exclude_dependencies")
        exclusions = options["exclude_dependencies"]
        if not isinstance(exclusions, list):
            raise PackageBuildError("exclude_dependencies must be a list of Python submodule paths")
        for exclusion in exclusions:
            if not isinstance(exclusion, str):
                raise PackageBuildError("Dependency exclusions must be Python submodule paths")
            relative = PurePosixPath(exclusion)
            parts = relative.parts
            module_parts = (*parts[:-1], relative.stem) if relative.suffix == ".py" else parts
            if (
                len(parts) < 2
                or relative.as_posix() != exclusion
                or not all(part.isidentifier() for part in module_parts)
            ):
                raise PackageBuildError(f"Invalid dependency submodule exclusion: {exclusion!r}")

    files = (
        [
            (path.relative_to(dependencies).as_posix(), path)
            for path in dependencies.rglob("*")
            if path.is_file() and not path.is_symlink() and path.suffix.lower() != ".pyc"
        ]
        if dependencies
        else []
    )
    for exclusion in exclusions:
        if not any(name == exclusion or name.startswith(exclusion + "/") for name, _ in files):
            raise PackageBuildError(f"Dependency exclusion matched no packaged files: {exclusion}")
    return [
        (f"dependencies/{name}", path)
        for name, path in files
        if not any(name == exclusion or name.startswith(exclusion + "/") for exclusion in exclusions)
    ]


def _package_files(directory: Path, package_path: Path) -> list[Path]:
    output = package_path.resolve()
    icons = _root_icons(directory)
    if len(icons) > 1:
        raise PackageBuildError(f"Exactly one integration icon is required; found: {_icon_names(icons)}")
    files = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if is_excluded_development_path(relative):
            continue
        if path.is_symlink():
            raise PackageBuildError(f"Deployment source cannot be a symlink: {relative.as_posix()}")
        if not path.is_file():
            continue
        if path.resolve() == output:
            continue
        if not is_deployment_source(relative):
            continue
        files.append(path)
    return files


def _write_file(archive: zipfile.ZipFile, path: Path, archive_name: str) -> None:
    info = zipfile.ZipInfo(archive_name, date_time=ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = ZIP_FILE_MODE << 16
    archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
