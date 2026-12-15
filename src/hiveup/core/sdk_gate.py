"""Decide which HiveUp major version validates an integration.

CI runs HiveUp 2 and HiveUp 3 side by side, and each one uses `hiveup ci --sdk-gate` to skip the
integrations that the other one validates. The two rules together must cover every integration
exactly once, so that no integration is validated by neither version:

- HiveUp 2 validates an integration whose requirements.txt asks for an SDK major version below 3.
- HiveUp 3 validates every other integration: SDK 3 or later, and a requirements.txt that is
  missing, cannot be decoded, or has no SDK version. HiveUp 3 then reports those problems.

This file is the only part of the gate that differs between the release/2.x and master branches.
"""

from __future__ import annotations

from pathlib import Path

from hiveup.sdk_requirement import declared_sdk_major

OTHER_HIVEUP = "HiveUp 3"


def gate_skip_reason(integration_dir: Path) -> str | None:
    """Return why another HiveUp major version validates the integration, or None when this one does."""

    major = declared_sdk_major(integration_dir / "requirements.txt")
    if major is None:
        return f"requirements.txt has no SDK version that HiveUp 2 can read — {OTHER_HIVEUP} validates it"
    if major >= 3:
        return f"requirements.txt asks for SDK {major} — {OTHER_HIVEUP} validates it"
    return None
