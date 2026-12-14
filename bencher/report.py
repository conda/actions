"""Upload data from a workflow_run artifact without executing producer code."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import UUID

FILES = {
    "benchmark_results.json",
    "baseline_results.json",
    "runner_metadata.json",
    "event.json",
}


def github(endpoint, payload=None):
    """Call `gh api` and return its JSON. A payload is sent as a POST body."""
    command = ["gh", "api", endpoint]
    if payload is not None:
        command += ["--method", "POST", "--input", "-"]
    return json.loads(
        subprocess.check_output(
            command, input=json.dumps(payload).encode() if payload else None
        )
    )


def download(repository, run, artifact_name, directory):
    """Save the run's named artifact into `directory`, or return False if missing."""
    # Paginate because a test matrix may produce many unrelated artifacts.
    for page in range(1, 100):
        artifacts = github(
            f"repos/{repository}/actions/runs/{run['id']}/artifacts"
            f"?per_page=100&page={page}"
        )["artifacts"]
        for artifact in artifacts:
            if artifact["name"] != artifact_name or artifact["expired"]:
                continue
            archive = subprocess.check_output(
                [
                    "gh",
                    "api",
                    f"repos/{repository}/actions/artifacts/{artifact['id']}/zip",
                ]
            )
            read_bundle(archive, directory)
            return True
        if len(artifacts) < 100:
            return False
    raise ValueError("Too many artifact pages")


def read_bundle(archive, directory):
    """Read only the files in `FILES`, so the artifact cannot pick output paths."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        # Read only fixed filenames. Never extract paths or execute artifact code.
        selected = [entry for entry in bundle.infolist() if entry.filename in FILES]
        if len({entry.filename for entry in selected}) != len(selected):
            raise ValueError("Duplicate benchmark artifact files")
        if sum(entry.file_size for entry in selected) > 32 * 1024 * 1024:
            raise ValueError("Benchmark artifact is too large")
        for entry in selected:
            (directory / entry.filename).write_bytes(bundle.read(entry))


def read_json(directory, filename):
    return json.loads((directory / filename).read_text(encoding="utf-8"))


def pull_request(directory, run, repository):
    """Return (number, base SHA), or None if the PR head moved on since the run."""
    event = read_json(directory, "event.json")
    number = event["number"]
    if type(number) is not int or not 0 < number < 2**53:
        raise ValueError("Invalid pull request number")
    pr = github(f"repos/{repository}/pulls/{number}")
    if (
        pr["head"]["sha"] != run["head_sha"]
        or pr["head"]["repo"]["full_name"] != run["head_repository"]["full_name"]
    ):
        return None
    recorded = event["pull_request"]
    if (
        recorded["head"]["sha"] != pr["head"]["sha"]
        or not re.fullmatch(r"[a-f0-9]{40}", recorded["base"]["sha"])
        or recorded["base"]["ref"] != pr["base"]["ref"]
    ):
        raise ValueError("Benchmark event does not match the pull request")
    # The base may have advanced since this producer started.
    return number, recorded["base"]["sha"]


def testbed(head, metadata, sha):
    """Build the testbed name from the runner image, architecture, Python and CPU."""
    if head["commit_info"]["id"] != sha or metadata["harness_sha"] != sha:
        raise ValueError("Benchmark revision or harness does not match the workflow")
    if metadata["runner"] not in {"ubuntu-24.04", "ubuntu-26.04"}:
        raise ValueError("Unexpected benchmark runner image")
    machine = head["machine_info"]
    python = ".".join(machine["python_version"].split(".")[:2])
    name = re.sub(
        r"[^\w.-]+",
        "-",
        f"{metadata['runner']}-{machine['machine']}-py{python}-"
        f"{machine['cpu']['brand_raw']}",
        flags=re.ASCII,
    )
    if len(name) > 64:
        name = f"{name[:51]}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"
    return name


def comparison_reason(head, base, base_sha):
    """Return why base and head cannot be compared, or None if they can."""
    if base["commit_info"]["id"] != base_sha:
        raise ValueError("Base revision does not match the producer event")
    machine, baseline_machine = head["machine_info"], base["machine_info"]
    if any(
        machine[key] != baseline_machine[key]
        for key in ("system", "machine", "python_version")
    ) or (machine["cpu"]["brand_raw"] != baseline_machine["cpu"]["brand_raw"]):
        return "Base and head runner metadata differ."
    names = {item["fullname"] for item in head["benchmarks"]}
    if not names or names != {item["fullname"] for item in base["benchmarks"]}:
        return "Base and head benchmark names differ or are empty."
    return None


def summarize(message):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(message, file=summary)


def neutral(repository, run, title, message, informational=False, details_url=None):
    """Post a neutral check on the run's head commit."""
    github(
        f"repos/{repository}/check-runs",
        {
            "name": "Benchmark measurements (informational)"
            if informational
            else "Benchmark comparison",
            "head_sha": run["head_sha"],
            "status": "completed",
            "conclusion": "neutral",
            "details_url": details_url or run["html_url"],
            "output": {"title": title, "summary": message},
        },
    )


def report_metric(bmf_version):
    """Map a Bencher project's BMF version (0 or 1) to the metric it reports."""
    if type(bmf_version) is not int or bmf_version not in (0, 1):
        raise ValueError("Unsupported Bencher project BMF version")
    return "mean" if bmf_version else "value"


def project_metric(project, credentials):
    """Ask Bencher which metric the project reports."""
    result = subprocess.run(
        ["bencher", "project", "view", project, *credentials],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise ValueError("Could not read Bencher project")
    try:
        return report_metric(json.loads(result.stdout)["bmf_version"])
    except (ValueError, KeyError, TypeError):
        raise ValueError("Invalid Bencher project response") from None


def threshold(test, minimum, maximum, upper, metric):
    """Return `bencher run` options for an upper latency threshold."""
    return [
        "--threshold-measure",
        "latency",
        "--threshold-test",
        test,
        "--threshold-min-sample-size",
        str(minimum),
        "--threshold-max-sample-size",
        str(maximum),
        "--threshold-upper-boundary",
        str(upper),
    ] + (["--threshold-metric", metric] if metric != "value" else [])


def report_links(uploaded):
    """Return the report URL and the chart URLs for an uploaded Bencher report."""
    project = quote(uploaded["project"]["slug"], safe="")
    report_id = str(UUID(uploaded["uuid"]))
    results = [result for iteration in uploaded["results"] for result in iteration]
    benchmarks = list(
        dict.fromkeys(str(UUID(result["benchmark"]["uuid"])) for result in results)
    )
    measures = list(
        dict.fromkeys(
            str(UUID(measure["measure"]["uuid"]))
            for result in results
            for measure in result["measures"]
        )
    )
    if not project or not benchmarks or not measures:
        raise ValueError("Bencher report has no chart data")
    query = {
        "branches": str(UUID(uploaded["branch"]["uuid"])),
        "heads": str(UUID(uploaded["branch"]["head"]["uuid"])),
        "testbeds": str(UUID(uploaded["testbed"]["uuid"])),
        "metrics": report_metric(uploaded.get("bmf_version", 0)),
        "report": report_id,
    }
    for field in ("start_time", "end_time"):
        instant = datetime.fromisoformat(uploaded[field].replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("Bencher report time has no timezone")
        query[field] = int(instant.timestamp() * 1000)
    if query["end_time"] < query["start_time"]:
        raise ValueError("Bencher report times are reversed")
    # Bencher queries at most eight entries per dimension and 64 combinations.
    # shortcut: split variant filters too if a chart exceeds 64 variant/measure lines.
    charts = [
        f"https://bencher.dev/perf/{project}?"
        + urlencode(
            {
                **query,
                "benchmarks": ",".join(benchmarks[b : b + 8]),
                "measures": ",".join(measures[m : m + 8]),
            }
        )
        for b in range(0, len(benchmarks), 8)
        for m in range(0, len(measures), 8)
    ]
    return f"https://bencher.dev/console/projects/{project}/reports/{report_id}", charts


def run_bencher(command):
    """Run `bencher` and return its exit code and report links, if any."""
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    try:
        links = report_links(json.loads(result.stdout))
    except (ValueError, KeyError, TypeError, AttributeError):
        if not result.returncode:
            raise ValueError("Invalid Bencher report response") from None
        links = None
    if result.returncode:
        # Captured output can contain credentials. Never copy it into logs or checks.
        print(f"::error::Bencher command exited with code {result.returncode}.")
    return result.returncode, links


def upload(directory, run, project, policy, ci_id, bed, pr):
    """Upload to Bencher, comparing a PR head with a base from the same runner."""
    key, token = os.environ.get("INPUT_API_KEY"), os.environ.get("INPUT_API_TOKEN")
    if bool(key) == bool(token):
        raise ValueError("Configure exactly one Bencher API key or API token")
    credentials = ["--key" if key else "--token", key or token]
    metric = project_metric(project, credentials)
    common = [
        "bencher",
        "run",
        "--project",
        project,
        *credentials,
        "--testbed",
        bed,
        "--adapter",
        "python_pytest",
        "--format",
        "json",
        "--quiet",
    ]
    reports = {}
    options = ["--thresholds-reset"]
    if pr:
        number, base_sha = pr
        branch = f"pr-{number}"
        baseline = f"{branch}-base-{run['id']}-{run['run_attempt']}"
        result, reports["Base"] = run_bencher(
            common
            + [
                "--branch",
                baseline,
                "--hash",
                base_sha,
                "--file",
                str(directory / "baseline_results.json"),
            ],
        )
        if result:
            return result, reports
        options += [
            "--start-point",
            baseline,
            "--start-point-hash",
            base_sha,
            "--start-point-reset",
        ]
        if policy == "percentage":
            options += threshold("percentage", 1, 1, 0.25, metric)
            options += ["--ci-only-on-alert", "--ci-number", str(number)]
    else:
        branch = run["head_branch"]
        options += threshold("t_test", 10, 64, 0.99, metric)
    if not pr or policy == "percentage":
        options += ["--err", "--github-actions", os.environ["GH_TOKEN"]]
        if ci_id:
            options += ["--ci-id", ci_id]
    result, reports["PR head" if pr else "Head"] = run_bencher(
        common
        + [
            "--branch",
            branch,
            "--hash",
            run["head_sha"],
            *options,
            "--file",
            str(directory / "benchmark_results.json"),
        ],
    )
    return result, reports


def report(directory, run, repository, project, policy, ci_id):
    """Upload the downloaded results if they are usable and summarize the outcome."""
    is_pr = run["event"] == "pull_request"
    pr = pull_request(directory, run, repository) if is_pr else None
    if is_pr and not pr:
        summarize("Skipped measurements for an outdated pull request head.")
        return 0
    head = read_json(directory, "benchmark_results.json")
    reason = None
    if not (directory / "runner_metadata.json").exists():
        reason = "The producer did not record its runner and benchmark harness."
    else:
        bed = testbed(
            head, read_json(directory, "runner_metadata.json"), run["head_sha"]
        )
    if not reason and pr:
        reason = (
            comparison_reason(
                head, read_json(directory, "baseline_results.json"), pr[1]
            )
            if (directory / "baseline_results.json").exists()
            else "The base run did not produce benchmark results."
        )
    if reason:
        message = (
            f"{reason} No performance comparison was made. See the producer artifact."
        )
        summarize(message)
        if pr:
            neutral(repository, run, "PR comparison is unavailable", message)
        return 0
    result, reports = upload(directory, run, project, policy, ci_id, bed, pr)
    # Bencher overwrites the step summary, so explain the policy after uploading.
    if pr:
        message = (
            f"Measured {len(head['benchmarks'])} benchmarks at the base and PR "
            "revisions "
            "on the same runner, using the PR head's harness and dependencies. "
        )
        if policy == "informational":
            message += (
                "These measurements are informational. No regression gate was applied."
            )
        else:
            message += "The alert tolerance is a 25% latency increase."
        message += " Runner load and cache state can still vary."
    else:
        message = (
            "Historical alerts use a 99% t-test with 10 to 64 previous measurements."
        )
    message += " Charts and alerts use the latency mean."
    ignored = sum(
        item["fullname"].endswith("_bencher_ignore") for item in head["benchmarks"]
    )
    if ignored:
        message += (
            f" {ignored} benchmarks explicitly suppress alerts but retain measurements."
        )
    if result:
        message += " Bencher did not complete successfully. See the reporting log."
    for label, links in reports.items():
        if links:
            report_url, charts = links
            chart_links = ", ".join(
                f"[chart {number}]({url})" for number, url in enumerate(charts, 1)
            )
            message += (
                f"\n\n- {label}: {chart_links}, "
                f"[report (sign-in required)]({report_url})"
            )
    summarize(message)
    if pr and policy == "informational":
        title = (
            "Measurement upload failed" if result else "Informational PR measurements"
        )
        head_links = reports.get("PR head")
        neutral(
            repository,
            run,
            title,
            message,
            informational=True,
            details_url=head_links[1][0] if head_links else None,
        )
    return result


def main():
    """Run the action for a `workflow_run` event and return the exit code."""
    if os.environ["GITHUB_EVENT_NAME"] != "workflow_run":
        raise ValueError("This action requires a workflow_run event")
    event = json.loads(
        Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
    )
    run = event["workflow_run"]
    if run["event"] not in ("pull_request", "push"):
        raise ValueError("Unsupported benchmark producer event")
    project, policy = os.environ["INPUT_PROJECT"], os.environ["INPUT_PR_POLICY"]
    if policy not in ("percentage", "informational"):
        raise ValueError("Unknown PR policy")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", project):
        raise ValueError("Invalid Bencher project slug")
    repository = os.environ["GITHUB_REPOSITORY"]
    with tempfile.TemporaryDirectory(
        prefix="bencher-", dir=os.environ["RUNNER_TEMP"]
    ) as temp:
        directory = Path(temp)
        if not download(repository, run, os.environ["INPUT_ARTIFACT_NAME"], directory):
            summarize(
                "The producer has no current benchmark artifact. Nothing was uploaded."
            )
            return 0
        return report(
            directory, run, repository, project, policy, os.environ["INPUT_CI_ID"]
        )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        ValueError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ):
        # Subprocess exception strings can contain credential-bearing arguments.
        print(
            "::error::Benchmark reporting failed. "
            "Check the producer data and reporting log."
        )
        raise SystemExit(1) from None
