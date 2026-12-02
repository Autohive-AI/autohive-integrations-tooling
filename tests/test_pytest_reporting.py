"""Exercise pytest capture through the real isolated test check, not mocked events."""

import json
import re
import sys
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

import hiveup.cli as cli
from hiveup.checks import tests as test_checks
from hiveup.checks.static import check_tests
from hiveup.core.environment import IntegrationEnvironment
from hiveup.core.results import ValidationReport


@pytest.fixture
def run_suite(tmp_path, monkeypatch):
    integration = tmp_path / "demo"
    tests = integration / "tests"
    tests.mkdir(parents=True)
    (integration / "runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\nfilterwarnings = always\n", encoding="utf-8")
    environment = IntegrationEnvironment(tmp_path / "env", Path(sys.executable), "test", created=False)
    monkeypatch.setattr(test_checks, "prepare_environment", lambda *args, **kwargs: environment)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_PLUGINS", "pytest_cov.plugin")

    def run(source, *, conftest="", options=""):
        (tests / "test_demo_unit.py").write_text(
            "import pytest, warnings, runtime\npytestmark = pytest.mark.unit\n" + textwrap.dedent(source),
            encoding="utf-8",
        )
        (tmp_path / "conftest.py").write_text(textwrap.dedent(conftest), encoding="utf-8")
        monkeypatch.setenv("PYTEST_ADDOPTS", options)
        return check_tests(integration)

    return run


def test_capture_records_distinct_occurrences_and_late_warnings(run_suite):
    result = run_suite(
        """
        @pytest.fixture(autouse=True)
        def around_test():
            warnings.warn("setup warning")
            yield
            warnings.warn("teardown warning")

        def emit():
            warnings.warn("shared warning\\nsecond line 界", UserWarning)

        def test_one():
            emit()
            emit()

        def test_two():
            emit()
        """,
        conftest="""
        import pytest, warnings
        def pytest_configure(config):
            config.issue_config_time_warning(UserWarning("configuration warning"), stacklevel=1)
            config.add_cleanup(lambda: config.issue_config_time_warning(UserWarning("cleanup warning"), stacklevel=1))
        class LatePlugin:
            @pytest.hookimpl(wrapper=True, tryfirst=True)
            def pytest_unconfigure(self, config):
                yield
                config.issue_config_time_warning(UserWarning("dynamic shutdown warning"), stacklevel=1)
        def pytest_sessionstart(session):
            session.config.pluginmanager.register(LatePlugin(), "late-plugin")
        def pytest_collection_modifyitems():
            warnings.warn("collection warning")
        def pytest_terminal_summary():
            warnings.warn("late warning", UserWarning)
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_unconfigure(config):
            yield
            config.issue_config_time_warning(UserWarning("unconfigure warning"), stacklevel=1)
        """,
    )
    assert result.status == "passed", result.raw_output
    report = result.test_results
    assert report is not None, result.raw_output
    assert report["exit_code"] == 0
    assert report["counts"] == {"passed": 2}
    assert report["collected"] == 2
    assert len(report["warnings"]) == 13
    shared = [warning for warning in report["warnings"] if warning["message"].startswith("shared warning")]
    assert len(shared) == 3
    assert len({warning["nodeid"] for warning in shared}) == 2
    assert len({(warning["filename"], warning["lineno"]) for warning in shared}) == 1
    assert shared[0]["message"] == "shared warning\nsecond line 界"
    assert shared[0]["category"] == "builtins.UserWarning"
    assert any(w["message"] == "configuration warning" and w["nodeid"] == "" for w in report["warnings"])
    assert any(w["message"] == "late warning" and w["nodeid"] == "" for w in report["warnings"])
    for message in ("unconfigure warning", "dynamic shutdown warning", "cleanup warning"):
        assert any(w["message"] == message and w["when"] == "config" for w in report["warnings"])
    assert any(w["message"] == "collection warning" and w["when"] == "collect" for w in report["warnings"])
    for phase in ("setup", "teardown"):
        warnings = [w for w in report["warnings"] if w["message"] == f"{phase} warning"]
        assert len(warnings) == 2
        assert all(w["nodeid"] and w["when"] == "runtest" for w in warnings)
    assert "warnings summary" in result.raw_output
    assert ValidationReport([result]).to_dict()["results"][0]["test_results"] == report


def test_capture_preserves_outcomes_and_does_not_count_successful_phases_or_subtests(run_suite):
    result = run_suite("""
        @pytest.fixture
        def setup_error():
            raise RuntimeError("setup sentinel")

        @pytest.fixture
        def teardown_error():
            yield
            raise RuntimeError("teardown sentinel")

        def test_pass(): pass
        def test_fail(): assert False, "failure sentinel"
        def test_setup(setup_error): pass
        def test_teardown(teardown_error): pass

        @pytest.mark.skip(reason="skip sentinel")
        def test_skip(): pass

        @pytest.mark.xfail(reason="expected failure")
        def test_xfail(): assert False

        @pytest.mark.xfail(reason="unexpected pass")
        def test_xpass(): pass

        def test_subtests(subtests):
            with subtests.test(label="passing"):
                assert True
            with subtests.test(label="failing"):
                assert False, "subtest sentinel"
        """)
    assert result.status == "failed"
    report = result.test_results
    assert report is not None, result.raw_output
    assert report["exit_code"] == 1
    assert report["counts"] == {"passed": 2, "failed": 2, "error": 2, "skipped": 1, "xfailed": 1, "xpassed": 1}
    subtests = [item for item in report["outcomes"] if item["subtest"]]
    assert [item["outcome"] for item in subtests] == ["passed", "failed"]
    for diagnostic in ("setup sentinel", "teardown sentinel", "failure sentinel", "subtest sentinel"):
        assert diagnostic in result.raw_output


@pytest.mark.parametrize(
    ("source", "conftest", "exit_code", "counts", "diagnostic"),
    [
        ("def test_warning(): warnings.warn('fatal warning')", "", 1, {"failed": 1}, "fatal warning"),
        ("raise ValueError('collection sentinel')", "", 2, {"error": 1}, "collection sentinel"),
        ("def helper(): pass", "", 5, {}, "no tests ran"),
        ("def test_stop(): raise KeyboardInterrupt()", "", 2, {}, "KeyboardInterrupt"),
    ],
)
def test_capture_preserves_nonstandard_exits(run_suite, source, conftest, exit_code, counts, diagnostic):
    result = run_suite(source, conftest=conftest, options="-W error")
    assert result.status == "failed"
    assert result.test_results is not None, result.raw_output
    assert result.test_results["exit_code"] == exit_code
    assert result.test_results["counts"] == counts
    assert diagnostic in result.raw_output


@pytest.mark.parametrize(
    ("source", "hook", "body"),
    [
        ("def test_ok(): pass", "pytest_collection_modifyitems()", "raise RuntimeError('reporter sentinel')"),
        (
            "def test_ok(): pass",
            "pytest_runtest_logreport(report)",
            "if report.when == 'call': raise RuntimeError('reporter sentinel')",
        ),
        (
            "raise ValueError('collection sentinel')",
            "pytest_collectreport(report)",
            "if report.failed: raise RuntimeError('reporter sentinel')",
        ),
        (
            "def test_warning(): warnings.warn('warning sentinel')",
            "pytest_warning_recorded(warning_message)",
            "raise RuntimeError('reporter sentinel')",
        ),
    ],
)
def test_internal_reporting_errors_select_fallback_instead_of_claiming_complete_capture(run_suite, source, hook, body):
    result = run_suite(
        source,
        conftest=f"import pytest\n@pytest.hookimpl(tryfirst=True)\ndef {hook}:\n    {body}\n",
    )
    assert result.status == "failed"
    assert "reporter sentinel" in result.raw_output
    assert "INTERNALERROR" in result.raw_output
    assert result.test_results is None
    assert "capture unavailable" in result.messages[-1].message
    assert "test_results" not in ValidationReport([result]).to_dict()["results"][0]


@pytest.mark.parametrize(
    ("source", "conftest", "options"),
    [
        (
            "import logging\ndef test_log(): logging.warning('stdout diagnostic sentinel')",
            "",
            "-o log_cli=true -o log_cli_level=WARNING",
        ),
        (
            "import logging\ndef test_log(): logging.warning('stdout diagnostic sentinel')",
            "",
            "--log-cli-level=WARNING",
        ),
        ("def test_print(): print('stdout diagnostic sentinel')", "", "--capture=tee-sys"),
        ("def test_print(): print('stdout diagnostic sentinel')", "", "-s"),
        ("import os\ndef test_write(): os.write(1, b'stdout diagnostic sentinel\\n')", "", "--capture=sys"),
        (
            "def test_ok(): pass",
            "def pytest_terminal_summary(terminalreporter):\n"
            "    terminalreporter.write_line('stdout diagnostic sentinel')",
            "",
        ),
        (
            "def test_ok(): pass",
            "def pytest_report_collectionfinish(): return ['stdout diagnostic sentinel']",
            "",
        ),
        ("def test_stop(): pytest.exit('stdout diagnostic sentinel', returncode=0)", "", ""),
    ],
)
def test_successful_stdout_diagnostics_remain_visible_across_outputs(
    run_suite, tmp_path, monkeypatch, capsys, source, conftest, options
):
    result = run_suite(source, conftest=conftest, options=options)
    assert result.status == "passed", result.raw_output
    assert "stdout diagnostic sentinel" in result.raw_output
    report = ValidationReport([result])
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: report)
    comment, outputs = tmp_path / "comment.md", tmp_path / "outputs"
    output = CliRunner().invoke(cli.app, ["ci", "demo", "--comment-file", str(comment), "--output-file", str(outputs)])
    assert output.exit_code == 0, output.output
    monkeypatch.setattr(sys, "argv", ["run_tests.py", str(tmp_path / "demo")])
    assert test_checks.main() == 0
    compatibility_output = capsys.readouterr().out
    for surface in (output.output, comment.read_text(), outputs.read_text(), compatibility_output):
        assert surface.count("stdout diagnostic sentinel") == 1
    assert result.test_results is not None
    assert result.test_results["raw_output_required"] is True
    assert report.to_dict()["results"][0]["raw_output"] == result.raw_output


@pytest.mark.parametrize(
    ("options", "diagnostic"),
    [
        ("--durations=0", "slowest"),
        ("-rP", "passing output sentinel"),
        ("--collect-only", "::test_view"),
        ("--fixtures", "fixture documentation sentinel"),
        ("--fixtures-per-test", "fixture documentation sentinel"),
        ("--trace-config", "PLUGIN registered:"),
        ("-vvv", "::test_view"),
        ("-o verbosity_test_cases=2", "::test_view"),
    ],
)
def test_explicit_native_pytest_views_remain_visible(run_suite, tmp_path, monkeypatch, capsys, options, diagnostic):
    result = run_suite(
        '''
        @pytest.fixture
        def diagnostic_fixture():
            """fixture documentation sentinel"""
            return runtime.VALUE
        def test_view(diagnostic_fixture):
            print('passing output sentinel')
            assert diagnostic_fixture == 1
        ''',
        options=options,
    )
    assert result.status == "passed", result.raw_output
    assert diagnostic in result.raw_output
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: ValidationReport([result]))
    comment, outputs = tmp_path / "comment.md", tmp_path / "outputs"
    output = CliRunner().invoke(cli.app, ["ci", "demo", "--comment-file", str(comment), "--output-file", str(outputs)])
    assert output.exit_code == 0, output.output
    monkeypatch.setattr(sys, "argv", ["run_tests.py", str(tmp_path / "demo")])
    assert test_checks.main() == 0
    compatibility_output = capsys.readouterr().out
    for surface in (output.output, comment.read_text(), outputs.read_text(), compatibility_output):
        assert diagnostic in surface


@pytest.mark.parametrize("exit_code", [0, 1])
def test_internal_error_handler_exit_still_selects_incomplete_capture_fallback(run_suite, exit_code):
    result = run_suite(
        "def test_ok(): pass",
        conftest="""
        import pytest
        def pytest_collection_modifyitems():
            raise RuntimeError('internal error sentinel')
        @pytest.hookimpl(tryfirst=True)
        def pytest_internalerror():
            pytest.exit('custom internal exit sentinel', returncode=EXIT_CODE)
        """.replace("EXIT_CODE", str(exit_code)),
    )
    assert result.status == ("failed" if exit_code else "passed"), result.raw_output
    assert "custom internal exit sentinel" in result.raw_output
    assert result.test_results is None
    assert "capture unavailable" in result.messages[-1].message


@pytest.mark.parametrize("shutdown", ["finish", "finish-wrapper", "finish-warning", "unconfigure", "cleanup"])
def test_aborted_shutdown_does_not_publish_complete_capture(run_suite, shutdown):
    hooks = {
        "finish": """
            @pytest.hookimpl(trylast=True)
            def pytest_sessionfinish():
                raise RuntimeError('shutdown error sentinel')
        """,
        "finish-wrapper": """
            @pytest.hookimpl(wrapper=True, tryfirst=True)
            def pytest_sessionfinish():
                yield
                raise RuntimeError('shutdown error sentinel')
        """,
        "finish-warning": """
            def pytest_sessionfinish(session):
                session.config.issue_config_time_warning(UserWarning('shutdown warning'), stacklevel=1)
            @pytest.hookimpl(tryfirst=True)
            def pytest_warning_recorded(warning_message):
                if str(warning_message.message) == 'shutdown warning':
                    raise RuntimeError('shutdown error sentinel')
        """,
        "unconfigure": """
            class LatePlugin:
                @pytest.hookimpl(wrapper=True, tryfirst=True)
                def pytest_unconfigure(self):
                    yield
                    raise RuntimeError('shutdown error sentinel')
            def pytest_sessionstart(session):
                session.config.pluginmanager.register(LatePlugin(), 'late-plugin')
        """,
        "cleanup": """
            def pytest_configure(config):
                def cleanup():
                    raise RuntimeError('shutdown error sentinel')
                config.add_cleanup(cleanup)
        """,
    }
    # Failure already sets exit 1, so matching the subprocess exit alone cannot
    # distinguish a complete failed suite from an aborted shutdown.
    result = run_suite(
        "def test_fail(): assert False, 'test failure sentinel'",
        conftest="import pytest\n" + textwrap.dedent(hooks[shutdown]),
    )
    assert result.status == "failed"
    assert "shutdown error sentinel" in result.raw_output
    if shutdown not in {"finish", "finish-warning"}:
        assert "test failure sentinel" in result.raw_output
    assert result.test_results is None
    assert "capture unavailable" in result.messages[-1].message


def test_capture_observes_warning_limit_after_terminal_summary(run_suite):
    if not hasattr(pytest.ExitCode, "MAX_WARNINGS_ERROR"):
        pytest.skip("This pytest version does not support --max-warnings")
    result = run_suite(
        "def test_ok(): pass",
        conftest="import warnings\ndef pytest_terminal_summary(): warnings.warn('late warning')",
        options="--max-warnings=0",
    )
    assert result.status == "failed"
    assert result.test_results is not None, result.raw_output
    assert result.test_results["exit_code"] != 0
    assert result.test_results["counts"] == {"passed": 1}
    assert len(result.test_results["warnings"]) == 1


@pytest.mark.parametrize("phase", ["setup", "call", "teardown", "collect"])
def test_plugin_specific_outcomes_fall_back_instead_of_becoming_passes(run_suite, phase):
    hook = "pytest_make_collect_report" if phase == "collect" else "pytest_runtest_makereport"
    condition = "report.nodeid.endswith('test_demo_unit.py')" if phase == "collect" else f"report.when == {phase!r}"
    result = run_suite(
        "def test_retry(): pass",
        conftest="""
        import pytest
        @pytest.hookimpl(wrapper=True)
        def HOOK():
            report = yield
            if CONDITION:
                report.outcome = "rerun"
            return report
        def pytest_report_teststatus(report):
            if report.outcome == "rerun":
                return "rerun", "R", "RERUN"
        """.replace("CONDITION", condition).replace("HOOK", hook),
    )
    assert result.status == ("failed" if phase == "collect" else "passed"), result.raw_output
    assert result.test_results is None
    if phase != "collect":
        assert "1 rerun" in result.raw_output
    assert "capture unavailable" in result.messages[-1].message


def test_failed_report_write_retains_shutdown_and_cleanup_warnings(run_suite):
    result = run_suite(
        "def test_ok(): pass",
        conftest="""
        import pytest
        from pathlib import Path
        class LatePlugin:
            @pytest.hookimpl(wrapper=True, tryfirst=True)
            def pytest_unconfigure(self, config):
                yield
                config.issue_config_time_warning(UserWarning("unpersisted shutdown sentinel"), stacklevel=1)
        def pytest_sessionstart(session):
            session.config.pluginmanager.register(LatePlugin(), "late-plugin")
        def pytest_configure(config):
            def cleanup():
                config.issue_config_time_warning(UserWarning("unpersisted cleanup sentinel"), stacklevel=1)
                Path(config.getoption("--hiveup-report")).mkdir()
            config.add_cleanup(cleanup)
        """,
    )
    assert result.status == "passed", result.raw_output
    assert result.test_results is None
    assert "unpersisted shutdown sentinel" in result.raw_output
    assert "unpersisted cleanup sentinel" in result.raw_output
    assert "capture unavailable" in result.messages[-1].message


@pytest.mark.parametrize(
    "corruption",
    [
        "missing",
        "malformed",
        "deep-json",
        "unsupported",
        "incomplete",
        "wrong-exit",
        "bad-warning",
        "bad-output-flag",
        "write-error",
    ],
)
def test_capture_failure_retains_original_output_and_pytest_exit(run_suite, corruption):
    conftest = """
        import json, pytest
        from pathlib import Path
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_cmdline_main(config):
            if MODE == "write-error":
                Path(config.getoption("--hiveup-report")).mkdir()
            result = yield
            if MODE != "write-error":
                path = Path(config.getoption("--hiveup-report"))
                mode = MODE
                if mode == "missing":
                    path.unlink()
                elif mode == "malformed":
                    path.write_text("{truncated")
                elif mode == "deep-json":
                    path.write_text("[" * 2000 + "0" + "]" * 2000)
                elif mode != "write-error":
                    report = json.loads(path.read_text())
                    if mode == "unsupported": report["schema_version"] = 2
                    if mode == "incomplete": report["complete"] = False
                    if mode == "wrong-exit": report["exit_code"] = 2
                    if mode == "bad-warning": report["warnings"] = [None]
                    if mode == "bad-output-flag": report["raw_output_required"] = "false"
                    path.write_text(json.dumps(report))
            return result
        """.replace("MODE", repr(corruption))
    result = run_suite("def test_ok(): warnings.warn('fallback warning')", conftest=conftest)
    assert result.status == "passed", result.raw_output
    assert result.test_results is None
    assert "fallback warning" in result.raw_output
    assert "1 passed" in result.raw_output
    assert "test_results" not in ValidationReport([result]).to_dict()["results"][0]


def test_abrupt_exit_does_not_invent_a_complete_report(run_suite):
    result = run_suite("""
        def test_abort(capsys):
            import os
            with capsys.disabled():
                print("abrupt exit sentinel", flush=True)
                os._exit(19)
        """)
    assert result.status == "failed"
    assert result.test_results is None
    assert "abrupt exit sentinel" in result.raw_output


@pytest.mark.parametrize("capture", [True, False])
@pytest.mark.parametrize("failed", [True, False])
def test_real_capture_and_fallback_render_consistently_in_cli_markdown_json_and_actions(
    run_suite, tmp_path, monkeypatch, capsys, capture, failed
):
    conftest = """
        import sys
        from pathlib import Path
        def pytest_unconfigure():
            print("999 passed in 0.01s", file=sys.stderr)
        """
    if not capture:
        conftest += """
        import pytest
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_cmdline_main(config):
            result = yield
            Path(config.getoption("--hiveup-report")).unlink()
            return result
        """
    result = run_suite(
        textwrap.dedent("""
            def emit():
                warnings.warn("shared warning\\n``` 界", UserWarning)
            def test_one():
                emit()
                emit()
            def test_two():
                emit()
            """)
        + ("\ndef test_failure(): assert False, 'render failure sentinel'" if failed else ""),
        conftest=conftest,
    )
    assert result.status == ("failed" if failed else "passed"), result.raw_output
    report = ValidationReport([result])
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: report)
    runner = CliRunner()
    comment, outputs = tmp_path / "comment.md", tmp_path / "outputs"
    ci = runner.invoke(cli.app, ["ci", "demo", "--comment-file", str(comment), "--output-file", str(outputs)])
    assert ci.exit_code == int(failed), ci.output
    encoded = runner.invoke(cli.app, ["test", "demo", "--json"])
    assert encoded.exit_code == int(failed), encoded.output
    decoded = json.loads(encoded.output)["results"][0]
    assert decoded["raw_output"] == result.raw_output
    monkeypatch.setattr(sys, "argv", ["run_tests.py", str(tmp_path / "demo")])
    assert test_checks.main() == int(failed)
    compatibility_output = capsys.readouterr().out
    for output in (ci.output, comment.read_text(), outputs.read_text(), compatibility_output):
        assert "999 passed in 0.01s" in output  # Uncaptured stderr is not silently hidden.
        if capture:
            summary = "failed — 2 passed, 1 failed, 3 warnings" if failed else "passed — 2 passed, 3 warnings"
            assert f"[demo] tests: {summary}" in output
            if not failed:
                assert "UserWarning — 3 occurrences" in output
                assert "Source: demo/tests/test_demo_unit.py:" in output
                assert output.count("- demo/tests/test_demo_unit.py::test_") == 2
                assert "warnings.warn(" not in output
        else:
            assert "structured pytest capture unavailable" in output.lower()
            assert "warnings summary" in output
        if failed:
            assert "render failure sentinel" in output
    if capture:
        assert decoded["test_results"]["counts"] == ({"passed": 2, "failed": 1} if failed else {"passed": 2})
        assert re.search(rf"demo\s+2/{3 if failed else 2}\s+", comment.read_text())
        assert "````text\n" in comment.read_text()
    else:
        assert "test_results" not in decoded


def test_warning_groups_keep_category_source_line_and_test_identity(run_suite, tmp_path, monkeypatch):
    result = run_suite("""
        def emit(message="shared", category=UserWarning, filename="/unknown/one/helper.py", line=7):
            warnings.warn_explicit(message, category, filename, line)
        @pytest.mark.parametrize("number", range(3))
        def test_many(number):
            emit()
        def test_distinct():
            emit(category=DeprecationWarning)
            emit(filename="/unknown/two/helper.py")
            emit(line=8)
            emit(message="different")
        """)
    assert result.status == "passed", result.raw_output
    monkeypatch.setattr(cli, "run_validation", lambda *args, **kwargs: ValidationReport([result]))
    output = CliRunner().invoke(cli.app, ["test", "demo"])
    assert output.exit_code == 0, output.output
    assert "UserWarning — 3 occurrences" in output.output
    assert output.output.count("UserWarning — 1 occurrence") == 3
    assert "DeprecationWarning — 1 occurrence" in output.output
    assert "Affected tests: 3" in output.output
    assert output.output.count("- demo/tests/test_demo_unit.py::test_distinct") == 4
    assert "/unknown/" not in output.output
