from __future__ import annotations

import copy
import io
import json
import re
import subprocess
import zipfile
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import pytest
import report

HEAD = "a" * 40
BASE = "b" * 40


def uploaded_report(number):
    # Fields consumed from Bencher's JsonReport, including nested iterations.
    return {
        "uuid": str(UUID(int=number)),
        "project": {"slug": "canonical-project"},
        "branch": {
            "uuid": str(UUID(int=number + 10)),
            "head": {"uuid": str(UUID(int=number + 20))},
        },
        "testbed": {"uuid": str(UUID(int=30))},
        "start_time": "2026-12-01T10:00:00Z",
        "end_time": "2026-12-01T10:00:00Z",
        "results": [
            [
                {
                    "benchmark": {"uuid": str(UUID(int=40))},
                    "measures": [{"measure": {"uuid": str(UUID(int=50))}}],
                }
            ]
        ],
    }


@pytest.fixture
def producer(tmp_path, monkeypatch):
    run = {
        "id": 123,
        "run_attempt": 2,
        "head_sha": HEAD,
        "head_branch": "feature",
        "head_repository": {"full_name": "fork/project"},
        "html_url": "https://github.com/conda/project/actions/runs/123",
        "event": "pull_request",
    }
    head = {
        "commit_info": {"id": HEAD},
        "machine_info": {
            "system": "Linux",
            "machine": "x86_64",
            "python_version": "3.12.13",
            "cpu": {"brand_raw": "AMD EPYC 9V45", "hz_actual_friendly": "2 GHz"},
        },
        "benchmarks": [
            {"fullname": "test_build"},
            {"fullname": "test_convert_bencher_ignore"},
        ],
    }
    base = copy.deepcopy(head)
    base["commit_info"]["id"] = BASE
    pr = {
        "number": 42,
        "head": {"sha": HEAD, "repo": {"full_name": "fork/project"}},
        # Deliberately advanced: the event-time base must still be used.
        "base": {"sha": "c" * 40, "ref": "main"},
    }
    event_pr = copy.deepcopy(pr)
    event_pr["base"]["sha"] = BASE
    data = {
        "event.json": {"number": 42, "pull_request": event_pr},
        "benchmark_results.json": head,
        "baseline_results.json": base,
        "runner_metadata.json": {"runner": "ubuntu-24.04", "harness_sha": HEAD},
    }
    for name, contents in data.items():
        (tmp_path / name).write_text(json.dumps(contents))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("GH_TOKEN", "github-test-token")
    monkeypatch.setenv("INPUT_API_KEY", "bencher-test-key")
    monkeypatch.delenv("INPUT_API_TOKEN", raising=False)
    checks, commands = [], []
    project_commands = []
    project = {"bmf_version": 0}
    uploads = [uploaded_report(1), uploaded_report(2)]

    def github(endpoint, payload=None):
        if payload:
            checks.append(payload)
            return {}
        return pr

    def execute(command, **kwargs):
        if command[1:3] == ["project", "view"]:
            assert kwargs["capture_output"] is True
            assert kwargs["text"] is True
            project_commands.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps(project))
        commands.append(command)
        result = uploads[0 if command[-1].endswith("baseline_results.json") else 1]
        return SimpleNamespace(returncode=0, stdout=json.dumps(result))

    monkeypatch.setattr(report, "github", github)
    monkeypatch.setattr(report.subprocess, "run", execute)
    return SimpleNamespace(
        directory=tmp_path,
        run=run,
        head=head,
        base=base,
        pr=pr,
        data=data,
        checks=checks,
        commands=commands,
        uploads=uploads,
        project=project,
        project_commands=project_commands,
    )


def run_report(producer, policy="percentage"):
    return report.report(
        producer.directory, producer.run, "conda/project", "project", policy, "builds"
    )


@pytest.mark.parametrize("runner", ["ubuntu-24.04", "ubuntu-26.04"])
def test_paired_upload_uses_event_base_without_rewriting_results(producer, runner):
    metadata = producer.data["runner_metadata.json"]
    metadata["runner"] = runner
    (producer.directory / "runner_metadata.json").write_text(json.dumps(metadata))
    assert run_report(producer) == 0
    baseline, head = producer.commands
    for command in (baseline, head):
        assert command[command.index("--testbed") + 1] == (
            f"{runner}-x86_64-py3.12-AMD-EPYC-9V45"
        )
    assert baseline[baseline.index("--hash") + 1] == BASE
    branch = baseline[baseline.index("--branch") + 1]
    assert branch == "pr-42-base-123-2"
    assert head[head.index("--start-point") + 1] == branch
    assert head[head.index("--start-point-hash") + 1] == BASE
    assert head[head.index("--threshold-test") + 1] == "percentage"
    assert head[head.index("--threshold-upper-boundary") + 1] == "0.25"
    assert "--err" in head
    assert "--github-actions" not in baseline
    assert "--start-point-clone-thresholds" not in head
    assert (
        report.read_json(producer.directory, "benchmark_results.json") == producer.head
    )
    assert (
        "1 benchmarks explicitly suppress alerts"
        in (producer.directory / "summary").read_text()
    )


@pytest.mark.parametrize("field", ["sha", "repo"])
def test_stale_or_unrelated_head_never_uploads(producer, field):
    producer.pr["head"][field] = (
        "c" * 40 if field == "sha" else {"full_name": "other/project"}
    )
    assert run_report(producer) == 0
    assert not producer.commands
    assert not producer.checks


@pytest.mark.parametrize("field", ["number", "head", "base_sha", "base_ref"])
def test_invalid_event_is_rejected_before_upload(producer, field):
    event = producer.data["event.json"]
    if field == "number":
        event["number"] = True
    elif field == "head":
        event["pull_request"]["head"]["sha"] = "c" * 40
    else:
        event["pull_request"]["base"]["sha" if field == "base_sha" else "ref"] = (
            "invalid"
        )
    (producer.directory / "event.json").write_text(json.dumps(event))
    with pytest.raises(ValueError):
        run_report(producer)
    assert not producer.commands


@pytest.mark.parametrize("missing", ["baseline_results.json", "runner_metadata.json"])
def test_missing_comparison_data_is_neutral(producer, missing):
    (producer.directory / missing).unlink()
    assert run_report(producer) == 0
    assert not producer.commands
    assert producer.checks[0]["conclusion"] == "neutral"
    assert "No performance comparison" in producer.checks[0]["output"]["summary"]


@pytest.mark.parametrize("change", ["names", "python_version", "cpu"])
def test_incomparable_pair_is_neutral(producer, change):
    if change == "names":
        producer.base["benchmarks"].pop()
    elif change == "cpu":
        producer.base["machine_info"]["cpu"]["brand_raw"] = "Other CPU"
    else:
        producer.base["machine_info"][change] = "3.12.12"
    (producer.directory / "baseline_results.json").write_text(json.dumps(producer.base))
    assert run_report(producer) == 0
    assert not producer.commands
    assert producer.checks[0]["conclusion"] == "neutral"


@pytest.mark.parametrize(
    "filename,field",
    [
        ("benchmark_results.json", "commit_info"),
        ("baseline_results.json", "commit_info"),
        ("runner_metadata.json", "harness_sha"),
        ("runner_metadata.json", "runner"),
    ],
)
def test_wrong_revisions_or_runner_are_rejected(producer, filename, field):
    data = producer.data[filename]
    data[field] = {"id": "d" * 40} if field == "commit_info" else "wrong"
    (producer.directory / filename).write_text(json.dumps(data))
    with pytest.raises(ValueError):
        run_report(producer)
    assert not producer.commands


@pytest.mark.parametrize("runner", ["ubuntu-latest", "ubuntu-22.04", "ubuntu-28.04"])
def test_unpinned_or_unsupported_runner_is_rejected(producer, runner):
    metadata = producer.data["runner_metadata.json"]
    metadata["runner"] = runner
    (producer.directory / "runner_metadata.json").write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="Unexpected benchmark runner image"):
        run_report(producer)
    assert not producer.commands


@pytest.mark.parametrize("runner", ["ubuntu-24.04", "ubuntu-26.04"])
def test_testbed_uses_producer_and_ignores_variable_frequency(producer, runner):
    metadata = producer.data["runner_metadata.json"]
    metadata["runner"] = runner
    bed = report.testbed(producer.head, metadata, HEAD)
    assert bed == f"{runner}-x86_64-py3.12-AMD-EPYC-9V45"
    producer.base["machine_info"]["cpu"]["hz_actual_friendly"] = "3 GHz"
    assert report.comparison_reason(producer.head, producer.base, BASE) is None
    producer.head["machine_info"]["cpu"]["brand_raw"] = "Very long CPU " * 20
    first = report.testbed(producer.head, metadata, HEAD)
    assert len(first) == 64
    producer.head["machine_info"]["cpu"]["brand_raw"] += "2"
    assert report.testbed(producer.head, metadata, HEAD) != first


def test_informational_upload_does_not_gate_or_inherit_thresholds(producer):
    assert run_report(producer, "informational") == 0
    for command in producer.commands:
        assert "--threshold-test" not in command
        assert "--github-actions" not in command
        assert "--err" not in command
    assert "--thresholds-reset" in producer.commands[1]
    assert "--start-point-reset" in producer.commands[1]
    assert producer.checks[0]["conclusion"] == "neutral"
    assert "No regression gate" in producer.checks[0]["output"]["summary"]


@pytest.mark.parametrize("policy", ["percentage", "informational"])
def test_pr_links_use_uploaded_reports_and_exact_chart_filters(producer, policy):
    assert run_report(producer, policy) == 0
    summary = (producer.directory / "summary").read_text()
    charts = re.findall(r"https://bencher.dev/perf/[^)]+", summary)
    assert len(charts) == 2
    for uploaded, url in zip(producer.uploads, charts):
        assert urlparse(url).path == "/perf/canonical-project"
        assert parse_qs(urlparse(url).query) == {
            "branches": [uploaded["branch"]["uuid"]],
            "heads": [uploaded["branch"]["head"]["uuid"]],
            "testbeds": [uploaded["testbed"]["uuid"]],
            "benchmarks": [str(UUID(int=40))],
            "measures": [str(UUID(int=50))],
            "metrics": ["value"],
            "start_time": ["1796119200000"],
            "end_time": ["1796119200000"],
            "report": [uploaded["uuid"]],
        }
        assert (
            "https://bencher.dev/console/projects/canonical-project/reports/"
            + uploaded["uuid"]
        ) in summary
    assert "Base" in summary
    assert "PR head" in summary
    assert "sign-in required" in summary
    for command in producer.commands:
        assert command[command.index("--format") + 1] == "json"
        assert "--quiet" in command
    if policy == "informational":
        [check] = producer.checks
        assert check["details_url"] == charts[1]
        assert check["output"]["summary"] == summary.strip()
        assert check["conclusion"] == "neutral"


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize(
    "event,policy",
    [
        ("pull_request", "percentage"),
        ("pull_request", "informational"),
        ("push", "informational"),
    ],
)
def test_project_version_selects_threshold_and_chart_metric(
    producer, version, event, policy
):
    producer.project["bmf_version"] = version
    producer.run["event"] = event
    metric = "mean" if version else "value"
    for uploaded in producer.uploads:
        uploaded["bmf_version"] = version
        uploaded["results"][0][0]["measures"][0]["metrics"] = [
            {"name": metric, "value": 10.0}
        ]
    assert run_report(producer, policy) == 0
    [view] = producer.project_commands
    assert view == [
        "bencher",
        "project",
        "view",
        "project",
        "--key",
        "bencher-test-key",
    ]
    for command in producer.commands:
        if version and "--threshold-test" in command:
            assert command[command.index("--threshold-metric") + 1] == "mean"
        else:
            assert "--threshold-metric" not in command
        assert "--average" not in command
        assert "--fold" not in command
        assert "--bmf-version" not in command
    summary = (producer.directory / "summary").read_text()
    charts = re.findall(r"https://bencher.dev/perf/[^)]+", summary)
    assert charts
    assert all(parse_qs(urlparse(url).query)["metrics"] == [metric] for url in charts)
    assert "latency mean" in summary


@pytest.mark.parametrize(
    "status,stdout",
    [
        (1, "bencher-test-key"),
        (0, "not JSON bencher-test-key"),
        (0, "{}"),
        (0, '{"bmf_version": 2}'),
        (0, '{"bmf_version": true}'),
    ],
)
def test_unknown_project_version_stops_before_upload(
    producer, monkeypatch, capsys, status, stdout
):
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if command[1:3] == ["project", "view"]:
            return SimpleNamespace(returncode=status, stdout=stdout)
        return SimpleNamespace(returncode=0, stdout=json.dumps(producer.uploads[0]))

    monkeypatch.setattr(report.subprocess, "run", execute)
    with pytest.raises(ValueError, match="Bencher project"):
        run_report(producer)
    assert len(commands) == 1
    assert commands[0][1:3] == ["project", "view"]
    assert not (producer.directory / "summary").exists()
    captured = capsys.readouterr()
    assert "bencher-test-key" not in captured.out + captured.err


def test_push_links_include_every_benchmark_and_measure_within_chart_limits(producer):
    producer.run.update(event="push", head_branch="main")
    uploaded = producer.uploads[1]
    uploaded["results"] = [
        [
            {
                "benchmark": {"uuid": str(UUID(int=100 + benchmark))},
                "measures": [
                    {"measure": {"uuid": str(UUID(int=200 + measure))}}
                    for measure in range(9)
                ],
            }
            for benchmark in range(9)
        ]
    ]
    uploaded["results"] *= 2
    assert run_report(producer) == 0
    summary = (producer.directory / "summary").read_text()
    charts = re.findall(r"https://bencher.dev/perf/[^)]+", summary)
    assert len(charts) == 4
    pairs = set()
    for url in charts:
        query = parse_qs(urlparse(url).query)
        benchmarks = query["benchmarks"][0].split(",")
        measures = query["measures"][0].split(",")
        assert 1 <= len(benchmarks) <= 8
        assert 1 <= len(measures) <= 8
        pairs.update(
            (benchmark, measure) for benchmark in benchmarks for measure in measures
        )
        assert query["report"] == [uploaded["uuid"]]
    assert len(pairs) == 81
    assert producer.uploads[0]["uuid"] not in summary
    assert "PR head" not in summary
    assert not producer.checks


@pytest.mark.parametrize(
    "stdout",
    [
        "not JSON bencher-test-key",
        "{}",
        json.dumps({**uploaded_report(1), "results": None}),
    ],
)
def test_invalid_upload_response_never_claims_success_or_exposes_output(
    producer, monkeypatch, capsys, stdout
):
    monkeypatch.setattr(
        report.subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(producer.project)
            if command[1:3] == ["project", "view"]
            else stdout,
        ),
    )
    with pytest.raises(ValueError, match="Bencher report"):
        run_report(producer, "informational")
    assert not producer.checks
    assert not (producer.directory / "summary").exists()
    assert "bencher-test-key" not in capsys.readouterr().out


def test_failed_head_keeps_base_links_without_claiming_head_uploaded(
    producer, monkeypatch
):
    def execute(command, **kwargs):
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        if command[1:3] == ["project", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(producer.project))
        if command[-1].endswith("baseline_results.json"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(producer.uploads[0]))
        return SimpleNamespace(returncode=1, stdout="bencher-test-key")

    monkeypatch.setattr(report.subprocess, "run", execute)
    assert run_report(producer, "informational") == 1
    summary = (producer.directory / "summary").read_text()
    assert producer.uploads[0]["uuid"] in summary
    assert producer.uploads[1]["uuid"] not in summary
    assert "bencher-test-key" not in summary
    assert producer.checks[0]["details_url"] == producer.run["html_url"]
    assert producer.checks[0]["conclusion"] == "neutral"


def test_alert_exit_status_keeps_the_uploaded_head_links(producer, monkeypatch):
    def execute(command, **kwargs):
        if command[1:3] == ["project", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(producer.project))
        baseline = command[-1].endswith("baseline_results.json")
        return SimpleNamespace(
            returncode=0 if baseline else 1,
            stdout=json.dumps(producer.uploads[0 if baseline else 1]),
        )

    monkeypatch.setattr(report.subprocess, "run", execute)
    assert run_report(producer) == 1
    summary = (producer.directory / "summary").read_text()
    for uploaded in producer.uploads:
        assert uploaded["uuid"] in summary
    assert "Bencher did not complete successfully" in summary
    assert not producer.checks


def test_historical_upload_keeps_history_and_t_test(producer):
    producer.run.update(event="push", head_branch="main")
    assert run_report(producer, "informational") == 0
    [command] = producer.commands
    assert "--start-point-reset" not in command
    assert command[command.index("--branch") + 1] == "main"
    assert command[command.index("--threshold-test") + 1] == "t_test"
    assert command[command.index("--threshold-min-sample-size") + 1] == "10"
    assert "--err" in command
    assert not producer.checks


def test_os_upgrade_starts_a_separate_history(producer):
    producer.run.update(event="push", head_branch="main")
    assert run_report(producer) == 0
    metadata = producer.data["runner_metadata.json"]
    metadata["runner"] = "ubuntu-26.04"
    (producer.directory / "runner_metadata.json").write_text(json.dumps(metadata))
    assert run_report(producer) == 0

    previous, upgraded = producer.commands
    assert previous[previous.index("--branch") + 1] == "main"
    assert upgraded[upgraded.index("--branch") + 1] == "main"
    assert previous[previous.index("--testbed") + 1] == (
        "ubuntu-24.04-x86_64-py3.12-AMD-EPYC-9V45"
    )
    assert upgraded[upgraded.index("--testbed") + 1] == (
        "ubuntu-26.04-x86_64-py3.12-AMD-EPYC-9V45"
    )


def test_failed_baseline_does_not_upload_head_or_claim_success(producer, monkeypatch):
    calls = []

    def fail(command, **kwargs):
        if command[1:3] == ["project", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(producer.project))
        calls.append(command)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(report.subprocess, "run", fail)
    assert run_report(producer, "informational") == 1
    assert len(calls) == 1
    assert producer.checks[0]["output"]["title"] == "Measurement upload failed"
    assert producer.checks[0]["conclusion"] == "neutral"


def test_legacy_token(producer, monkeypatch):
    monkeypatch.delenv("INPUT_API_KEY")
    monkeypatch.setenv("INPUT_API_TOKEN", "legacy-test-token")
    assert run_report(producer) == 0
    assert "--token" in producer.commands[0]
    assert "--key" not in producer.commands[0]
    assert producer.project_commands[0][-2:] == ["--token", "legacy-test-token"]


def test_bundle_never_extracts_untrusted_paths(tmp_path):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        bundle.writestr("../escaped", "unsafe")
        bundle.writestr("report.py", "unsafe")
        bundle.writestr("event.json", "{}")
    report.read_bundle(stream.getvalue(), tmp_path)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["event.json"]


def test_duplicate_bundle_file_is_rejected(tmp_path):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        bundle.writestr("event.json", "{}")
        with pytest.warns(UserWarning):
            bundle.writestr("event.json", "{}")
    with pytest.raises(ValueError, match="Duplicate"):
        report.read_bundle(stream.getvalue(), tmp_path)


def test_download_finds_artifact_after_first_page(tmp_path, monkeypatch):
    pages = iter(
        [
            {"artifacts": [{"name": "other"}] * 100},
            {
                "artifacts": [
                    {"name": "benchmark-results-v3", "expired": False, "id": 999}
                ]
            },
        ]
    )
    monkeypatch.setattr(report, "github", lambda endpoint: next(pages))
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        bundle.writestr("event.json", "{}")

    def download(command):
        assert command[-1] == "repos/conda/project/actions/artifacts/999/zip"
        return stream.getvalue()

    monkeypatch.setattr(subprocess, "check_output", download)
    assert report.download(
        "conda/project", {"id": 123}, "benchmark-results-v3", tmp_path
    )
    assert (tmp_path / "event.json").read_text() == "{}"
