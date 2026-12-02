# Bencher reporting

Report pytest-benchmark artifacts from a completed workflow to Bencher. Benchmark
execution stays in the repository's unprivileged test workflow. This action runs
in a separate `workflow_run` workflow with upload credentials, including for fork
PRs. It reads data files only and never checks out or executes producer code.

```yaml
name: Track Benchmarks
on:
  workflow_run:
    workflows: [Tests]
    types: [completed]
permissions: {}
jobs:
  report:
    if: >-
      !github.event.repository.fork
      && contains(fromJSON('["success", "failure"]'), github.event.workflow_run.conclusion)
      && (github.event.workflow_run.event == 'pull_request'
          || (github.event.workflow_run.event == 'push'
              && github.event.workflow_run.head_branch == 'main'))
    runs-on: ubuntu-latest
    permissions:
      actions: read
      checks: write
      pull-requests: write
    steps:
      - uses: conda/actions/bencher@main # Pin to a reviewed commit in production.
        with:
          project: my-project
          api-key: ${{ secrets.BENCHER_API_KEY }}
          pr-policy: percentage
```

The reporter must exist on the default branch before `workflow_run` can use it.
Use concurrency grouped by producer repository and PR number or branch to cancel
outdated reporters. The action also skips PR heads that no longer match GitHub.
Python 3.10+ and GitHub CLI must be installed on the reporting runner.
The action uses the official setup action's default CLI version for Bencher Cloud.
Create the Bencher project before using the action. The reporter reads its BMF
version before uploading and stops if that lookup fails. It supports versions
0 and 1 without changing the project's version.

## Producer artifact

Upload one flat artifact named `benchmark-results-v3`, containing:

- `benchmark_results.json`, pytest-benchmark output at the actual head commit
- `baseline_results.json`, output at the event's actual base commit for PRs
- `event.json`, copied from `$GITHUB_EVENT_PATH` before leaving the producer
- `runner_metadata.json`, with `runner: "ubuntu-26.04"` (recommended) or
  `runner: "ubuntu-24.04"` and `harness_sha` equal to the head commit, plus optional
  image metadata for diagnostics

Pin the benchmark producer to one of these two runner labels and record that exact
label in `runner_metadata.json`. The action rejects `ubuntu-latest` and other labels
for producers so benchmark histories stay tied to a specific Ubuntu release.

Run the base and head sequentially on the same runner, using the head's benchmark
tests and resolved dependencies for both. Keep their actual commit IDs in the
JSON. Record the runner image version, dependency inventory and optional
`bencher noise` output alongside these files for diagnosis. These diagnostics do
not prove that timings are free from load or cache effects.

The action validates commit IDs, the recorded PR event against GitHub, harness
revision, runner label, CPU model, architecture and full Python version. Both
runs must contain the same nonempty set of benchmark fullnames. A missing base
run or incomparable pair produces a neutral check and no upload. Testbed names
use the producer's Ubuntu label, architecture, Python minor version and CPU model.
Moving a producer from Ubuntu 24.04 to 26.04 starts a separate performance history.
The reporting runner does not determine the testbed and may use `ubuntu-latest`
because it does not measure benchmarks. Image patch versions remain diagnostics
so routine image releases do not discard historical comparisons.

## Viewing results

The reporting workflow summary links to charts and the exact Bencher report for
each uploaded revision. PRs include both the measured base and head. The neutral
informational check links directly to the first head chart and includes all links
in its summary.

Charts for public projects open without signing in. Each chart selects the report's
branch head, testbed, benchmarks, measures and time range. Larger reports have
multiple chart links because Bencher accepts at most eight benchmarks and eight
measures per chart. The separate report links require a Bencher sign-in.
Bencher also returns at most 64 variant/measure lines per chart. Reports with
larger parameter sets may require narrower filters in Bencher's Explore view.

Charts and alerts use the pytest latency mean, stored as `value` at BMF version 0
and `mean` at version 1. Version 1 also retains the median and spread as separate
metrics, which can be selected in Bencher's charts. Choosing a median chart does
not change the action's alert policy. The action does not set `--average` or
`--fold`, which Bencher ignores at version 1.

## Alert policies

`pr-policy: percentage` compares each PR with a separate baseline branch for that
producer run. It alerts on latency increases over 25%. This avoids mixing PR
baseline measurements into main history. Reruns use the producer run ID and
attempt to keep their baselines separate.

`pr-policy: informational` uploads paired measurements without PR thresholds or
a passing performance check. It creates an explicitly neutral check. Upload
failures still fail the reporting job.

For individual noisy benchmarks, append `_bencher_ignore` to the fixture's
`benchmark.fullname` before measuring. Bencher retains their measurements but
suppresses alerts. The action uploads the original JSON without rewriting names
or selecting a partial subset of results.

Pushes use historical latency thresholds with a 99% t-test and 10 to 64 previous
measurements under either PR policy. `ci-id` optionally identifies the Bencher
GitHub check. `api-token` supports existing user tokens instead of `api-key`.
`github-token` defaults to `github.token`. `artifact-name` can override the v3
name when a producer deliberately changes its artifact layout.

See Bencher's [GitHub Actions guide](https://bencher.dev/docs/how-to/github-actions/),
[relative benchmarking guide](https://bencher.dev/docs/how-to/track-benchmarks/#relative-continuous-benchmarking)
and [alert suppression](https://bencher.dev/docs/explanation/thresholds/#suppressing-alerts).
