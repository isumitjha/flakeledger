# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- The action input `comment` posts the report on the pull request when a run has failures, and edits that comment in later runs. It needs `pull-requests: write`; without it, as on pull requests from forks, the step logs a warning and its result does not change.
- A test that failed and then passed on a retry in one run is recorded as such, with the letter `r`: Surefire's `<flakyFailure>` and `<flakyError>`, and a test that one `<testsuite>` reports with a failure and a pass, as Gradle's test-retry plugin writes it. It is flaky, and it is not a failure of the run it passed in: `report` lists it as retried. Across test suites a test still keeps its worst result.

### Changed

- A test is judged by its flip rate only once it has 20 passing or failing results in the history; `report --min-runs` and the action input `min-runs` change the number. Before, one real break in a short history could make the test's next failure count as known flaky. Passing and failing on the same commit still makes a test flaky at once. The action refuses a `min-runs` above `keep`, which would turn the flip rate off.

## [0.1.0]

### Added

- `flakeledger record` adds the outcome of each test in a run's JUnit XML reports (pass, failure, error or skip, by classname and name) to a JSON history that keeps the latest 50 runs (`--keep`). The history is written to a temporary file and moved into place.
- `flakeledger report` lists the flaky tests in the history: those that passed and failed on the same commit, and those whose flip rate is above `--threshold` (default 0.2). Given the current run's reports, it says which failures are known to be flaky and which are new; with `--commit`, a failure on a commit where the test passed before is known flaky too. Output as text, `--json` or `--markdown`.
- Exit codes for scripts: 0 when there are no new failures, 1 when there are, 2 on usage errors and on missing, unreadable or invalid reports and histories.
- A composite GitHub Action that restores the history from the Actions cache, reports on the run, records it, writes the job summary and saves the history under a new key. A history that exists but fails to download, or that another job of the same run already saved under the same name, stops the step instead of being replaced. Pull requests start from the default branch's history, and save only into their own scope. It needs only `contents: read`, refuses to run on `pull_request_target`, and installs nothing: it runs with Python 3.13 or later from `PATH` or the runner's tool cache.
- Reads reports from pytest, Jest, JUnit 5 with Surefire, Go and PHPUnit: a `testsuites` or bare `testsuite` root, and nested suites. Refuses reports with a DOCTYPE, reports over 64 MiB or nested more than 1,000 elements deep, symbolic links and files that are not regular files. Glob patterns never follow symbolic links below their fixed part.
- Test names are printed with control characters escaped, with workflow commands stopped in GitHub mode, and as code in the job summary, where they cannot add HTML, links, mentions or table columns.
