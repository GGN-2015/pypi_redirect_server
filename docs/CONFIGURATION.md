# Configuration

PyPI Redirect Server can be configured with command-line flags or environment
variables. Command-line flags take precedence because they are parsed after the
environment is read.

## Settings

| Flag | Environment variable | Default | Description |
| --- | --- | --- | --- |
| `--package-dir` | `PYPI_REDIRECT_PACKAGE_DIR` | `packages` | Directory containing cached package files. The directory is created when the server starts. |
| `--upstream` | `PYPI_REDIRECT_UPSTREAM` | `https://pypi.org` | Upstream PyPI-compatible repository used for packages that are not cached locally. The value can be a site root such as `https://pypi.org` or a Simple API root such as `https://pypi.org/simple`. |
| `--host` | `PYPI_REDIRECT_HOST` | `127.0.0.1` | Network interface to bind. Use `0.0.0.0` to listen on all IPv4 interfaces. |
| `--port` | `PYPI_REDIRECT_PORT` | `8080` | TCP port to listen on. |
| `--rescan-interval` | `PYPI_REDIRECT_RESCAN_INTERVAL` | `5.0` | Minimum number of seconds between package directory scans. Use `0` to scan on every request. |
| `--no-hashes` | `PYPI_REDIRECT_NO_HASHES` | disabled | Do not add `#sha256=` fragments to local package links. |
| `--all-versions` | `PYPI_REDIRECT_ALL_VERSIONS` | disabled | Return every cached version for a project instead of only the latest matching version. |
| `--quiet` | `PYPI_REDIRECT_QUIET` | disabled | Suppress startup messages. Request routing logs are always written to stdout. |

Boolean environment variables accept `1`, `true`, or `yes`.

## Upstream URL Rules

The upstream URL must be an absolute `http` or `https` URL. Query strings and
fragments are not accepted.

Both of these values redirect missing package `demo` to
`https://pypi.org/simple/demo/`:

```console
pypi-redirect-server --upstream https://pypi.org
pypi-redirect-server --upstream https://pypi.org/simple
```

Mirrors with a path prefix are also supported:

```console
pypi-redirect-server --upstream https://mirror.example/pypi/simple
```

A request for `/simple/demo/` redirects to:

```text
https://mirror.example/pypi/simple/demo/
```

## Version Selection

When multiple versions of the same project are cached, the server returns only
the latest matching version by default. The version is inferred from wheel and
source distribution filenames.

Direct HTTP clients can request a specific local version:

```text
/simple/demo/?version=1.0.0
```

They can also request the latest patch release for a minor version:

```text
/simple/demo/?minor=1.2
```

Use `--all-versions` if you want the Simple API page to expose every cached
version:

```console
pypi-redirect-server --all-versions
```

Pip does not send command-line version constraints such as `demo==1.0.0` to the
index server. If you need pip to choose among older cached versions, run with
`--all-versions`.

## Request Logs

Every handled request writes one key-value log line to stdout. The line includes
the client address, method, path, status, routing action, package name, requested
version when known, selected local version when known, and whether the request
was redirected upstream.

Example:

```text
time=2026-05-28T06:56:05Z client=127.0.0.1:65503 method=GET path="/simple/demo/" status=200 action=local-index project=demo requested_version=- selected_version=2.0.0 upstream=no
```
