# Autohive Integrations Tooling

Validation tools and CI/CD workflows for Autohive integrations.

> 📖 **Building an integration?** See the [SDK documentation](https://github.com/autohive-ai/integrations-sdk/tree/master/docs/manual) for the tutorial, structure reference, and patterns.

**Requires: Python 3.13+**

## What's Included

| File | Description |
|------|-------------|
| `action.yml` | Composite GitHub Action for cross-repo integration validation ([usage](#usage-as-github-action)) |
| `scripts/validate_integration.py` | Structure and config validation ([docs](scripts/docs/validate_integration.md)) |
| `scripts/check_code.py` | Syntax, import, JSON, lint, format, security, dependency, and config sync checks ([docs](scripts/docs/check_code.md)) |
| `scripts/check_imports.py` | Import availability checker ([docs](scripts/docs/check_imports.md)) |
| `scripts/check_readme.py` | README update verification ([docs](scripts/docs/check_readme.md)) |
| `scripts/check_version_bump.py` | Version bump verification with bump-level recommendations ([docs](scripts/docs/check_version_bump.md)) |
| `scripts/check_config_sync.py` | Config-code sync checker ([docs](scripts/docs/check_config_sync.md)) |
| `scripts/run_tests.py` | Unit test runner with coverage ([docs](scripts/docs/run_tests.md)) |
| `scripts/get_changed_dirs.py` | Changed directory detection ([docs](scripts/docs/get_changed_dirs.md)) |
| `hiveup release-plan` / `release-changes` / `release-manifest` | Manual or version-bump release selection and checksummed deployment manifests |
| `.github/workflows/validate-integration.yml` | PR validation pipeline |
| `.github/workflows/self-test.yml` | Regression guard for tooling scripts |
| `.github/workflows/conv-commits.yml` | Conventional commit enforcement |
| `requirements-dev.txt` | Dev tool dependencies (ruff, bandit, pip-audit, pytest, pytest-asyncio, pytest-cov) |
| `ruff.toml` | Ruff linter and formatter configuration |
| `CONTRIBUTING.md` | Contributor guide |
| `LOCAL_DEVELOPMENT.md` | Local development workflow and documentation map |
| `INTEGRATION_CHECKLIST.md` | Manual review checklist |
| `tests/examples/` | Test fixtures for validation scripts |

## CI Pipeline

```mermaid
flowchart TB
    subgraph triggers["Triggers"]
        PR["Pull Request"]
        PUSH_SCRIPTS["Push — scripts/ or tests/ changed"]
        PUSH_MAIN["Push — master/main"]
    end

    subgraph wf1["validate-integration.yml"]
        ACTION["action.yml (composite action)"]
        ACTION --> INSTALL["Install HiveUp"]
        INSTALL --> CI["hiveup ci"]
        CI -->|discover changed dirs from base ref| COND{dirs empty?}
        COND -->|Yes| SKIP[Skip all checks]
        COND -->|No| GROUPS["Five result groups:<br/>structure · code · tests · readme · version"]
        GROUPS --> CMT_POST[Post PR comment]
    end

    subgraph wf2["self-test.yml"]
        ST[Run scripts against tests/examples/]
    end

    subgraph wf3["conv-commits.yml"]
        PRT[Validate PR title]
        CMT[Validate commit messages]
    end

    subgraph external["External Repos"]
        EXT["uses: autohive-ai/autohive-integrations-tooling@v2"]
    end

    PR --> wf1
    PR --> wf2
    PR --> wf3
    PUSH_SCRIPTS --> wf2
    PUSH_MAIN --> wf3
    EXT -.-> ACTION
```

**What each HiveUp result group owns:**

| Result group | HiveUp checks | Checks |
|--------------|---------------|--------|
| Structure | `structure` | Folder name, required files, config.json schema, `__init__.py`, requirements.txt, tests/, icon size, unused scopes ([legacy script details](scripts/docs/validate_integration.md)) |
| Code | `syntax`, `imports`, `json`, `lint`, `format`, `security`, `audit`, `sync`, `fetch` | Isolated dependency and import validation, compilation, JSON validity, Ruff, Bandit, pip-audit, config sync, and fetch-response patterns ([legacy code-check details](scripts/docs/check_code.md)) |
| Tests | `tests` | Runs each integration's `test_*_unit.py` files with pytest and isolated dependencies; warns if none exist ([legacy runner details](scripts/docs/run_tests.md)) |
| README | `readme` | For a new integration, checks that the repository README was updated ([legacy check details](scripts/docs/check_readme.md)) |
| Version | `version` | Checks that config.json version increased and recommends a bump level ([legacy check details](scripts/docs/check_version_bump.md)) |

When directories are not supplied, `hiveup ci` discovers changed integration directories from `base_ref`; the legacy discovery behavior is documented [here](scripts/docs/get_changed_dirs.md).

## Usage as GitHub Action

This repository provides a composite GitHub Action that other repos can use to validate integrations.

### Basic usage

```yaml
name: Validate Integration

on:
  pull_request:
    branches: [master, main]

jobs:
  validate:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - uses: autohive-ai/autohive-integrations-tooling@v2
        with:
          base_ref: origin/${{ github.base_ref }}
```

### Inputs

| Input | Required | Default | Description |
|-------|----------|---------|-------------|
| `base_ref` | No* | — | Git ref to diff against for detecting changed directories |
| `directories` | No* | — | Space-separated list of directories to validate (skips auto-detection) |
| `python_version` | No | `3.13` | Python version to use |
| `post_comment` | No | `true` | Post a sticky PR comment with results |
| `comment_header` | No | `validation-results-v3` | Header used to identify the sticky PR comment. HiveUp 2 defaults to `validation-results`, so the two versions keep separate comments |

\* Either `base_ref` or `directories` must be provided.

### Outputs

| Output | Description |
|--------|-------------|
| `directories` | Space-separated list of validated directories |
| `skipped_directories` | Space-separated list of directories skipped because another HiveUp major version validates them. See [Running two HiveUp major versions](#running-two-hiveup-major-versions) |
| `structure_result` | `success`, `failure`, or `skipped` |
| `code_result` | `success`, `failure`, or `skipped` |
| `tests_result` | `success`, `failure`, or `skipped` |
| `readme_result` | `success`, `failure`, or `skipped` |
| `version_result` | `success`, `failure`, or `skipped` |
| `structure_output` | Full output of the structure check |
| `code_output` | Full output of the code check |
| `tests_output` | Test summary and warning groups; original output for failures, capture fallback, or extra diagnostics |
| `readme_output` | Full output of the README check |
| `version_output` | Full output of the version check |
| `comment_path` | Path to the rendered Markdown PR comment body, useful for fork-safe comment posting from a separate workflow |

### Running two HiveUp major versions

A repository whose integrations pin different SDK major versions runs HiveUp 2
(`@v2`) and HiveUp 3 (`@v3`) as two jobs. The action reads the SDK major version from
every changed integration's `requirements.txt` and skips the integrations that the
other version validates, so each integration is validated exactly once:

| HiveUp | Validates |
|--------|-----------|
| `v2` | SDK major version below 3 |
| `v3` | SDK 3 or later, and a `requirements.txt` that is missing, cannot be decoded, or has no SDK version |

A skipped integration is listed in the PR comment, in a `::notice::` annotation, and in
the `skipped_directories` output, and it does not make the job fail. When a version skips
every changed integration, it writes no PR comment and deletes its earlier comment. HiveUp 2
and HiveUp 3 use different default `comment_header` values (`validation-results` and
`validation-results-v3`), so one job does not delete the comment of the other. If you set
`comment_header`, keep the two values different.

Only `hiveup ci`, which the action runs, skips integrations. `hiveup validate`, `check`,
`test` and `package` never skip an integration, so HiveUp 3 still validates SDK 1.x and
2.x integrations locally. `hiveup create` and `hiveup init` scaffold SDK 2.1.0 until SDK
3.0.0 is stable.

### PR Comment

When `post_comment` is enabled, the action posts a sticky comment on the PR with a summary table showing ✅ Passed, ⚠️ Passed with warnings, or ❌ Failed for each check, along with expandable full output.

Test summaries use captured pytest outcomes and retain the compatibility runner's
coverage parser, including branch-coverage totals. Passing tests show grouped
warnings with separate occurrence and affected-test counts; failing tests keep
their full diagnostic output. Invalid capture falls back to the original pytest
output. Tables use displayed Unicode width. Multi-integration README/version
blocks identify their integration, and diagnostic backticks cannot close the
surrounding Markdown fence.

Markdown, console failure details, and Action outputs compare structured/raw
diagnostics after removing ANSI colors and surrounding whitespace. Distinct
diagnostics remain separate. JSON retains raw diagnostic data, except that exact
duplicate Bandit `nosec encountered` lines are intentionally removed at the check
level on **all** surfaces. Successful security checks also show their distinct
`nosec` warnings in the console. Warning source summaries use package-,
integration-, or workspace-relative paths; an unknown absolute source displays
its basename without merging distinct original sources.

## Versioning

The **major** version of this tooling matches the [Autohive Integrations SDK](https://github.com/autohive-ai/integrations-sdk) major version it targets. The **minor** and **patch** versions are the tooling's own iteration and do _not_ correspond to SDK releases.

For example, `2.1.0` means "the second tooling release for SDK v2" — it does not imply an SDK `2.1.0` exists.

| Tooling version | Meaning |
|-----------------|---------|
| `2.0.0` | Initial tooling release for SDK v2 |
| `2.1.0` | New checks or features (still SDK v2) |
| `2.1.1` | Bug-fix to the tooling (still SDK v2) |
| `2.4.0a1` | First Python HiveUp rewrite prerelease after tooling `2.3.0` |
| `2.4.1` | Stable HiveUp patch release with improved CI output and behavior |
| `2.5.0` | GitHub deployment release selection and manifest support |
| `2.5.1` | Reject unsupported root input-schema combinators, arrays without items, and empty custom auth |
| `2.5.2` | Slugify user-facing config names for default package filenames |
| `2.5.3` | Require a `~=` or `==` pin on the SDK requirement |
| `2.5.4` | Scaffold SDK 2.1.0 starters with auth-matched test fixtures; warn on SDK requirements below 2.1.0 |
| `2.5.5` | Correct fetch/structure validation, Lambda wheel selection, and local/CI reporting |
| `2.6.0` | `hiveup ci` skips SDK 3+ integrations so HiveUp 2 and 3 can run side by side; validate file unions; structured pytest results; accept SDK pre-release pins |
| `3.0.0` | `hiveup ci` validates SDK 3+ and unpinned integrations and skips SDK 1–2 integrations, which HiveUp 2 validates; separate default PR comment header |

The Python distribution, import package, and executable are all named `hiveup`.
`src/hiveup/__init__.py` is the single package-version source; build metadata
reads the version from there.

## GitHub deployment release metadata

`hiveup release-plan` resolves `all` or a comma/newline-separated manual
selection to top-level integration paths without evaluating shell input.
`hiveup release-changes --base-ref <sha>` is the merge-CI equivalent: it emits
only new integrations and integrations whose semantic version increased since
the supplied commit. A merge with no integration version bumps produces no
release.

`hiveup release-manifest` verifies every selected `<path>.zip` and writes the
schema consumed by Autohive. Manifest schema 3 records whether the release is
an incremental merge release or a manual snapshot, the current and preceding
commit SHAs, the GitHub workflow run ID, repository path, config name and
version, package type, byte size, and SHA-256. This lets Autohive consume every
release after its stored cursor and deterministically keep the newest package
when a repository path occurs more than once.

The top-level integration folder is the repository identity. No separate source
ID is generated or maintained. The optional release configuration is used only
for package-type overrides:

```json
{
  "schema_version": 1,
  "integrations": {
    "renamed-folder": {
      "package_type": "container"
    }
  }
}
```

`package_type` is `preserve` by default; `zip` and `container` are explicit
requests that Autohive still validates against its server-side conversion
policy. A folder move is surfaced as a new repository path and requires a
one-time reviewed binding in Autohive. Stale paths and unsafe selections fail
before a release is created.

## Install HiveUp from a local build

HiveUp is currently distributed as a local build. It is **not
published to PyPI**. PyPI Trusted Publishing is deferred to
[issue #50](https://github.com/Autohive-AI/autohive-integrations-tooling/issues/50).

Build the wheel and source distribution:

```bash
git clone https://github.com/Autohive-AI/autohive-integrations-tooling.git
cd autohive-integrations-tooling

uv python install 3.13
uv venv --python 3.13
source .venv/bin/activate   # Linux/macOS
# .venv\Scripts\activate    # Windows
uv pip install -r requirements-dev.txt
python -m build
python -m twine check dist/*
```

Install the resulting wheel as an isolated command-line tool:

```bash
uv tool install --force ./dist/hiveup-3.0.0-py3-none-any.whl
hiveup --version
```

`pipx` is also supported:

```bash
pipx install --force ./dist/hiveup-3.0.0-py3-none-any.whl
```

Rebuild and repeat the `--force` installation to upgrade a local build.
To remove it:

```bash
uv tool uninstall hiveup
# or: pipx uninstall hiveup
```

Pull-request CI builds both `hiveup-3.0.0-py3-none-any.whl` and
`hiveup-3.0.0.tar.gz`, verifies their metadata, installs the wheel outside the
source checkout, exercises the supported CLI lifecycle, and uploads them as a
GitHub Actions artifact. The scaffold smoke covers `create` and `init` with
none, custom, and platform auth against SDK exactly 2.1.0 on Python 3.13. Its
generated unit tests run with network connections blocked. It does not publish
either distribution.

### Compatibility

| Component | Supported contract |
|-----------|--------------------|
| Python running HiveUp | Python 3.13+ |
| Integration SDK | SDK 2.x (`autohive-integrations-sdk~=2.0`) |
| Deployment dependencies | CPython 3.13, x86-64, glibc 2.34 (Amazon Linux 2023) |
| Integration icons | Exactly one regular, non-symlink PNG, JPG, or JPEG; exactly 512×512 |
| Integration entry point | Root-level `.py` file with a valid, non-keyword identifier stem and `<module> = Integration.load(...)` |
| Reserved runtime file | `main.py` may not be an integration entry point |

### Migrating from the .NET HiveUp tool

The Python rewrite preserves the established command name and parity surface:

| .NET command | Python command |
|--------------|----------------|
| `hiveup create` | `hiveup create` |
| `hiveup init` | `hiveup init` |
| `hiveup validate` | `hiveup validate` |
| `hiveup auth` | `hiveup auth` |
| `hiveup package` | `hiveup package` |
| `hiveup list-templates` | Removed; the Python rewrite currently has one SDK-aligned scaffold |

The Python CLI also provides focused `check`, isolated `test`, CI, and `doctor`
commands. Local action execution is not part of .NET parity and is tracked in
[issue #49](https://github.com/Autohive-AI/autohive-integrations-tooling/issues/49).

After installing the local wheel, the old global .NET tool can be removed when
the developer is ready:

```bash
dotnet tool uninstall --global Autohive.Integrations.Cli
```

Legacy validation entry points under `scripts/` remain available as compatibility
paths, but new local workflows should use `hiveup validate`, `hiveup check`, and
`hiveup test` directly.

## Repository development setup

```bash
uv python install 3.13
uv venv --python 3.13
source .venv/bin/activate   # Linux/macOS
# .venv\Scripts\activate    # Windows
uv pip install -r requirements-dev.txt
uv pip install -e .
```

## HiveUp scaffolding (prerelease)

Create a public integration, or initialize the current directory:

```bash
hiveup create my-integration
mkdir my-integration && cd my-integration
hiveup init --name "My Integration"
```

Both commands generate `autohive-integrations-sdk~=2.1.0` requirements and a
matching README. This range accepts SDK 2.1.x (`>=2.1.0,<2.2.0`), not SDK 3.x.
Existing integrations keep their own SDK requirements; this starter default is
not a new minimum enforced across all integrations.

Custom auth generates an editable API-key starter schema. Platform auth requires an explicit provider; scopes are optional:

```bash
hiveup create my-integration --auth-type custom
hiveup create my-integration \
  --auth-type platform \
  --auth-provider github \
  --auth-scopes repo,read:user
```

Generated unit-test contexts match the selected mode: no auth uses `{}`, Custom
uses `{"auth_type": "Custom", "credentials": {"api_key": "test-only-api-key"}}`,
and platform OAuth uses `PlatformOauth2` with a dummy `access_token` in
`credentials`. The starter test checks successful SDK action execution without
provider requests; it does not exercise the SDK HTTP transport. Keep required
custom fields in the schema and update dummy credentials when those fields change.

Authentication edits are always explicit. Existing compatible custom schemas and platform metadata are preserved:

```bash
hiveup auth my-integration --auth-type custom
hiveup auth my-integration --auth-type platform --auth-provider github --auth-scopes repo
hiveup auth my-integration --auth-type none
```

`hiveup auth` changes `config.json` only; it does not rewrite existing unit-test
fixtures. Update those fixtures yourself after changing auth modes or fields.

`create` and `init` refuse non-empty directories by default. `--force` uses per-file atomic replacement with rollback for scaffold-owned files, preserves other developer files, and rejects symlinked targets or scaffold paths.

An integration may opt out of unused optional dependency submodules with a
root `.hiveup-package.json` file:

```json
{"exclude_dependencies": ["sqlglot/executor"]}
```

Paths are relative to the installed dependencies directory and must name a
Python submodule file or directory, below the package root. Whole packages,
metadata, globs, absolute paths, traversal and symlinked policy files are rejected.
An exclusion that matches no packaged files fails the build, including with
`--skip-validate`. The policy file is not shipped, installed dependencies are
not modified, and integrations without a policy retain all dependency modules.
Only exclude modules proven unused by the integration and its dependencies;
run startup and regression tests against the resulting ZIP on the target runtime.
Dependency metadata is preserved for inventory and advisory scanning.

`hiveup package` produces a root-layout deployment ZIP containing Python source,
`config.json`, the single validated icon, deliberate runtime files under
`assets/` or `fonts/`, and generated `dependencies/`. It uses
`requirements.txt` to stage dependencies but does not ship it. Hidden files,
tests, development directories, symlinks, bytecode, nested requirements files,
and ZIP files are excluded. Package outputs must use a `.zip` extension and may
not overwrite integration source; default output names are built only from
filename-safe `config.name` and `config.version` values. Use `--output` to select
another destination explicitly.

Packaging always requires the top-level `requirements.txt` to declare
`autohive-integrations-sdk` with a stable lower bound of `1.0.2` or later. This
deployment safety check still runs with `--skip-validate`, so a release workflow
cannot package an integration that permits an older SDK.

A pin to a pre-release of the SDK (dev, alpha, beta or release candidate) is
accepted, and is read as the release that it comes before:
`autohive-integrations-sdk~=3.0.0rc1` and `autohive-integrations-sdk==3.0.0.dev0`
are both read as `3.0.0`. Pip installs a pre-release only when the requirement
names one. A pin to a post-release (`2.1.0.post1`) or a local version is refused.
With `~=3.0.0rc1`, pip installs any later version in `3.0.x` when one is
available, pre-releases included; `==3.0.0rc1` stays on that one version. Move
the pin to `~=3.0.0` after the final release.

Dependency wheels target **CPython 3.13, x86-64, and Amazon Linux 2023 / glibc
2.34**, the Lambda Python 3.13 runtime. Pip receives every compatible PEP 600
platform tag from `manylinux_2_34_x86_64` down to `manylinux_2_5_x86_64`, plus
the legacy `manylinux2014`, `manylinux2010`, and `manylinux1` x86-64 aliases.
A single `--platform` value is insufficient: pip treats manylinux platform
arguments literally rather than expanding all older glibc floors. Passing
only `manylinux2014_x86_64` can therefore select an older dependency release
even when a newer compatible wheel is available.

Packaging remains binary-only (`--only-binary=:all:`), accepts compatible
stable-ABI and pure-Python wheels, and excludes wheels tagged for newer glibc,
other architectures, musl, or free-threaded CPython. Compatibility relies on
the wheel's declared tags; it is not a vulnerability scan. Requirements and
exact pins still control which versions can be selected. Rebuild and inspect
the affected archives before deployment; this change does not update existing
deployed packages. See [issue #51](https://github.com/Autohive-AI/autohive-integrations-tooling/issues/51).

SDK **2.1.0 is the recommended minimum**. The structure check warns when the
declared SDK lower bound is older, including SDK 1.x and 2.0.x. It checks
`requirements.txt`, not whichever SDK happens to be installed in the Tooling
environment. SDK 2.1.0 and newer stable SDK 2.x bounds do not trigger this
upgrade warning. Exact pins still receive a separate recommendation to use `~=`.

These advisories do not fail validation or packaging. `hiveup ci` includes them
in the structure output, GitHub warning annotations, and PR comments.
`hiveup package` also reports SDK advisories, even with `--skip-validate`, and
emits warning annotations when running in GitHub Actions. Existing dependency
pins are not rewritten. Before upgrading an SDK 1.x integration, check its
compatibility with SDK 2.x.

## Local Testing

```bash
# Validate structure and config
hiveup check structure my-integration

# Run code quality checks (syntax, imports, JSON, lint, format, security, deps, config sync, fetch pattern)
hiveup validate my-integration

# Machine-readable output, or apply supported Ruff lint/format fixes
hiveup validate --json my-integration
hiveup validate --fix my-integration

# Select checks by name
hiveup validate --skip tests,audit my-integration
hiveup validate --only structure,sync my-integration

# In PR/CI mode, pass a base ref so config/input drift fails for brand-new integrations
hiveup validate --base-ref origin/main my-integration

# Check integration imports only
hiveup check imports my-integration

# Validate all integrations (auto-discovers at repo root)
hiveup validate
```

Without a base ref, HiveUp cannot distinguish a new integration from an
existing one, so a missing canonical `test_*_unit.py` file is reported as a
warning for compatibility. With a resolvable base ref it remains a warning for
existing integrations and fails for new integrations. A supplied but
unresolvable ref is a processing error; fetch the ref before validating.

Legacy script commands remain available as compatibility interfaces while
integrations and external workflows migrate to HiveUp.

### Running unit tests

The test runner discovers `test_*_unit.py` files and runs them with pytest and coverage:

```bash
# Run unit tests for specific integrations
hiveup test my-integration

# Run unit tests for multiple integrations
hiveup test hackernews bitly notion

# Run unit tests for all integrations (auto-discovers)
hiveup test
```

Integrations without `test_*_unit.py` files are skipped with a warning.

HiveUp captures pytest outcomes and warnings with a standalone plugin loaded in
the temporary test workspace. Local output, GitHub Action outputs, and the PR
comment use the same captured data. Equivalent warnings are grouped by category,
message, source file, and line, with separate occurrence and affected-test counts.
Warnings remain non-failing unless pytest is configured to fail on them.

Pytest failure diagnostics and coverage remain available. If structured capture
is unavailable or invalid, or pytest reports an internal error, HiveUp shows the
original pytest output without rerunning the tests. Explicit live/tee output,
extra diagnostic views, custom terminal summaries, and early-exit reasons retain
the original output too. Diagnostics written directly to stderr outside pytest's
warning hooks remain visible. No integration dependency or `conftest.py` change
is needed.

`hiveup test --json` includes an additive `test_results` object when capture
succeeds; the existing `raw_output` always retains the original captured output.
See [structured test results](scripts/docs/run_tests.md#structured-test-results)
for the fields and outcome-counting rules.

> **Note:** HiveUp runs only unit tests. Live integration tests
> (`test_*_integration.py`) require credentials and a separate developer or
> authorized live-test runner. This reporting feature does not change TeamCity's
> live-test runner or create a native CI test dashboard.

The test infrastructure (`pyproject.toml`, `conftest.py`, `requirements-test.txt`) lives in the integrations repo — see its `CONTRIBUTING.md` for how to write and run tests locally.

### Dependency isolation and caching

HiveUp resolves imports and runs unit tests in a separate virtual environment for each integration and dependency profile. An integration pinned to an older SDK or dependency version therefore cannot change the packages used by HiveUp or another integration. The isolated test workspace mirrors deployed runtime files, then adds the integration's `test/` or `tests/` tree for test code and fixtures. Production tests therefore cannot pass by reading an undeclared root file that packaging would omit.

Prepared environments are reused until the integration path, `requirements.txt` contents, Python interpreter/version, or required test tooling changes. HiveUp prefers `uv` for environment creation and package installation when it is available, and otherwise falls back to the standard-library `venv` module and pip. Cache entries unused for 30 days are removed automatically.

The cache is stored outside integration directories:

- Linux/macOS: `${XDG_CACHE_HOME:-~/.cache}/hiveup/envs`
- Windows: `%LOCALAPPDATA%\hiveup\envs`
- Override for local development and CI: set `HIVEUP_CACHE_DIR` (environments are stored in its `envs` subdirectory)

## Integration Requirements

See `INTEGRATION_CHECKLIST.md` for full details.

### Required Files
- `config.json` - Integration configuration
- `{name}.py` - Main implementation
- `__init__.py` - Package init (minimal, optional for modular integrations with `actions/`)
- `requirements.txt` - Dependencies (SDK pin required; `autohive-integrations-sdk~=2.1.0` recommended, older supported bounds warn)
- `README.md` - Documentation
- `icon.png`, `icon.jpg`, or `icon.jpeg` - Integration icon (512x512 pixels)
- `tests/` - Test folder with `__init__.py`, `context.py` or `conftest.py`, and `test_*_unit.py`

## Integrations

<!-- Add your integration here when submitting a PR -->
| Integration | Description | Auth Type |
|-------------|-------------|-----------|

## Refreshing deployed dependencies in bulk

Bump affected integrations' `config.json` versions in one PR and merge it.
Actions runs HiveUp, stores ZIPs and a manifest in a GitHub Release, and Admin
syncs the batch for Create/Bind and bulk upload. Publish through the existing page.

Every build resolves requirements into fresh Linux/Python 3.13 staging and ignores
local `dependencies/`. Compatible ranges may pick up newer packages; exact pins
remain pinned. Update requirements too when the fix is outside the allowed range.

`release-changes` selects new/version-bumped folders; `release-manifest` hashes
their ZIPs. `release-plan` supports snapshots run directly from GitHub Actions.
See the [integration workflow guide](https://github.com/Autohive-AI/autohive-integrations/blob/feat/440/package-release-pipeline/docs/integration-release-workflow.md)
for the daily flow and rollout reference.
