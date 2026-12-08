"""The composite action's own scripts, run with bash as a GitHub runner would run them."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
ACTION = (ROOT / "action.yml").read_text()
WORKFLOWS = {path.name: path.read_text() for path in (ROOT / ".github" / "workflows").glob("*.yml")}
FILES = {"action.yml": ACTION} | WORKFLOWS


def scripts(text):
    """The `run:` scripts in a workflow or action file, by step id (or line number)."""
    found, lines, step = {}, text.splitlines(), ""
    for number, line in enumerate(lines):
        if re.match(r"\s*- ", line):
            step = str(number)
        if match := re.match(r"\s*-? ?id: (\S+)$", line):
            step = match[1]
        if match := re.match(r"(\s*)run: \|$", line):
            indent = len(match[1]) + 2
            body = []
            for next_line in lines[number + 1 :]:
                if next_line.strip() and not next_line.startswith(" " * indent):
                    break
                body.append(next_line[indent:])
            found[step] = "\n".join(body).strip() + "\n"
        elif match := re.match(r"\s*(?:- )?run: (.+)$", line):
            found[step] = match[1] + "\n"
    return found


@pytest.mark.parametrize("text", FILES.values(), ids=FILES.keys())
def test_scripts_never_contain_expressions(text):
    """Inputs and event data reach scripts as environment variables: an expression in a script
    would paste its value into the code, and a crafted value could run commands."""
    found = scripts(text)
    assert found
    assert [step for step, script in found.items() if "${{" in script] == []


@pytest.mark.parametrize("text", FILES.values(), ids=FILES.keys())
def test_actions_are_pinned_to_a_full_commit_with_its_version(text):
    uses = re.findall(r"uses: (\S+)(.*)", text)
    assert uses
    for action, comment in uses:
        if action.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", action), action
        assert re.fullmatch(r" # v\d+\.\d+\.\d+", comment), action


def bash(script, env, cwd):
    """Run `script` as the runner does (`bash --noprofile --norc -eo pipefail`)."""
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def outputs(path):
    return (
        dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}
    )


@pytest.fixture
def runner(tmp_path):
    """A GitHub runner's environment for the action's steps, without any real GitHub."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    (tmp_path / "work").mkdir()
    return {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(tmp_path),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_ACTION_PATH": str(ROOT),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "RUNNER_TOOL_CACHE": str(tmp_path / "toolcache"),
        "FLAKELEDGER_HISTORY": str(tmp_path / "temp" / "flakeledger" / "history.json"),
    }


def test_setup_finds_python_and_derives_the_cache_key_from_the_name(runner, tmp_path):
    history = Path(runner["FLAKELEDGER_HISTORY"])
    history.parent.mkdir(parents=True)
    history.write_text("left by an earlier use of the action")
    name = "CI-tests, linux"
    result = bash(scripts(ACTION)["python"], runner | {"FLAKELEDGER_NAME": name}, tmp_path)
    assert result.returncode == 0, result.stderr
    found = outputs(tmp_path / "output")
    assert os.path.samefile(found["path"], sys.executable)
    assert found["key"] == "flakeledger-" + hashlib.sha256(name.encode()).hexdigest()[:16]
    assert not history.exists()


def test_setup_keys_are_never_a_prefix_of_another_name(runner, tmp_path):
    keys = []
    for name in ("tests-ubuntu-24.04", "tests-ubuntu-24.04-arm"):
        (tmp_path / "output").unlink(missing_ok=True)
        bash(scripts(ACTION)["python"], runner | {"FLAKELEDGER_NAME": name}, tmp_path)
        keys.append(outputs(tmp_path / "output")["key"] + "-")
    assert not keys[1].startswith(keys[0])


def test_setup_refuses_pull_request_target(runner, tmp_path):
    env = runner | {"GITHUB_EVENT_NAME": "pull_request_target", "FLAKELEDGER_NAME": "x"}
    result = bash(scripts(ACTION)["python"], env, tmp_path)
    assert result.returncode == 2
    assert "refusing to run on pull_request_target" in result.stdout
    assert outputs(tmp_path / "output") == {}


def junit(path, cases):
    body = "".join(
        f'<testcase classname="c" name="{name}">{"<failure/>" if outcome == "fail" else ""}'
        "</testcase>"
        for name, outcome in cases.items()
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<testsuite>{body}</testsuite>")


def step(runner, tmp_path, files, attempt, restored=True, keep="50", min_runs="3"):
    """Run the action's main step for one run, and return its exit code, outputs and summary.
    The cache found the history if there is one, and restored it if `restored`."""
    for name in ("output", "summary.md"):
        (tmp_path / name).unlink(missing_ok=True)
    found = (
        "flakeledger-0123456789abcdef-99-1" if Path(runner["FLAKELEDGER_HISTORY"]).exists() else ""
    )
    env = runner | {
        "FLAKELEDGER_SAVED": "false",
        "FLAKELEDGER_FOUND": found,
        "FLAKELEDGER_RESTORED": found if restored else "",
        "FLAKELEDGER_PYTHON": sys.executable,
        "FLAKELEDGER_FILES": files,
        "FLAKELEDGER_KEEP": keep,
        "FLAKELEDGER_THRESHOLD": "0.2",
        "FLAKELEDGER_MIN_RUNS": min_runs,
        "FLAKELEDGER_COMMIT": f"commit{attempt}",
        "FLAKELEDGER_RUN": f"100-{attempt}",
    }
    result = bash(scripts(ACTION)["run"], env, tmp_path / "work")
    summary = tmp_path / "summary.md"
    return result, outputs(tmp_path / "output"), summary.read_text() if summary.exists() else ""


def test_each_run_is_reported_on_before_it_is_recorded(runner, tmp_path):
    reports = tmp_path / "work" / "test results"
    for attempt in range(1, 4):
        junit(reports / "unit.xml", {"t": "pass", "u": "pass"})
        result, found, _ = step(runner, tmp_path, "\n  test results/*.xml\n\n", attempt)
        assert result.returncode == 0, result.stderr
        assert found["status"] == "0"
    # A test that breaks now has not flipped before: recorded first, its own failure would give
    # it a flip rate of 1 in 3 and make it look flaky.
    junit(reports / "unit.xml", {"t": "fail", "u": "pass"})
    result, found, summary = step(runner, tmp_path, "test results/*.xml", 4)
    assert result.returncode == 0, result.stderr
    assert found == {
        "new-failures": "1",
        "known-flaky": "0",
        "flaky": "0",
        "recorded": "true",
        "status": "1",
    }
    assert "| ` c::t ` | new | 3 passed, 0 failed in the history |" in summary
    history = json.loads(Path(runner["FLAKELEDGER_HISTORY"]).read_text())
    assert [run["id"] for run in history["runs"]] == ["100-1", "100-2", "100-3", "100-4"]
    assert history["tests"]["c"] == {"t": "pppf", "u": "pppp"}


def test_min_runs_reaches_the_report(runner, tmp_path):
    for attempt, outcome in enumerate(["pass", "fail", "pass"], start=1):
        junit(tmp_path / "work" / "junit.xml", {"t": outcome})
        step(runner, tmp_path, "junit.xml", attempt)
    junit(tmp_path / "work" / "junit.xml", {"t": "fail"})
    result, found, _ = step(runner, tmp_path, "junit.xml", 4)  # min-runs 3: the flip rate counts
    assert result.returncode == 0, result.stderr
    assert (found["status"], found["known-flaky"], found["new-failures"]) == ("0", "1", "0")
    result, found, _ = step(runner, tmp_path, "junit.xml", 5, min_runs="20")
    assert (found["status"], found["known-flaky"], found["new-failures"]) == ("1", "0", "1")


@pytest.mark.parametrize(("keep", "min_runs", "status"), [("2", "3", 2), ("3", "3", 0)])
def test_keep_below_min_runs_is_refused(runner, tmp_path, keep, min_runs, status):
    junit(tmp_path / "work" / "junit.xml", {"t": "pass"})
    result, _, _ = step(runner, tmp_path, "junit.xml", 1, keep=keep, min_runs=min_runs)
    assert result.returncode == status
    refused = "keep (2) is below min-runs (3), so the history could never hold enough results"
    assert (refused in result.stdout) == (status == 2)


def test_an_invalid_report_is_not_recorded(runner, tmp_path):
    junit(tmp_path / "work" / "good.xml", {"t": "pass"})
    step(runner, tmp_path, "good.xml", 1)
    history = Path(runner["FLAKELEDGER_HISTORY"])
    before = history.read_bytes()
    (tmp_path / "work" / "bad.xml").write_text("<testsuite>")
    result, found, _ = step(runner, tmp_path, "good.xml\nbad.xml", 2)
    assert result.returncode == 0, result.stderr
    assert found == {"status": "2"}
    assert "bad.xml is not well-formed XML" in result.stderr
    assert history.read_bytes() == before


def test_a_history_that_failed_to_restore_is_not_replaced(runner, tmp_path):
    junit(tmp_path / "work" / "junit.xml", {"t": "fail"})
    step(runner, tmp_path, "junit.xml", 1)
    history = Path(runner["FLAKELEDGER_HISTORY"])
    before = history.read_bytes()
    result, found, _ = step(runner, tmp_path, "junit.xml", 2, restored=False)
    assert result.returncode == 2
    assert "the cache has a history for this name, but restoring it failed" in result.stdout
    assert found == {}
    assert history.read_bytes() == before


def test_two_jobs_of_one_run_cannot_share_a_history(runner, tmp_path):
    junit(tmp_path / "work" / "junit.xml", {"t": "pass"})
    env = runner | {"FLAKELEDGER_SAVED": "true", "FLAKELEDGER_FILES": "junit.xml"}
    result = bash(scripts(ACTION)["run"], env, tmp_path / "work")
    assert result.returncode == 2
    assert (
        "another job of this workflow run already saved a history with this name" in result.stdout
    )
    assert outputs(tmp_path / "output") == {}


def test_files_must_name_a_report(runner, tmp_path):
    result, found, _ = step(runner, tmp_path, " \n\n", 1)
    assert result.returncode == 2
    assert "the files input names no JUnit report" in result.stdout
    assert found == {}


def test_the_last_step_exits_with_the_status():
    assert list(scripts(ACTION).values())[-1] == 'exit "$FLAKELEDGER_STATUS"\n'
