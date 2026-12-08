import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from flakeledger import cli
from flakeledger.cli import History, Run, main, stats

FIXTURES = Path(__file__).parent / "fixtures"
CLI = Path(__file__).parent.parent / "src" / "flakeledger" / "cli.py"
CHILD = {"pass": "", "fail": "<failure/>", "error": "<error/>", "skip": "<skipped/>"}


def junit(path, cases):
    """Write a JUnit report to `path` with `cases`: "classname::name", or a (classname, name)
    tuple, mapped to pass, fail, error or skip."""
    body = ""
    for key, outcome in cases.items():
        classname, name = key.split("::") if isinstance(key, str) else key
        body += f"<testcase classname={quoteattr(classname)} name={quoteattr(name)}>"
        body += f"{CHILD[outcome]}</testcase>"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'<testsuites><testsuite name="suite">{body}</testsuite></testsuites>')
    return path


def flakeledger(capsys, *args):
    try:
        code = main([str(arg) for arg in args])
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    """Record a run with `cases` as its report, under the ID `name` and commit `commit`."""
    for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    history = tmp_path / "history.json"

    def record(name, cases, commit="", keep=50):
        report = junit(tmp_path / "reports" / f"{name}.xml", cases)
        code, _, err = flakeledger(
            capsys, "record", "--history", history, "--run", name, "--commit", commit,
            "--keep", keep, report,
        )  # fmt: skip
        assert code == 0, err
        return history

    return record


def history_of(outcomes, commits=None):
    """A History with one test, ("c", "t"), and one run per letter of `outcomes`."""
    commits = commits or [None] * len(outcomes)
    return History([Run(str(i), c) for i, c in enumerate(commits)], {("c", "t"): outcomes})


@pytest.mark.parametrize(
    ("outcomes", "flips", "rate"),
    [
        ("pppp", 0, 0.0),
        ("pfpf", 3, 1.0),
        ("ppfp", 2, 2 / 3),
        ("pfff", 1, 1 / 3),
        ("ppppfppppp", 2, 2 / 9),
        ("p-sf-p", 2, 1.0),  # skips and runs without the test are left out
        ("fe", 0, 0.0),  # an error is a failure too
        ("pe", 1, 1.0),
        ("p", 0, None),
        ("s-s", 0, None),
    ],
)
def test_flip_rate_is_flips_per_pair_of_consecutive_results(outcomes, flips, rate):
    found = stats(history_of(outcomes), ("c", "t"))
    assert found.flips == flips
    assert found.rate == pytest.approx(rate) if rate is not None else found.rate is None


def test_a_flip_rate_equal_to_the_threshold_is_not_flaky():
    found = stats(history_of("pppppfppppp"), ("c", "t"))  # 2 flips in 10 pairs
    assert found.rate == 0.2
    assert not found.flaky(0.2, 1)
    assert found.flaky(0.19, 1)


def test_passing_and_failing_on_one_commit_is_flaky_whatever_the_flip_rate():
    found = stats(history_of("ppfpp", ["a", "b", "b", "c", "d"]), ("c", "t"))
    assert found.commits == ("b",)
    assert found.flaky(1.0, 100)


def test_runs_without_a_commit_are_not_taken_for_one_commit():
    found = stats(history_of("pf", [None, None]), ("c", "t"))
    assert found.commits == ()
    assert not found.flaky(1.0, 1)


def test_skips_on_a_commit_do_not_count_as_passing_there():
    found = stats(history_of("sf", ["a", "a"]), ("c", "t"))
    assert not found.flaky(1.0, 1)


def test_a_retry_makes_a_test_flaky_and_counts_as_a_pass():
    found = stats(history_of("pppr"), ("c", "t"))
    assert (found.passed, found.failed, found.flips, found.retried) == (4, 0, 0, 1)
    assert found.flaky(1.0, 100)


def test_the_flip_rate_counts_only_with_enough_results():
    found = stats(history_of("p-psf"), ("c", "t"))  # 3 results: pass, pass, fail
    assert found.rate == 0.5
    assert found.flaky(0.2, 3)
    assert not found.flaky(0.2, 4)


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        (
            "pytest.xml",
            {
                ("tests.test_calc", "test_add"): "p",
                ("tests.test_calc", "test_divide"): "f",
                ("tests.test_calc", "test_overflow"): "s",
                ("tests.test_db", "test_query"): "e",
                ("tests.test_net.TestClient", "test_fetch[https://example.com|200]"): "p",
                ("tests.test_net.TestClient", "test_retry"): "s",
            },
        ),
        (
            "jest.xml",
            {
                ("Calculator adds two numbers", "Calculator adds two numbers"): "p",
                ("Calculator divides by zero", "Calculator divides by zero"): "f",
                ("Calculator rounds to cents", "Calculator rounds to cents"): "s",
                ("api client retries on 503", "api client retries on 503"): "p",
            },
        ),
        (
            "junit5.xml",  # a bare <testsuite>; a flakyFailure, then a pass on a rerun
            {
                ("com.example.CalculatorTest", "addsNumbers()"): "p",
                ("com.example.CalculatorTest", "dividesNumbers()"): "f",
                ("com.example.CalculatorTest", "readsConfig()"): "e",
                ("com.example.CalculatorTest", "addsMany(int, int)[1]"): "p",
                ("com.example.CalculatorTest", "usesGpu()"): "s",
                ("com.example.CalculatorTest", "timesOutSometimes()"): "r",
            },
        ),
        (
            "gradle.xml",  # test-retry writes each attempt as a <testcase>
            {
                ("com.example.NetworkTest", "fetchesProfile()"): "r",
                ("com.example.NetworkTest", "parsesHeaders()"): "p",
                ("com.example.NetworkTest", "retriesOnReset()"): "f",
            },
        ),
        (
            "go.xml",
            {
                ("example.com/calc", "TestAdd"): "p",
                ("example.com/calc", "TestAdd/negative_numbers"): "p",
                ("example.com/calc", "TestDivide"): "f",
                ("example.com/calc", "TestSlow"): "s",
                ("example.com/calc/server", "TestServe"): "p",
            },
        ),
        (
            "nested.xml",  # without classname, the innermost suite's name is used
            {
                ("Tests.CalculatorTest", "testSubtract"): "p",
                ("Tests.CalculatorTest", "testAdd with data set #0"): "p",
                ("Tests.CalculatorTest", "testAdd with data set #1"): "f",
                ("smoke", "starts"): "p",
            },
        ),
    ],
)
def test_reads_the_reports_of_several_test_runners(fixture, expected):
    assert cli.parse(FIXTURES / fixture) == expected


def test_a_test_reported_twice_in_a_run_keeps_its_worst_outcome(tmp_path):
    first = junit(tmp_path / "a.xml", {"c::t1": "pass", "c::t2": "skip", "c::t3": "fail"})
    second = junit(tmp_path / "b.xml", {"c::t1": "fail", "c::t2": "pass", "c::t3": "error"})
    assert cli.results([str(first), str(second)]) == {
        ("c", "t1"): "f",
        ("c", "t2"): "p",
        ("c", "t3"): "e",
    }


def test_a_failure_and_a_pass_in_one_testsuite_is_a_retry(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text(
        '<testsuites><testsuite name="one">'
        '<testcase classname="c" name="retried"><failure/></testcase>'
        '<testcase classname="c" name="retried"><error/></testcase>'
        '<testcase classname="c" name="retried"/>'
        '<testcase classname="c" name="broken"><failure/></testcase>'
        '<testcase classname="c" name="broken"><failure/></testcase>'
        '<testcase classname="c" name="flaky"><flakyError/></testcase>'
        '<testcase classname="c" name="rerun"><failure/><rerunFailure/></testcase>'
        '<testcase classname="c" name="same"/>'
        '</testsuite><testsuite name="two">'
        '<testcase classname="c" name="same"><failure/></testcase>'
        "</testsuite></testsuites>"
    )
    assert cli.parse(report) == {
        ("c", "retried"): "r",
        ("c", "broken"): "f",
        ("c", "flaky"): "r",
        ("c", "rerun"): "f",
        ("c", "same"): "f",  # different tests of one name in two suites: the worst wins
    }


def test_a_testcase_with_several_outcomes_takes_the_worst(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text(
        '<testsuite name="s"><testcase classname="c" name="t"><skipped/><failure/></testcase>'
        '<testcase classname="c" name="u"><failure/><error/></testcase></testsuite>'
    )
    assert cli.parse(report) == {("c", "t"): "f", ("c", "u"): "e"}


def test_testcases_directly_in_testsuites_are_read(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text(
        '<testsuites name="all"><testcase classname="c" name="t"><failure/></testcase>'
        '<testcase name="u"/><properties><testcase name="ignored"/></properties></testsuites>'
    )
    assert cli.parse(report) == {("c", "t"): "f", ("", "u"): "p"}


def test_record_appends_each_run_to_the_history(run):
    run("1", {"a::pass": "pass", "a::fail": "fail"}, commit="c1")
    history = run("2", {"a::pass": "pass", "a::fail": "error", "b::new": "skip"}, commit="c2")
    assert json.loads(history.read_text()) == {
        "flakeledger": 1,
        "runs": [{"id": "1", "commit": "c1"}, {"id": "2", "commit": "c2"}],
        "tests": {"a": {"fail": "fe", "pass": "pp"}, "b": {"new": "-s"}},
    }


def test_the_history_keeps_only_the_latest_runs(run):
    run("1", {"a::old": "pass", "a::kept": "fail"})
    run("2", {"a::old": "fail", "a::kept": "pass"})
    run("3", {"a::kept": "pass"}, keep=3)
    run("4", {"a::kept": "fail"}, keep=3)
    history = run("5", {"a::kept": "pass", "a::new": "pass"}, keep=3)
    data = json.loads(history.read_text())
    assert [run["id"] for run in data["runs"]] == ["3", "4", "5"]
    assert data["tests"] == {"a": {"kept": "pfp", "new": "--p"}}


def test_record_refuses_a_run_that_is_already_in_the_history(run, capsys, tmp_path):
    history = run("1", {"a::t": "pass"})
    before = history.read_bytes()
    code, _, err = flakeledger(
        capsys, "record", "--history", history, "--run", "1", FIXTURES / "go.xml"
    )
    assert (code, err) == (2, f"flakeledger: run 1 is already in {history}\n")
    assert history.read_bytes() == before


def test_a_failure_that_passed_and_failed_before_is_known_flaky(run, capsys, tmp_path):
    for i, outcome in enumerate(["pass", "fail", "pass", "fail"]):
        history = run(str(i), {"a::flaky": outcome, "a::stable": "pass"})
    current = junit(tmp_path / "current.xml", {"a::flaky": "fail", "a::stable": "fail"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, "--min-runs", 4, current)
    assert code == 1
    assert out == (
        "flakeledger: 4 runs in the history, 1 flaky test (flip rate above 0.2 in 4 or more "
        "results, or passed and failed on one commit):\n"
        "  a::flaky  flip rate 1.00: 3 flips in 4 runs\n"
        "\n"
        "This run: 2 failures, 1 new:\n"
        "  new          a::stable  4 passed, 0 failed in the history\n"
        "  known flaky  a::flaky   flip rate 1.00: 3 flips in 4 runs\n"
        "\n"
        "1 new failure: not known to be flaky.\n"
    )


def test_a_run_whose_failures_are_all_known_flaky_exits_zero(run, capsys, tmp_path):
    for i, outcome in enumerate(["pass", "fail", "pass"]):
        history = run(str(i), {"a::flaky": outcome})
    current = junit(tmp_path / "current.xml", {"a::flaky": "fail", "a::other": "pass"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, "--min-runs", 3, current)
    assert code == 0
    assert out.endswith("\nNo new failures: every failure is a known flaky test.\n")


def test_by_default_a_short_history_does_not_make_a_real_break_look_flaky(run, capsys, tmp_path):
    for i, outcome in enumerate(["pass", "pass", "fail"]):
        history = run(str(i), {"a::broken": outcome})
    current = junit(tmp_path / "current.xml", {"a::broken": "fail"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, current)
    assert code == 1
    assert "  new          a::broken  2 passed, 1 failed in the history\n" in out
    assert flakeledger(capsys, "report", "--history", history, "--min-runs", 3, current)[0] == 0


def test_a_test_that_passed_on_a_retry_is_not_a_failure(run, capsys, tmp_path):
    history = run("1", {"a::t": "pass", "a::u": "pass"}, commit="c1")
    code, out, _ = flakeledger(
        capsys, "report", "--history", history, FIXTURES / "gradle.xml", FIXTURES / "go.xml"
    )
    assert code == 1
    assert out.splitlines()[2:6] == [
        "This run: 2 failures, 2 new, 1 retried:",
        "  new          com.example.NetworkTest::retriesOnReset()  not in the history",
        "  new          example.com/calc::TestDivide               not in the history",
        "  retried      com.example.NetworkTest::fetchesProfile()  not in the history",
    ]
    retried = tmp_path / "retried.xml"
    retried.write_text(
        '<testsuite><testcase classname="a" name="u"><failure/></testcase>'
        '<testcase classname="a" name="u"/></testsuite>'
    )
    code, out, _ = flakeledger(capsys, "report", "--history", history, retried)
    assert code == 0
    assert out.endswith("\nNo failures in this run: every test that failed passed on a retry.\n")
    code, out, _ = flakeledger(capsys, "report", "--history", history, "--json", retried)
    assert json.loads(out)["current"]["retried"][0]["name"] == "u"


def test_a_retry_in_the_history_makes_a_test_known_flaky(run, capsys, tmp_path):
    history = run("1", {"a::t": "pass"}, commit="c1")
    retried = tmp_path / "retried.xml"
    retried.write_text(
        '<testsuite><testcase classname="a" name="t"><failure/></testcase>'
        '<testcase classname="a" name="t"/></testsuite>'
    )
    code, _, err = flakeledger(
        capsys, "record", "--history", history, "--run", "2", "--commit", "c2", retried
    )
    assert code == 0, err
    assert json.loads(history.read_text())["tests"] == {"a": {"t": "pr"}}
    current = junit(tmp_path / "current.xml", {"a::t": "fail"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, current)
    assert code == 0
    assert (
        "  known flaky  a::t  flip rate 0.00: 0 flips in 2 runs; passed on a retry in 1 run\n"
        in out
    )


def test_a_run_without_failures_exits_zero(run, capsys, tmp_path):
    history = run("1", {"a::t": "fail"})
    current = junit(tmp_path / "current.xml", {"a::t": "pass", "a::u": "skip"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, current)
    assert code == 0
    assert out.endswith("\nThis run: 0 failures, 0 new.\n\nNo failures in this run.\n")


def test_a_failure_of_a_test_not_in_the_history_is_new(capsys, tmp_path):
    current = junit(tmp_path / "current.xml", {"a::t": "error"})
    code, out, _ = flakeledger(capsys, "report", "--history", tmp_path / "none.json", current)
    assert code == 1
    assert "  new          a::t  not in the history\n" in out


def test_a_classname_that_repeats_the_name_is_shown_once(capsys, tmp_path):
    code, out, _ = flakeledger(
        capsys, "report", "--history", tmp_path / "h.json", FIXTURES / "jest.xml"
    )
    assert code == 1
    assert "  new          Calculator divides by zero  not in the history\n" in out


def test_report_without_reports_only_lists_flaky_tests(run, capsys):
    run("1", {"a::t": "pass"}, commit="abc")
    history = run("2", {"a::t": "fail"}, commit="abc")
    code, out, _ = flakeledger(capsys, "report", "--history", history, "--threshold", "1")
    assert code == 0
    assert out == (
        "flakeledger: 2 runs in the history, 1 flaky test (flip rate above 1 in 20 or more "
        "results, or passed and failed on one commit):\n"
        "  a::t  flip rate 1.00: 1 flip in 2 runs; passed and failed on abc\n"
    )


def test_flaky_tests_are_listed_with_the_highest_flip_rate_first(run, capsys):
    low, high, words = "ppffp", "pfpfp", {"p": "pass", "f": "fail"}
    for i in range(5):
        history = run(str(i), {"a::a_low": words[low[i]], "a::z_high": words[high[i]]})
    args = ("--threshold", "0.3", "--min-runs", 5)
    code, out, _ = flakeledger(capsys, "report", "--history", history, *args)
    assert code == 0
    assert out.splitlines()[1:] == [
        "  a::z_high  flip rate 1.00: 4 flips in 5 runs",
        "  a::a_low   flip rate 0.50: 2 flips in 5 runs",
    ]


def test_a_failure_on_a_commit_where_the_test_passed_before_is_known_flaky(run, capsys, tmp_path):
    history = run("1", {"a::t": "pass"}, commit="abc123")
    current = junit(tmp_path / "current.xml", {"a::t": "fail"})
    args = ("report", "--history", history, current)
    assert flakeledger(capsys, *args)[0] == 1
    assert flakeledger(capsys, *args, "--commit", "other")[0] == 1
    code, out, _ = flakeledger(capsys, *args, "--commit", "abc123")
    assert code == 0
    assert "  known flaky  a::t  passed on this commit in an earlier run\n" in out


def test_json_output(run, capsys, tmp_path):
    run("1", {"a::flaky": "pass"}, commit="c1")
    history = run("2", {"a::flaky": "fail", "a::broken": "fail"}, commit="c1")
    current = junit(tmp_path / "current.xml", {"a::flaky": "fail", "a::broken": "error"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, "--json", current)
    assert code == 1
    flaky = {
        "classname": "a",
        "name": "flaky",
        "passed": 1,
        "failed": 1,
        "flips": 1,
        "flip_rate": 1.0,
        "passed_and_failed_on": ["c1"],
        "retried_runs": 0,
    }
    assert json.loads(out) == {
        "runs": 2,
        "threshold": 0.2,
        "min_runs": 20,
        "flaky": [flaky],
        "current": {
            "failures": [
                {
                    "classname": "a",
                    "name": "broken",
                    "passed": 0,
                    "failed": 1,
                    "flips": 0,
                    "flip_rate": None,
                    "passed_and_failed_on": [],
                    "retried_runs": 0,
                    "outcome": "error",
                    "new": True,
                    "flaky": False,
                    "passed_on_this_commit": False,
                },
                flaky
                | {
                    "outcome": "failure",
                    "new": False,
                    "flaky": True,
                    "passed_on_this_commit": False,
                },
            ],
            "new": 1,
            "retried": [],
        },
    }


def test_markdown_shows_names_and_commits_as_code(run, capsys, tmp_path):
    names = {
        "pipe": "a|b",
        "code": "`whoami`",
        "html": "<img src=x onerror=alert(1)>",
        "link": "[click](https://example.com)",
        "mention": "@octocat fixes #1",
        "newline": "x\ny",
    }
    run("1", {("c", name): "pass" for name in names.values()}, commit="@team #7")
    history = run("2", {("c", name): "fail" for name in names.values()}, commit="@team #7")
    current = junit(tmp_path / "current.xml", {("c", names["pipe"]): "fail", ("new", "x"): "fail"})
    code, out, _ = flakeledger(capsys, "report", "--history", history, "--markdown", current)
    assert code == 1
    why = "flip rate 1.00: 1 flip in 2 runs; passed and failed on ` @team #7 `"
    assert out == "\n".join(
        [
            "### flakeledger",
            "",
            "1 new failure: not known to be flaky.",
            "",
            (
                "2 runs in the history, 6 flaky tests (flip rate above 0.2 in 20 or more results, "
                "or passed and failed on one commit)."
            ),
            "",
            "| Failure in this run | Verdict | History |",
            "| --- | --- | --- |",
            "| ` new::x ` | new | not in the history |",
            rf"| ` c::a\|b ` | known flaky | {why} |",
            "",
            "<details><summary>6 flaky tests</summary>",
            "",
            "| Flaky test | Why |",
            "| --- | --- |",
            f"| ` c::<img src=x onerror=alert(1)> ` | {why} |",
            f"| ` c::@octocat fixes #1 ` | {why} |",
            f"| ` c::[click](https://example.com) ` | {why} |",
            f"| `` c::`whoami` `` | {why} |",
            rf"| ` c::a\|b ` | {why} |",
            rf"| ` c::x\ny ` | {why} |",
            "",
            "</details>",
            "",
        ]
    )


def test_code_spans_hold_any_name():
    assert cli.code("a|b") == r"` a\|b `"
    assert cli.code("``x`") == "``` ``x` ```"
    assert cli.code("x" * 300) == "` " + "x" * cli.MAX_NAME + "… `"


def test_markdown_shortens_long_tables():
    rows = [[f"t{i}"] for i in range(cli.MAX_ROWS + 5)]
    lines = cli.table(["Test"], rows)
    assert lines[-4:] == [f"| t{cli.MAX_ROWS - 1} |", "", "5 more not shown.", ""]


def commands(out):
    """The workflow commands a GitHub runner would act on in `out`: a line that starts with
    `::name`, after spaces, or that holds `##[name` anywhere, unless commands are stopped."""
    found, token = [], ""
    for line in out.splitlines():
        line = line.lstrip()
        if token:
            token = "" if line == f"::{token}::" else token
        elif line.startswith("::stop-commands::"):
            token = line.removeprefix("::stop-commands::")
        elif line.startswith("::"):
            found.append(re.split(r"[ :]", line[2:], maxsplit=1)[0])
        elif "##[" in line:
            found.append(re.split(r"[ \]]", line.split("##[", 1)[1], maxsplit=1)[0])
    return found


def test_github_mode_writes_the_summary_and_outputs(run, capsys, tmp_path, monkeypatch):
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    summary.write_text("Earlier step\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    for i, outcome in enumerate(["pass", "fail", "pass"]):
        history = run(str(i), {"a::flaky": outcome})
    hostile = "::error title=x::pwned\n::add-mask::secret ##[warning]y"
    current = junit(tmp_path / "current.xml", {"a::flaky": "fail", ("a", hostile): "fail"})
    args = ("--min-runs", 3, "--history", history, current)
    code, out, _ = flakeledger(capsys, "report", "--github", *args)
    assert code == 1
    assert commands(out) == ["error"]
    assert out.endswith("::error title=flakeledger::1 new failure: not known to be flaky.\n")
    assert output.read_text() == "new-failures=1\nknown-flaky=1\nflaky=1\n"
    text = summary.read_text()
    assert text.startswith("Earlier step\n\n### flakeledger\n")
    assert r"| ` a::::error title=x::pwned\n::add-mask::secret ##[warning]y ` | new |" in text


def test_github_mode_stops_workflow_commands_in_errors_and_record(run, capsys, tmp_path):
    report = tmp_path / "::error::x.xml"
    report.write_text("not xml")
    code, _, err = flakeledger(
        capsys, "record", "--github", "--history", tmp_path / "h.json", "--run", "1", report
    )
    assert code == 2
    assert commands(err) == []
    junit(report, {"a::t": "pass"})
    code, out, _ = flakeledger(
        capsys,
        "record",
        "--github",
        "--history",
        tmp_path / "h.json",
        "--run",
        "::warning::x",
        report,
    )
    assert code == 0
    assert commands(out) == []


def test_billion_laughs_is_refused_quickly(capsys, tmp_path):
    entities = "".join(f'<!ENTITY lol{i} "{f"&lol{i - 1};" * 10}">' for i in range(1, 10))
    report = tmp_path / "bomb.xml"
    report.write_text(
        f'<?xml version="1.0"?><!DOCTYPE testsuite [<!ENTITY lol0 "lol">{entities}]>'
        '<testsuite><testcase classname="&lol9;" name="t"/></testsuite>'
    )
    code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert (code, err) == (
        2,
        f"flakeledger: {report} has a DOCTYPE declaration, which JUnit reports do not use\n",
    )


@pytest.mark.parametrize(
    "doctype",
    [
        '<!DOCTYPE testsuite [<!ENTITY secret SYSTEM "file://{path}">]>',
        '<!DOCTYPE testsuite [<!ENTITY % remote SYSTEM "file://{path}"> %remote;]>',
        '<!DOCTYPE testsuite SYSTEM "file://{path}">',
    ],
)
def test_external_entities_are_never_read(capsys, tmp_path, doctype):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET")
    report = tmp_path / "xxe.xml"
    report.write_text(
        doctype.format(path=secret)
        + '<testsuite><testcase classname="&secret;" name="t"/></testsuite>'
    )
    history = tmp_path / "h.json"
    code, out, err = flakeledger(capsys, "record", "--history", history, "--run", "1", report)
    assert code == 2
    assert "DOCTYPE" in err
    assert "TOP-SECRET" not in out + err
    assert not history.exists()


def test_reports_above_the_size_limit_are_refused(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "MAX_BYTES", 200)
    report = junit(tmp_path / "r.xml", {"a::t": "pass"})
    report.write_text(report.read_text().ljust(200))
    assert cli.parse(report) == {("a", "t"): "p"}
    report.write_text(report.read_text() + " ")
    code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert (code, err) == (2, f"flakeledger: {report} is larger than 0 MiB\n")


def test_a_huge_report_is_refused_without_reading_all_of_it(capsys, tmp_path):
    report = tmp_path / "huge.xml"
    with report.open("wb") as file:
        file.truncate(cli.MAX_BYTES * 16)  # sparse: takes no disk space
    code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert (code, err) == (2, f"flakeledger: {report} is larger than 64 MiB\n")


def test_reports_nested_too_deep_are_refused(capsys, tmp_path):
    report = tmp_path / "deep.xml"
    inner = cli.MAX_DEPTH - 2  # below <testsuite> and <testcase>
    case = '<testcase classname="c" name="t">' + "<x>" * inner + "</x>" * inner + "</testcase>"
    report.write_text(f"<testsuite>{case}</testsuite>")
    assert cli.parse(report) == {("c", "t"): "p"}
    report.write_text(f"<testsuite><x>{case}</x></testsuite>")
    code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert (code, err) == (2, f"flakeledger: {report} nests elements more than 1000 deep\n")


@pytest.mark.parametrize("encoding", ["utf-7", "rot13", "no-such-encoding"])
def test_a_report_in_an_encoding_the_parser_cannot_use_exits_two(capsys, tmp_path, encoding):
    report = tmp_path / "r.xml"
    report.write_text(f'<?xml version="1.0" encoding="{encoding}"?><testsuite/>')
    code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert code == 2
    assert err.startswith(f"flakeledger: {report} has an encoding that cannot be read: ")
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "is not well-formed XML: no element found: line 1, column 0"),
        ("not xml", "is not well-formed XML: syntax error: line 1, column 0"),
        ("<testsuite><testcase", "is not well-formed XML: unclosed token: line 1, column 11"),
        ("<html><body/></html>", "is not a JUnit report: it starts with <html>"),
        ('<testsuite><testcase classname="c"/></testsuite>', "has a <testcase> without a name"),
        ("<testsuite>&undefined;</testsuite>", "is not well-formed XML: undefined entity"),
    ],
)
def test_malformed_reports_exit_two(capsys, tmp_path, content, message):
    report = tmp_path / "r.xml"
    report.write_text(content)
    code, out, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert code == 2
    assert out == ""
    assert err.startswith(f"flakeledger: {report} {message}")


def test_symlinks_directories_and_fifos_are_not_read(capsys, tmp_path):
    target = junit(tmp_path / "real.xml", {"a::t": "fail"})
    (tmp_path / "link.xml").symlink_to(target)
    (tmp_path / "folder.xml").mkdir()
    os.mkfifo(tmp_path / "fifo.xml")
    for name, reason in [
        ("link.xml", "is a symbolic link"),
        ("folder.xml", "is not a regular file"),
        ("fifo.xml", "is not a regular file"),
        ("missing.xml", "cannot be read: No such file or directory"),
    ]:
        path = tmp_path / name
        code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", path)
        assert (code, err) == (2, f"flakeledger: {path} {reason}\n")


def test_glob_patterns_match_without_following_symlinks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for path in ["reports/a.xml", "reports/unit/b.xml", "reports/unit/deep/c.xml", "other/d.xml"]:
        junit(tmp_path / path, {"a::t": "pass"})
    (tmp_path / "reports" / "unit" / "notes.txt").write_text("")
    (tmp_path / "reports" / "linked").symlink_to(tmp_path / "other")
    (tmp_path / "reports" / "link.xml").symlink_to(tmp_path / "other" / "d.xml")
    assert cli.expand(["reports/**/*.xml"]) == [
        Path("reports/a.xml"),
        Path("reports/unit/b.xml"),
        Path("reports/unit/deep/c.xml"),
    ]
    assert cli.expand(["reports/*.xml", "reports/a.xml"]) == [Path("reports/a.xml")]
    assert cli.expand([str(tmp_path / "reports" / "*" / "b.xml")]) == [
        tmp_path / "reports" / "unit" / "b.xml"
    ]


def test_a_file_whose_name_looks_like_a_pattern_is_read_as_it_is(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    junit(tmp_path / "test[1].xml", {"a::t": "pass"})
    assert cli.expand(["test[1].xml"]) == [Path("test[1].xml")]


def test_a_pattern_that_matches_nothing_exits_two(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, _, err = flakeledger(
        capsys, "record", "--history", "h.json", "--run", "1", "reports/**/*.xml"
    )
    assert (code, err) == (2, "flakeledger: no file matches reports/**/*.xml\n")
    assert not (tmp_path / "h.json").exists()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{", "is not a flakeledger history: Expecting property name enclosed in double quotes"),
        ("[" * 1_000_000 + "]" * 1_000_000, "is not a flakeledger history: "),  # RecursionError
        (b"\xff\xfe\x00", "is not a flakeledger history: "),
        ("[]", "is not a flakeledger history that this version can read"),
        ('{"flakeledger": 2, "runs": [], "tests": {}}', "is not a flakeledger history that"),
        ('{"flakeledger": 1, "runs": {}, "tests": {}}', "is not a flakeledger history that"),
        (
            '{"flakeledger": 1, "runs": [{"id": 1}], "tests": {}}',
            "is not a flakeledger history that",
        ),
        ('{"flakeledger": 1, "runs": [{"id": "1", "commit": 2}], "tests": {}}', "is not a"),
        ('{"flakeledger": 1, "runs": [{"id": "1"}], "tests": {"c": "p"}}', "is not a"),
        ('{"flakeledger": 1, "runs": [{"id": "1"}], "tests": {"c": {"t": "pp"}}}', "is not a"),
        ('{"flakeledger": 1, "runs": [{"id": "1"}], "tests": {"c": {"t": "x"}}}', "is not a"),
    ],
)
def test_an_invalid_history_exits_two_and_is_left_alone(capsys, tmp_path, content, message):
    history = tmp_path / "h.json"
    if isinstance(content, bytes):
        history.write_bytes(content)
    else:
        history.write_text(content)
    before = history.read_bytes()
    report = junit(tmp_path / "r.xml", {"a::t": "pass"})
    for command in (["report"], ["record", "--run", "x"]):
        code, _, err = flakeledger(capsys, *command, "--history", history, report)
        assert code == 2
        assert err.startswith(f"flakeledger: {history} {message}")
    assert history.read_bytes() == before


def test_the_history_is_unchanged_when_a_report_is_invalid(run, capsys, tmp_path):
    history = run("1", {"a::t": "pass"})
    before = history.read_bytes()
    good = junit(tmp_path / "good.xml", {"a::t": "pass"})
    bad = tmp_path / "bad.xml"
    bad.write_text("<testsuite>")
    code, _, _ = flakeledger(capsys, "record", "--history", history, "--run", "2", good, bad)
    assert code == 2
    assert history.read_bytes() == before


def test_a_failed_write_leaves_the_old_history_and_no_temporary_file(
    run, capsys, tmp_path, monkeypatch
):
    history = run("1", {"a::t": "pass"})
    before = history.read_bytes()

    def fail(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", fail)
    report = junit(tmp_path / "r.xml", {"a::t": "fail"})
    code, _, err = flakeledger(capsys, "record", "--history", history, "--run", "2", report)
    assert (code, err) == (2, f"flakeledger: cannot write {history}: No space left on device\n")
    assert history.read_bytes() == before
    assert not list(history.parent.glob(".history.json.*"))


def test_a_history_too_large_to_read_again_is_not_written(run, capsys, tmp_path, monkeypatch):
    for i in range(5):
        history = run(str(i), {"a::t": "pass"})
    before = history.read_bytes()
    monkeypatch.setattr(cli, "MAX_BYTES", len(before) + 10)  # still above the report's size
    report = junit(tmp_path / "r.xml", {"a::t": "pass"})
    code, _, err = flakeledger(capsys, "record", "--history", history, "--run", "x", report)
    assert (code, err) == (
        2,
        f"flakeledger: {history} would be larger than 0 MiB; keep fewer runs\n",
    )
    assert history.read_bytes() == before


def test_a_history_that_cannot_be_written_exits_two(capsys, tmp_path):
    (tmp_path / "file").write_text("")
    history = tmp_path / "file" / "h.json"
    report = junit(tmp_path / "r.xml", {"a::t": "pass"})
    code, _, err = flakeledger(capsys, "record", "--history", history, "--run", "1", report)
    assert (code, err) == (2, f"flakeledger: cannot write {history}: File exists\n")


def test_record_creates_missing_folders_and_prints_a_summary(capsys, tmp_path):
    history = tmp_path / "a" / "b" / "history.json"
    code, out, _ = flakeledger(
        capsys, "record", "--history", history, "--run", "7-1", FIXTURES / "pytest.xml"
    )
    assert code == 0
    assert out == (
        f"flakeledger: recorded run 7-1: 6 tests (2 failed, 2 skipped).\n{history} holds 1 run.\n"
    )
    assert json.loads(history.read_text())["runs"] == [{"id": "7-1", "commit": None}]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["record", "--history", "h.json", "--run", "1"], "the following arguments are required"),
        (["record", "--history", "h.json", "--run", "1", "--keep", "0", "r.xml"], "--keep"),
        (["record", "--history", "h.json", "--run", " ", "r.xml"], "--run is empty"),
        (["report", "--history", "h.json", "--threshold", "1.5"], "--threshold"),
        (["report", "--history", "h.json", "--threshold", "nan"], "--threshold"),
        (["report", "--history", "h.json", "--min-runs", "0"], "--min-runs"),
        (["report", "--history", "h.json", "--json", "--markdown"], "not allowed with"),
        (["report"], "--history"),
        ([], "the following arguments are required: COMMAND"),
    ],
)
def test_usage_errors_exit_two(capsys, tmp_path, monkeypatch, args, message):
    monkeypatch.chdir(tmp_path)
    junit(tmp_path / "r.xml", {"a::t": "pass"})
    code, _, err = flakeledger(capsys, *args)
    assert code == 2
    assert message in err


def test_an_unexpected_error_exits_two_not_one(capsys, tmp_path, monkeypatch):
    def broken(*args):
        raise ZeroDivisionError("bug")

    monkeypatch.setattr(cli, "stats", broken)
    report = junit(tmp_path / "r.xml", {"a::t": "fail"})
    code, _, err = flakeledger(capsys, "report", "--history", tmp_path / "h.json", report)
    assert code == 2
    assert "ZeroDivisionError: bug" in err


def test_text_output_pads_names_to_a_limited_width(capsys, tmp_path):
    long = "x" * 1000
    current = junit(tmp_path / "r.xml", {("c", long): "fail", "c::short": "fail"})
    code, out, _ = flakeledger(capsys, "report", "--history", tmp_path / "h.json", current)
    assert code == 1
    short = next(line for line in out.splitlines() if "c::short" in line)
    assert short == "  new          c::short" + " " * (cli.MAX_NAME - 8) + "  not in the history"


def test_names_that_the_output_encoding_cannot_show_are_escaped(tmp_path, monkeypatch):
    report = junit(tmp_path / "r.xml", {"c::测试": "fail"})
    stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(stdout, encoding="ascii"))
    assert main(["report", "--history", str(tmp_path / "h.json"), str(report)]) == 1
    sys.stdout.flush()
    assert b"  new          c::\\u6d4b\\u8bd5  not in the history\n" in stdout.getvalue()


def test_the_action_can_run_the_script_without_installing_it():
    result = subprocess.run(
        [sys.executable, "-I", str(CLI), "--help"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert result.stdout.startswith("usage: flakeledger")
