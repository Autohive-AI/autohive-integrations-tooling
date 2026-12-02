# run_tests.py

Discovers and runs unit tests for integration directories, installing each integration's own dependencies first.

## Overview

Each integration pins its own SDK version in `requirements.txt`. The test runner prepares a cached, isolated environment and runs pytest **per integration** so each integration is tested against its own SDK and dependency pins.

Integrations without `test_*_unit.py` files are skipped with a warning — they do not cause a failure.

## Usage

```bash
python scripts/run_tests.py [dir ...]
```

### Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| `dir` | No (zero or more) | Integration directories to test. If omitted, auto-discovers all directories with a `config.json` |

### Exit Codes

| Code | Meaning |
|------|---------|
| `0`  | All tests passed (or no tests found) |
| `1`  | One or more test failures |
| `2`  | An error occurred (directory not found) |

### Examples

```bash
# Run tests for a single integration
python scripts/run_tests.py hackernews

# Run tests for multiple integrations
python scripts/run_tests.py hackernews bitly notion

# Auto-discover and run all integrations with unit tests
python scripts/run_tests.py
```

## How It Works

```mermaid
flowchart TD
    A[Resolve directories] --> B{For each directory}
    B --> C{Has test_*_unit.py files?}
    C -->|No| D[Skip with warning]
    C -->|Yes| E[Install requirements.txt]
    E --> F[Run pytest]
    F --> G{Tests passed?}
    G -->|Yes| H[Record pass]
    G -->|No| I[Record failure]
    D --> B
    H --> B
    I --> B
    B --> J[Print summary]
    J --> K{Any failures?}
    K -->|Yes| L[Exit 1]
    K -->|No| M[Exit 0]
```

### Step-by-Step

1. Resolve integration directories from CLI args or auto-detect (subdirectories with `config.json`)
2. For each directory, check for `test_*_unit.py` files in `tests/`
3. Skip directories without unit tests (warn but don't fail)
4. For each testable integration:
   a. Prepare or reuse an external environment from the integration's `requirements.txt`
   b. Stage the deployment source allowlist plus the integration's `test/` or `tests/` tree
   c. Copy HiveUp's standalone capture plugin into the temporary workspace
   d. Run pytest with `--import-mode=importlib`, `-m unit`, coverage enabled, and the capture plugin explicitly loaded
   e. Read structured outcomes and warnings before removing the workspace; retain the original output for diagnostics and fallback
5. Print summary of passed/failed integrations
6. Exit 0 if all passed, 1 if any failed

### Per-Integration Isolation

Different integrations may pin different SDK versions. For example:

- `bitly/requirements.txt` → `autohive-integrations-sdk~=1.0.2`
- `notion/requirements.txt` → `autohive-integrations-sdk~=2.0.1`

The test runner handles this with an external cached environment keyed by the
integration path, requirements, Python interpreter, and test tooling. It never
installs integration dependencies into HiveUp's own environment, and one
integration cannot overwrite another integration's SDK version.

The temporary test workspace contains the same production files accepted by
deployment packaging, plus the complete root `test/` or `tests/` tree for test
modules and fixtures. Unrelated root files and assets that packaging excludes
(`*.zip`, `*.pyc`, and nested `requirements.txt`) are unavailable during tests.

### Test Discovery

Unit test files must follow the naming convention `test_*_unit.py` and be located in the integration's `tests/` directory:

```
my-integration/
  tests/
    test_my_integration_unit.py   ← discovered
    test_my_integration.py        ← NOT discovered (legacy manual test)
    conftest.py                   ← loaded by pytest automatically
```

## Output Format

The compatibility script prints its existing integration/coverage table followed
by the same structured test details used by `hiveup test`, GitHub Action outputs,
and PR comments. For example:

```text
[demo] tests: passed — 2 passed, 3 warnings
  Warnings:
    ⚠️ UserWarning — 3 occurrences
       Example warning
       Source: demo/helper.py:7
       Affected tests:
         - demo/tests/test_demo_unit.py::test_one
         - demo/tests/test_demo_unit.py::test_two
```

Warnings are grouped by their full category identity, message, original source
file, and line. Displayed paths are package- or integration-relative where
possible. Groups affecting more than two distinct tests show the number of tests
instead of listing all node IDs. A warning outside a test does not acquire an
invented affected-test name. Multiline messages are preserved.

Warnings do not change a passing result unless pytest itself fails, such as with
`-W error` or a supported warning-limit option. Failed runs retain the original
pytest failure details, including captured test output. Diagnostics written to
stderr outside pytest's warning hooks are also retained, separately from grouped
warning records.

Successful runs retain the original output when pytest is configured for live
logging, non-FD capture (`-s`, `--capture=sys`, or `--capture=tee-sys`), durations,
extra outcome details, collection/fixture views, trace-config, or verbose per-test
output (including `verbosity_test_cases`). Early-exit reasons and custom
collection/terminal summaries are retained too. These runs show the structured
summary followed by the original output rather than duplicate warning groups.
Unknown terminal-summary hooks conservatively select this view, even if a hook
does not print anything. Ordinary runs keep the concise grouped-warning view.

If capture is missing, incomplete, unsupported, malformed, or inconsistent with
the process exit code, HiveUp displays a notice and the original pytest output.
Internal pytest errors also select this fallback: a failing reporter can prevent
earlier events from reaching capture. Capture is written once, after successful
session shutdown and configuration cleanup; aborted shutdown selects fallback
even when its exit code matches an existing test failure. If the report cannot be
written, captured warning records are also printed to stderr so warnings emitted
after pytest's summary remain visible. HiveUp does not rerun tests. Pytest's own
warning summary stays enabled. Coverage collection and its existing parser are
unchanged.

Integrations without canonical unit files still produce the existing notice:

```text
⚠️  No unit tests (test_*_unit.py) found in: my-integration
⚠️  No unit tests to run
```

## Structured test results

`hiveup test --json`, `hiveup validate --json`, and `hiveup ci --json` retain their
existing check-result fields. A test check adds `test_results` only when capture
is valid. Non-test checks are unchanged, and `raw_output` always retains the
original combined pytest stdout/stderr. The internal temporary report is deleted
with the workspace; use JSON output if you need to retain the structured result.

The version 1 payload contains these fields:

| Field | Meaning |
| --- | --- |
| `schema_version` | Payload version, currently `1` |
| `complete` | `true` after pytest session reporting, shutdown hooks, and configuration cleanup finish normally |
| `exit_code` | Original pytest process exit code, not HiveUp's aggregate exit code |
| `collected`, `deselected` | Pytest's selected-test count and deselection count |
| `raw_output_required` | Boolean indicating that successful human-readable output must also retain `raw_output` |
| `counts` | Non-subtest outcome counts; absent categories have count zero |
| `outcomes` | Records with `nodeid`, `phase`, `outcome`, and a `subtest` flag |
| `warnings` | Records with fully qualified `category`, `message`, `filename`, `lineno`, `nodeid`, and `when` |
| `stderr` | Original stderr, including diagnostics outside warning capture |

Outcome categories are `passed`, `failed`, `error`, `skipped`, `xfailed`, and
`xpassed`. Phases are `setup`, `call`, `teardown`, and `collect`.
Successful setup/teardown phases are not counted as passed tests. Native subtest
records remain separate and do not inflate the parent-test counts. As in pytest,
a passed call followed by a teardown failure has both a passed outcome and an
error outcome: the sum of outcome counts is not a count of unique test cases.
The existing table ratio counts only passed/failed parent outcomes; the detail
summary also names errors, skips, xfails/xpasses, deselections, and subtests.
Plugin-specific outcomes that the schema cannot represent, such as `rerun`,
select original-output fallback rather than being counted as passes.

The output flag covers the explicit diagnostic modes and reporting hooks above;
it does not detect arbitrary writes from every plugin or from a test temporarily
disabling capture with `capsys.disabled()`. JSON `raw_output` still retains all
captured process output regardless of this flag.

Warning `when` values are pytest's `config`, `collect`, and `runtest` phases.
Configuration/collection warnings can have an empty `nodeid`. Occurrence counts
and distinct affected-test counts are intentionally different. A warning promoted
to an exception is a failure, not necessarily a captured warning record.

HiveUp still uses pytest's exit code for the check's status and its existing
aggregate exit-code mapping. Missing test files and environment/dependency
failures keep their existing behavior. No integration dependency, test file, or
repository `conftest.py` modification is required for capture.

## Unit Tests Only

This script only runs **unit tests** (`test_*_unit.py`). Integration tests (`test_*_integration.py`) are a separate concern:

- They require real API credentials and are excluded from HiveUp's CI profile.
- They are not auto-discovered by pytest (`python_files` restricts discovery to `test_*_unit.py`).
- Developers run them locally by passing the file path explicitly: `pytest <integration>/tests/test_*_integration.py -m integration`

See the integrations repo's `CONTRIBUTING.md` for full details on running both test types.

## Integration with CI

`action.yml` installs HiveUp and invokes `hiveup ci`. HiveUp's `tests` check owns the tests result group and runs unit tests with isolated per-integration dependencies. When directories are not supplied, HiveUp discovers changed integrations from the supplied base ref; live integration tests remain excluded from this profile.

This feature updates the existing console output, Action `tests_output`, and
Markdown PR report. It does not publish a native GitHub per-test dashboard or
change TeamCity's separate credentialed live-test runner and test reporting.

The test infrastructure (`pyproject.toml`, `conftest.py`, `requirements-test.txt`) lives in the integrations repo — see its `CONTRIBUTING.md` for how to write and run tests locally.
