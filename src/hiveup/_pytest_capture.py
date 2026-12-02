"""Standalone pytest plugin, copied into HiveUp's temporary test workspace.

Keep this module independent of HiveUp: the integration's interpreter loads it.
"""

import json
import sys
from collections import Counter
from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption("--hiveup-report", help="Write HiveUp's structured pytest report.")


def pytest_configure(config):
    destination = config.getoption("--hiveup-report")
    if destination:
        config.pluginmanager.register(_Capture(destination), "hiveup-result-capture")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    result = yield
    # The normal command returns only after finish hooks, unconfigure wrappers,
    # and config cleanups succeed. Never publish a report from aborted shutdown.
    capture = config.pluginmanager.get_plugin("hiveup-result-capture")
    if capture is not None:
        capture._write_report()
    return result


class _Capture:
    def __init__(self, destination):
        self.destination = Path(destination)
        self.session = None
        self.finished = False
        self.outcomes = []
        self.warnings = []
        self.deselected = 0
        self.raw_output_required = False

    def pytest_sessionstart(self, session):
        self.session = session

    def pytest_deselected(self, items):
        self.deselected += len(items)

    def pytest_keyboard_interrupt(self):
        # This also observes pytest.exit(..., returncode=0). Keep its reason.
        self.raw_output_required = True

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_report_collectionfinish(self):
        result = yield
        if any(result):
            self.raw_output_required = True
        return result

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_logreport(self, report):
        # Let pytest classify xfails and update parents with failing native subtests.
        try:
            result = yield
        finally:
            # A failing reporting hook must not erase the outcome it received.
            outcome = report.outcome
            if hasattr(report, "wasxfail") and report.skipped:
                outcome = "xfailed"
            elif hasattr(report, "wasxfail") and report.passed:
                outcome = "xpassed"
            elif report.failed:
                outcome = "error" if report.when in {"setup", "teardown"} else "failed"
            # Ignore only native successful setup/teardown. Unsupported plugin
            # outcomes must reach the parent validator and select fallback.
            if not (report.passed and report.when in {"setup", "teardown"}):
                self.outcomes.append(
                    {
                        "nodeid": report.nodeid,
                        "phase": report.when,
                        "outcome": outcome,
                        "subtest": hasattr(report, "context"),
                    }
                )
        return result

    def pytest_collectreport(self, report):
        if not report.passed:
            self.outcomes.append(
                {
                    "nodeid": report.nodeid,
                    "phase": "collect",
                    "outcome": "error" if report.failed else report.outcome,
                    "subtest": False,
                }
            )

    def pytest_warning_recorded(self, warning_message, when, nodeid):
        category = warning_message.category
        self.warnings.append(
            {
                "category": f"{category.__module__}.{category.__qualname__}",
                "message": str(warning_message.message),
                "filename": warning_message.filename,
                "lineno": warning_message.lineno,
                "nodeid": nodeid,
                "when": when,
            }
        )

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_internalerror(self):
        # Other handlers may stop dispatch with pytest.exit and a custom code.
        self.outcomes.append({"nodeid": "", "phase": "internal", "outcome": "error", "subtest": False})
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self):
        result = yield
        self.finished = True
        return result

    def _write_report(self):
        if not self.finished or self.session is None:
            return
        counts = Counter(item["outcome"] for item in self.outcomes if not item["subtest"])
        config = self.session.config
        # Explicit live output and custom terminal summaries contain diagnostics
        # that outcome/warning events cannot represent. Retain the original text
        # for these runs rather than trying to parse or intercept terminal writes.
        raw_output_required = (
            self.raw_output_required
            or config.getoption("capture", default=None) != "fd"
            or config.getoption("log_cli_level", default=None) is not None
            or (config.pluginmanager.hasplugin("logging") and config.getini("log_cli"))
            or config.getoption("durations", default=None) is not None
            or any(option in config.getoption("reportchars", default="") for option in "sxXpPaA")
            or config.get_verbosity(pytest.Config.VERBOSITY_TEST_CASES) > 0
            or any(
                config.getoption(option, default=False)
                for option in (
                    "collectonly",
                    "setuponly",
                    "setupshow",
                    "setupplan",
                    "showfixtures",
                    "show_fixtures_per_test",
                    "traceconfig",
                )
            )
            or any(
                hook.function.__module__
                not in {
                    "_pytest.runner",
                    "_pytest.pastebin",
                    "_pytest.warnings",
                    "_pytest.terminal",
                    "pytest_cov.plugin",
                }
                for hook in config.hook.pytest_terminal_summary.get_hookimpls()
            )
        )
        report = {
            "schema_version": 1,
            "complete": True,
            "exit_code": int(self.session.exitstatus),
            "collected": self.session.testscollected,
            "deselected": self.deselected,
            "raw_output_required": raw_output_required,
            "counts": dict(counts),
            "outcomes": self.outcomes,
            "warnings": self.warnings,
        }
        try:
            self.destination.write_text(json.dumps(report, ensure_ascii=True), encoding="utf-8")
            return True
        except OSError as exc:
            # Reporting must never change pytest's exit code or hide its output.
            print(f"HiveUp structured pytest capture unavailable: {exc}", file=sys.stderr)
            # Warnings from shutdown/cleanup can arrive after pytest's summary.
            # Preserve them even when the structured report cannot be written.
            for warning in self.warnings:
                print(
                    f"{warning['filename']}:{warning['lineno']}: {warning['category']}: {warning['message']}",
                    file=sys.stderr,
                )
            return False
