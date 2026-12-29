"""Copy files from external locations as defined in `sync.yml`."""

from __future__ import annotations

import json
import os
import re
import sys
from argparse import ArgumentParser, ArgumentTypeError, Namespace
from collections import defaultdict
from contextlib import contextmanager
from enum import Enum
from functools import cache
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING

import yamlrocks
from github import Auth, Github, GithubException, UnknownObjectException
from jinja2.environment import Environment
from jinja2.loaders import FileSystemLoader
from jinja2.runtime import Context, Undefined
from jinja2.utils import missing
from jsonschema import ValidationError, validate
from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.measure import Measurement
from rich.padding import Padding
from rich.table import Table
from wrapt import ObjectProxy

if TYPE_CHECKING:
    import weakref
    from collections.abc import Generator, MutableMapping, Sequence
    from typing import Any

    from github.Repository import Repository
    from jinja2.environment import Template
    from jinja2.loaders import BaseLoader
    from jinja2.style import Style

    AuditCurrent = tuple[str, str, str]
    AuditCounter = dict[str, int]
    AuditRegister = dict[str, Any]
    Removal = tuple[str, Path, str | None]
    Rendered = tuple[str, str, dict[str, Any]]
    StubsCacheKey = tuple[weakref.ref[BaseLoader], str]


INDENT = 4
FEATURE_KEY = "feature"
CONSOLE = Console(color_system="standard", width=100_000_000, record=True)
# schema for the configuration file shipped alongside this action
CONFIG_SCHEMA = Path(__file__).parent / "config.schema.json"
# YAML document markers are only recognized at column 0; slices keep a `---`
DOCUMENT_MARKER = re.compile(rb"^(?:---|\.\.\.)(?:[ \t]+(?:#.*)?)?$")
# a slice of only a separator has no content or comments to preserve
EMPTY_DOCUMENT_LINE = re.compile(rb"^---[ \t]*$")

# a rendered line that is only one or more `# template-files-<tag>` markers left
# behind after Jinja consumes the block tags; matched per line so the whole line
# (and its newline) is removed, while a marker with trailing text is preserved.
# Multiple markers stack on one rendered line when adjacent source lines each
# end their `[%- ... %]` tag with a `-`, which strips the newline between them.
# `MULTILINE` makes `^` match the start of every line rather than only the first.
TEMPLATE_MARKER = re.compile(
    r"""
    ^[ \t]*                           # leading indentation
    (?:                               # one or more stacked markers
        \#[ \t]*template-files-[a-z]+
        [ \t]*                        # optional whitespace between markers
    )+
    (?:\r?\n|\Z)                      # end of the line, or end of file
    """,
    flags=re.VERBOSE | re.MULTILINE,
)


def print(renderable, *, indent: int = 0, console: Console = CONSOLE, **kwargs) -> None:
    if indent:
        renderable = Padding.indent(renderable, indent)
    console.print(renderable, **kwargs)


def perror(
    renderable,
    *,
    console: Console = CONSOLE,
    style: Style | str | None = "bold red",
    **kwargs,
) -> None:
    try:
        console.stderr = True
        print(renderable, console=console, style=style, **kwargs)
    finally:
        console.stderr = False


class ActionError(Exception):
    pass


class TemplateState(Enum):
    UNUSED = "unused"
    MISSING = "missing"
    USED = "used"
    CONTEXT = "context"
    OPTIONAL = "optional"

    @classmethod
    def from_count(cls, count: int) -> TemplateState:
        if count < 0:
            return cls.MISSING
        if count == 0:
            return cls.UNUSED
        return cls.USED

    @classmethod
    def from_value(cls, value: Any) -> TemplateState:
        if isinstance(value, Undefined):
            return cls.MISSING
        if value is missing:
            return cls.OPTIONAL
        return cls.CONTEXT

    @cache
    def _get_emoji_style(self) -> tuple[str, str]:
        match self:
            case self.UNUSED:
                return ":warning-emoji:", "yellow"
            case self.MISSING:
                return ":cross_mark-emoji:", "red"
            case self.USED:
                return ":white_check_mark-emoji:", "green"
            case self.CONTEXT:
                return ":books-emoji:", "blue"
            case self.OPTIONAL:
                return ":heavy_plus_sign-emoji:", "yellow"
            case _:  # pragma: no cover
                raise ValueError("Invalid TemplateState")

    @property
    def emoji(self) -> str:
        return self._get_emoji_style()[0]

    @property
    def style(self) -> str:
        return self._get_emoji_style()[1]

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        # trying to return this in any other way will result in rich splitting the emoji
        # and the text into separate lines
        yield console.render_str(f"{self.emoji} [{self.style}]({self.value})[/]")

    def __rich_measure__(
        self, console: Console, options: ConsoleOptions
    ) -> Measurement:
        # explicitly calculate the size of the emoji and the text, otherwise, rich will
        # decide the emoji has no width and use the default/terminal width as the max
        # len(emoji) + space + parenthesis + len(value)
        size = console.measure(self.emoji).maximum + 1 + 2 + len(self.value)
        return Measurement(size, size)


class AuditStubs(ObjectProxy):
    # see jinja2.environment.Environment._load_template
    def __init__(
        self, environment: Environment, cache: MutableMapping[StubsCacheKey, Template]
    ) -> None:
        super().__init__(cache)
        self._self_environment = environment

    @property
    def environment(self) -> Environment:
        return self._self_environment

    def count(
        self,
        key: str,
        increment: int | None = None,
        *,
        hit: bool = False,
    ) -> None:
        # count template usage
        if None not in (
            current := getattr(self.environment, "current", None),
            stubs := getattr(self.environment, "stubs", None),
        ):
            if increment is not None:
                stubs[current][key] += increment
            elif hit:
                # check cache was previously a bust
                assert stubs[current][key] == -1
                # override cache bust with a hit
                stubs[current][key] = +1

    def get(self, key: StubsCacheKey, default: Any = None) -> Template:
        try:
            value = self.__wrapped__[key]
        except KeyError:
            # KeyError: key does not exist
            self.count(key[-1], -1)
            return default
        else:
            self.count(key[-1], +1)
            return value

    def __setitem__(self, key: StubsCacheKey, value: Template) -> None:
        self.__wrapped__[key] = value
        self.count(key[-1], hit=True)


class AuditContext(Context):
    def register(self, environment: Environment, key: str, value: Any) -> None:
        # register variable usage, no point to count usage since it will always be 1
        if None not in (
            current := getattr(environment, "current", None),
            variables := getattr(environment, "variables", None),
        ):
            variables[current][key] = value

    def resolve_or_missing(self, key: str) -> Any:
        # delegate to Context
        value = super().resolve_or_missing(key)
        # register variable usage
        self.register(self.environment, key, value)
        return value


def toyaml(value: Any, flow: bool = False) -> str:
    # single quotes so output matches the formatting used by the repositories'
    # pre-commit hooks; block style keeps multi-line strings and collections
    # readable, and flow=True collapses them onto one line instead
    option = yamlrocks.OPT_SINGLE_QUOTES
    if flow:
        option |= yamlrocks.OPT_FLOW_STYLE
    # a bare scalar ignores the flow option, so force inline style by dumping it
    # as a single-item list and stripping the surrounding brackets
    if flow and isinstance(value, str):
        rendered = yamlrocks.dumps([value], option=option, width=10**9).decode()
        return rendered.strip()[1:-1]
    return yamlrocks.dumps(value, option=option, width=10**9).decode().strip()


class AuditEnvironment(Environment):
    current: tuple[str, str, str] | None = None
    stubs: dict[AuditCurrent, AuditCounter]
    variables: dict[AuditCurrent, AuditRegister]

    context_class: type[Context] = AuditContext
    undefined: type[Undefined]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.filters["dedent"] = dedent
        self.filters["toyaml"] = toyaml
        self.stubs = defaultdict(lambda: defaultdict(int))
        self.variables = defaultdict(dict)
        self.cache = AuditStubs(self, self.cache)

    @contextmanager
    def audit(
        self, file: str, src: str, dst: str
    ) -> Generator[tuple[AuditCounter, AuditRegister], None, None]:
        class AuditUndefined(Undefined):
            # this is used to distinguish between optional and missing context values
            def __str__(_self) -> str:
                # only store undefined variables, ignore missing attributes/elements
                if _self._undefined_obj is missing and self.current:
                    self.variables[self.current][_self._undefined_name] = _self
                return super().__str__()

        stored_undefined = self.undefined
        try:
            # set current file & custom undefined
            self.current = (file, src, dst)
            self.undefined = AuditUndefined

            yield self.stubs[self.current], self.variables[self.current]
        finally:
            # clear current file & reset undefined
            self.current = None
            self.undefined = stored_undefined


def validate_file(value: str) -> Path | None:
    try:
        path = Path(value).expanduser().resolve()
        path.read_text()
        return path
    except (IsADirectoryError, PermissionError) as err:
        # IsADirectoryError: value is a directory, not a file
        # PermissionError: value is not readable
        raise ArgumentTypeError(f"{value} is not a valid file: {err}")
    except FileNotFoundError:
        # FileNotFoundError: value does not exist
        return None


def validate_dir(value: str) -> Path:
    try:
        path = Path(value).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        ignore = path / ".ignore"
        ignore.touch()
        ignore.unlink()
        return path
    except (FileExistsError, PermissionError) as err:
        # FileExistsError: value is a file, not a directory
        # PermissionError: value is not writable
        raise ArgumentTypeError(f"{value} is not a valid directory: {err}")


def parse_args(args: Sequence[str] | None = None) -> Namespace:
    # parse CLI for inputs
    parser = ArgumentParser()
    parser.add_argument("--config", type=validate_file, required=True)
    parser.add_argument("--stubs", type=validate_dir, required=True)
    return parser.parse_args(args)


def fetch_mapping(upstream_repo: Repository) -> dict[str, list[dict]]:
    """Fetch the feature mapping, where each choice maps to a list of file entries."""
    try:
        content = upstream_repo.get_contents("templates/features.yml").decoded_content
    except (UnknownObjectException, GithubException) as err:
        if getattr(err, "status", None) == 404:
            # 404: no mapping in the upstream, nothing to expand
            return {}
        raise
    mapping = yamlrocks.loads(content)
    if not isinstance(mapping, dict):
        raise ValueError(
            f"Expected a mapping in `{upstream_repo.full_name}`, got {type(mapping)}"
        )
    for choice, files in mapping.items():
        if not isinstance(files, list):
            raise ValueError(
                f"Expected a list of files for `{choice}` in "
                f"`{upstream_repo.full_name}`, got {type(files)}"
            )
    return mapping


def expand_feature(item: dict, mapping: dict) -> list[dict]:
    """Expand a `feature` entry into the mapping's file entries."""
    if FEATURE_KEY not in item:
        perror(
            f"* :cross_mark: Invalid file definition (`{item}`), "
            f"expected `{FEATURE_KEY}`"
        )
        raise ActionError
    choice = item[FEATURE_KEY]
    if not isinstance(choice, str) or choice not in mapping:
        perror(f"* :cross_mark: Unknown feature choice (`{choice}`)")
        raise ActionError

    features = []
    for entry in mapping[choice]:
        # the toggle's context wins over the mapping entry's context
        context = {**entry.get("with", {}), **item.get("with", {})}
        features.append({**entry, "with": context} if context else {**entry})
    return features


def read_config(config: Path) -> list:
    # read once with round-trip, so later edits keep comments, one doc per document
    raw = config.read_bytes()
    schema = json.loads(CONFIG_SCHEMA.read_text())
    slices = [part for part in split_documents(raw) if part.strip()]
    # keep comment-only/header slices so rewrites preserve them, but drop slices
    # that are only bare separators (redundant `---` lines)
    documents = [
        yamlrocks.loads(part, option=yamlrocks.OPT_ROUND_TRIP)
        for part in slices
        if not all(
            not line.strip() or EMPTY_DOCUMENT_LINE.match(line)
            for line in part.splitlines()
        )
    ]
    # a file of only separators is still an empty configuration
    if not documents and slices:
        documents = [yamlrocks.loads(slices[0], option=yamlrocks.OPT_ROUND_TRIP)]
    # an empty chunk is an empty document ([]); anything else must be a mapping
    for document in documents:
        validate(document.to_dict(), schema=schema)
    # a file with no documents is still not a valid configuration
    if not documents:
        validate(None, schema=schema)
    return documents


def split_documents(raw: bytes) -> list[bytes]:
    """Split a YAML stream into per-document slices, keeping their separators."""
    documents: list[bytes] = []
    chunk: list[bytes] = []
    for line in raw.splitlines(keepends=True):
        content = line.rstrip(b"\r\n")
        if DOCUMENT_MARKER.match(content):
            if chunk:
                documents.append(b"".join(chunk))
            # normalize `...` to `---`; yamlrocks drops `...` when edited
            chunk = [b"---" + line[3:] if content.startswith(b"...") else line]
        else:
            chunk.append(line)
    if chunk:
        documents.append(b"".join(chunk))
    return documents


def _as_mapping(document) -> dict:
    # a plain mapping for reading; round-trip documents expose `to_dict` and an
    # empty document (`[]`) flattens to an empty mapping
    mapping = document if isinstance(document, dict) else document.to_dict()
    return mapping if isinstance(mapping, dict) else {}


def update_config(config_path: Path, documents: list, obsolete: list) -> int:
    """Drop obsolete entries from the configuration, preserving comments."""
    if not obsolete:
        return 0

    try:
        # remove in reverse order so the indices of earlier entries remain valid
        for document, upstream_name, index in sorted(obsolete, reverse=True):
            config = documents[document]
            del config[upstream_name][index]
            if not config[upstream_name]:
                del config[upstream_name]

        # slices keep their own `---` markers and line endings, so concatenating the
        # round-trip output preserves both; ensure the file ends with a newline
        contents = b"".join(document.to_yaml() for document in documents)
        config_path.write_bytes(
            contents if contents.endswith(b"\n") else contents + b"\n"
        )
    except (OSError, ValueError) as err:
        # OSError: configuration is not writable
        # ValueError: rewrite would corrupt the document, e.g. removing an anchor
        perror(f"* :cross_mark: Failed to update `{config_path}`: {err}")
        return 1

    print(f"* :memo: Removed obsolete entries from `{config_path}`")
    return 0


def parse_config(file: str | dict) -> tuple[str | None, Path, bool, dict[str, Any]]:
    src: str | None
    dst: Path
    remove: bool
    context: dict[str, Any]

    if isinstance(file, str):
        src = file
        dst = Path(file)
        remove = False
        context = {}
    elif isinstance(file, dict):
        src = file.get("src", None)
        if (tmp := file.get("dst", src)) is None:
            perror(f"* :cross_mark: Invalid file definition (`{file}`), expected `dst`")
            raise ActionError
        dst = Path(tmp)
        remove = file.get("remove", False)
        context = file.get("with", {})
    else:
        perror(
            f"* :cross_mark: Invalid file definition (`{file}`), "
            f"expected `str` or `dict`"
        )
        raise ActionError

    # to template a file we need a source file
    if not remove and src is None:
        perror(f"* :cross_mark: Invalid file definition (`{file}`), expected `src`")
        raise ActionError

    return src, dst, remove, context


def remove_file(dst: Path, missing: str | None = None) -> int:
    reason = f" (`{missing}` not found)" if missing else ""
    try:
        dst.unlink()
    except FileNotFoundError:
        # FileNotFoundError: dst does not exist
        print(f"* :warning-emoji: `{dst}` already removed{reason}", indent=INDENT)
    except (IsADirectoryError, PermissionError) as err:
        # IsADirectoryError: dst is a directory
        # PermissionError: not possible to remove dst
        perror(f"* :cross_mark: Failed to remove `{dst}`{reason}: {err}", indent=INDENT)
        return 1
    else:
        print(f"* :cross_mark_button: `{dst}` removed{reason}", indent=INDENT)
    return 0  # no errors


def read_lock(path: Path) -> dict[str, dict]:
    """Read the lockfile of files owned by the sync, `{}` if missing/malformed."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as err:
        # OSError: lockfile is not readable
        perror(f"* :warning-emoji: Failed to read `{path}`: {err}", style="yellow")
        return {}

    try:
        lock = yamlrocks.loads(content)
    except yamlrocks.YAMLRocksError as err:
        # YAMLRocksError: lockfile is not valid YAML
        perror(f"* :warning-emoji: Failed to parse `{path}`: {err}", style="yellow")
        return {}

    if lock is None:
        return {}
    if not isinstance(lock, dict):
        perror(
            f"* :warning-emoji: Expected a mapping in `{path}`, got {type(lock)}",
            style="yellow",
        )
        return {}
    return lock


def write_lock(path: Path, plan: dict[str, dict]) -> None:
    """Write the lockfile of files owned by the sync, sorted by destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"# generated by conda/actions/template-files; do not edit by hand\n"
        + yamlrocks.dumps(plan, option=yamlrocks.OPT_SORT_KEYS)
    )


def template_file(
    env: Environment,
    current_repo: Repository,
    upstream_repo: Repository,
    src: str | None,
    dst: Path,
    context: dict[str, Any],
) -> tuple[int, bool]:
    # fetch src file
    try:
        content = upstream_repo.get_contents(src).decoded_content.decode()
    except GithubException as err:
        if err.status != 404:
            # GithubException: anything but a missing file, e.g. an API failure,
            # must not delete `dst`
            perror(f"* :cross_mark: Failed to fetch `{src}`: {err}", indent=INDENT)
            return 1, False

        # missing src: treat as if it had `remove: true`
        errors = remove_file(dst, missing=src)
        return errors, not errors

    # standard context with source and destination details
    standard_context = {
        # the current repository from which this GHA is being run,
        # where the new files will be written
        "repo": current_repo,
        "dst": current_repo,
        "destination": current_repo,
        "current": current_repo,
        # source (should be rarely, if ever, used in templating)
        "src": upstream_repo,
        "source": upstream_repo,
    }

    with env.audit(upstream_repo.full_name, src, dst) as (stubs, variables):
        try:
            template = env.from_string(content)
            rendered = template.render(**{**context, **standard_context})
            rendered = TEMPLATE_MARKER.sub("", rendered)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(rendered)
        except Exception as err:
            # Exception: catch all errors whether they are Jinja2 or Python errors
            perror(f"* :cross_mark: Failed to template `{src}`: {err}", indent=INDENT)
            return 1, False

        # display stubs & context for this file
        table = None
        error = False
        warning = False
        if stubs or variables:
            table = Table.grid(padding=(0, 1))
            # stubs
            for stub, count in stubs.items():
                state = TemplateState.from_count(count)
                table.add_row("*", state, f"`{stub}`")
            # variables
            for variable, value in variables.items():
                if variable in standard_context:
                    continue
                state = TemplateState.from_value(value)
                if isinstance(value, Undefined):
                    error = True
                    value = ""
                elif value is missing:
                    warning = True
                    value = ""
                table.add_row("*", state, f"`{variable}={value}`")
            for variable in set(context) - set(variables):
                value = context[variable]
                table.add_row("*", TemplateState.UNUSED, f"`{variable}={value}`")

        if error:
            perror(f"* :cross_mark: Context missing `{src}` → `{dst}`", indent=INDENT)
        elif warning:
            print(f"* :warning-emoji: `{src}` → `{dst}`", indent=INDENT)
        else:
            print(f"* :white_check_mark: `{src}` → `{dst}`", indent=INDENT)
        if table:
            print(table, indent=INDENT * 2)

        return int(error), False


class LocalContents:
    # mirror GitHub contents object
    def __init__(self, path: Path):
        try:
            self.decoded_content = path.read_text().encode()
        except FileNotFoundError as err:
            raise UnknownObjectException(404, f"{path} not found") from err


class LocalRepository:
    # mirror GitHub repository object
    def __init__(self, *paths: str | os.PathLike[str] | Path) -> None:
        self.path = Path(*paths).resolve()
        if not paths or not self.path.is_dir():
            raise FileNotFoundError(f"{self.path} is not a directory")

        # constants
        self.html_url = f"file://{self.path}"
        self.user = "<local>"
        self.name = self.path

    @property
    def full_name(self) -> str:
        return f"{self.user}/{self.name}"

    def get_contents(self, path: str) -> LocalContents:
        return LocalContents(self.path / path)


def iterate_config(
    config_path: Path,
    documents: list,
    gh: Github,
    env: Environment,
    current_repo: Repository,
) -> tuple[int, list[Removal], list[Rendered]]:
    # process documents in order; sections are applied sequentially, later ones win
    errors = 0
    obsolete: list[tuple[int, str, int]] = []
    removals: list[Removal] = []
    rendered: list[Rendered] = []
    seen_upstreams: set[str] = set()
    seen_destinations: set[str] = set()
    plan: dict[str, dict] = {}
    # upstreams and dsts that failed this run; the lock diff leaves them alone
    failed_upstreams: set[str] = set()
    removed: set[str] = set()
    for document_index, document in enumerate(documents):
        # read a plain mapping; `documents` stays editable for `update_config`
        for upstream_name, files in _as_mapping(document).items():
            if upstream_name in seen_upstreams:
                warning = f"Upstream `{upstream_name}` is used more than once"
                print(f"* :warning-emoji: {warning}", indent=INDENT)
            seen_upstreams.add(upstream_name)

            try:
                if upstream_name.startswith("."):
                    upstream_repo = LocalRepository(config_path.parent / upstream_name)
                else:
                    upstream_repo = gh.get_repo(upstream_name)
            except (UnknownObjectException, FileNotFoundError) as err:
                # UnknownObjectException: repository does not exist
                # FileNotFoundError: path does not exist
                perror(f"* :cross_mark: Failed to fetch `{upstream_name}`: {err}")
                errors += 1
                failed_upstreams.add(upstream_name)
                continue
            else:
                print(
                    f"* :arrows_counterclockwise: Fetching files from `{upstream_name}`"
                )

            try:
                mapping = fetch_mapping(upstream_repo)
            except ValueError as err:
                # ValueError: malformed mapping, report and skip this upstream
                perror(f"* :cross_mark: Failed to fetch `{upstream_name}`: {err}")
                errors += 1
                failed_upstreams.add(upstream_name)
                continue

            for index, file in enumerate(files):
                if isinstance(file, dict) and FEATURE_KEY in file:
                    choice = file[FEATURE_KEY]
                    feature = True
                    if file.get("remove"):
                        # a feature chooses files; it cannot remove them directly
                        perror(
                            f"* :cross_mark: Invalid file definition (`{file}`), "
                            f"`remove` is not allowed with `{FEATURE_KEY}`"
                        )
                        errors += 1
                        continue
                    if not isinstance(choice, str) or choice not in mapping:
                        # a vanished choice resolves to zero files; its previously
                        # owned files are removed by the lock diff below
                        obsolete.append((document_index, upstream_name, index))
                        continue
                    entries = expand_feature(file, mapping)
                else:
                    entries = [file]
                    choice = ""
                    feature = False

                all_obsolete = bool(entries)
                for entry in entries:
                    try:
                        # parse/standardize configuration
                        src, dst, remove, context = parse_config(entry)
                    except ActionError:
                        # a broken entry means the block is not fully obsolete
                        all_obsolete = False
                        errors += 1
                        continue

                    if str(dst) in seen_destinations:
                        print(
                            f"* :warning-emoji: Destination `{dst}` is used "
                            f"more than once",
                            indent=INDENT,
                        )
                    seen_destinations.add(str(dst))

                    if remove:
                        file_errors = remove_file(dst)
                        file_obsolete = not file_errors
                        src = None  # explicit removal: no missing source to report
                    else:
                        file_errors, file_obsolete = template_file(
                            env, current_repo, upstream_repo, src, dst, context
                        )
                    if file_obsolete:
                        removals.append((choice, dst, src))
                        removed.add(str(dst))
                    else:
                        all_obsolete = False
                        if choice and not file_errors:
                            rendered.append((choice, str(dst), context))
                        # record intent even for a failed template, so the lock
                        # always reflects what this run means to own
                        entry_plan = {"upstream": upstream_name, "src": src}
                        if feature:
                            entry_plan[FEATURE_KEY] = choice
                        plan[str(dst)] = entry_plan
                    errors += file_errors

                # an obsolete ordinary entry, or a feature block whose every file
                # is obsolete, is dropped from the config by its own index
                if all_obsolete:
                    obsolete.append((document_index, upstream_name, index))

    # anything the previous run owned but this one does not is removed
    for dst, info in read_lock(config_path.parent / "lock.yml").items():
        dst = str(Path(dst))
        if dst in plan:
            continue
        if info.get("upstream") in failed_upstreams:
            # a failed upstream may still own this file; keep it for the next run
            plan[dst] = info
            continue
        if dst in removed:
            # already removed and reported during the walk
            continue
        src = info.get("src")
        file_errors = remove_file(Path(dst))
        removals.append((info.get(FEATURE_KEY, ""), Path(dst), src))
        errors += file_errors

    errors += update_config(config_path, documents, obsolete)
    try:
        write_lock(config_path.parent / "lock.yml", plan)
    except OSError as err:
        # OSError: lockfile is not writable
        perror(f"* :cross_mark: Failed to write lockfile: {err}")
        errors += 1
    return errors, removals, rendered


def get_removals_text(removals: Sequence[Removal]) -> str:
    if not removals:
        return ""

    lines = ["> [!NOTE]", "> :wastebasket: **Removed files**", ">"]
    for choice, dst, src in removals:
        reason = f" (`{src}` not found)" if src else ""
        toggle = f"**{choice}** — " if choice else ""
        lines.append(f"> - {toggle}`{dst}`{reason}")
    return "\n".join(lines) + "\n\n"


def get_rendered_text(rendered: Sequence[Rendered]) -> str:
    if not rendered:
        return ""

    grouped: dict[str, list[Rendered]] = {}
    for item in rendered:
        grouped.setdefault(item[0], []).append(item)

    lines = ["**Applied features**", ""]
    for choice, items in grouped.items():
        lines.append(f"- **{choice}**")
        for _, dst, context in items:
            values = ", ".join(f"{key}={context[key]}" for key in sorted(context))
            detail = f" ({values})" if values else ""
            lines.append(f"  - `{dst}`{detail}")
    return "\n".join(lines) + "\n\n"


def get_summary_text(
    html: str, removals: Sequence[Removal], rendered: Sequence[Rendered] = ()
) -> str:
    return (
        f"### :mag: Templating Audit\n"
        f"{get_removals_text(removals)}{get_rendered_text(rendered)}{html}"
    )


def get_output_text(
    errors: int,
    html: str,
    removals: Sequence[Removal],
    rendered: Sequence[Rendered] = (),
) -> str:
    return (
        # https://docs.github.com/en/actions/writing-workflows/choosing-what-your-workflow-does/workflow-commands-for-github-actions#setting-an-output-parameter
        # https://docs.github.com/en/actions/writing-workflows/choosing-what-your-workflow-does/workflow-commands-for-github-actions#multiline-strings
        f"summary<<GITHUB_OUTPUT_summary\n"
        f"{get_removals_text(removals)}"
        f"{get_rendered_text(rendered)}"
        f"<details{' open' if errors else ''}>\n"
        f"<summary>:mag: Templating Audit</summary>\n"
        f"\n"
        f"{html}\n"
        f"\n"
        f"</details>\n"
        f"GITHUB_OUTPUT_summary\n"
    )


def dump_summary(
    errors: int,
    removals: Sequence[Removal],
    rendered: Sequence[Rendered] = (),
    *,
    console: Console = CONSOLE,
) -> None:
    # dump summary to GitHub Actions summary
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    output_path = os.getenv("GITHUB_OUTPUT")
    if summary_path or output_path:
        html = console.export_text()
    if summary_path:
        with Path(summary_path).open("a") as fh:
            fh.write(get_summary_text(html, removals, rendered))
    if output_path:
        with Path(output_path).open("a") as fh:
            fh.write(get_output_text(errors, html, removals, rendered))


def main():
    args = parse_args()
    removals: list[Removal] = []
    rendered: list[Rendered] = []
    if not args.config:
        print(":warning-emoji: No configuration file found, nothing to update")
        dump_summary(0, removals)
        sys.exit(0)
    errors = 0

    try:
        config = read_config(args.config)
    except (ValidationError, yamlrocks.YAMLRocksError) as err:
        perror(f":cross_mark: Failed to read `{args.config}`: {err}")
        dump_summary(1, removals)
        sys.exit(1)

    # initialize stub loader
    loader = FileSystemLoader(args.stubs)

    # initialize Jinja environment
    env = AuditEnvironment(
        loader=loader,
        # {{ }} is used in MermaidJS
        # ${{ }} is used in GitHub Actions
        # { } is used in Python
        # %( )s is used in Python
        block_start_string="[%",
        block_end_string="%]",
        variable_start_string="[[",
        variable_end_string="]]",
        comment_start_string="[#",
        comment_end_string="#]",
        keep_trailing_newline=True,
    )

    # initialize GitHub client
    gh = Github(auth=Auth.Token(os.environ["GITHUB_TOKEN"]))

    # get current repository
    current_name = os.environ["GITHUB_REPOSITORY"]
    try:
        current_repo = gh.get_repo(current_name)
    except UnknownObjectException as err:
        perror(f":cross_mark: Failed to fetch `{current_name}`: {err}")
        errors += 1

    if not errors:
        errors, removals, rendered = iterate_config(
            args.config, config, gh, env, current_repo
        )

    # provide audit of stub usage
    stubs = defaultdict(int)
    for counts in env.stubs.values():
        for key, count in counts.items():
            stubs[key] += count

    if stubs:
        table = Table("Stub", "State", "Count", box=box.MARKDOWN)
        for stub, count in stubs.items():
            state = TemplateState.from_count(count)
            table.add_row(f"`{stub}`", state, str(abs(count)))
        print(table)

    if errors:
        perror(f"Got {errors} error(s)")

    dump_summary(errors, removals, rendered)
    sys.exit(errors)


if __name__ == "__main__":
    main()
