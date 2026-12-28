from __future__ import annotations

import json
import sys
from argparse import ArgumentTypeError, Namespace
from contextlib import nullcontext
from inspect import isgenerator
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
import yamlrocks
from github import GithubException, UnknownObjectException
from jinja2.environment import Environment
from jinja2.exceptions import TemplateNotFound
from jinja2.loaders import FileSystemLoader
from jinja2.runtime import DebugUndefined, StrictUndefined, Undefined
from jinja2.utils import missing
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from rich.console import Console
from rich.measure import Measurement
from rich.text import Text

from template_files import (
    ActionError,
    AuditContext,
    AuditEnvironment,
    AuditStubs,
    LocalRepository,
    TemplateState,
    dump_summary,
    expand_feature,
    fetch_mapping,
    get_output_text,
    get_summary_text,
    iterate_config,
    parse_args,
    parse_config,
    perror,
    print,
    read_config,
    read_lock,
    remove_file,
    split_documents,
    template_file,
    update_config,
    validate_dir,
    validate_file,
    write_lock,
)

if TYPE_CHECKING:
    from typing import Any, Final

    from pytest import CaptureFixture, MonkeyPatch
    from pytest_mocker import MockerFixture


ON_LINUX: Final = sys.platform == "linux"
DATA: Final = Path(__file__).parent / "data"
CONFIGS: Final = DATA / "configs"
SCHEMA: Final = Path(__file__).parent / "config.schema.json"
EXPECTED: Final = DATA / "expected"
TEMPLATES: Final = DATA / "templates"
UPSTREAM: Final = DATA / "upstream"

WARNING_EMOJI: Final = "\N{WARNING SIGN}\N{VARIATION SELECTOR-16}"
CROSS_MARK_EMOJI: Final = "\N{CROSS MARK}\N{VARIATION SELECTOR-16}"
CHECK_MARK_EMOJI: Final = "\N{WHITE HEAVY CHECK MARK}\N{VARIATION SELECTOR-16}"
BOOKS_EMOJI: Final = "\N{BOOKS}\N{VARIATION SELECTOR-16}"
PLUS_SIGN_EMOJI: Final = "\N{HEAVY PLUS SIGN}\N{VARIATION SELECTOR-16}"


@pytest.fixture
def console() -> Console:
    return Console(color_system="standard", width=100_000_000, record=True)


def ids(value: Any) -> Any:
    if isinstance(value, TemplateState):
        return value.value
    elif isinstance(value, Path):
        return str(Path(*value.parts[-2:]))
    return value


def test_print(capsys: CaptureFixture, console: Console) -> None:
    print("foo", console=console)
    stdout, stderr = capsys.readouterr()
    assert stdout == "foo\n"
    assert not stderr

    print("foo", style="bold", console=console)
    stdout, stderr = capsys.readouterr()
    assert stdout == "\x1b[1mfoo\x1b[0m\n"
    assert not stderr

    print("foo", style="bold yellow", indent=4, console=console)
    stdout, stderr = capsys.readouterr()
    assert stdout == "\x1b[1;33m    \x1b[0m\x1b[1;33mfoo\x1b[0m\n"
    assert not stderr


def test_perror(capsys: CaptureFixture, console: Console) -> None:
    perror("foo", console=console)
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert stderr == "\x1b[1;31mfoo\x1b[0m\n"

    perror("foo", style="bold", console=console)
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert stderr == "\x1b[1mfoo\x1b[0m\n"

    perror("foo", style="bold yellow", indent=4, console=console)
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert stderr == "\x1b[1;33m    \x1b[0m\x1b[1;33mfoo\x1b[0m\n"


def test_TemplateState() -> None:
    assert set(TemplateState.__members__.values()) == {
        TemplateState.UNUSED,
        TemplateState.MISSING,
        TemplateState.USED,
        TemplateState.CONTEXT,
        TemplateState.OPTIONAL,
    }


@pytest.mark.parametrize(
    "count,expected",
    [
        (-2, TemplateState.MISSING),
        (-1, TemplateState.MISSING),
        (0, TemplateState.UNUSED),
        (1, TemplateState.USED),
        (2, TemplateState.USED),
    ],
    ids=ids,
)
def test_TemplateState_from_count(count: int, expected: TemplateState) -> None:
    assert TemplateState.from_count(count) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (Undefined(), TemplateState.MISSING),
        (StrictUndefined(), TemplateState.MISSING),
        (DebugUndefined(), TemplateState.MISSING),
        (missing, TemplateState.OPTIONAL),
        ("value", TemplateState.CONTEXT),
    ],
)
def test_TemplateState_from_value(value: Any, expected: TemplateState) -> None:
    assert TemplateState.from_value(value) == expected


@pytest.mark.parametrize(
    "state,emoji,style",
    [
        (TemplateState.UNUSED, ":warning-emoji:", "yellow"),
        (TemplateState.MISSING, ":cross_mark-emoji:", "red"),
        (TemplateState.USED, ":white_check_mark-emoji:", "green"),
        (TemplateState.CONTEXT, ":books-emoji:", "blue"),
        (TemplateState.OPTIONAL, ":heavy_plus_sign-emoji:", "yellow"),
    ],
    ids=ids,
)
def test_TemplateState_get_emoji_style(
    state: TemplateState, emoji: str, style: str
) -> None:
    assert state.emoji == emoji
    assert state.style == style


@pytest.mark.parametrize(
    "state,emoji,style",
    [
        (TemplateState.UNUSED, WARNING_EMOJI, "yellow"),
        (TemplateState.MISSING, CROSS_MARK_EMOJI, "red"),
        (TemplateState.USED, CHECK_MARK_EMOJI, "green"),
        (TemplateState.CONTEXT, BOOKS_EMOJI, "blue"),
        (TemplateState.OPTIONAL, PLUS_SIGN_EMOJI, "yellow"),
    ],
    ids=ids,
)
def test_TemplateState_rich_console(
    console: Console, state: TemplateState, emoji: str, style: str
) -> None:
    result = state.__rich_console__(console, console.options)
    assert isgenerator(result)
    expanded = list(result)
    assert len(expanded) == 1
    text = expanded[0]
    assert isinstance(text, Text)
    assert text.plain == f"{emoji} ({state.value})"
    assert text.spans[-1].style == style


@pytest.mark.parametrize(
    "state",
    [
        TemplateState.UNUSED,
        TemplateState.MISSING,
        TemplateState.USED,
        TemplateState.CONTEXT,
        TemplateState.OPTIONAL,
    ],
    ids=ids,
)
def test_TemplateState_rich_measure(console: Console, state: TemplateState) -> None:
    size = console.measure(state.emoji).maximum + 1 + 2 + len(state.value)
    assert state.__rich_measure__(console, console.options) == Measurement(size, size)


def test_AuditStubs(mocker: MockerFixture) -> None:
    environment = Environment()
    cache = {(None, "stub"): "placeholder"}
    audit = AuditStubs(environment, cache)

    count = mocker.spy(audit, "count")

    assert audit.get((None, "stub")) == "placeholder"
    assert count.call_count == 1
    assert audit.get((None, "missing")) is None
    assert count.call_count == 2


def test_AuditContext(mocker: MockerFixture) -> None:
    environment = Environment()
    context = AuditContext(environment, {}, None, {})
    context.vars["variable"] = (value := uuid4().hex)

    register = mocker.spy(context, "register")

    assert context.resolve_or_missing("variable") == value
    assert register.call_count == 1
    assert context.resolve_or_missing("missing") == missing
    assert register.call_count == 2


def test_AuditEnvironment() -> None:
    environment = AuditEnvironment(loader=FileSystemLoader(UPSTREAM))
    context = AuditContext(environment, {}, None, {})
    context.vars["variable"] = (value := uuid4().hex)

    with environment.audit(*(current := ("file", "src", "dst"))) as (stubs, variables):
        assert isinstance(stubs, dict) and not stubs
        assert isinstance(variables, dict) and not variables

        assert environment.current == current
        assert environment.stubs[current] is stubs
        assert environment.variables[current] is variables

        for _ in range(5):
            assert environment.get_template("stub")
        for _ in range(3):
            with pytest.raises(TemplateNotFound):
                environment.get_template("missing")
        assert context.resolve_or_missing("variable") == value
        assert context.resolve_or_missing("missing") == missing

        assert stubs["stub"] == +5
        assert stubs["missing"] == -3
        assert variables["variable"] == value
        assert variables["missing"] == missing


def test_AuditEnvironment_dedent() -> None:
    environment = AuditEnvironment()
    template = environment.from_string("{{ value | dedent }}")
    assert template.render(value="  first\n    second\n") == "first\n  second\n"
    assert template.render(value="") == ""


def test_AuditEnvironment_toyaml() -> None:
    environment = AuditEnvironment()
    template = environment.from_string("{{ value | toyaml }}")
    # block style by default; quoting is only inserted when YAML would
    # otherwise change the value
    assert template.render(value=["/a", "/b"]) == "- /a\n- /b"
    assert template.render(value=["true"]) == "- 'true'"
    assert template.render(value=[""]) == "- ''"
    assert template.render(value=[]) == "[]"
    assert template.render(value="conda") == "conda"
    # multi-line strings render as block scalars
    assert (
        template.render(value="docs/**\nnews/TEMPLATE")
        == "|-\n  docs/**\n  news/TEMPLATE"
    )
    assert (
        template.render(value={"exclude": "docs/**\nnews/TEMPLATE"})
        == "exclude: |-\n  docs/**\n  news/TEMPLATE"
    )


def test_AuditEnvironment_toyaml_flow() -> None:
    environment = AuditEnvironment()
    template = environment.from_string("{{ value | toyaml(true) }}")
    # flow=True inlines collections and multi-line strings
    assert template.render(value=["/a", "/b"]) == "[/a, /b]"
    assert template.render(value={"exclude": "/x"}) == "{exclude: /x}"
    assert (
        template.render(value="docs/**\nnews/TEMPLATE") == '"docs/**\\nnews/TEMPLATE"'
    )
    assert template.render(value="true") == "'true'"


def test_validate_file(tmp_path: Path) -> None:
    # directory
    with pytest.raises(ArgumentTypeError, match=r"not a valid file"):
        assert validate_file(tmp_path)

    # missing
    assert validate_file(tmp_path / "missing") is None

    # file
    (file := tmp_path / "file").write_text(uuid4().hex)
    assert validate_file(file) == file

    # permissions
    stat = file.stat()
    try:
        # make file unreadable
        file.chmod(0o000)
        with pytest.raises(ArgumentTypeError, match=r"not a valid file"):
            assert validate_file(tmp_path)
    finally:
        # cleanup so tmp_path can be removed
        file.chmod(stat.st_mode)


def test_validate_dir(tmp_path: Path) -> None:
    # directory
    assert validate_dir(tmp_path)

    # missing
    assert validate_dir(tmp_path / "missing")

    # file
    (path := tmp_path / "file").write_text(uuid4().hex)
    with pytest.raises(ArgumentTypeError, match=r"not a valid directory"):
        assert validate_dir(path) == path

    # permissions
    # TODO: not easy to test using either chmod or chown


def test_parse_args(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        assert parse_args([])

    (config := tmp_path / "config.yml").write_text("")
    with pytest.raises(SystemExit):
        assert parse_args([f"--config={config}"])

    (stubs := tmp_path / "stubs").mkdir()
    with pytest.raises(SystemExit):
        assert parse_args([f"--stubs={stubs}"])

    assert parse_args([f"--config={config}", f"--stubs={stubs}"]) == Namespace(
        config=config, stubs=stubs
    )


@pytest.mark.parametrize(
    "path,raises",
    [
        *[(path, False) for path in (CONFIGS / "valid").iterdir()],
        *[(path, True) for path in (CONFIGS / "invalid").iterdir()],
    ],
    ids=ids,
)
def test_read_config(path: Path, raises: bool) -> None:
    with pytest.raises(ValidationError) if raises else nullcontext():
        assert isinstance(read_config(path), list)


def test_read_config_documents() -> None:
    """Each YAML document is returned in order, without merging."""
    documents = read_config(CONFIGS / "valid/documents.yml")
    assert [doc.to_dict() for doc in documents] == [
        {"org/one": [{"src": "path/to/file", "dst": "path/to/file"}]},
        {
            "org/two": [
                {
                    "src": "path/to/other",
                    "dst": "path/to/other",
                    "with": {"variable": "value"},
                }
            ]
        },
    ]


@pytest.mark.parametrize(
    "content,documents",
    [
        pytest.param(
            "a/b:\n  - x\n---\nc/d:\n  - y\n",
            [{"a/b": ["x"]}, {"c/d": ["y"]}],
            id="two-documents",
        ),
        # empty documents and redundant separators are dropped
        pytest.param(
            "a/b:\n  - x\n---\n---\nc/d:\n  - y\n",
            [{"a/b": ["x"]}, {"c/d": ["y"]}],
            id="empty-between",
        ),
        pytest.param(
            "---\na/b:\n  - x\n",
            [{"a/b": ["x"]}],
            id="leading-separator",
        ),
        pytest.param(
            "a/b:\n  - x\n---\n",
            [{"a/b": ["x"]}],
            id="trailing-separator",
        ),
    ],
    ids=ids,
)
def test_read_config_corner_cases(tmp_path: Path, content: str, documents: list):
    """Handle empty documents and stray separators."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(content)
    assert [doc.to_dict() for doc in read_config(config_path)] == documents


@pytest.mark.parametrize(
    "content,documents",
    [
        pytest.param("", None, id="empty"),
        pytest.param("# only a comment\n", [[]], id="comment-only"),
        pytest.param("---\n", [[]], id="separator-only"),
        pytest.param("---\n---\n", [[]], id="two-separators"),
    ],
)
def test_read_config_empty_documents(
    tmp_path: Path, content: str, documents: list | None
) -> None:
    """Comment-only and separator-only chunks are empty documents; blank is not."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(content)
    if documents is None:
        with pytest.raises(ValidationError):
            read_config(config_path)
    else:
        assert [doc.to_dict() for doc in read_config(config_path)] == documents


def test_read_config_header_comment(tmp_path: Path) -> None:
    """A comment before the first separator is kept, not treated as an empty config."""
    config_path = tmp_path / "config.yml"
    config_path.write_text("# header comment\n---\na/b:\n  - x\n")
    documents = read_config(config_path)
    # the header chunk is preserved so rewrites keep the comment
    assert [doc.to_dict() for doc in documents] == [[], {"a/b": ["x"]}]


def test_read_config_rejects_sequence(tmp_path: Path) -> None:
    """A document that is a non-empty list is rejected, not silently ignored."""
    config_path = tmp_path / "config.yml"
    config_path.write_text("- a\n- b\n")
    with pytest.raises(ValidationError):
        read_config(config_path)


def test_split_documents() -> None:
    """Documents are split on separator lines, keeping their separators."""
    assert split_documents(b"a/b:\n---\nc/d:\n") == [
        b"a/b:\n",
        b"---\nc/d:\n",
    ]
    assert split_documents(b"a/b:\n...\nc/d:\n") == [
        b"a/b:\n",
        b"---\nc/d:\n",
    ]
    assert split_documents(b"a/b:\n") == [b"a/b:\n"]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"a/b:\n  - x\n---\nc/d:\n  - y\n", id="lf"),
        pytest.param(
            b"a/b:\n  - x\r\n--- # second\r\nc/d:\n  - y\r\n",
            id="crlf-separator-comment",
        ),
    ],
)
def test_split_documents_round_trip(raw: bytes) -> None:
    """Splitting and re-joining multi-document content is lossless."""
    parts = split_documents(raw)
    assert b"".join(parts) == raw
    docs = [yamlrocks.loads(part, option=yamlrocks.OPT_ROUND_TRIP) for part in parts]
    assert [doc.to_dict() for doc in docs] == [{"a/b": ["x"]}, {"c/d": ["y"]}]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"a/b:\n  - x\r\n---\r\nc/d:\n  - y\r\n", id="crlf"),
        pytest.param(
            b"a/b:\n  - x\n--- # second\nc/d:\n  - y\n", id="separator-comment"
        ),
        pytest.param(
            b"a/b:\n  - x\n--- \nc/d:\n  - y\n", id="separator-trailing-space"
        ),
        pytest.param(b"a/b:\n  - x\n...\nc/d:\n  - y\n", id="end-marker"),
    ],
)
def test_read_config_document_boundaries(tmp_path: Path, content: bytes) -> None:
    """Separators with CRLF, comments, whitespace, or `...` split documents."""
    config_path = tmp_path / "config.yml"
    config_path.write_bytes(content)
    assert [doc.to_dict() for doc in read_config(config_path)] == [
        {"a/b": ["x"]},
        {"c/d": ["y"]},
    ]


def test_config_schema_rejects_unknown_entry_key(tmp_path: Path) -> None:
    """Unknown entry keys are typos, not extensions."""
    config_path = tmp_path / "config.yml"
    config_path.write_text("org/repo:\n  - src: x\n    dts: y\n")
    with pytest.raises(ValidationError):
        read_config(config_path)


def test_config_schema_configs() -> None:
    """The generic schema accepts the fixtures whose failures happen at sync time."""
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))

    for directory in ("valid", "inconsistent"):
        for path in (CONFIGS / directory).iterdir():
            documents = read_config(path)
            assert documents, path
            for document in documents:
                assert validator.is_valid(document.to_dict()), path

    # all `invalid` fixtures fail the generic schema
    for path in (CONFIGS / "invalid").iterdir():
        with pytest.raises(ValidationError):
            read_config(path)


@pytest.mark.parametrize(
    "upstream",
    [
        "conda/conda-build",
        "conda/conda",
        "conda/staged-recipes",
        ".github/template-files",
    ],
    ids=["dash", "plain", "plain-dash", "local"],
)
def test_config_schema_upstream_names(upstream: str) -> None:
    """Upstream names may contain dashes and dots (e.g. `conda/conda-build`)."""
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    assert validator.is_valid({upstream: ["path/to/file"]})


@pytest.mark.parametrize(
    "upstream",
    ["conda", "owner/repo/extra", "spaces here/repo"],
    ids=["no-slash", "too-many-slashes", "spaces"],
)
def test_config_schema_invalid_upstream_names(upstream: str) -> None:
    """Reject names that are neither `owner/repo` nor a local directory."""
    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    assert not validator.is_valid({upstream: ["path/to/file"]})


@pytest.mark.parametrize(
    "path,config,raises",
    [
        *[(path, None, False) for path in (CONFIGS / "valid").iterdir()],
        *[(path, None, True) for path in (CONFIGS / "inconsistent").iterdir()],
        pytest.param(None, {"org/repo": [1]}, True, id="cannot parse number"),
        pytest.param(None, {"org/repo": [True]}, True, id="cannot parse bool"),
    ],
    ids=ids,
)
def test_parse_config(path: Path | None, config: dict | None, raises: bool) -> None:
    # read config from path
    if path:
        config = yamlrocks.loads(path.read_bytes())
    # either path or config must be provided
    assert config is not None

    for repo, files in config.items():
        for file in files:
            # feature entries are expanded against the mapping, not parsed
            if isinstance(file, dict) and "feature" in file:
                continue
            with pytest.raises(ActionError) if raises else nullcontext():
                assert parse_config(file)


def test_fetch_mapping(tmp_path: Path) -> None:
    repo = LocalRepository(tmp_path)
    assert fetch_mapping(repo) == {}
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "features.yml").write_text(
        "on_demand_release:\n"
        "  - src: templates/releases/RELEASE.md\n"
        "    dst: RELEASE.md\n"
    )
    assert fetch_mapping(repo) == {
        "on_demand_release": [
            {"src": "templates/releases/RELEASE.md", "dst": "RELEASE.md"}
        ]
    }
    (tmp_path / "templates" / "features.yml").write_text(
        "cadence_release: not-a-list\n"
    )
    with pytest.raises(ValueError):
        fetch_mapping(repo)
    (tmp_path / "templates" / "features.yml").write_text("- a\n")
    with pytest.raises(ValueError):
        fetch_mapping(repo)


def test_iterate_config_malformed_mapping(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    write_mapping(upstream, "- not a mapping\n")
    config_path = tmp_path / "config.yml"
    config_path.write_text(".upstream:\n  - feature: on_demand_release\n")

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors >= 1
    assert removals == []
    _, stderr = capsys.readouterr()
    assert ".upstream" in stderr


def test_expand_feature() -> None:
    mapping = {
        "on_demand_release": [
            {"src": "x"},
            {"src": "y", "with": {"on_demand": True}},
        ]
    }
    assert (
        expand_feature({"feature": "on_demand_release"}, mapping)
        == mapping["on_demand_release"]
    )
    assert expand_feature(
        {"feature": "on_demand_release", "with": {"v": 1}}, mapping
    ) == [
        {"src": "x", "with": {"v": 1}},
        {"src": "y", "with": {"on_demand": True, "v": 1}},
    ]
    for item in (
        {"feature": "weekly"},
        {"feature": 1},
        {"frobnicate": "on_demand_release"},
    ):
        with pytest.raises(ActionError):
            expand_feature(item, mapping)


def test_remove_file(tmp_path: Path, capsys: CaptureFixture) -> None:
    # directory
    assert remove_file(tmp_path) == 1
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert "Failed to remove" in stderr

    # missing
    assert remove_file(tmp_path / "missing") == 0
    stdout, stderr = capsys.readouterr()
    assert "already removed" in stdout
    assert not stderr

    # file
    (file := tmp_path / "file").touch()
    assert remove_file(file) == 0
    stdout, stderr = capsys.readouterr()
    assert "removed" in stdout

    # permissions
    (file := tmp_path / "file").touch()
    stat = tmp_path.stat()
    try:
        # make directory unreadable
        tmp_path.chmod(0o000)
        assert remove_file(file) == 1
        stdout, stderr = capsys.readouterr()
        assert not stdout
        assert "Failed to remove" in stderr
    finally:
        # cleanup so tmp_path can be removed
        tmp_path.chmod(stat.st_mode)


def test_template_file(tmp_path: Path, capsys: CaptureFixture) -> None:
    environment = AuditEnvironment(loader=FileSystemLoader(UPSTREAM))
    current = LocalRepository(tmp_path)
    upstream = LocalRepository(UPSTREAM)

    # template without errors
    assert template_file(
        environment,
        current,
        upstream,
        "success",
        tmp_path / "out",
        {"variable": "value"},
    ) == (0, False)
    stdout, stderr = capsys.readouterr()
    assert stdout
    assert not stderr

    # template with missing context
    assert template_file(
        environment, current, upstream, "success", tmp_path / "out", {}
    ) == (1, False)
    stdout, stderr = capsys.readouterr()
    assert stdout
    assert stderr

    # missing source: remove dst and mark the config entry obsolete
    assert template_file(
        environment, current, upstream, "missing", tmp_path / "out", {}
    ) == (0, True)
    assert not (tmp_path / "out").exists()
    stdout, stderr = capsys.readouterr()
    assert not stderr
    assert "removed" in next(
        line for line in stdout.splitlines() if "not found" in line
    )

    # missing source and missing destination
    assert template_file(
        environment, current, upstream, "missing", tmp_path / "out", {}
    ) == (0, True)
    stdout, stderr = capsys.readouterr()
    assert not stderr
    assert "already removed" in next(
        line for line in stdout.splitlines() if "not found" in line
    )

    # template python error
    assert template_file(
        environment, current, upstream, "python_error", tmp_path / "out", {}
    ) == (1, False)
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert stderr

    # template error
    assert template_file(
        environment, current, upstream, "template_error", tmp_path / "out", {}
    ) == (1, False)
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert stderr


@pytest.mark.parametrize("test_after_build", [False, True])
@pytest.mark.parametrize("conda_build_arguments", ["", "-c conda-canary/label/dev"])
def test_template_file_removes_conditional_markers(
    tmp_path: Path, test_after_build: bool, conda_build_arguments: str
) -> None:
    (tmp_path / "template.yml").write_text(
        "with:\n"
        "  # Keep this comment.\n"
        "  # template-files-if [%- if test_after_build %]\n"
        "  test-after-build: 'true'\n"
        "  # template-files-endif [%- endif %]\n"
        "  # template-files-if [%- if conda_build_arguments %]\n"
        "  conda-build-arguments: [[ conda_build_arguments ]]\n"
        "  # template-files-endif [%- endif %]\n"
        "  upload: dry-run\n"
    )
    environment = AuditEnvironment(
        block_start_string="[%",
        block_end_string="%]",
        variable_start_string="[[",
        variable_end_string="]]",
        keep_trailing_newline=True,
    )
    repository = LocalRepository(tmp_path)
    dst = tmp_path / "out.yml"

    assert template_file(
        environment,
        repository,
        repository,
        "template.yml",
        dst,
        {
            "test_after_build": test_after_build,
            "conda_build_arguments": conda_build_arguments,
        },
    ) == (0, False)

    expected = "with:\n  # Keep this comment.\n"
    if test_after_build:
        expected += "  test-after-build: 'true'\n"
    if conda_build_arguments:
        expected += "  conda-build-arguments: -c conda-canary/label/dev\n"
    expected += "  upload: dry-run\n"
    assert dst.read_text() == expected


@pytest.mark.parametrize(
    "content,expected",
    [
        ("# template-files-if", ""),
        ("before\n  # template-files-endif \t", "before\n"),
        (
            (
                "# template-files-set\n# template-files-else\n\n"
                "run: |\n"
                "  # template-files-raw\n"
                "  [[ -f file ]] && echo hello\n"
                "  # template-files-endraw\n"
            ),
            "\nrun: |\n  [[ -f file ]] && echo hello\n",
        ),
        (
            (
                "# template-files-if explanation\n"
                "value: true  # template-files-endif\n"
                "text: '# template-files-else'\n"
                "# An ordinary comment.\n\n"
                "last line without newline"
            ),
            (
                "# template-files-if explanation\n"
                "value: true  # template-files-endif\n"
                "text: '# template-files-else'\n"
                "# An ordinary comment.\n\n"
                "last line without newline"
            ),
        ),
        # adjacent source lines collapse stacked markers onto one rendered line
        ("# template-files-set# template-files-if\nvalue\n", "value\n"),
        ("# template-files-set # template-files-if\nvalue\n", "value\n"),
    ],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_template_file_removes_only_marker_lines(
    tmp_path: Path, content: str, expected: str, newline: str
) -> None:
    (tmp_path / "template").write_text(content)
    environment = AuditEnvironment(keep_trailing_newline=True, newline_sequence=newline)
    repository = LocalRepository(tmp_path)
    dst = tmp_path / "out"

    assert template_file(environment, repository, repository, "template", dst, {}) == (
        0,
        False,
    )
    assert dst.read_bytes() == expected.replace("\n", newline).encode()


def test_template_file_markers(tmp_path: Path) -> None:
    environment = AuditEnvironment(
        loader=FileSystemLoader(TEMPLATES),
        block_start_string="[%",
        block_end_string="%]",
        variable_start_string="[[",
        variable_end_string="]]",
        comment_start_string="[#",
        comment_end_string="#]",
        keep_trailing_newline=True,
    )
    repository = LocalRepository(TEMPLATES)

    assert template_file(
        environment, repository, repository, "markers", tmp_path / "out", {}
    ) == (0, False)
    assert (tmp_path / "out").read_text() == (
        EXPECTED / "success" / "markers"
    ).read_text()


def test_template_file_fetch_error(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    environment = AuditEnvironment(loader=FileSystemLoader(UPSTREAM))
    current = LocalRepository(tmp_path)
    upstream = LocalRepository(UPSTREAM)
    dst = tmp_path / "out"
    dst.write_text("existing")

    def fail(src: str) -> None:
        raise GithubException(500, "boom")

    # failed fetches other than a missing source must not delete dst
    monkeypatch.setattr(upstream, "get_contents", fail)
    assert template_file(environment, current, upstream, "success", dst, {}) == (
        1,
        False,
    )
    assert dst.read_text() == "existing"
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert "Failed to fetch" in stderr


def test_update_config_format(tmp_path: Path) -> None:
    """Rewriting keeps one `---` line between documents and a final newline."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "# header\n"
        ".one:\n"
        "  - src: keep\n"
        "    dst: a\n"
        "  - src: gone\n"
        "    dst: b\n"
        "---\n"
        ".two:\n"
        "  - src: keep\n"
        "    dst: c\n"
    )

    documents = read_config(config_path)
    # drop the second entry of the first document
    assert update_config(config_path, documents, [(0, ".one", 1)]) == 0
    assert config_path.read_text() == (
        "# header\n"
        ".one:\n"
        "  - src: keep\n"
        "    dst: a\n"
        "---\n"
        ".two:\n"
        "  - src: keep\n"
        "    dst: c\n"
    )


def test_update_config_preserves_separator(tmp_path: Path) -> None:
    """Rewriting keeps a separator comment and does not invent a blank line."""
    config_path = tmp_path / "config.yml"
    config_path.write_bytes(
        b".one:\n"
        b"  - src: keep\n"
        b"    dst: a\n"
        b"  - src: gone\n"
        b"    dst: b\n"
        b"--- # second\n"
        b".two:\n"
        b"  - src: keep\n"
        b"    dst: c\n"
    )

    documents = read_config(config_path)
    # drop the second entry of the first document
    assert update_config(config_path, documents, [(0, ".one", 1)]) == 0
    assert config_path.read_bytes() == (
        b".one:\n"
        b"  - src: keep\n"
        b"    dst: a\n"
        b"--- # second\n"
        b".two:\n"
        b"  - src: keep\n"
        b"    dst: c\n"
    )


def test_update_config_anchor(tmp_path: Path, capsys: CaptureFixture) -> None:
    config_path = tmp_path / "config.yml"
    original = (
        ".upstream:\n"
        "  - src: missing\n"
        "    dst: a\n"
        "    with: &vars\n"
        "      variable: value\n"
        "  - src: keep\n"
        "    dst: b\n"
        "    with: *vars\n"
    )
    config_path.write_text(original)

    # dropping an anchor that is still referenced must not corrupt the config
    documents = read_config(config_path)
    assert update_config(config_path, documents, [(0, ".upstream", 0)]) == 1
    assert config_path.read_text() == original
    _, stderr = capsys.readouterr()
    assert "anchor" in stderr


def test_update_config_invalid_yaml(tmp_path: Path, capsys: CaptureFixture) -> None:
    config_path = tmp_path / "config.yml"
    original = "a: [unclosed\n"
    config_path.write_text(original)

    # parsing now happens once in `read_config`
    with pytest.raises(yamlrocks.YAMLRocksError):
        read_config(config_path)
    assert config_path.read_text() == original


def test_iterate_config(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "keep").write_text("keep")
    (tmp_path / ".other").mkdir()
    (tmp_path / "gone").write_text("gone")

    (config_path := tmp_path / "config.yml").write_text(
        "# leading comment\n"
        ".upstream:\n"
        "  # keep this entry\n"
        "  - src: keep\n"
        "    dst: keep.txt\n"
        "  # source was retired upstream\n"
        "  - src: missing\n"
        "    dst: gone\n"
        "  # destination is already gone\n"
        "  - dst: absent.txt\n"
        "    remove: true\n"
        "\n"
        "# empty after cleanup\n"
        ".other:\n"
        "  - dst: absent2.txt\n"
        "    remove: true\n"
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0

    # destination handling
    assert (tmp_path / "keep.txt").read_text() == "keep"
    assert not (tmp_path / "gone").exists()
    assert removals == [
        ("", Path("gone"), "missing"),
        ("", Path("absent.txt"), None),
        ("", Path("absent2.txt"), None),
    ]

    # obsolete entries are gone, everything else (including comments) is kept
    assert [doc.to_dict() for doc in read_config(config_path)] == [
        {".upstream": [{"src": "keep", "dst": "keep.txt"}]}
    ]
    config_text = config_path.read_text()
    assert config_text.startswith("# leading comment\n")
    assert "keep this entry" in config_text
    assert "retired upstream" not in config_text

    stdout, stderr = capsys.readouterr()
    assert "not found" in stdout
    assert "already removed" in stdout
    assert "Removed obsolete entries" in stdout
    assert not stderr


def test_iterate_config_multiple_documents(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "one").write_text("one")
    (upstream / "two").write_text("two")

    # sections are separate documents, applied sequentially
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "# yaml-language-server: $schema=one.json\n"
        ".upstream:\n"
        "  - src: one\n"
        "    dst: one.txt\n"
        "---\n"
        "# yaml-language-server: $schema=two.json\n"
        ".upstream:\n"
        "  - src: two\n"
        "    dst: two.txt\n"
        "  # source was retired upstream, dropped from its own document\n"
        "  - src: missing\n"
        "    dst: retired.txt\n"
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0
    assert (tmp_path / "one.txt").read_text() == "one"
    assert (tmp_path / "two.txt").read_text() == "two"
    assert removals == [("", Path("retired.txt"), "missing")]

    # each document keeps its own comment block and separator
    assert [doc.to_dict() for doc in read_config(config_path)] == [
        {".upstream": [{"src": "one", "dst": "one.txt"}]},
        {".upstream": [{"src": "two", "dst": "two.txt"}]},
    ]
    config_text = config_path.read_text()
    assert "---" in config_text
    assert "one.json" in config_text
    assert "two.json" in config_text

    stdout, stderr = capsys.readouterr()
    assert "Upstream `.upstream` is used more than once" in stdout
    assert not stderr


def test_iterate_config_duplicate_destination(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "one").write_text("one")
    (other := tmp_path / ".other").mkdir()
    (other / "two").write_text("two")

    # two upstreams target the same destination, the later one wins
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        ".upstream:\n"
        "  - src: one\n"
        "    dst: shared.txt\n"
        ".other:\n"
        "  - src: two\n"
        "    dst: shared.txt\n"
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, _, _ = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0
    assert (tmp_path / "shared.txt").read_text() == "two"
    stdout, _ = capsys.readouterr()
    assert "Destination `shared.txt` is used more than once" in stdout


def test_iterate_config_fetch_error(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (tmp_path / ".upstream").mkdir()
    (tmp_path / "kept").write_text("kept")
    config_path = tmp_path / "config.yml"
    config_path.write_text(".upstream:\n  - src: keep\n    dst: kept\n")

    original = LocalRepository.get_contents

    def fail(self: LocalRepository, src: str) -> None:
        if src != "templates/features.yml":
            raise GithubException(500, "boom")
        return original(self, src)

    # other fetch failures are errors and leave dst and the config untouched
    monkeypatch.setattr(LocalRepository, "get_contents", fail)
    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 1
    assert removals == []
    assert (tmp_path / "kept").read_text() == "kept"
    assert config_path.read_text() == ".upstream:\n  - src: keep\n    dst: kept\n"
    _, stderr = capsys.readouterr()
    assert "Failed to fetch" in stderr


def write_mapping(repo: Path, text: str) -> None:
    (repo / "templates").mkdir(exist_ok=True)
    (repo / "templates" / "features.yml").write_text(text)


def test_iterate_config_feature(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    (upstream / "templates" / "x").write_text("rendered-x")
    (upstream / "templates" / "y").write_text("rendered-y")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        ".upstream:\n  - feature: on_demand_release\n    with:\n      v: 1\n"
    )
    write_mapping(
        upstream,
        "on_demand_release:\n"
        "  - src: templates/x\n"
        "    dst: out-x\n"
        "    with:\n"
        "      on_demand: true\n"
        "  - src: templates/y\n"
        "    dst: out-y\n"
        "    with:\n"
        "      on_demand: true\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, rendered = iterate_config(
        config_path,
        read_config(config_path),
        None,
        environment,
        current,
    )
    assert errors == 0
    assert removals == []

    # the feature expands to each mapping entry, whose src is upstream-root-relative
    assert (tmp_path / "out-x").read_text() == "rendered-x"
    assert (tmp_path / "out-y").read_text() == "rendered-y"
    assert config_path.read_text().count("feature: on_demand_release") == 1

    # the summary names the toggle and every file it produced
    assert rendered == [
        ("on_demand_release", "out-x", {"on_demand": True, "v": 1}),
        ("on_demand_release", "out-y", {"on_demand": True, "v": 1}),
    ]
    assert read_lock(tmp_path / "lock.yml") == {
        "out-x": {
            "upstream": ".upstream",
            "src": "templates/x",
            "feature": "on_demand_release",
        },
        "out-y": {
            "upstream": ".upstream",
            "src": "templates/y",
            "feature": "on_demand_release",
        },
    }


@pytest.mark.parametrize("dst", ["RELEASE.md", ".github/workflows/prepare-release.yml"])
def test_iterate_feature_paths(
    tmp_path: Path,
    capsys: CaptureFixture,
    monkeypatch: MonkeyPatch,
    dst: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    # src is upstream-root-relative and dst is repo-root-relative in v2: the
    # mapping's `src` is read as-is, with no join onto the mapping's directory
    (upstream := tmp_path / ".upstream").mkdir()
    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text(".upstream:\n  - feature: on_demand_release\n")
    (upstream / "templates" / "releases").mkdir(parents=True)
    (upstream / "templates" / "releases" / "RELEASE.md").write_text("release doc")
    write_mapping(
        upstream,
        f"on_demand_release:\n  - src: templates/releases/RELEASE.md\n    dst: {dst}\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path,
        read_config(config_path),
        None,
        environment,
        current,
    )
    assert errors == 0
    assert removals == []

    assert (tmp_path / dst).read_text() == "release doc"
    # written to the repo-root dst, never nested beside the mapping or source
    assert not (upstream / dst).exists()
    assert not (upstream / "templates" / dst).exists()
    assert not (tmp_path / "templates" / dst).exists()


def test_iterate_feature_partial_removal(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    (upstream / "templates" / "keep.md").write_text("release doc")

    # header comment survives; the mapping lives in the upstream
    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text("# header\n.upstream:\n  - feature: on_demand_release\n")
    write_mapping(
        upstream,
        "on_demand_release:\n"
        "  - src: templates/keep.md\n"
        "    dst: RELEASE.md\n"
        "  - src: templates/gone.md\n"
        "    dst: EXTRAS.md\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, rendered = iterate_config(
        config_path,
        read_config(config_path),
        None,
        environment,
        current,
    )
    assert errors == 0

    # the surviving entry is written; the missing one is only reported as removed
    assert (tmp_path / "RELEASE.md").read_text() == "release doc"
    assert not (tmp_path / "EXTRAS.md").exists()
    assert removals == [("on_demand_release", Path("EXTRAS.md"), "templates/gone.md")]
    assert rendered == [("on_demand_release", "RELEASE.md", {})]

    # a partial removal leaves the feature in the config (and its header)
    assert "feature: on_demand_release" in config_path.read_text()
    assert config_path.read_text().startswith("# header\n")

    # the lock drops the file that is no longer produced
    assert read_lock(tmp_path / "lock.yml") == {
        "RELEASE.md": {
            "upstream": ".upstream",
            "src": "templates/keep.md",
            "feature": "on_demand_release",
        }
    }


def test_iterate_feature_full_removal(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    (upstream / "templates" / "keep").write_text("keep")

    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text(
        "# header\n"
        ".upstream:\n"
        "  - feature: on_demand_release\n"
        "  - src: templates/keep\n"
        "    dst: keep.txt\n"
    )
    write_mapping(
        upstream,
        "on_demand_release:\n"
        "  - src: templates/gone-a.md\n"
        "    dst: RELEASE.md\n"
        "  - src: templates/gone-b.md\n"
        "    dst: EXTRAS.md\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, rendered = iterate_config(
        config_path,
        read_config(config_path),
        None,
        environment,
        current,
    )
    assert errors == 0
    assert rendered == []

    # every feature file is missing, so nothing is produced
    assert not (tmp_path / "RELEASE.md").exists()
    assert not (tmp_path / "EXTRAS.md").exists()
    assert (tmp_path / "keep.txt").read_text() == "keep"

    # a full removal drops the feature block but keeps the ordinary entry
    assert [doc.to_dict() for doc in read_config(config_path)] == [
        {".upstream": [{"src": "templates/keep", "dst": "keep.txt"}]}
    ]
    assert config_path.read_text().startswith("# header\n")

    # each removed feature file names its toggle, with repo-root-relative dst
    assert removals == [
        ("on_demand_release", Path("RELEASE.md"), "templates/gone-a.md"),
        ("on_demand_release", Path("EXTRAS.md"), "templates/gone-b.md"),
    ]

    # the lock keeps only the still-produced literal file
    assert read_lock(tmp_path / "lock.yml") == {
        "keep.txt": {"upstream": ".upstream", "src": "templates/keep"}
    }


def test_iterate_feature_error_keeps_block(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text("# header\n.upstream:\n  - feature: on_demand_release\n")
    write_mapping(
        upstream,
        "on_demand_release:\n"
        "  - src: templates/gone.md\n"
        "    dst: RELEASE.md\n"
        "  - only: nonsense\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path,
        read_config(config_path),
        None,
        environment,
        current,
    )

    # one entry errors while the other is obsolete
    assert errors == 1
    assert removals == [("on_demand_release", Path("RELEASE.md"), "templates/gone.md")]

    # an erroring entry must not make a partial block look fully obsolete
    assert "feature: on_demand_release" in config_path.read_text()

    # nothing is owned, so the lock is empty
    assert read_lock(tmp_path / "lock.yml") == {}


def test_summary_lists_feature_files(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    (upstream / "templates" / "doc.md").write_text("release {{ placeholder }}")

    config_path = tmp_path / "config.yml"
    config_path.write_text(".upstream:\n  - feature: on_demand_release\n")
    write_mapping(
        upstream,
        "on_demand_release:\n"
        "  - src: templates/doc.md\n"
        "    dst: RELEASE.md\n"
        "    with:\n"
        "      placeholder: X.Y.Z\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, rendered = iterate_config(
        config_path,
        read_config(config_path),
        None,
        environment,
        current,
    )
    assert errors == 0
    assert removals == []
    assert (tmp_path / "RELEASE.md").read_text() == "release X.Y.Z"

    summary = get_summary_text("<audit>", removals, rendered)
    assert "on_demand_release" in summary
    assert "RELEASE.md" in summary
    assert "placeholder=X.Y.Z" in summary


def test_lock_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "lock.yml"
    assert read_lock(path) == {}

    plan = {
        "REVER.xsh": {
            "upstream": "conda/infrastructure",
            "src": "templates/releases/rever.xsh",
        },
        "docs/RELEASE.md": {
            "upstream": "conda/infrastructure",
            "src": "templates/releases/RELEASE.md",
            "feature": "on_demand_release",
        },
    }
    write_lock(path, plan)
    assert path.read_text().startswith("# generated by ")
    assert read_lock(path) == plan

    # deterministic: same content regardless of insertion order
    write_lock(path, {"a": {"upstream": "u", "src": "s"}, **plan})
    first = path.read_text()
    write_lock(path, {**plan, "a": {"upstream": "u", "src": "s"}})
    assert path.read_text() == first


def test_read_lock_bad(tmp_path: Path, capsys: CaptureFixture) -> None:
    path = tmp_path / "lock.yml"
    path.write_text("- not a mapping\n")
    assert read_lock(path) == {}
    _, stderr = capsys.readouterr()
    assert "lock" in stderr

    path.write_text("a: [unclosed\n")
    assert read_lock(path) == {}
    _, stderr = capsys.readouterr()
    assert "lock" in stderr


def test_iterate_feature_remove_rejected(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    (upstream / "templates" / "doc.md").write_text("release doc")
    (tmp_path / "RELEASE.md").write_text("keep me")

    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text(
        ".upstream:\n  - feature: on_demand_release\n    remove: true\n"
    )
    write_mapping(
        upstream,
        "on_demand_release:\n"
        "  - src: templates/doc.md\n"
        "    dst: RELEASE.md\n"
        "  - dst: RELEASE.md\n"
        "    remove: true\n",
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors >= 1
    assert removals == []
    assert (tmp_path / "RELEASE.md").read_text() == "keep me"
    _, stderr = capsys.readouterr()
    assert "`remove` is not allowed" in stderr


def test_iterate_feature_vanished_choice_removes_files(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    # the upstream lost `templates/features.yml` entirely
    (tmp_path / ".upstream").mkdir()

    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text("# header\n.upstream:\n  - feature: on_demand_release\n")
    write_lock(
        tmp_path / "lock.yml",
        {
            "RELEASE.md": {
                "upstream": ".upstream",
                "src": "templates/releases/RELEASE.md",
                "feature": "on_demand_release",
            },
            ".github/workflows/prepare-release.yml": {
                "upstream": ".upstream",
                "src": "templates/workflows/prepare-release.yml",
                "feature": "on_demand_release",
            },
        },
    )
    (tmp_path / "RELEASE.md").write_text("release")
    workflow = tmp_path / ".github" / "workflows" / "prepare-release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("workflow")

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0
    assert sorted(removals) == [
        (
            "on_demand_release",
            Path(".github/workflows/prepare-release.yml"),
            "templates/workflows/prepare-release.yml",
        ),
        ("on_demand_release", Path("RELEASE.md"), "templates/releases/RELEASE.md"),
    ]

    assert not (tmp_path / "RELEASE.md").exists()
    assert not workflow.exists()

    # the vanished choice is dropped from the config, its files from the lock
    assert all(not doc.to_dict() for doc in read_config(config_path))
    assert config_path.read_text().startswith("# header\n")
    assert read_lock(tmp_path / "lock.yml") == {}
    _, stderr = capsys.readouterr()
    assert not stderr


def test_iterate_feature_seen_choice_writes_lock(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "templates").mkdir()
    (upstream / "templates" / "doc.md").write_text("release doc")

    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text(".upstream:\n  - feature: on_demand_release\n")
    write_mapping(
        upstream, "on_demand_release:\n  - src: templates/doc.md\n    dst: RELEASE.md\n"
    )

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0
    assert removals == []
    assert (tmp_path / "RELEASE.md").read_text() == "release doc"
    assert read_lock(tmp_path / "lock.yml") == {
        "RELEASE.md": {
            "upstream": ".upstream",
            "src": "templates/doc.md",
            "feature": "on_demand_release",
        }
    }


def test_iterate_removes_literal_file_dropped_from_config(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (upstream := tmp_path / ".upstream").mkdir()
    (upstream / "keep").write_text("keep")
    (upstream / "gone").write_text("gone")

    # the config no longer lists the literal entry for `gone.txt`
    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text(".upstream:\n  - src: keep\n    dst: keep.txt\n")
    write_lock(
        tmp_path / "lock.yml",
        {
            "keep.txt": {"upstream": ".upstream", "src": "keep"},
            "gone.txt": {"upstream": ".upstream", "src": "gone"},
        },
    )
    (tmp_path / "gone.txt").write_text("gone")

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0
    assert removals == [("", Path("gone.txt"), "gone")]
    assert not (tmp_path / "gone.txt").exists()
    assert read_lock(tmp_path / "lock.yml") == {
        "keep.txt": {"upstream": ".upstream", "src": "keep"}
    }


def test_iterate_keeps_files_of_failed_upstream(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    # the only upstream is remote and cannot be fetched
    def get_repo(name: str) -> None:
        raise UnknownObjectException(404, f"{name} not found")

    gh = Namespace(get_repo=get_repo)

    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text("org/repo:\n  - src: keep\n    dst: keep.txt\n")
    write_lock(
        tmp_path / "lock.yml",
        {
            "keep.txt": {"upstream": "org/repo", "src": "keep"},
            "owned.txt": {"upstream": "org/repo", "src": "owned"},
        },
    )
    (tmp_path / "owned.txt").write_text("owned")

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), gh, environment, current
    )
    assert errors >= 1
    assert removals == []

    # a failed upstream must not lose the files it previously owned
    assert (tmp_path / "owned.txt").read_text() == "owned"
    assert read_lock(tmp_path / "lock.yml") == {
        "keep.txt": {"upstream": "org/repo", "src": "keep"},
        "owned.txt": {"upstream": "org/repo", "src": "owned"},
    }
    _, stderr = capsys.readouterr()
    assert "Failed to fetch" in stderr


def test_iterate_removes_missing_literal_once(
    tmp_path: Path, capsys: CaptureFixture, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    (tmp_path / ".upstream").mkdir()

    # `gone` is in the old lock, still in the config, but its src is missing
    config_path = (tmp_path / "config.yml").resolve()
    config_path.write_text(".upstream:\n  - src: missing\n    dst: gone\n")
    write_lock(
        tmp_path / "lock.yml",
        {"gone": {"upstream": ".upstream", "src": "missing"}},
    )
    (tmp_path / "gone").write_text("gone")

    environment = AuditEnvironment(loader=FileSystemLoader(tmp_path))
    current = LocalRepository(tmp_path)
    errors, removals, _rendered = iterate_config(
        config_path, read_config(config_path), None, environment, current
    )
    assert errors == 0

    # the dst is reported exactly once, even though the lock diff covers it too
    assert removals == [("", Path("gone"), "missing")]
    assert not (tmp_path / "gone").exists()
    assert read_lock(tmp_path / "lock.yml") == {}


def test_get_summary_text() -> None:
    summary = get_summary_text(text := uuid4().hex, [])
    assert text in summary
    assert "### :mag: Templating Audit" in summary
    assert "Removed files" not in summary

    summary = get_summary_text(text, [("", Path("a.txt"), "missing.txt")])
    assert "> :wastebasket: **Removed files**" in summary
    assert "> - `a.txt` (`missing.txt` not found)" in summary
    assert summary.index("> [!NOTE]") < summary.index(text)

    # a feature removal names its toggle
    summary = get_summary_text(
        text, [("on_demand_release", Path("a.txt"), "missing.txt")]
    )
    assert "> - **on_demand_release** — `a.txt` (`missing.txt` not found)" in summary


def test_get_output_text() -> None:
    output = get_output_text(0, text := uuid4().hex, [])
    assert "<details>" in output
    assert "<summary>:mag: Templating Audit</summary>" in output
    assert text in output
    assert "Removed files" not in output
    output = get_output_text(1, text := uuid4().hex, [])
    assert "<details open>" in output
    assert text in output

    # removals are rendered before, and therefore outside, the details block
    output = get_output_text(0, text, [("", Path("a.txt"), None)])
    assert "> - `a.txt`\n" in output
    assert output.index("> [!NOTE]") < output.index("<details>")


def test_dump_summary(
    capsys: CaptureFixture, monkeypatch: MonkeyPatch, tmp_path: Path, console: Console
) -> None:
    (step_summary := tmp_path / "step_summary").write_text(
        old_summary := "text to append\n"
    )
    (output := tmp_path / "output").write_text(old := "text to append\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    print(text := uuid4().hex, console=console)
    perror(error := uuid4().hex, console=console)
    dump_summary(0, [], console=console)
    stdout, stderr = capsys.readouterr()
    assert text in stdout
    assert error in stderr
    first = get_summary_text(f"{text}\n{error}\n", [])
    assert step_summary.read_text() == old_summary + first
    assert output.read_text() == old + get_output_text(0, f"{text}\n{error}\n", [])

    output.write_text(old)

    print(text := uuid4().hex, console=console)
    perror(error := uuid4().hex, console=console)
    removals = [("", Path("a.txt"), "missing.txt")]
    dump_summary(1, removals, console=console)
    stdout, stderr = capsys.readouterr()
    assert text in stdout
    assert error in stderr
    assert step_summary.read_text() == old_summary + first + get_summary_text(
        f"{text}\n{error}\n", removals
    )
    assert output.read_text() == old + get_output_text(
        1, f"{text}\n{error}\n", removals
    )
