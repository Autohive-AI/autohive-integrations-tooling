"""Human-readable validation output."""

from __future__ import annotations

from hiveup.core.results import CheckResult, ValidationReport
from hiveup.render.text import bandit_warnings, format_table, raw_output_without_messages, test_details

STATUS_ICON = {
    "passed": "✅",
    "warning": "⚠️",
    "failed": "❌",
    "error": "💥",
    "skipped": "⏭️",
}


def render_report(report: ValidationReport) -> None:
    if report.skipped:
        print("\nSkipped: validated by another HiveUp major version")
        print("=" * 80)
        for skipped in report.skipped:
            print(f"{STATUS_ICON['skipped']} {skipped.integration}: {skipped.reason}")

    if not report.results:
        print("No integrations to validate.")
        return

    print("\nValidation summary")
    print("=" * 80)
    _render_table(report.results)

    details = [
        result
        for result in report.results
        if result.messages
        or result.test_results is not None
        or (result.check == "security" and bandit_warnings(result))
    ]
    if details:
        print("\nDetails")
        print("=" * 80)
        for result in details:
            _render_result_details(result)

    print("\nResult")
    print("=" * 80)
    if report.exit_code() == 0:
        if any(result.status == "warning" for result in report.results):
            print("⚠️ Validation passed with warnings")
        else:
            print("✅ Validation passed")
    elif report.exit_code() == 1:
        print("❌ Validation failed")
    else:
        print("💥 Validation could not complete")


def _render_table(results: list[CheckResult]) -> None:
    rows = [
        (
            result.integration,
            result.check,
            f"{STATUS_ICON[result.status]} {result.status}",
            f"{result.duration_s:.2f}s",
        )
        for result in results
    ]
    headers = ("Integration", "Check", "Status", "Time")
    print(format_table(headers, rows))


def _render_result_details(result: CheckResult) -> None:
    if result.check == "tests" and result.test_results is not None:
        print(f"\n{test_details(result)}")
    else:
        print(f"\n{STATUS_ICON[result.status]} {result.integration} / {result.check}")
    for message in result.messages:
        prefix = "❌" if message.severity == "error" else "⚠️" if message.severity == "warning" else "ℹ️"
        location = ""
        if message.file:
            location = message.file
            if message.line:
                location += f":{message.line}"
            location += ": "
        print(f"  {prefix} {location}{message.message}")
        if message.fix_hint:
            print(f"     Fix: {message.fix_hint}")
    if result.check == "security" and result.status not in {"failed", "error"}:
        for warning in bandit_warnings(result):
            print(f"  ⚠️ {warning}")
    output = raw_output_without_messages(result)
    fallback = result.check == "tests" and result.test_results is None
    if (result.status in {"failed", "error"} or fallback) and output:
        print("  Output:")
        for line in output.splitlines():
            print(f"    {line}")
