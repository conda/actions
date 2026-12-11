# Template Files

A composite GitHub Action to template (or copy) files from other repositories and
commits them to the specified PR.

## Action Inputs

| Name | Description | Default |
|------|-------------|---------|
| `config` | Configuration path defining what files to template/copy. | `.github/template-files/config.yml` |
| `stubs` | Path to where stub files are located in the current repository. | `.github/template-files/templates/` |
| `token` | GitHub token to fetch remote files from repositories (no extra permissions are needed to access public repositories). | `${{ github.token }}` |

## Action Outputs

| Name | Description |
|------|-------------|
| `summary` | Summary of the files that were templated/copied. |

## Sample Workflows

In your GitHub repository include this action in your workflows:

```yaml
name: Template Files

on:
  workflow_dispatch:

jobs:
  template:
    steps:
      - uses: conda/actions/template-files
        with:
          token: ...
```

## Sample Config (e.g., `.github/templates/config.yml`)

```yaml
user/repo:
  # copy to same path
  - path/to/file
  - src: path/to/file

  # copy to different path
  - src: path/to/other
    dst: path/to/another

  # templating
  - src: path/to/template
    with:
      name: value

  # removing
  - dst: path/to/remove
    remove: true
```

## Template Filters

Templates have access to the [Jinja filters](https://jinja.palletsprojects.com/en/stable/templates/#builtin-filters) plus `dedent` (the standard library's [`textwrap.dedent`](https://docs.python.org/3/library/textwrap.html#textwrap.dedent)), which removes the indentation common to every line:

```jinja
[% set fragment %][% include 'fragment.yml' ignore missing %][% endset -%]
[[ fragment | dedent | indent(2, first=true) if fragment else '' ]]
```

This lets a fragment be written as standalone YAML and still be indented for its destination.

## YAML-Safe Block Tags

Jinja's default delimiters (`{{ }}`, `{% %}`) collide with Mermaid, GitHub Actions
expressions, and Python, so this action uses `[[ ]]` for expressions and `[% %]` for
statements. A bare `[% ... %]` line would not parse as YAML, so put block tags on a
YAML comment line prefixed with `template-files:`:

```yaml
# template-files: [%- set gha_dirs = ... %]
# template-files: [%- if gha_dirs %]
name: ci
# template-files: [%- else %]
name: disabled
# template-files: [%- endif %]
```

This keeps the template valid YAML, so dependabot and pre-commit YAML hooks can parse it
before Jinja runs. After rendering, the leading `# template-files:` text is still there,
so the action strips any line matching

```
# template-files:
```

The prefix is a fixed sentinel, not a Jinja tag name, so the same `# template-files:` is
used for every block tag and for variable output alike. Trailing text after the colon is
allowed but ignored. Those lines are removed from the rendered file along with their
newline, so no blank lines are left behind. An ordinary comment that does not start with
`# template-files:` is kept.

Older templates used `# template-files-<tag>` (for example `# template-files-if`). Those
lines are still stripped so existing templates keep working; new templates should use the
`# template-files:` form.


## Missing Sources

A `src` that no longer exists upstream is treated as if it had `remove: true`: the
destination is deleted and the entry is dropped from this config in the same run.
Entries whose destination is already gone are dropped too. Other fetch failures are
still reported as errors, and the config keeps its comments either way.
