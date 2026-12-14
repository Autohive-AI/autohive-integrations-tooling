# Local Development Guide

How to use the validation tools locally while developing an integration.

## Setup

```bash
uv python install 3.13
uv venv --python 3.13
source .venv/bin/activate   # Linux/macOS
# .venv\Scripts\activate    # Windows
uv pip install -r requirements-dev.txt
uv pip install -e .
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for full setup instructions and project conventions.

## Development Workflow

### Generate from an OpenAPI spec

Use `hiveup generate-openapi` to create an SDK 2.1 integration before validation:

```bash
hiveup generate-openapi examples/openapi/customers.openapi.yaml --name example-invoices --output build/example-invoices --workflow examples/openapi/invoice.workflow.yaml
hiveup check structure build/example-invoices
hiveup test build/example-invoices
```

The [generator guide](docs/OPENAPI_GENERATOR.md) documents the inputs, chained calls,
regeneration process, and limits. The [Bitly recipe](examples/openapi/bitly) supplies a real API
snapshot, independent request tests, and an offline local demonstration.

When building an integration, run the checks in this order. This matches what CI does on your PR.

### 1. Validate structure and config

```bash
hiveup check structure my-integration
```

Run this **first** — it catches structural problems before you waste time on code quality checks. It validates:

- Folder name is lowercase
- All required files exist (`config.json`, `requirements.txt`, `README.md`, and a PNG/JPG/JPEG icon; a missing root `__init__.py` warns except with `actions/` or a recognized vendor-package collision, where an absolute runtime import matches the directory name and a declared dependency has the same normalized name)
- `config.json` has the required fields and valid schema
- `__init__.py` is minimal (only import + `__all__`)
- `requirements.txt` pins `autohive-integrations-sdk`; `~=2.1.0` is recommended, and older supported lower bounds warn without failing
- `tests/` folder has `__init__.py`, `context.py` or `conftest.py`, and at least one `test_*_unit.py`
- Icon is exactly 512x512 pixels
- OAuth scopes are actually used (heuristic)

### 2. Run all code quality checks

```bash
hiveup validate my-integration
```

This is the comprehensive check — it runs 10 steps in sequence:

1. Prepares an isolated environment for your `requirements.txt` dependencies
2. Checks Python syntax (`py_compile`)
3. Verifies all imports resolve (`check_imports`)
4. Validates all JSON files parse correctly
5. Lints with `ruff check`
6. Checks formatting with `ruff format --check`
7. Scans for security issues with `bandit`
8. Audits dependencies for known CVEs with `pip-audit`
9. Cross-validates `config.json` against your code (`check_config_sync`)
10. Checks SDK 2.x `context.fetch()` response handling (`check_fetch_pattern`)

When run with `--base-ref`, config/code input drift is still only a warning for integrations that already existed at that ref, but it fails for brand-new integrations. The base ref must be fetched locally:

```bash
hiveup validate --base-ref origin/main my-integration
```

The same history policy applies to canonical unit-test filenames. Without a
base ref, a missing `test_*_unit.py` file warns because HiveUp cannot determine
whether the integration is new. With a resolvable base ref, existing
integrations warn and new integrations fail. An unresolvable supplied ref is a
processing error rather than being treated as evidence that the integration is
new.

### 3. Fix common issues

```bash
# Apply the supported lint and format fixes, then validate again
hiveup validate --fix my-integration
```

For advanced standalone Ruff use:

```bash
ruff check --fix --config /path/to/autohive-integrations-tooling/ruff.toml my-integration
ruff format --config /path/to/autohive-integrations-tooling/ruff.toml my-integration
```

> **Note:** Point `--config` to `ruff.toml` in this tooling repo. If you're working inside the tooling repo, use `--config ruff.toml`. If your integration lives in a separate repo, use the full path to the tooling repo's `ruff.toml`.

Then re-run `hiveup validate` to confirm everything passes.

## Running Individual Tools

You don't always need the full suite. Use individual scripts when working on specific issues.

### Check imports only

```bash
# Check a single file
python scripts/check_imports.py my-integration/my_integration.py

# Also verify that imported names exist (imports modules — use with trusted code only)
python scripts/check_imports.py --verify-names my-integration/my_integration.py
```

### Check config-code sync only

```bash
hiveup check sync my-integration

# Fail input drift when this is a brand-new integration compared with the base ref
hiveup check sync --base-ref origin/main my-integration
```

Useful when you've added or renamed actions and want to verify `config.json` matches your `@action` decorators and `inputs` access patterns. Action mismatches always fail. Input drift warns for existing integrations, and fails for new integrations when `--base-ref` is provided. Renamed integration directories are treated as existing when git rename detection can match their `config.json` to the previous path.

### Check multiple integrations

HiveUp validation commands accept multiple directories:

```bash
hiveup validate integration-a integration-b
hiveup check sync integration-a integration-b
```

### Auto-discover all integrations

```bash
# Validates every integration folder at the repo root
hiveup validate
```

### Check what CI would check on your branch

```bash
# See which integration dirs changed compared to main
python scripts/get_changed_dirs.py origin/main

# Run the canonical changed-integration profile locally
hiveup validate --changed --base-ref origin/main
```

## Typical Iteration Cycle

```
1. Edit code
2. hiveup validate --fix my-integration   (auto-fix lint and formatting)
3. hiveup validate my-integration         (full check)
4. Fix any remaining issues
5. Repeat from 1
```

Once everything passes, run `hiveup validate` for a final check before pushing.

## Running Tests

Unit tests and integration tests are run separately. See the integrations repo's [CONTRIBUTING.md](https://github.com/autohive-ai/autohive-integrations/blob/master/CONTRIBUTING.md#running-tests) for full details.

### Unit tests (CI + local)

```bash
# Via HiveUp (installs deps per-integration, runs with coverage)
hiveup test my-integration

# Or directly via pytest (from the integrations repo root)
pytest my-integration/
```

### Integration tests (local only)

Integration tests (`test_*_integration.py`) call real APIs and are **never** run in CI. They must be invoked by passing the file path explicitly:

```bash
pytest my-integration/tests/test_my_integration_integration.py -m integration
```

They are excluded from auto-discovery by two mechanisms:
1. `python_files` in `pyproject.toml` only matches `test_*_unit.py`
2. `addopts` includes `-m unit`, which deselects `@pytest.mark.integration` tests

## What CI Runs on Your PR

The `validate-integration.yml` workflow uses `action.yml`, which installs HiveUp and invokes `hiveup ci`. HiveUp discovers changed integrations from the base ref and reports five groups:

| Result group | HiveUp checks | What It Does |
|--------------|---------------|--------------|
| Structure | `structure` | Structure and config validation |
| Code | `syntax`, `imports`, `json`, `lint`, `format`, `security`, `audit`, `sync`, `fetch` | Compilation, imports, JSON, Ruff, security, dependencies, config sync, and fetch patterns |
| Tests | `tests` | Installs isolated dependencies and runs unit tests |
| README | `readme` | Checks that the repository README was updated for new integrations |
| Version | `version` | Checks that config.json version increased and recommends a bump level |

If no integration directories changed (only tooling or test infrastructure changed), all five groups are skipped.

Results are posted as a sticky PR comment showing ✅ Passed, ⚠️ Passed with warnings, or ❌ Failed for each check.

SDK lower bounds below 2.1.0 produce non-blocking warnings in structure output,
GitHub annotations, and PR comments. Release packaging also reports these
advisories, including with `hiveup package --skip-validate`. The hard deployment
minimum remains 1.0.2; no integration dependency pins are changed automatically.

Other repositories can use the same action — see [Usage as GitHub Action](README.md#usage-as-github-action) in the README.

## Documentation Map

### For integration developers

| Document | Purpose |
|----------|---------|
| [CONTRIBUTING.md](CONTRIBUTING.md) | **Start here.** Setup, project conventions, folder structure, commit format, PR process. |
| [INTEGRATION_CHECKLIST.md](INTEGRATION_CHECKLIST.md) | Detailed checklist to review before submitting a PR. Covers every required file, config field, and common mistake. |
| [LOCAL_DEVELOPMENT.md](LOCAL_DEVELOPMENT.md) | This file. How to use the validation tools locally during development. |
| [OPENAPI_GENERATOR.md](docs/OPENAPI_GENERATOR.md) | Generate integrations and chained actions from OpenAPI; includes a maintainer guide and failure limits. |
| [README.md](README.md) | Repository overview, CI pipeline diagram, file listing, integrations table. |

### Script reference (in `scripts/docs/`)

Detailed documentation for each validation script — usage, arguments, exit codes, how it works, CI integration.

| Document | Script | When to read it |
|----------|--------|-----------------|
| [validate_integration.md](scripts/docs/validate_integration.md) | `validate_integration.py` | Understanding what structure/config checks are performed and why |
| [check_code.md](scripts/docs/check_code.md) | `check_code.py` | Understanding the 10 code quality checks and their failure output |
| [check_imports.md](scripts/docs/check_imports.md) | `check_imports.py` | Understanding how imports are resolved (AST parsing, relative imports, `--verify-names`) |
| [check_config_sync.md](scripts/docs/check_config_sync.md) | `check_config_sync.py` | Understanding how config.json is cross-validated against code (AST-based action and input detection) |
| [check_readme.md](scripts/docs/check_readme.md) | `check_readme.py` | Understanding the README update requirement for new integrations |
| [check_version_bump.md](scripts/docs/check_version_bump.md) | `check_version_bump.py` | Understanding the version bump requirement and bump-level recommendations |
| [get_changed_dirs.md](scripts/docs/get_changed_dirs.md) | `get_changed_dirs.py` | Understanding how CI detects which integrations to validate |

### Test fixtures (in `tests/examples/`)

Used by `self-test.yml` to regression-test the validation scripts. Also useful as references.

| Fixture | Purpose |
|---------|---------|
| `good-integration/` | **Working reference** — passes all validation checks |
| `Bad-Integration/` | Deliberately invalid (uppercase name, missing files, bad config) |
| `bad-icon/` | Valid structure but wrong icon size (100x100 instead of 512x512) |
| `config-mismatch/` | Deliberate config↔code mismatches (missing actions, undocumented params) |
| `netlify/` | Real-world-style integration with multiple actions and OAuth auth |
| `submodule-imports/` | Import checker fixtures (valid and invalid submodule imports) |
| `relative-imports/` | Import checker fixtures (valid and invalid relative imports) |
| `name-verification/` | Import checker fixtures for `--verify-names` flag |
