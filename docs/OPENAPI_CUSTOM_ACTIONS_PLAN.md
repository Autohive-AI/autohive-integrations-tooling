# Custom action design decisions

HiveUp OpenAPI generator 0.4.0 implements option A. See the
[workflow reference and example](OPENAPI_GENERATOR.md#custom-python-actions).

**Use custom Python only if the generator cannot meet the requirements.** Keep
supported API calls and workflows in the existing declarative forms. Describe the
missing capability in the handler docstring. Move back to a generated action when
that capability becomes available.

| Approach | Decision | Reason |
| --- | --- | --- |
| A. Reference a file per action | Implemented | The recipe owns the handler, schemas and tests. A clean build needs no previous output. |
| B. Reference a Python step | Deferred | A custom step would need a typed result, example outputs for downstream tests and explicit error behavior within the workflow. |
| C. Merge marked regions | Rejected | A rebuild would depend on previous output. Renamed actions, removed sections and overlapping edits could lose code. |

The workflow references self-contained files. The generator reads them without
executing Python. The entry point loads each handler from its own integration directory.
The SDK validates the contract. Independent tests verify the implementation.
The deployment archive contains only the runtime source and deployment assets.

The first release supports whole actions. Shared helper packages, additional dependency
files, generated behavior tests for arbitrary code and automatic merging of edits are
outside this implementation.
