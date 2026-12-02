from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yamlrocks

FAKE_CLI = """
import json
import os
import sys
from pathlib import Path

command = Path(sys.argv[0]).name
args = sys.argv[1:]
if command == "conda" and args[0] != "build":
    sys.exit(0)
if command == "gh":
    sys.exit("unexpected GitHub CLI invocation")
stage = "upload" if command == "anaconda" else "test" if "--test" in args else "build"
with open("events.jsonl", "a") as events:
    events.write(json.dumps({"stage": stage, "args": args}) + "\\n")
if os.environ["FAIL_STAGE"] == stage:
    sys.exit("simulated " + stage + " failure")
if stage == "build":
    directory = Path("pkgs/linux-64")
    directory.mkdir(parents=True)
    packages = [directory / name for name in (
        "demo-1.0-py310_0.conda",
        "demo-1.0-py311_0.tar.bz2",
        "unrelated-1.0-0.conda",
    )]
    for package in packages:
        package.touch()
else:
    packages = [Path(arg) for arg in args if arg.endswith((".conda", ".tar.bz2"))]
    if not packages or any(not package.is_file() for package in packages):
        sys.exit("expected existing package archives")
for package in packages:
    tested = package.with_name(package.name + ".tested")
    if stage == "upload" and not tested.is_file():
        sys.exit("attempted upload before package tests passed")
    if stage == "test" or stage == "build" and "--no-test" not in args:
        tested.touch()
"""


@pytest.mark.parametrize(
    ("test_after_build", "upload", "fail_stage", "expected_stages"),
    [
        (None, "true", "", ["build", "upload"]),
        ("true", "true", "", ["build", "test", "upload"]),
        ("true", "true", "test", ["build", "test"]),
        ("true", "true", "build", ["build"]),
        ("true", "false", "", ["build", "test"]),
    ],
    ids=["default", "deferred", "test-fails", "build-fails", "without-upload"],
)
def test_canary_tests_packages_before_upload(
    tmp_path: Path,
    test_after_build: str | None,
    upload: str,
    fail_stage: str,
    expected_stages: list[str],
) -> None:
    action = yamlrocks.loads(Path(__file__).with_name("action.yml").read_bytes())
    step = next(step for step in action["runs"]["steps"] if step.get("id") == "build")
    inputs = {
        name: definition.get("default", "")
        for name, definition in action["inputs"].items()
    }
    inputs.update(
        {
            "package-name": "demo",
            "subdir": "linux-64",
            "conda-build-arguments": "-c build-channel --override-channels",
            "anaconda-org-channel": "canary",
            "upload": upload,
        }
    )
    if test_after_build is not None:
        inputs["test-after-build"] = test_after_build
    env = {}
    for name, expression in step["env"].items():
        match = re.fullmatch(r"\$\{\{ inputs\.(.+) \}\}", expression)
        env[name] = inputs[match[1]] if match else ""

    (tmp_path / "recipe").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command in ("conda", "anaconda", "gh"):
        executable = bin_dir / command
        executable.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
        executable.chmod(0o755)
    script = tmp_path / "build.sh"
    script.write_text(step["run"])

    result = subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env={
            **os.environ,
            **env,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAIL_STAGE": fail_stage,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    if fail_stage:
        assert result.returncode != 0, result.stderr
        assert f"simulated {fail_stage} failure" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
    ]
    assert [event["stage"] for event in events] == expected_stages

    build_args = events[0]["args"]
    assert ("--no-test" in build_args) == (test_after_build == "true")
    assert ("--no-anaconda-upload" in build_args) == (test_after_build == "true")
    for event in events:
        args = event["args"]
        if event["stage"] in ("build", "test"):
            assert "--croot=./pkgs" in args
            assert args[args.index("-m") + 1] == "recipe/conda_build_config.yaml"
            assert args[args.index("-c") + 1] == "build-channel"
            assert "--override-channels" in args
        if event["stage"] in ("test", "upload"):
            assert {arg for arg in args if arg.endswith((".conda", ".tar.bz2"))} == {
                "./pkgs/linux-64/demo-1.0-py310_0.conda",
                "./pkgs/linux-64/demo-1.0-py311_0.tar.bz2",
            }
