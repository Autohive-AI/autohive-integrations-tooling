# validate_integration.py

Integration structure and configuration validator.

**Requires: Python 3.13+**

## Overview

This script validates that integration directories follow the required folder structure, naming conventions, and configuration schema. It checks for required files, validates `config.json` structure and content, verifies auth configuration, inspects action definitions, and detects potentially unused OAuth scopes.

This is the most comprehensive validation tool in the tooling suite, covering structural and configuration correctness rather than code quality (which is handled by `check_code.py`).

## Usage

```bash
# Validate specific integrations
python scripts/validate_integration.py <dir> [dir ...]

# Validate all integrations (auto-discovers integration folders at repo root)
python scripts/validate_integration.py
```

### Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| `dir` | No | One or more integration directories to validate. If omitted, auto-discovers all integration folders at the repository root. |

### Exit Codes

| Code | Meaning |
|------|---------|
| `0`  | All validations passed (possibly with warnings) |
| `1`  | One or more validation errors found |
| `2`  | An error occurred (folder not found, missing arguments) |

### Examples

```bash
# Validate a single integration
python scripts/validate_integration.py my-integration

# Validate multiple integrations
python scripts/validate_integration.py my-integration another-api

# Validate all integrations in the repo
python scripts/validate_integration.py

# Combine with get_changed_dirs.py
python scripts/validate_integration.py $(python scripts/get_changed_dirs.py origin/main)
```

## Validations Performed

The validator runs 9 checks in sequence for each integration directory:

### 1. Folder Name (`_check_folder_name`)

| Check | Severity | Description |
|-------|----------|-------------|
| Lowercase | Error | Folder name must be all lowercase |
| No spaces | Error | Folder name cannot contain spaces |
| Valid characters | Warning | Should only contain `a-z`, `0-9`, and `-` |

```
✅ my-integration       (correct)
✅ shopify-admin         (correct)
❌ My-Integration        (uppercase)
❌ my integration        (spaces)
⚠️ my_integration        (underscores - warning only)
```

### 2. Required Files (`_check_required_files`)

Checks that all mandatory files exist in the integration directory:

| File | Severity | Description |
|------|----------|-------------|
| `config.json` | Error | Integration configuration |
| `requirements.txt` | Error | Python dependencies |
| `README.md` | Error | Integration documentation |
| `icon.png`, `icon.jpg`, or `icon.jpeg` | Error | Exactly one regular, non-symlink integration icon — must be exactly 512x512 pixels |
| `__init__.py` | Warning | Python package init — optional for modular integrations with `actions/` or a recognized vendor-package name collision |

Omit the root `__init__.py` when it would shadow a vendor package. The validator
recognizes this case when runtime Python source contains an absolute import of
the integration directory's exact name and `requirements.txt` declares a
distribution with the same normalized name. For example, a `supadata/`
integration that declares `supadata` and uses `from supadata import Supadata`
does not receive the missing-init warning, even without `actions/`.

Requirement parsing joins continuation lines and ignores comments and pip
options such as `--hash`. Option arguments are not dependency declarations,
and requirements or constraints included through `-r` or `-c` are not resolved
for this exception. A UTF-8 BOM in the requirements or Python source does not
prevent collision recognition.

Comments, strings, relative imports, and imports found only in excluded
development files such as `tests/` do not qualify. The validator does not execute
integration code or infer mappings between differently named distributions and
import packages. Ordinary missing-init cases still warn. The modular exception
is unchanged: adding a root init can cause circular imports when action modules
use absolute imports of the integration instance.

### 3. config.json Validation (`_check_config_json`)

#### Required Fields

| Field | Type | Description |
|-------|------|-------------|
| `name` | string | Integration identifier |
| `version` | string | Semantic version format (`x.y.z`) |
| `description` | string | Clear description of the integration |
| `entry_point` | string | Main Python file (must exist on disk) |
| `actions` | object | At least one action must be defined |

#### Recommended Fields

| Check | Severity | Description |
|-------|----------|-------------|
| `display_name` present and non-empty | Warning | Human-readable name for the integration |

#### Auth Configuration (`_validate_auth_config`)

Validates based on `auth.type`:

| Auth Type | Required Fields | Description |
|-----------|----------------|-------------|
| `platform` | `provider`, `scopes` (array) | OAuth2-based authentication |
| `custom` | `fields.properties` | API key or token-based authentication |
| _(omitted)_ | — | No authentication (public APIs) |

#### Action Configuration (`_validate_actions_config`)

For each action defined in `config.json`:

| Check | Severity | Description |
|-------|----------|-------------|
| Action key is lowercase | Warning | Should be `snake_case` |
| `display_name` present | Warning | Human-readable name |
| `description` present | Warning | What the action does |
| `input_schema` present | Warning | JSON Schema for input |
| No root-level `anyOf`, `oneOf`, or `allOf` in `input_schema` | Error | Claude rejects these tool schemas through both Anthropic and Amazon Bedrock |
| A file reference in `anyOf` or `oneOf` only as "a file or null" or "a file or a string" | Error | In another union, the platform can handle an ordinary value as a file |
| `output_schema` present | Warning | JSON Schema for output |

Root-level input-schema combinators fail validation for both new and existing
integrations. Each error identifies the action and schema path, for example
`actions.search_companies_by_owner_name.input_schema.anyOf`. This check runs in
`hiveup check structure`, `hiveup validate`, `hiveup ci`, and the compatibility
script `validate_integration.py`.

Use an object input schema with `properties` and `required`. For alternatives
such as "provide an owner ID, email, or name", describe the accepted inputs in
the schema and enforce the cross-field requirement in the action handler.
Combinators nested inside property schemas and root-level combinators in
`output_schema` remain allowed.

#### A file reference in a union

An action declares a file field with a reference to the SDK's file schema. The
platform does not validate a value against the schema: it reads a value as a
file from its form. In `anyOf` or `oneOf`, it can thus handle an ordinary value
as a file when a branch that does not apply declares a file at the same
position.

So a file reference can be in a union in one way only: as a branch that is the
reference itself, where each other branch is `{"type": "null"}` or
`{"type": "string"}`:

```json
"invoice": {
  "anyOf": [
    { "$ref": "https://cdn.autohive.com/schemas/sdk/file/v1.json" },
    { "type": "null" }
  ]
}
```

This check runs on `input_schema` and `output_schema`, for each `anyOf` and
`oneOf` at any depth. A union that holds a file reference in another way is an
error. Examples:

- A branch that is an object with a file property, also when a constant tells
  the branches apart.
- A branch that is an array of files, or an object whose other property values
  are files.
- A file reference beside a branch that is an object, a number, or a schema
  with no `type`.

A file reference that is not in a union is not affected, and neither is a union
that holds no file reference. A file reference in `allOf` is accepted.

To correct the error, declare the file outside the union. For example, use two
optional properties in place of a union of two objects, and state in each
description when the property applies.

No integration needs a file in another kind of union now. The rule will be made
wider when one does.

### 4. \_\_init\_\_.py Minimality (`_check_init_py`)

Verifies that `__init__.py` contains only import and `__all__` statements:

```python
# ✅ Correct
from .my_integration import my_integration
__all__ = ["my_integration"]

# ❌ Too much code
from .my_integration import my_integration
import logging
logger = logging.getLogger(__name__)
__all__ = ["my_integration"]
```

Allowed patterns:
- `from .module import name`
- `__all__ = [...]`

### 5. requirements.txt Check (`_check_requirements_txt`)

| Check | Severity | Description |
|-------|----------|-------------|
| `autohive-integrations-sdk` present | Error | SDK dependency is mandatory |
| Stable SDK lower bound of at least 1.0.2 | Error | Hard deployment minimum, also enforced during packaging with `--skip-validate`. A pin to a pre-release (dev, alpha, beta or release candidate), such as `~=3.0.0rc1`, is accepted and read as that release (`3.0.0`). A pin to a post-release or a local version is refused |
| SDK lower bound below 2.1.0 | Warning | Recommend `autohive-integrations-sdk~=2.1.0` or later, including for SDK 1.x and 2.0.x requirements |
| SDK pinned with `~=` or `==` | Error | A requirement with only `>=` or `>` can install a later major version |
| Exact SDK pin (`==` or `===`) | Warning | Use `~=` so patch releases are installed |

The recommendation checks the declared lower bound, not the SDK installed in
the Tooling environment. Newer stable SDK 2.x lower bounds do not trigger the
upgrade warning. SDK advisories do not fail validation or packaging, and
packaging still reports them with `--skip-validate`. Check SDK 2.x compatibility
before upgrading an SDK 1.x integration; dependency pins are not rewritten.

### 6. Tests Folder (`_check_tests_folder`)

| Check | Severity | Description |
|-------|----------|-------------|
| `tests/` directory exists | Error | Test directory required |
| `tests/__init__.py` exists | Error | Test package init |
| `tests/context.py` or `tests/conftest.py` exists | Error | Test import/fixture setup (either one satisfies this check) |
| `tests/test_*_unit.py` exists | Error | At least one discoverable unit test file |

### 7. Deployment Symlinks (`_check_deployment_symlinks`)

Rejects source and runtime-asset symlinks that deployment packaging cannot
include. Symlinks inside explicitly excluded development directories are
ignored. This keeps validation, isolated tests, and deployment archives aligned
without dereferencing content from outside the integration.

### 8. Main Python File (`_check_main_python_file`)

Inspects the entry point's AST for the required integration export and all
`.py` files for expected imports. This supports modular integrations where
action handlers are split across multiple files.

| Check | Severity | Description |
|-------|----------|-------------|
| `Integration` imported | Warning | Should import from SDK |
| `ActionHandler` imported | Warning | Should import from SDK |
| Named module-scope export | Error | Entry point `<stem>.py` must assign `<stem> = Integration.load(...)` at module scope; SDK class and module aliases are accepted |

Use `Integration.load()` for SDK config discovery, or pass an explicit config
path such as `"config.json"` or `Path(__file__).with_name("config.json")`. For
example, `from autohive_integrations_sdk import Integration as SDKRuntime`
followed by `demo = SDKRuntime.load()` is valid in `demo.py`. There is no
separate text-search warning for the spelling `Integration.load`.

A comment, string, call in another file, or assignment inside a function does
not satisfy the entry-point export requirement. These rules apply to
`hiveup check structure`, `hiveup validate`, `hiveup ci`, and the compatibility
script `validate_integration.py`.

> **Note:** Action decorator matching (config ↔ code) is handled by `check_config_sync.py`, which uses AST parsing for more accurate bidirectional validation.

### 9. Unused Scopes Detection (`_check_unused_scopes`)

For integrations using platform (OAuth2) authentication, the validator uses a heuristic to detect scopes that may not be needed:

1. Extract keywords from each scope (e.g., `read:sites` → `["read", "sites"]`)
2. Collect text from all action names, descriptions, and display names
3. Check if meaningful keywords (length > 3, not generic like `read`/`write`) appear in action text
4. Report scopes with no keyword matches as potentially unused

This is a **heuristic check** and may produce false positives — the warning asks the developer to verify manually.

## How It Works

```mermaid
flowchart TD
    A[Parse arguments or auto-discover folders] --> B{For each integration folder}
    B --> C[Check folder name]
    C --> D[Check required files]
    D --> E[Validate config.json]
    E --> F[Check __init__.py minimality]
    F --> G[Check requirements.txt]
    G --> H[Check tests/ folder]
    H --> I[Reject deployment symlinks]
    I --> J[Check main Python file]
    J --> K[Check for unused scopes]
    K --> L[Print results]
    L --> B
    B --> M[Print summary]
    M --> N{Any errors?}
    N -->|Yes| O[Exit 1]
    N -->|No| P[Exit 0]
```

## Auto-Discovery

When no arguments are provided, the script auto-discovers integration folders at the repository root by:

1. Iterating all directories in the repository root
2. Skipping known infrastructure directories (`.github`, `.git`, `scripts`, `tests`, `template-structure`, `__pycache__`, `.vscode`, `.idea`, `node_modules`)
3. Skipping hidden directories (starting with `.`)
4. Including directories that contain `config.json` or any `.py` file

## Output Format

### Per-Integration Output

```
============================================================
Integration: my-integration
============================================================

Errors (2):
  ❌ Missing integration icon: icon.png, icon.jpg, or icon.jpeg
  ❌ requirements.txt must include 'autohive-integrations-sdk'

Warnings (1):
  ⚠️ Version should follow semantic versioning (x.y.z): '1.0'
```

### Summary Output

```
============================================================
SUMMARY
============================================================
Integrations validated: 3
Total errors: 2
Total warnings: 1

❌ Validation FAILED - please fix errors before submitting PR
```

## Error vs Warning

| Severity | Effect | When Used |
|----------|--------|-----------|
| **Error** | Fails validation (exit 1) | Missing required files, invalid config structure, missing SDK dependency |
| **Warning** | Passes validation (exit 0) | Style issues, missing optional fields, potential unused scopes |

## Integration with CI

`action.yml` installs HiveUp and invokes `hiveup ci`. HiveUp's `structure` check owns the structure result group. When directories are not supplied, HiveUp discovers changed integrations from the supplied base ref before running the five result groups.

The script is also exercised by the `self-test.yml` workflow, which runs it against the test examples in `tests/examples/` as a regression guard whenever `scripts/` or `tests/` change.
