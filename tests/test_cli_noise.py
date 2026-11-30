"""The smoke runs' CLI-noise capture (M7b, PyAutoHeart#380 / PyAutoHands#344).

A passing script keeps its stderr tail; the report parses Python warnings and
default-format log lines out of it into ``test-results/cli_noise.json``
(``cli_noise/1``, the shape of Heart's M7a unit-run plugin). Stdout is never
scanned, and nothing about the capture can change a script's outcome.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

AUTOHANDS_DIR = Path(__file__).parent.parent / "autohands"
sys.path.insert(0, str(AUTOHANDS_DIR))

import build_util  # noqa: E402
import cli_noise  # noqa: E402
from result_collector import RunReport, Status  # noqa: E402


# --- the parser ----------------------------------------------------------------

STDERR = """\
/ws/scripts/imaging/fit.py:12: UserWarning: the mask is
  warnings.warn("the mask is")
/opt/venv/lib/python3.12/site-packages/jax/_src/numpy.py:301: DeprecationWarning: jax.numpy.foo is deprecated since 0.4.30
  return _old(x)
WARNING:autofit.non_linear.search:search took 12.5s
ERROR:jax._src.xla_bridge:An NVIDIA GPU may be present
CRITICAL::empty logger name
12:00:00: INFO: a timestamped line, not a warning
2026-11-30 12:00:00: INFO: nor this
Traceback (most recent call last):
  File "x.py", line 3, in <module>
ValueError: not a warning either
INFO:autofit:info is not noise
WARNING: no logger field
"""


def test_parser_reads_warnings_with_their_source_line():
    rows = cli_noise.parse_stderr(STDERR)
    warnings_ = [r for r in rows if r["kind"] == "warning"]
    assert warnings_ == [
        {"kind": "warning", "category": "UserWarning",
         "filename": "/ws/scripts/imaging/fit.py", "lineno": 12,
         "message": "the mask is", "source": 'warnings.warn("the mask is")'},
        {"kind": "warning", "category": "DeprecationWarning",
         "filename": "/opt/venv/lib/python3.12/site-packages/jax/_src/numpy.py",
         "lineno": 301,
         "message": "jax.numpy.foo is deprecated since 0.4.30",
         "source": "return _old(x)"},
    ]


def test_parser_reads_default_format_log_lines_at_warning_and_above():
    logs = [r for r in cli_noise.parse_stderr(STDERR) if r["kind"] == "log"]
    assert logs == [
        {"kind": "log", "category": "log.WARNING",
         "logger": "autofit.non_linear.search", "message": "search took 12.5s"},
        {"kind": "log", "category": "log.ERROR",
         "logger": "jax._src.xla_bridge", "message": "An NVIDIA GPU may be present"},
        {"kind": "log", "category": "log.CRITICAL", "logger": "root",
         "message": "empty logger name"},
    ]


def test_parser_ignores_lines_that_are_not_warnings():
    assert len(cli_noise.parse_stderr(STDERR)) == 5
    assert cli_noise.parse_stderr("") == []
    assert cli_noise.parse_stderr(None) == []
    assert cli_noise.parse_stderr("x.py:3: error: mypy says no\nplain text\n") == []


def test_module_and_origin(tmp_path):
    ws = tmp_path / "ws"
    assert cli_noise.module_of("/v/lib/python3.12/site-packages/jax/_src/numpy.py", ws) \
        == "jax._src.numpy"
    assert cli_noise.module_of("/usr/lib/python3.12/warnings.py", ws) == "warnings"
    assert cli_noise.module_of("/ci/PyAutoFit/autofit/non_linear/search.py", ws) \
        == "autofit.non_linear.search"
    # A workspace file is a script, even in a folder named like a package.
    assert cli_noise.module_of(str(ws / "scripts" / "autofit" / "a.py"), ws) == "<script>"
    assert cli_noise.module_of("scripts/a.py", ws) == "<script>"
    assert cli_noise.module_of("<frozen importlib._bootstrap>", ws) == "<frozen>"
    assert cli_noise.origin("<script>") == "first_party"
    assert cli_noise.origin("autofit.non_linear.search") == "first_party"
    assert cli_noise.origin("jax._src.numpy") == "third_party"
    assert cli_noise.origin("<frozen>") == "third_party"


# --- a PASS keeps its stderr tail ----------------------------------------------


@pytest.fixture
def real_interpreter(monkeypatch):
    monkeypatch.setattr(build_util, "BUILD_PYTHON_INTERPRETER", sys.executable)


def test_a_pass_keeps_its_stderr_tail_bounded(tmp_path, monkeypatch, real_interpreter):
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "loud.py"
    script.write_text(
        "import sys\n"
        "print('stdout is dropped')\n"
        "for i in range(300):\n"
        "    print(f'err {i}', file=sys.stderr)\n"
    )
    report = RunReport(project="t", directory="d", run_type="script")
    build_util.execute_script(str(script), report=report, env=dict(os.environ))

    result = report.results[0]
    assert result.status == Status.PASSED
    lines = result.stderr_tail.splitlines()
    assert len(lines) == build_util.STDERR_TAIL_LINES == 200
    assert lines[0] == "err 100" and lines[-1] == "err 299"
    assert "stdout is dropped" not in result.stderr_tail
    # The tail itself never reaches the per-run JSON.
    assert "stderr_tail" not in result.to_dict()


# --- end to end through the runner ---------------------------------------------

NOISY = """\
import logging, sys, warnings
print("stdout.py:1: UserWarning: on stdout, never scanned")
warnings.warn("old thing is deprecated", DeprecationWarning, stacklevel=1)
for _ in range(3):
    warnings.warn("value is odd", stacklevel=1)
logging.warning("root says hi")
print("12:00:00: INFO: not a warning", file=sys.stderr)
"""


def _workspace(tmp_path):
    (tmp_path / "config" / "build").mkdir(parents=True)
    (tmp_path / "config" / "build" / "no_run.yaml").write_text("")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "noisy.py").write_text(NOISY)
    (scripts / "clean.py").write_text("print('clean')\n")
    return tmp_path


def test_runner_writes_cli_noise_and_the_pass_is_unchanged(tmp_path):
    ws = _workspace(tmp_path)
    env = dict(os.environ, PYTHONPATH=str(AUTOHANDS_DIR))
    env.pop("CLI_NOISE_REPO", None)
    proc = subprocess.run(
        [sys.executable, str(AUTOHANDS_DIR / "run_python.py"), "widgets", "scripts",
         "--report-dir", "test-results"],
        cwd=str(ws), env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    out = ws / "test-results"
    report = json.loads((out / "widgets__scripts__script.json").read_text())
    assert report["summary"] == {"passed": 2}
    # The per-run JSON's published shape is untouched.
    assert all("warnings" not in r and "stderr_tail" not in r for r in report["results"])

    data = json.loads((out / "cli_noise.json").read_text())
    assert data["schema"] == "cli_noise/1"
    assert data["repo"] == "widgets"
    assert {"python", "at", "records"} <= set(data)
    assert "error" not in data
    rows = {(r["warncls"], r["module"], r["raw_example"]): r for r in data["records"]}
    assert set(rows) == {
        ("DeprecationWarning", "<script>", "old thing is deprecated"),
        ("UserWarning", "<script>", "value is odd"),
        ("log.WARNING", "root", "root says hi"),
    }
    odd = rows[("UserWarning", "<script>", "value is odd")]
    assert odd["count"] == 1  # one call site warns once under the default filter
    assert odd["first_nodeid"] == "scripts/noisy.py"
    assert odd["path"] == "scripts/noisy.py:5"
    assert odd["origin"] == "first_party" and odd["kind"] == "warning"
    assert rows[("log.WARNING", "root", "root says hi")]["origin"] == "third_party"
    for r in data["records"]:
        assert {"key", "repo", "warncls", "module", "msg", "raw_example", "count",
                "first_nodeid", "origin", "kind"} <= set(r)
    assert data["scripts"]["scripts/clean.py"] == []

    # A second run into the same report dir replaces its rows, never doubles.
    proc = subprocess.run(
        [sys.executable, str(AUTOHANDS_DIR / "run_python.py"), "widgets", "scripts",
         "--report-dir", "test-results"],
        cwd=str(ws), env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0
    again = json.loads((out / "cli_noise.json").read_text())
    assert [r["count"] for r in again["records"]] == [r["count"] for r in data["records"]]


# --- the capture can never change an outcome ------------------------------------


def test_a_crashing_parser_leaves_the_outcome_unchanged(tmp_path, monkeypatch, real_interpreter):
    ws = _workspace(tmp_path)
    monkeypatch.chdir(ws)

    def boom(text):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(cli_noise, "parse_stderr", boom)
    report = RunReport(project="widgets", directory="scripts", run_type="script")
    build_util.execute_script(str(ws / "scripts" / "noisy.py"), report=report,
                              env=dict(os.environ))
    report.write(ws / "test-results")

    assert report.results[0].status == Status.PASSED
    assert not report.has_failures
    per_run = json.loads((ws / "test-results" / "widgets__scripts__script.json").read_text())
    assert per_run["results"][0]["status"] == "passed"
    assert "warnings" not in per_run["results"][0]
    data = json.loads((ws / "test-results" / "cli_noise.json").read_text())
    assert "parser exploded" in data["error"]
    assert data["records"] == []


def test_a_crashing_writer_still_leaves_an_error_file(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("writer exploded")

    monkeypatch.setattr(cli_noise, "write", boom)
    report = RunReport(project="widgets", directory="scripts", run_type="script")
    report.write(tmp_path)  # must not raise
    data = json.loads((tmp_path / "cli_noise.json").read_text())
    assert "writer exploded" in data["error"]
    assert data["schema"] == "cli_noise/1" and data["records"] == []


# --- review round 1 ------------------------------------------------------------

# The format the workspaces' config/logging.yaml gives the root logger's
# console handler, whose stream is ext://sys.stdout.
WORKSPACE_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


def test_stdout_records_only_the_configured_log_format_at_warning_and_above():
    stdout = "\n".join([
        "2026-11-30 10:54:13,543 - autofit.non_linear.search - WARNING - af warn",
        "2026-11-30 10:54:13,544 - jax._src.xla_bridge - ERROR - no gpu",
        "2026-11-30 10:54:13,545 - autofit - INFO - info is not noise",
        "WARNING:autofit:a tutorial print in the default format",
        "/ws/scripts/a.py:3: UserWarning: a stdout warning lookalike",
        "Note - WARNING - prose, not a log line",
        "2026-11-30 10:54:13,546 - autofit - WARNING - ",
        "x 2026-11-30 10:54:13,547 - autofit - WARNING - not anchored",
    ])
    assert cli_noise.parse_stdout(stdout) == [
        {"kind": "log", "category": "log.WARNING",
         "logger": "autofit.non_linear.search", "message": "af warn"},
        {"kind": "log", "category": "log.ERROR",
         "logger": "jax._src.xla_bridge", "message": "no gpu"},
    ]


CONFIGURED_LOGGER = f"""\
import logging, logging.config, sys
logging.config.dictConfig({{
    "version": 1, "disable_existing_loggers": False,
    "handlers": {{"console": {{"class": "logging.StreamHandler", "level": "INFO",
                              "stream": "ext://sys.stdout", "formatter": "f"}}}},
    "root": {{"level": "INFO", "handlers": ["console"]}},
    "formatters": {{"f": {{"format": "{WORKSPACE_LOG_FORMAT}"}}}},
}})
logging.getLogger("autofit.non_linear.search").warning("af warn")
logging.getLogger("autofit").info("af info")
print("WARNING:autofit:a tutorial print")
print("/ws/scripts/a.py:3: UserWarning: a stdout lookalike")
"""


def test_a_configured_format_warning_on_stdout_is_recorded(tmp_path, monkeypatch,
                                                           real_interpreter):
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "logs.py"
    script.write_text(CONFIGURED_LOGGER)
    report = RunReport(project="widgets", directory="scripts", run_type="script")
    build_util.execute_script(str(script), report=report, env=dict(os.environ))
    report.write(tmp_path / "out")

    assert report.results[0].status == Status.PASSED
    data = json.loads((tmp_path / "out" / "cli_noise.json").read_text())
    assert [(r["warncls"], r["module"], r["raw_example"], r["origin"])
            for r in data["records"]] == [
        ("log.WARNING", "autofit.non_linear.search", "af warn", "first_party")]


def test_repeats_do_not_hide_a_later_distinct_warning(tmp_path, monkeypatch,
                                                      real_interpreter):
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "many.py"
    script.write_text(
        "import sys\n"
        "for _ in range(60):\n"
        "    print('WARNING:autofit:same again', file=sys.stderr)\n"
        "print('WARNING:autofit:the distinct one', file=sys.stderr)\n"
    )
    report = RunReport(project="widgets", directory="scripts", run_type="script")
    build_util.execute_script(str(script), report=report, env=dict(os.environ))
    report.write(tmp_path / "out")

    data = json.loads((tmp_path / "out" / "cli_noise.json").read_text())
    counts = {r["raw_example"]: r["count"] for r in data["records"]}
    assert counts == {"same again": 60, "the distinct one": 1}


def test_aggregate_results_counts_no_phantom_run_for_cli_noise(tmp_path):
    from aggregate_results import aggregate

    report = RunReport(project="widgets", directory="scripts", run_type="script")
    from result_collector import ScriptResult
    report.results.append(ScriptResult(file="scripts/a.py", status=Status.PASSED,
                                       duration_seconds=1.0, cap_seconds=300,
                                       exit_code=0))
    report.write(tmp_path)
    (tmp_path / "cli_noise.json").write_text(json.dumps(
        {"schema": "cli_noise/1", "repo": "widgets", "records": []}))

    out = aggregate(tmp_path)
    assert len(out["runs"]) == 1
    assert out["runs"][0]["project"] == "widgets"


def test_a_clean_rerun_clears_a_stale_error(tmp_path):
    cli_noise.write(tmp_path, "widgets", {"scripts/a.py": []},
                    {"scripts/a.py": "parse: RuntimeError('boom')"}, leg="L")
    assert "boom" in json.loads((tmp_path / "cli_noise.json").read_text())["error"]

    cli_noise.write(tmp_path, "widgets", {"scripts/a.py": []}, {}, leg="L")
    data = json.loads((tmp_path / "cli_noise.json").read_text())
    assert "error" not in data and "errors" not in data


def test_another_legs_error_survives_a_clean_leg(tmp_path):
    cli_noise.write(tmp_path, "widgets", {"scripts/a.py": []},
                    {"scripts/a.py": "parse: boom"}, leg="scripts")
    cli_noise.write(tmp_path, "widgets", {"notebooks/b.ipynb": []}, {}, leg="notebooks")
    assert json.loads((tmp_path / "cli_noise.json").read_text())["error"] == "parse: boom"


def test_full_stderr_is_parsed_so_a_flood_cannot_hide_an_early_warning(
        tmp_path, monkeypatch, real_interpreter):
    # The runner captures in text mode (universal newlines), so a ``\r``
    # progress bar arrives as many lines and can fill the stored tail. The
    # noise is parsed from the FULL stream, so it is never lost to that.
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "bar.py"
    script.write_text(
        "import sys, warnings\n"
        "warnings.warn('early warning', stacklevel=1)\n"
        "sys.stderr.write(''.join(f'\\r{i}%' for i in range(1000)) + '\\n')\n"
    )
    report = RunReport(project="widgets", directory="scripts", run_type="script")
    build_util.execute_script(str(script), report=report, env=dict(os.environ))

    result = report.results[0]
    assert result.status == Status.PASSED
    assert "early warning" not in result.stderr_tail  # pushed out of the tail
    assert [w["message"] for w in result.warnings] == ["early warning"]
    assert len(result.stderr_tail.split("\n")) == build_util.STDERR_TAIL_LINES
