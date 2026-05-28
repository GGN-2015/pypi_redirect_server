# Package Cache

The package cache is a regular directory on disk. PyPI Redirect Server scans it
for Python distribution files and exposes them through the PyPI Simple
Repository API.

## Supported Files

The scanner recognizes these file extensions:

- `.whl`
- `.tar.gz`
- `.tar.bz2`
- `.tar.xz`
- `.zip`
- `.tgz`

Wheel files are indexed by the distribution name in the wheel filename. Source
distributions are indexed by the part before the final version separator, for
example `demo-project-1.0.0.tar.gz` becomes `demo-project`.

Versions are inferred from normal wheel and source distribution filenames. The
server uses PEP 440 ordering when the optional `packaging` module is available
and falls back to a natural version sort otherwise.

If a filename is unusual and the project name cannot be inferred, put it inside
a directory named after the project:

```text
packages/
  demo-project/
    local-build.whl
```

## Examples

A flat cache works well for normal wheel and source distribution names:

```text
packages/
  demo_pkg-1.0.0-py3-none-any.whl
  other_project-2.1.0.tar.gz
```

Nested directories are also fine:

```text
packages/
  demo-pkg/
    demo_pkg-1.0.0-py3-none-any.whl
    demo_pkg-1.1.0-py3-none-any.whl
```

Project names are normalized with PEP 503 rules. `demo_pkg`, `demo.pkg`, and
`demo-pkg` all resolve to `demo-pkg`.

## Multiple Versions

When a project has multiple cached versions, the server returns the latest
version by default:

```text
packages/
  demo-pkg/
    demo_pkg-1.0.0-py3-none-any.whl
    demo_pkg-2.0.0-py3-none-any.whl
```

`/simple/demo-pkg/` returns the `2.0.0` link.

Direct HTTP clients can select an exact version:

```text
/simple/demo-pkg/?version=1.0.0
```

They can also select the latest patch release in a minor version:

```text
/simple/demo-pkg/?minor=1.2
```

Run with `--all-versions` to expose all cached versions on the project page.
This is useful when you want pip to resolve pinned versions client-side.

## Updating the Cache

The server rescans the cache periodically. The default interval is five seconds:

```console
pypi-redirect-server --rescan-interval 5
```

Use `--rescan-interval 0` when you want every request to see filesystem changes
immediately.
