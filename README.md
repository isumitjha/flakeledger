# flakeledger

[![CI](https://github.com/isumitjha/flakeledger/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/flakeledger/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

When a test fails in CI, the first question is whether the change broke it or the test fails now and then anyway. Flaky builds are common: in a study of 1,960 Java projects on GitHub Actions, builds that failed and then passed on a rerun of the same code [affected 51% of the projects](https://arxiv.org/abs/2602.02307). Answering the question needs the test's history, and CI shows one run at a time. Hosted services keep that history for you. [flaky-tests-detection](https://pypi.org/project/flaky-tests-detection/), an open-source tool that computes flip rates from JUnit reports, reads a folder of past reports that you have to keep yourself, and was last released in 2022.

`flakeledger` keeps the history in the GitHub Actions cache. Each run adds its JUnit XML results to a small JSON file of the last 50 runs. From that file it finds the flaky tests, and for the current run it says which failures are known to be flaky and which are new. The step fails on new failures, not on known flaky ones. It needs no service, and unless it comments on pull requests, no token and no write permission.

## Usage

```yaml
name: Tests

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884 # v10.3.0
      - run: uv run --frozen pytest --junitxml=junit.xml
      - uses: isumitjha/flakeledger@<commit-sha> # v0.1.0
        if: ${{ !cancelled() }}
        with:
          files: junit.xml
```

Replace `<commit-sha>` with the full commit SHA of the release you reviewed, as for any third-party action: a tag can be moved to other code, a commit cannot.

- Run it on pushes to the default branch, not only on pull requests: those runs build the history that pull requests start from.
- `if: ${{ !cancelled() }}` makes it run after the tests fail, which is when it has something to say.
- The test step above still fails the job on any failure, and flakeledger's job summary says which failures are known to be flaky. To let the job pass when every failure is a known flaky one, see [Passing on known flaky failures](#passing-on-known-flaky-failures).
- In a matrix, or with several test jobs in one workflow, give each its own `name`, such as `name: tests-${{ matrix.os }}`. Two jobs of one workflow run cannot use the same name: the second stops with exit code 2 if the first has saved its history already, and otherwise one of their saves is lost.
- Linux and macOS runners are supported. The action runs its script with Python 3.13 or later from `PATH` or from the runner's tool cache, which has it on GitHub-hosted runners; it installs nothing and leaves the job's Python and `PATH` as they are.

JUnit XML from other test runners works the same way:

| Runner | Write the report with | `files` |
| ------ | --------------------- | ------- |
| pytest | `pytest --junitxml=junit.xml` | `junit.xml` |
| Jest | `jest --ci --reporters=default --reporters=jest-junit` | `junit.xml` |
| Vitest | `vitest run --reporter=junit --outputFile=junit.xml` | `junit.xml` |
| Go | `gotestsum --junitfile junit.xml` | `junit.xml` |
| Maven | Surefire, by default | `**/target/surefire-reports/TEST-*.xml` |
| Gradle | by default | `**/build/test-results/**/*.xml` |

### Inputs

| Input | Default | Meaning |
| ----- | ------- | ------- |
| `files` | required | JUnit XML reports of this run, one per line: paths, or glob patterns in which `**` matches any number of folders |
| `name` | workflow name and job ID | Name of the history. Each job and matrix leg of a workflow needs its own |
| `keep` | `50` | How many of the latest runs the history keeps |
| `threshold` | `0.2` | A test whose flip rate is above this number from 0 to 1 is flaky |
| `min-runs` | `20` | A test is judged by its flip rate only once it has at least this many passing or failing results in the history. It cannot be above `keep` |
| `commit` | `github.sha` | Commit that the tests ran on |
| `comment` | `false` | `true` to post the report on the pull request; see [Pull request comment](#pull-request-comment) |

### Outputs

| Output | Meaning |
| ------ | ------- |
| `new-failures` | Number of failures in this run that are not known to be flaky |
| `known-flaky` | Number of failures in this run that are known to be flaky |
| `flaky` | Number of flaky tests in the history |

The step fails with exit code 1 when this run has a new failure, and with 2 when a report is missing or invalid, the history is invalid or could not be restored, another job of the run saved a history with the same `name`, or Python 3.13 cannot be found. The run is added to the history for exit codes 0 and 1, never for 2.

### Passing on known flaky failures

To let the job pass when every failure is a known flaky one, give the test step an `id` and `continue-on-error: true`. The flakeledger step then decides: it fails on new failures, and when a report is missing or invalid. A test command can also fail without a failing test in its report, for example when it crashes, cannot load a test file, or misses a coverage threshold, so the last step fails the job when the tests failed and their reports show no failure:

```yaml
      - id: tests
        run: uv run --frozen pytest --junitxml=junit.xml
        continue-on-error: true
      - id: flakeledger
        uses: isumitjha/flakeledger@<commit-sha> # v0.1.0
        with:
          files: junit.xml
      - if: steps.tests.outcome == 'failure' && steps.flakeledger.outputs.new-failures == '0' && steps.flakeledger.outputs.known-flaky == '0'
        run: |
          echo "::error::the tests failed, but their reports show no failing test"
          exit 1
```

### Pull request comment

With `comment: true`, a run on a pull request that has failures posts the report as a comment, so reviewers see which failures are known flakes without opening the job. Later runs of the pull request edit that comment, also when they have no failures, instead of adding new ones. Each history (`name`) has its own comment. Posting needs `pull-requests: write`:

```yaml
permissions:
  contents: read
  pull-requests: write

jobs:
  test:
    steps:
      # ...
      - uses: isumitjha/flakeledger@<commit-sha> # v0.1.0
        if: ${{ !cancelled() }}
        with:
          files: junit.xml
          comment: true
```

Runs from forks get a token that cannot write, so they post nothing; the step logs a warning and its result does not change. The same happens if `gh`, which GitHub-hosted runners have, is missing.

## How it works

1. The action restores the newest history with the same `name` from the Actions cache, if there is one. If the cache has one but downloading it fails, the step stops with exit code 2 instead of starting a new history that later runs would continue from; rerun the job.
2. `flakeledger report` reads this run's reports. Every `<testcase>` is a test, named by its `classname` and `name` attributes, or by its test suite's name and `name` when it has no `classname`. A test passed, failed (`<failure>`), had an error (`<error>`) or was skipped (`<skipped>`). It **passed on a retry** if it has Surefire's `<flakyFailure>` or `<flakyError>`, or if one `<testsuite>` reports it more than once with a failure and a pass, as Gradle's test-retry plugin does. Otherwise a test reported more than once in a run keeps its worst result: error, then failure, retry, pass and skip.
3. It finds the flaky tests in the history, that is the runs before this one:
   - A test that **passed and failed on the same commit** is flaky, whatever else the history says. This happens when a failed job is rerun, or when a scheduled run tests the same commit again.
   - A test that **passed on a retry** in any run is flaky too.
   - A test whose **flip rate** is above `threshold` is flaky, once it has at least `min-runs` passing or failing results in the history. A flip is a change from passing to failing or back between two consecutive results of the test. The flip rate is the number of flips divided by the number of pairs of consecutive results. Skips and runs without the test are left out, and an error counts as a failure. For example, pass, pass, fail, pass, skip, fail has 3 flips in 4 pairs (pass, pass, fail, pass, fail): a flip rate of 0.75. A test that broke once and was fixed has 2 flips, which is a flip rate of 0.04 in 50 results.
4. Each failure in this run is **known flaky** if the test is flaky, or if it passed on this run's commit in an earlier run. Any other failure is **new**, also when the test failed in earlier runs. A test that passed on a retry in this run is not a failure; it is listed as **retried**, and from the next run on it counts as flaky.
5. It prints the result to the log and adds it to the job summary.
6. `flakeledger record` then adds this run to the history: one result per test. It keeps the latest `keep` runs and drops tests that are in none of them. The file is written to a temporary file next to it and moved into place, so it is never left half written.
7. The action saves the history to the cache under a new key.

The current run is reported on before it is recorded, because a run cannot be evidence about itself: a test that breaks in this run has its first flip in this run.

```console
$ flakeledger report --history history.json junit.xml
flakeledger: 24 runs in the history, 1 flaky test (flip rate above 0.2 in 20 or more results, or passed and failed on one commit):
  tests.test_net::test_fetch  flip rate 0.65: 15 flips in 24 runs

This run: 2 failures, 1 new:
  new          tests.test_calc::test_divide  24 passed, 0 failed in the history
  known flaky  tests.test_net::test_fetch    flip rate 0.65: 15 flips in 24 runs

1 new failure: not known to be flaky.
```

The job summary has the same content as tables, with the flaky tests in a collapsed section.

The history is plain JSON. Each test has one letter per run, oldest first: `p` passed, `r` failed and then passed on a retry, `f` failed, `e` error, `s` skipped, `-` not in that run.

```json
{
 "flakeledger": 1,
 "runs": [
  {"id": "4101-1", "commit": "9f0c3e1a…"},
  {"id": "4102-1", "commit": "4be27d90…"},
  {"id": "4103-1", "commit": "4be27d90…"}
 ],
 "tests": {
  "tests.test_calc": {"test_add": "ppp", "test_divide": "pp-"},
  "tests.test_net": {"test_fetch": "pfp"}
 }
}
```

## Where the history lives

Every run saves the history as a new cache entry, with a key made of a hash of `name`, the run ID and the attempt. The next run restores the newest entry whose key starts with the hash of the same `name`. GitHub decides which entries a run can see and where it can save, based on the branch ([GitHub's rules](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#restrictions-for-accessing-a-cache)):

- Runs on the default branch from `push`, `schedule` or `workflow_dispatch` save into the default branch's scope. This is the history that every pull request starts from.
- A pull request's run restores the newest history that an earlier run of the same pull request saved, or else one from its base branch or the default branch. What it saves is scoped to the pull request's merge ref: only later runs of the same pull request can restore it, never the default branch or other pull requests. A pull request's failures therefore never become part of the default branch's history.
- GitHub removes cache entries that no run has used for 7 days, so on a quiet repository the history can expire, and the next run starts a new one. A weekly `schedule` trigger on the default branch keeps it.
- Two runs that start from the same history each save their own copy, and the next run continues from the newer one, so the other run's results are missing from it. On a busy default branch, a `concurrency` group on the workflow avoids this.
- A history that would grow beyond 64 MiB, which takes hundreds of thousands of tests, is not saved and fails the step; lower `keep`.
- An invalid history, such as one from a future version of flakeledger, fails the step instead of being replaced. To start over, change `name` or delete the history's entries under **Actions › Caches**.

## Security

- **Permissions.** The action needs only `contents: read`, and `pull-requests: write` with `comment: true`. Only the comment uses `GITHUB_TOKEN` and the GitHub API, to list the pull request's comments and to post or edit its own; the cache actions use the runner's own access to the cache.
- **What a pull request from a fork can write.** Only its own copy of the history: a `pull_request` run saves under the pull request's merge ref, which only that pull request's later runs restore. Under GitHub's current rules a run from a fork may also get read-only access to the cache, and then nothing is saved; the cache action logs a warning and the step goes on. A fork cannot write the default branch's history, so it cannot make a real failure on the default branch look flaky, or hide one in another pull request. It can make its own failures look flaky in its own later runs, since the reports come from its own tests: flakeledger tells reviewers which failures are known flakes, and is not a gate against a pull request that sets out to fool it.
- **What a fork can read.** The history it starts from: test names, results, run IDs and commit SHAs of the default branch. Anything that runs in a workflow of the repository can read the cache.
- **Events that run in the default branch's scope.** On `pull_request_target` the action refuses to start, because reports made by a pull request's code could be saved where every run reads them. `workflow_run` and `issue_comment` workflows also run in the default branch's scope; GitHub gives them read-only cache access unless the workflow sets `cache-mode: write`. Never give such a workflow `cache-mode: write` if it runs flakeledger on reports from a pull request.
- **Untrusted reports.** JUnit reports are written by the code under test, so they are treated as hostile. They are parsed with the standard library's ElementTree parser, without building a tree. A report with a DOCTYPE is refused before anything it declares is used, which rules out entity expansion ("billion laughs") and external entities. Reports over 64 MiB or with elements nested more than 1,000 deep are refused, so are symbolic links, folders and other files that are not regular files, and glob patterns never follow a symbolic link below the part without wildcards.
- **No script injection.** Inputs reach the action's scripts only as environment variables, never as text in them, and report paths are passed as arguments after `--`, never through a shell. The actions it uses are pinned to full commit SHAs.
- **Output.** Test names are printed with control characters escaped. In the action, workflow commands are stopped while the report is printed, so a test named `::error::…` or `##[add-mask]…` cannot add annotations, masks or other commands. In the job summary and the pull request comment, test names and commits from the history are shown as code, so they cannot add HTML, links or table columns, and GitHub turns no `@name` or `#1` in them into a mention or an issue link. The comment step edits only a comment that the workflow's token wrote and that starts with the history's marker.

## Limits

- The flip rate needs history. A test with fewer than `min-runs` passing or failing results is flaky only if it passed and failed on the same commit, so a new history, or a new test, needs at least 20 runs before its flip rate counts. A lower `min-runs` judges sooner, but with few results one real break looks flaky: a test that passed twice and then failed has a flip rate of 0.5, and with `min-runs: 3` its next failure would count as known flaky.
- Two different tests with the same classname and name are one test to flakeledger. In one `<testsuite>`, one of them failing and the other passing looks like a retry; in different test suites, as two Jest test files are, the failure wins. jest-junit's default classname is the describe blocks and test title, not the file; if two test files use the same ones, add `{filepath}` to its `classNameTemplate`.
- flakeledger only sees failures that the reports show as a `<testcase>`. A test command that fails for another reason, such as a crash, a test file that cannot load, or a coverage threshold, needs the last step shown in [Passing on known flaky failures](#passing-on-known-flaky-failures), and even that cannot notice it when the reports also have known flaky failures.
- A renamed test starts a new history. Only results are kept, not durations or failure messages.
- When the cache cannot save, as with read-only cache access, the run is left out of the history, with a warning in the log.

## Running it locally

```sh
uv tool install git+https://github.com/isumitjha/flakeledger
flakeledger report --history history.json junit.xml
flakeledger record --history history.json --run local-1 --commit "$(git rev-parse HEAD)" junit.xml
```

Run `report` before `record`, as the action does. `--json` and `--markdown` print the report in those formats instead of text. Quote glob patterns, such as `'reports/**/*.xml'`, so that flakeledger expands them rather than your shell. `flakeledger --help` and the help of each command list every option.

| Exit code | Meaning |
| --------- | ------- |
| 0 | `record`: the run was added. `report`: no failure in the given reports is new, or no reports were given |
| 1 | `report`: at least one failure in the given reports is not known to be flaky |
| 2 | Invalid options; a report or history that is missing, unreadable, too large or invalid; a pattern that matches no file; a run ID that is already in the history; or an unexpected error |

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

The tests run offline. They read JUnit reports as pytest, Jest, Surefire, Gradle, go-junit-report and PHPUnit write them, and run the action's own scripts with bash against a stand-in runner environment. The pull request comment's tests run the comment step's filter with `jq`, which GitHub-hosted runners have. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
