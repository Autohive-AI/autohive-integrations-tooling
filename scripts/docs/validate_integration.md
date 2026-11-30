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
| No union where a name is a file in one branch and an object in another, unless the branches are told apart | Error | The platform can handle the object as a file |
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

#### A file in one branch of a union

An action declares a file field with a reference to the SDK's file schema. A
schema can put that reference in one branch of `anyOf` or `oneOf`, and an
ordinary object under the same name in another branch:

```json
"oneOf": [
  {
    "properties": {
      "kind": { "const": "upload" },
      "doc": { "$ref": "https://cdn.autohive.com/schemas/sdk/file/v1.json" }
    },
    "required": ["kind", "doc"]
  },
  {
    "properties": {
      "kind": { "const": "record" },
      "doc": { "type": "object", "properties": { "content": { "type": "string" } } }
    },
    "required": ["kind", "doc"]
  }
]
```

The platform does not validate a value against the schema. It decides which
branches apply from a small set of keywords, and it reads an object that has a
`name` as a file. Thus, it can handle an ordinary object as a file when nothing
that it reads rules the file branch out. This check runs on `input_schema` and
`output_schema`, for each union at any depth, and reports an error for a pair
of branches when all of these are true:

- One branch declares the file reference at a position: the branch itself, a
  property, the items of an array, or a position deeper in those. A reference
  in `allOf`, in a nested union, or behind a reference into the same schema is
  found.
- The other branch declares the same name, and an object that is not a file
  can be at that position. Its schema there is not the file reference and an
  object can satisfy it, or the branch leaves the position open, for example
  with an array that has no `items`. A position that can only be a string, a
  number, a boolean, an array or null is not reported. Thus, "a file or null"
  and "a file or a string" are accepted. A branch that does not declare the
  name at all is not reported.
- No property tells the two branches apart.

A property tells two branches apart when:

- it is a property of each branch itself, not of an object deeper in the branch,
- it is in `required` in at least one of the two branches, or in the `required`
  beside the union, and
- each branch limits it with `const` or `enum`, and the two branches have no
  value in common. In `input_schema`, text that reads as a number or a boolean
  is the same value as that number or boolean.

The example above is accepted, because `kind` is required and has a different
constant in each branch. Other keywords, such as `type`, `pattern`, `format` or
`not`, do not tell branches apart for this check. `required` alone does not,
because a value can have the properties of both branches. The check is stricter
than the platform, which can also use `type`, `required` and a constant deeper
in a branch when it has the value. The check has only the schema, so it accepts
only what is safe for every value.

To correct the error, give each branch a required property with a different
`const` or `enum` value, or put the file and the object under different
property names. Where the file and the object are the two branches of one
union, for example `"anyOf": [<file reference>, {"type": "object"}]`, only
different property names correct it.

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
| Stable SDK lower bound of at least 1.0.2 | Error | Hard deployment minimum, also enforced during packaging with `--skip-validate` |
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
