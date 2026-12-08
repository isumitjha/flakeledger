"""Keep a history of test results from JUnit XML reports, and tell new failures from flaky ones.

`record` adds one run's outcomes to a JSON history of the last runs. `report` finds the flaky tests
in that history: those that passed and failed on the same commit, and those whose result flips
between passing and failing more often than a threshold. Given the current run's reports, it also
says which of their failures are known to be flaky and which are new.
"""

import argparse
import contextlib
import glob
import io
import itertools
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import traceback
from argparse import Namespace
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TextIO
from xml.etree.ElementTree import ParseError, XMLParser

FORMAT = 1  # of the history file
MAX_BYTES = 64 * 1024 * 1024  # largest JUnit report or history file that is read
MAX_ROWS = 100  # per table in the Markdown report
MAX_NAME = 200  # characters of a test name in the Markdown report, and of padding in the text one
MAX_DEPTH = 1000  # elements nested in a JUnit report
SUITES = ("testsuites", "testsuite")
# One letter per test and run: skipped, passed, failed and then passed on a retry, failed, error.
# A test reported in several test suites of a run keeps the highest rank.
RANK = {"s": 0, "p": 1, "r": 2, "f": 3, "e": 4}
ABSENT = "-"
PASSING = ("p", "r")
FAILING = ("f", "e")
# Elements in a <testcase> that decide its outcome; the first one present wins. Surefire adds a
# flakyFailure or flakyError for each failed attempt of a test that then passed on a rerun.
CHILDREN = (
    ("error", "e"),
    ("failure", "f"),
    ("flakyFailure", "r"),
    ("flakyError", "r"),
    ("skipped", "s"),
)
MAGIC = re.compile(r"[*?[]")

type Key = tuple[str, str]  # (classname, name)


class Failure(Exception):
    """Stops the command with exit status 2."""


def display(text: str) -> str:
    """`text` with control and other non-printable characters escaped, so a test name cannot
    start a new line in the log or send escape sequences."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def code(text: str) -> str:
    """`text` as a Markdown code span, also in a table cell: it cannot add HTML, links or table
    columns, and GitHub turns no @name or #number in it into a mention or an issue link."""
    text = display(text)
    if len(text) > MAX_NAME:
        text = text[:MAX_NAME] + "…"
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    return f"{fence} {text.replace('|', '\\|')} {fence}"  # even in code, "|" ends a table cell


def escape(text: str, prop: bool = False) -> str:
    """Escape a value for a GitHub workflow command (a property, if `prop`)."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


@contextlib.contextmanager
def verbatim(github: bool, file: TextIO) -> Generator[None]:
    """In GitHub mode, stop the runner from reading lines printed in the block to `file` as
    workflow commands: `::cmd::` at the start of a line, or `##[cmd]` anywhere in it, could come
    from a test name or a file name."""
    if not github:
        yield
        return
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", file=file, flush=True)
    try:
        yield
    finally:
        print(f"::{token}::", file=file, flush=True)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def label(key: Key) -> str:
    classname, name = key
    # jest-junit's default classname is the test's full name, as its name is.
    return f"{classname}::{name}" if classname and classname != name else name


def read(path: Path) -> bytes:
    """The bytes of the regular file at `path`, which must not be a symbolic link or larger than
    MAX_BYTES."""
    # O_NONBLOCK: opening a FIFO must not wait for a writer; it is refused below anyway.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        reason = "is a symbolic link" if os.path.islink(path) else f"cannot be read: {exc.strerror}"
        raise Failure(f"{path} {reason}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Failure(f"{path} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise Failure(f"{path} is larger than {MAX_BYTES // 2**20} MiB")
    return data


def add(outcomes: dict[Key, str], key: Key, outcome: str) -> None:
    """Note `outcome` for `key`. A test reported more than once in a run keeps its worst outcome:
    error, then failure, pass and skip."""
    outcomes[key] = max(outcomes.get(key, outcome), outcome, key=RANK.__getitem__)


class Cases:
    """An ElementTree parser target that keeps the outcome of each <testcase> in a JUnit report as
    the parser reads it, without building a tree."""

    def __init__(self) -> None:
        # (tag, name and number of the innermost testsuite) per open element
        self.open: list[tuple[str, str, int]] = []
        self.suites = 0
        self.case: Key | None = None
        self.depth = 0  # of the open testcase
        self.inside: set[str] = set()  # tags of the elements in it
        self.seen: dict[tuple[int, Key], set[str]] = {}  # outcomes by testsuite and test

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        # Refused before anything it declares is used: XML bombs and external entities both need
        # a DOCTYPE, and JUnit reporters do not write one.
        raise Failure("has a DOCTYPE declaration, which JUnit reports do not use")

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        parent, suite, number = self.open[-1] if self.open else ("", "", 0)
        if len(self.open) == MAX_DEPTH:
            raise Failure(f"nests elements more than {MAX_DEPTH} deep")
        if not self.open and tag not in SUITES:
            raise Failure(f"is not a JUnit report: it starts with <{tag}>")
        if tag == "testsuite" and parent in ("", *SUITES):
            suite = attrib.get("name", suite)
            self.suites += 1
            number = self.suites
        elif tag == "testcase" and parent in SUITES:
            if "name" not in attrib:
                raise Failure("has a <testcase> without a name")
            # Reporters that leave classname out get their test suite's name instead.
            self.case = (attrib.get("classname") or suite, attrib["name"])
            self.depth, self.inside = len(self.open), set()
        elif self.case:
            self.inside.add(tag)
        self.open.append((tag, suite, number))

    def end(self, tag: str) -> None:
        _, _, number = self.open.pop()
        if self.case and len(self.open) == self.depth:
            outcome = next((letter for child, letter in CHILDREN if child in self.inside), "p")
            self.seen.setdefault((number, self.case), set()).add(outcome)
            self.case = None

    def outcomes(self) -> dict[Key, str]:
        """Each test's outcome. A test that failed and passed in one testsuite was retried there,
        as with Gradle's test-retry plugin. Different testsuites can hold different tests of the
        same name, so across them the worst outcome wins."""
        outcomes: dict[Key, str] = {}
        for (_, key), letters in self.seen.items():
            retried = not letters.isdisjoint(PASSING) and not letters.isdisjoint(FAILING)
            add(outcomes, key, "r" if retried else max(letters, key=RANK.__getitem__))
        return outcomes


def parse(path: Path) -> dict[Key, str]:
    data = read(path)
    cases = Cases()
    parser = XMLParser(target=cases)
    try:
        parser.feed(data)
        parser.close()
    except ParseError as exc:
        raise Failure(f"{path} is not well-formed XML: {exc}") from exc
    except (LookupError, ValueError) as exc:  # an encoding that the parser cannot use
        raise Failure(f"{path} has an encoding that cannot be read: {exc}") from exc
    except Failure as exc:
        raise Failure(f"{path} {exc}") from exc
    return cases.outcomes()


def expand(patterns: Iterable[str]) -> list[Path]:
    """The files that `patterns` name. A pattern without `*`, `?` or `[`, or one that exists as it
    is, is a path. Others are glob patterns in which `**` matches any number of folders; below the
    part without wildcards they never enter a symlinked folder or match a symlink."""
    found: dict[Path, None] = {}
    for pattern in patterns:
        if not MAGIC.search(pattern) or os.path.lexists(pattern):
            found[Path(pattern)] = None
            continue
        parts = Path(pattern).parts
        fixed = next(i for i, part in enumerate(parts) if MAGIC.search(part))
        base = Path(*parts[:fixed])
        rest = re.compile(glob.translate(os.path.join(*parts[fixed:]), recursive=True))
        matches = []
        for root, _, names in os.walk(base):  # does not follow symlinked folders
            for name in names:
                path = Path(root, name)
                if rest.fullmatch(os.path.relpath(path, base)) and not path.is_symlink():
                    matches.append(path)
        if not matches:
            raise Failure(f"no file matches {pattern}")
        found.update(dict.fromkeys(sorted(matches)))
    return list(found)


def results(patterns: Iterable[str]) -> dict[Key, str]:
    """The outcome of each test in the JUnit reports that `patterns` name, taken together."""
    outcomes: dict[Key, str] = {}
    for path in expand(patterns):
        for key, outcome in parse(path).items():
            add(outcomes, key, outcome)
    return outcomes


@dataclass
class Run:
    id: str
    commit: str | None


@dataclass
class History:
    runs: list[Run] = field(default_factory=list)  # oldest first
    # One outcome letter per run in `runs`, or ABSENT for a run that did not report the test.
    tests: dict[Key, str] = field(default_factory=dict)


def valid(data: object) -> bool:
    if not isinstance(data, dict) or data.get("flakeledger") != FORMAT:
        return False
    runs, tests = data.get("runs"), data.get("tests")
    if not isinstance(runs, list) or not isinstance(tests, dict):
        return False
    letters = {*RANK, ABSENT}
    return all(
        isinstance(run, dict)
        and isinstance(run.get("id"), str)
        and isinstance(run.get("commit"), str | None)
        for run in runs
    ) and all(
        isinstance(names, dict)
        and all(
            isinstance(outcomes, str) and len(outcomes) == len(runs) and set(outcomes) <= letters
            for outcomes in names.values()
        )
        for names in tests.values()
    )


def load(path: Path) -> History:
    """The history at `path`, or an empty one if there is no file there yet."""
    if not os.path.lexists(path):
        return History()
    data = read(path)
    try:
        history = json.loads(data)
    except (ValueError, RecursionError) as exc:  # a UnicodeDecodeError is a ValueError
        raise Failure(f"{path} is not a flakeledger history: {exc}") from exc
    if not valid(history):
        raise Failure(f"{path} is not a flakeledger history that this version can read")
    return History(
        [Run(run["id"], run.get("commit") or None) for run in history["runs"]],
        {
            (classname, name): outcomes
            for classname, names in history["tests"].items()
            for name, outcomes in names.items()
        },
    )


def save(path: Path, history: History) -> None:
    """Write `history` to `path` atomically: a reader sees the old file or the new one."""
    tests: dict[str, dict[str, str]] = {}
    for (classname, name), outcomes in sorted(history.tests.items()):
        tests.setdefault(classname, {})[name] = outcomes
    runs = [{"id": run.id, "commit": run.commit} for run in history.runs]
    text = json.dumps({"flakeledger": FORMAT, "runs": runs, "tests": tests}, indent=1) + "\n"
    if len(text) > MAX_BYTES:  # it could not be read again
        raise Failure(f"{path} would be larger than {MAX_BYTES // 2**20} MiB; keep fewer runs")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    except OSError as exc:
        raise Failure(f"cannot write {path}: {exc.strerror or exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    except OSError as exc:
        raise Failure(f"cannot write {path}: {exc.strerror or exc}") from exc
    finally:
        with contextlib.suppress(FileNotFoundError):  # it is gone unless writing it failed
            os.unlink(temp)


@dataclass(frozen=True)
class Stats:
    """What the history says about one test."""

    key: Key
    passed: int
    failed: int  # failures and errors
    flips: int  # changes between passing and failing from one recorded result to the next
    commits: tuple[str, ...] = ()  # commits on which it both passed and failed
    retried: int = 0  # runs in which it failed and then passed on a retry

    @property
    def rate(self) -> float | None:
        """Flips per pair of consecutive results, skips and runs without the test left out."""
        pairs = self.passed + self.failed - 1
        return self.flips / pairs if pairs > 0 else None

    def flaky(self, threshold: float, min_runs: int) -> bool:
        if self.commits or self.retried:
            return True
        # With few results, one real break is enough for a high flip rate.
        rate = self.rate
        return rate is not None and self.passed + self.failed >= min_runs and rate > threshold


def stats(history: History, key: Key) -> Stats:
    outcomes = history.tests.get(key, "")
    runs = [
        (outcome in FAILING, run.commit)
        for outcome, run in zip(outcomes, history.runs, strict=False)
        if outcome in (*PASSING, *FAILING)
    ]
    flips = sum(a != b for (a, _), (b, _) in itertools.pairwise(runs))
    seen: dict[str, set[bool]] = {}
    for failed, commit in runs:
        if commit:
            seen.setdefault(commit, set()).add(failed)
    commits = tuple(commit for commit, kinds in seen.items() if len(kinds) == 2)
    failed = sum(failed for failed, _ in runs)
    return Stats(key, len(runs) - failed, failed, flips, commits, outcomes.count("r"))


@dataclass(frozen=True)
class Current:
    """A failure in the run being reported, or a test that passed there only on a retry."""

    key: Key
    outcome: str  # "f", "e" or "r"
    stats: Stats  # of the test in the history
    flaky: bool  # the history shows it is flaky
    passed_here: bool  # it passed on this run's commit in an earlier run

    @property
    def new(self) -> bool:
        return self.outcome in FAILING and not (self.flaky or self.passed_here)

    @property
    def kind(self) -> str:
        return "retried" if self.outcome == "r" else "new" if self.new else "known flaky"


def why(stats: Stats, commit: Callable[[str], str] = str) -> str:
    """Why a flaky test is flaky, with each commit shown by `commit`."""
    reasons = []
    if stats.rate is not None:
        runs = count(stats.passed + stats.failed, "run")
        reasons.append(f"flip rate {stats.rate:.2f}: {count(stats.flips, 'flip')} in {runs}")
    if stats.commits:
        shown = ", ".join(commit(sha[:12]) for sha in stats.commits[:3])
        more = f" and {len(stats.commits) - 3} more" if len(stats.commits) > 3 else ""
        reasons.append(f"passed and failed on {shown}{more}")
    if stats.retried:
        reasons.append(f"passed on a retry in {count(stats.retried, 'run')}")
    return "; ".join(reasons)


def history_note(failure: Current, commit: Callable[[str], str] = str) -> str:
    if failure.flaky:
        return why(failure.stats, commit)
    if failure.passed_here:
        return "passed on this commit in an earlier run"
    if not failure.stats.passed + failure.stats.failed:
        return "not in the history"
    return f"{failure.stats.passed} passed, {failure.stats.failed} failed in the history"


@dataclass(frozen=True)
class Report:
    runs: int  # in the history
    threshold: float
    min_runs: int
    flaky: list[Stats]  # flaky tests in the history, highest flip rate first
    # failures and retried tests of the reported run, if its reports were given
    current: list[Current] | None

    @property
    def new(self) -> int:
        return sum(failure.new for failure in self.current or [])

    @property
    def failures(self) -> int:
        return sum(failure.outcome in FAILING for failure in self.current or [])

    def verdict(self) -> tuple[int, str]:
        """(exit status, summary) for the reported run."""
        if self.current is None:
            return 0, ""
        if self.new:
            return 1, f"{count(self.new, 'new failure')}: not known to be flaky."
        if self.failures:
            return 0, "No new failures: every failure is a known flaky test."
        if self.current:
            return 0, "No failures in this run: every test that failed passed on a retry."
        return 0, "No failures in this run."

    def overview(self) -> str:
        text = f"{count(self.runs, 'run')} in the history, {count(len(self.flaky), 'flaky test')}"
        rate = f"flip rate above {self.threshold:g} in {self.min_runs} or more results"
        rule = f"{rate}, or passed and failed on one commit"
        return f"{text} ({rule})" if self.flaky else text


def table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows[:MAX_ROWS]]
    lines.append("")
    if len(rows) > MAX_ROWS:
        lines += [f"{len(rows) - MAX_ROWS} more not shown.", ""]
    return lines


def width(keys: Iterable[Key]) -> int:
    """The width to pad these tests' names to, so that a long one does not pad every line."""
    return min(max((len(display(label(key))) for key in keys), default=0), MAX_NAME)


def as_text(report: Report) -> str:
    lines = [f"flakeledger: {report.overview()}{':' if report.flaky else '.'}"]
    pad = width(stats.key for stats in report.flaky)
    lines += [f"  {display(label(s.key)):<{pad}}  {why(s)}" for s in report.flaky]
    if report.current is not None:
        retried = len(report.current) - report.failures
        tally = f"{count(report.failures, 'failure')}, {report.new} new"
        tally += f", {retried} retried" if retried else ""
        lines += ["", f"This run: {tally}{':' if report.current else '.'}"]
        pad = width(failure.key for failure in report.current)
        for failure in report.current:
            name = display(label(failure.key))
            lines.append(f"  {failure.kind:<11}  {name:<{pad}}  {history_note(failure)}")
        lines += ["", report.verdict()[1]]
    return "".join(display(line) + "\n" for line in lines)


def as_markdown(report: Report) -> str:
    text = ["### flakeledger", ""]
    # Only test names and commits come from the reports and the history; they are shown as code.
    if summary := report.verdict()[1]:
        text += [summary, ""]
    text += [report.overview() + ".", ""]
    if report.current:
        rows = [[code(label(f.key)), f.kind, history_note(f, code)] for f in report.current]
        text += table(["Failure in this run", "Verdict", "History"], rows)
    if report.flaky:
        text += [f"<details><summary>{count(len(report.flaky), 'flaky test')}</summary>", ""]
        text += table(
            ["Flaky test", "Why"], [[code(label(s.key)), why(s, code)] for s in report.flaky]
        )
        text += ["</details>", ""]
    return "\n".join(text)


def as_json(report: Report) -> str:
    def test(stats: Stats) -> dict[str, object]:
        classname, name = stats.key
        return {
            "classname": classname,
            "name": name,
            "passed": stats.passed,
            "failed": stats.failed,
            "flips": stats.flips,
            "flip_rate": None if stats.rate is None else round(stats.rate, 4),
            "passed_and_failed_on": list(stats.commits),
            "retried_runs": stats.retried,
        }

    data: dict[str, object] = {
        "runs": report.runs,
        "threshold": report.threshold,
        "min_runs": report.min_runs,
        "flaky": [test(stats) for stats in report.flaky],
        "current": None,
    }
    if report.current is not None:
        failures = [
            test(f.stats)
            | {
                "outcome": "error" if f.outcome == "e" else "failure",
                "new": f.new,
                "flaky": f.flaky,
                "passed_on_this_commit": f.passed_here,
            }
            for f in report.current
            if f.outcome in FAILING
        ]
        retried = [test(f.stats) for f in report.current if f.outcome == "r"]
        data["current"] = {"failures": failures, "new": report.new, "retried": retried}
    return json.dumps(data, indent=2) + "\n"


def report(args: Namespace) -> int:
    history = load(args.history)
    flaky = [stats(history, key) for key in history.tests]
    flaky = [s for s in flaky if s.flaky(args.threshold, args.min_runs)]
    flaky.sort(key=lambda s: (-(s.rate or 0), s.key))
    current = None
    if args.files:
        current = []
        for key, outcome in sorted(results(args.files).items()):
            if outcome in (*FAILING, "r"):
                outcomes = zip(history.tests.get(key, ""), history.runs, strict=False)
                passed_here = any(
                    outcome == "p" and run.commit == args.commit for outcome, run in outcomes
                )
                found = stats(history, key)
                flaky_here = found.flaky(args.threshold, args.min_runs)
                current.append(Current(key, outcome, found, flaky_here, passed_here))
        current.sort(key=lambda failure: (not failure.new, failure.outcome == "r", failure.key))
    result = Report(len(history.runs), args.threshold, args.min_runs, flaky, current)
    status, summary = result.verdict()
    render = {"text": as_text, "json": as_json, "markdown": as_markdown}[args.format]
    with verbatim(args.github, sys.stdout):
        sys.stdout.write(render(result))
        sys.stdout.flush()
    if args.github:
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as file:
                file.write("\n" + as_markdown(result))
        if path := os.environ.get("GITHUB_OUTPUT"):
            with open(path, "a", encoding="utf-8") as file:
                known = result.failures - result.new
                file.write(f"new-failures={result.new}\nknown-flaky={known}\nflaky={len(flaky)}\n")
        if status:
            print(f"::error title=flakeledger::{escape(summary)}", flush=True)
    return status


def record(args: Namespace) -> int:
    if not args.run.strip():
        raise Failure("--run is empty")
    history = load(args.history)
    if any(run.id == args.run for run in history.runs):
        raise Failure(f"run {args.run} is already in {args.history}")
    current = results(args.files)
    before = len(history.runs)
    history.runs.append(Run(args.run, args.commit or None))
    for key in current.keys() - history.tests.keys():
        history.tests[key] = ABSENT * before
    for key in history.tests:
        history.tests[key] += current.get(key, ABSENT)
    drop = max(len(history.runs) - args.keep, 0)
    history.runs = history.runs[drop:]
    history.tests = {
        key: outcomes[drop:]
        for key, outcomes in history.tests.items()
        if outcomes[drop:].strip(ABSENT)
    }
    save(args.history, history)
    tally = Counter(current.values())
    failed, skipped = tally["f"] + tally["e"], tally["s"]
    tests = f"{count(len(current), 'test')} ({failed} failed, {skipped} skipped)"
    with verbatim(args.github, sys.stdout):
        print(display(f"flakeledger: recorded run {args.run}: {tests}."))
        print(display(f"{args.history} holds {count(len(history.runs), 'run')}."), flush=True)
    return 0


def positive(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number above 0, got {text!r}")
    return number


def fraction(text: str) -> float:
    try:
        number = float(text)
    except ValueError:
        number = -1.0
    if not 0 <= number <= 1:  # also refuses nan
        raise argparse.ArgumentTypeError(f"expected a number from 0 to 1, got {text!r}")
    return number


def package_version() -> str:
    try:
        return version("isumitjha-flakeledger")
    except PackageNotFoundError:  # run straight from a checkout, as the action does
        return "unknown"


EXIT_STATUS = (
    "Exit status: 0 when the run is recorded, or the reported run has no new failures; 1 when "
    "report finds a failure that is not known to be flaky; 2 on usage errors and on missing, "
    "unreadable or invalid files."
)


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--history",
        type=Path,
        required=True,
        metavar="FILE",
        help="the JSON history; a missing file is an empty history",
    )
    common.add_argument(
        "--commit", default="", metavar="SHA", help="the commit that the run's tests ran on"
    )
    common.add_argument(
        "--github",
        action="store_true",
        help="for GitHub Actions: print with workflow commands stopped; report also writes the "
        "job summary and the outputs new-failures, known-flaky and flaky",
    )
    parser = argparse.ArgumentParser(
        prog="flakeledger",
        description="Keep a history of test results from JUnit XML reports, find the flaky "
        "tests in it, and tell a run's new failures from known flaky ones.",
        epilog=EXIT_STATUS,
    )
    parser.add_argument("--version", action="version", version=package_version())
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    record_parser = commands.add_parser(
        "record",
        parents=[common],
        help="add a run's outcomes to the history",
        description="Add the outcome of each test in a run's JUnit reports to the history, and "
        "drop the oldest runs beyond --keep.",
        epilog=EXIT_STATUS,
    )
    record_parser.add_argument(
        "--run",
        required=True,
        metavar="ID",
        help="a name for the run, unique in the history, such as the CI run's ID",
    )
    record_parser.add_argument(
        "--keep",
        type=positive,
        default=50,
        metavar="N",
        help="how many of the latest runs the history keeps (default: 50)",
    )
    record_parser.add_argument(
        "files",
        nargs="+",
        metavar="JUNIT",
        help="the run's JUnit XML reports: paths, or quoted glob patterns in which ** matches "
        "any number of folders",
    )
    report_parser = commands.add_parser(
        "report",
        parents=[common],
        help="list flaky tests, and tell new failures from known flaky ones",
        description="List the flaky tests in the history: those that passed and failed on one "
        "commit, and those whose flip rate is above --threshold in at least --min-runs results. "
        "Given the current run's JUnit reports, also say which of its failures are new. Run it "
        "before recording that run.",
        epilog=EXIT_STATUS,
    )
    report_parser.add_argument(
        "--threshold",
        type=fraction,
        default=0.2,
        metavar="RATE",
        help="a test whose flip rate is above this is flaky (default: 0.2)",
    )
    report_parser.add_argument(
        "--min-runs",
        type=positive,
        default=20,
        metavar="N",
        help="judge a test by its flip rate only once it has at least N passing or failing "
        "results in the history (default: 20)",
    )
    formats = report_parser.add_mutually_exclusive_group()
    formats.add_argument(
        "--json",
        dest="format",
        action="store_const",
        const="json",
        default="text",
        help="print JSON instead of text",
    )
    formats.add_argument(
        "--markdown",
        dest="format",
        action="store_const",
        const="markdown",
        help="print Markdown instead of text",
    )
    report_parser.add_argument(
        "files",
        nargs="*",
        metavar="JUNIT",
        help="the current run's JUnit XML reports, as for record; without them, report only "
        "lists the flaky tests",
    )
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):  # a name the terminal cannot show is escaped
            stream.reconfigure(errors="backslashreplace")
    try:
        return record(args) if args.command == "record" else report(args)
    except (Failure, OSError) as exc:
        message = str(exc) if isinstance(exc, Failure) else f"{exc.strerror or exc}"
        with verbatim(args.github, sys.stderr):
            print(f"flakeledger: {display(message)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("flakeledger: interrupted", file=sys.stderr)
        return 130
    except Exception:  # noqa: BLE001 - a bug must not exit with 1, which means "new failures"
        with verbatim(args.github, sys.stderr):
            traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
