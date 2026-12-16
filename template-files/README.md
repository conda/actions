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

Templates have access to the [Jinja filters](https://jinja.palletsprojects.com/en/stable/templates/#builtin-filters) plus `dedent` (the standard library's [`textwrap.dedent`](https://docs.python.org/3/library/textwrap.html#textwrap.dedent)), which removes the indentation common to every line, and `toyaml`, which renders a value as single-quoted YAML:

```jinja
[% set fragment %][% include 'fragment.yml' ignore missing %][% endset -%]
[[ fragment | dedent | indent(2, first=true) if fragment else '' ]]
```

This lets a fragment be written as standalone YAML and still be indented for its destination.

`toyaml` renders a value in block style and only inserts quotes when YAML would otherwise change it, so rendered output stays stable under the single-quote formatting used by most repositories' pre-commit hooks.

<table>
<tr>
<th>Jinja</th>
<th>Rendered</th>
</tr>
<tr>
<td>

```jinja
[[ "string" | toyaml ]]
```

</td>
<td>

```yaml
string
```

</td>
</tr>
<tr>
<td>

```jinja
exclude: [[ exclude | toyaml ]]
```

</td>
<td>

```yaml
exclude: |-
  docs/**
  news/TEMPLATE
```

</td>
</tr>
<tr>
<td>

```jinja
directories:[[ "\n" + (directories | toyaml | indent(2, first=true)) ]]
```

</td>
<td>

```yaml
directories:
  - /.github/workflows
  - /.github/actions/setup-env
```

</td>
</tr>
</table>

Pass `true` to render inline (flow) style instead, which collapses collections and multi-line strings onto one line:

```jinja
    directories: [[ directories | toyaml(true) ]]
```

renders `directories: [/.github/workflows, /.github/actions/setup-env]`.

## Template Comments

Templates can put Jinja block tags on `# template-files-<tag>` comment lines to
keep the source valid YAML. After rendering, the action removes lines containing
only these markers, such as `# template-files-if` or `# template-files-endraw`.
Ordinary comments, inline markers, and marker comments with additional text are
preserved.

## Missing Sources

A `src` that no longer exists upstream is treated as if it had `remove: true`: the
destination is deleted and the entry is dropped from this config in the same run.
Entries whose destination is already gone are dropped too. Other fetch failures are
still reported as errors, and the config keeps its comments either way.
