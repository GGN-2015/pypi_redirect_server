"""A small PyPI Simple Repository API server with upstream redirects."""

from __future__ import annotations

import argparse
import hashlib
import html
import mimetypes
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from email.utils import formatdate
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit

try:
    from packaging.version import InvalidVersion as PackagingInvalidVersion
    from packaging.version import Version as PackagingVersion
except Exception:  # pragma: no cover - optional dependency fallback
    try:
        from pip._vendor.packaging.version import InvalidVersion as PackagingInvalidVersion
        from pip._vendor.packaging.version import Version as PackagingVersion
    except Exception:  # pragma: no cover - pure stdlib fallback
        PackagingInvalidVersion = ValueError
        PackagingVersion = None


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_PACKAGE_DIR = "packages"
DEFAULT_RESCAN_INTERVAL = 5.0
DEFAULT_UPSTREAM = "https://pypi.org"
ENV_PREFIX = "PYPI_REDIRECT_"
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

SUPPORTED_DISTRIBUTION_SUFFIXES = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".whl",
    ".zip",
    ".tgz",
)


@dataclass(frozen=True)
class PackageFile:
    """A package distribution available from the local cache."""

    project: str
    version: Optional[str]
    filename: str
    path: Path
    size: int
    mtime_ns: int
    sha256: Optional[str]


@dataclass(frozen=True)
class ServerConfig:
    """Runtime settings for the HTTP server."""

    package_dir: Path
    upstream: str = DEFAULT_UPSTREAM
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    rescan_interval: float = DEFAULT_RESCAN_INTERVAL
    include_hashes: bool = True
    all_versions: bool = False
    quiet: bool = False


def normalize_project_name(name: str) -> str:
    """Normalize a Python project name according to PEP 503."""

    return re.sub(r"[-_.]+", "-", name).lower()


def is_valid_project_name(name: str) -> bool:
    """Return whether a project name fits the Python package name format."""

    return bool(PROJECT_NAME_RE.fullmatch(name))


def distribution_suffix(filename: str) -> Optional[str]:
    """Return the known distribution suffix for a file name."""

    lower_name = filename.lower()
    for suffix in SUPPORTED_DISTRIBUTION_SUFFIXES:
        if lower_name.endswith(suffix):
            return suffix
    return None


def infer_distribution_metadata(filename: str) -> Optional[Tuple[str, Optional[str]]]:
    """Infer a project name and version from a distribution file name."""

    suffix = distribution_suffix(filename)
    if suffix is None:
        return None

    stem = filename[: -len(suffix)]
    if suffix == ".whl":
        parts = stem.split("-")
        if len(parts) >= 5 and parts[0] and parts[1]:
            return parts[0], parts[1]
        return None

    project, separator, version = stem.rpartition("-")
    if separator and project and version:
        return project, version
    return None


def infer_project_name(filename: str) -> Optional[str]:
    """Infer a project name from a wheel or source distribution file name."""

    metadata = infer_distribution_metadata(filename)
    if metadata is None:
        return None
    return metadata[0]


def infer_project_version(filename: str) -> Optional[str]:
    """Infer a version from a wheel or source distribution file name."""

    metadata = infer_distribution_metadata(filename)
    if metadata is None:
        return None
    return metadata[1]


def natural_version_key(version: str) -> Tuple[Tuple[int, object], ...]:
    """Return a best-effort natural sort key for versions."""

    parts = re.split(r"([0-9]+)", version)
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in parts
        if part
    )


def version_sort_key(version: Optional[str]) -> Tuple[int, object]:
    """Return a comparable sort key that prefers PEP 440 when available."""

    if not version:
        return 0, ()
    if PackagingVersion is not None:
        try:
            return 2, PackagingVersion(version)
        except PackagingInvalidVersion:
            pass
    return 1, natural_version_key(version)


def latest_version(package_files: Iterable[PackageFile]) -> Optional[str]:
    """Return the latest known version among package files."""

    versions = [package.version for package in package_files if package.version]
    if not versions:
        return None
    return max(versions, key=version_sort_key)


def latest_package_files(package_files: Iterable[PackageFile]) -> List[PackageFile]:
    """Return files belonging to the latest known version."""

    files = list(package_files)
    version = latest_version(files)
    if version is None:
        return files
    return [package for package in files if package.version == version]


def version_selector_from_query(query: str) -> Tuple[Optional[str], Optional[str]]:
    """Read a non-standard local version selector from the query string."""

    params = parse_qs(query, keep_blank_values=False)
    for mode, key in (("exact", "version"), ("minor", "minor")):
        values = params.get(key)
        if values and values[0].strip():
            return mode, values[0].strip()
    return None, None


def matches_version_selector(
    package_file: PackageFile,
    mode: Optional[str],
    value: Optional[str],
) -> bool:
    """Return whether a package file matches a requested version selector."""

    if not mode or not value:
        return True
    if package_file.version is None:
        return False
    if mode == "exact":
        return package_file.version == value
    if mode == "minor":
        return package_file.version == value or package_file.version.startswith(value + ".")
    return True


def select_package_files(
    package_files: Iterable[PackageFile],
    mode: Optional[str],
    value: Optional[str],
    all_versions: bool,
) -> List[PackageFile]:
    """Select package files for a Simple API response."""

    candidates = [
        package for package in package_files
        if matches_version_selector(package, mode, value)
    ]
    if all_versions:
        return candidates
    return latest_package_files(candidates)


def sha256_file(path: Path) -> str:
    """Compute a sha256 digest for a file."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_upstream_url(upstream: str) -> str:
    """Validate and normalize an upstream repository URL."""

    upstream = upstream.strip().rstrip("/")
    parsed = urlsplit(upstream)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("upstream must be an absolute http or https URL")
    if parsed.query or parsed.fragment:
        raise ValueError("upstream must not include a query string or fragment")
    return upstream


def upstream_simple_base(upstream: str) -> str:
    """Return the upstream Simple API base URL."""

    upstream = validate_upstream_url(upstream)
    parsed = urlsplit(upstream)
    path = parsed.path.rstrip("/")
    if path == "/simple" or path.endswith("/simple"):
        simple_path = path + "/"
    else:
        simple_path = (path + "/simple/") if path else "/simple/"
    return urlunsplit((parsed.scheme, parsed.netloc, simple_path, "", ""))


def upstream_project_url(upstream: str, project: str, query: str = "") -> str:
    """Build the upstream Simple API URL for a project."""

    target = urljoin(upstream_simple_base(upstream), quote(project, safe="") + "/")
    if query:
        target = target + "?" + query
    return target


class PackageIndex:
    """An in-memory index of local package files."""

    def __init__(
        self,
        package_dir: Path,
        rescan_interval: float = DEFAULT_RESCAN_INTERVAL,
        include_hashes: bool = True,
    ) -> None:
        self.package_dir = package_dir
        self.rescan_interval = max(0.0, rescan_interval)
        self.include_hashes = include_hashes
        self._lock = threading.RLock()
        self._last_scan = 0.0
        self._projects: Dict[str, List[PackageFile]] = {}
        self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        """Refresh the package index if the scan interval has elapsed."""

        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_scan < self.rescan_interval:
                return
            self.package_dir.mkdir(parents=True, exist_ok=True)
            self._projects = self._scan()
            self._last_scan = now

    def list_projects(self) -> List[str]:
        """Return all known normalized project names."""

        self.refresh()
        with self._lock:
            return sorted(self._projects)

    def get_project_files(self, project: str) -> List[PackageFile]:
        """Return local distribution files for a normalized project name."""

        self.refresh()
        normalized = normalize_project_name(project)
        with self._lock:
            return list(self._projects.get(normalized, ()))

    def get_file(self, project: str, filename: str) -> Optional[PackageFile]:
        """Return a local distribution file by project and exact file name."""

        self.refresh()
        normalized = normalize_project_name(project)
        with self._lock:
            for package_file in self._projects.get(normalized, ()):
                if package_file.filename == filename:
                    return package_file
        return None

    def _scan(self) -> Dict[str, List[PackageFile]]:
        project_files: Dict[str, Dict[str, PackageFile]] = {}
        paths = sorted(
            (path for path in self.package_dir.rglob("*") if path.is_file()),
            key=lambda item: str(item.relative_to(self.package_dir)).lower(),
        )

        for path in paths:
            metadata = infer_distribution_metadata(path.name)
            project_name = metadata[0] if metadata else None
            version = metadata[1] if metadata else None
            if project_name is None:
                project_name = self._fallback_project_name(path)
            if project_name is None:
                continue
            if not is_valid_project_name(project_name):
                continue

            try:
                stat_result = path.stat()
                digest = sha256_file(path) if self.include_hashes else None
            except OSError:
                continue

            normalized = normalize_project_name(project_name)
            by_filename = project_files.setdefault(normalized, {})
            by_filename.setdefault(
                path.name,
                PackageFile(
                    project=normalized,
                    version=version,
                    filename=path.name,
                    path=path,
                    size=stat_result.st_size,
                    mtime_ns=stat_result.st_mtime_ns,
                    sha256=digest,
                ),
            )

        return {
            project: self._sort_package_files(files.values())
            for project, files in project_files.items()
        }

    def _fallback_project_name(self, path: Path) -> Optional[str]:
        suffix = distribution_suffix(path.name)
        if suffix is None or path.parent == self.package_dir:
            return None
        return path.parent.name

    def _sort_package_files(self, package_files: Iterable[PackageFile]) -> List[PackageFile]:
        files = sorted(package_files, key=lambda package: package.filename.lower())
        files.sort(key=lambda package: version_sort_key(package.version), reverse=True)
        return files


class PyPIRedirectHTTPServer(ThreadingHTTPServer):
    """HTTP server carrying configuration and the local package index."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        config: ServerConfig,
        package_index: PackageIndex,
    ) -> None:
        super().__init__(server_address, request_handler_class)
        self.config = config
        self.package_index = package_index


class PyPIRedirectHandler(BaseHTTPRequestHandler):
    """Request handler for the local Simple API server."""

    server: PyPIRedirectHTTPServer

    def do_GET(self) -> None:
        self._handle_request(send_body=True)

    def do_HEAD(self) -> None:
        self._handle_request(send_body=False)

    def log_message(self, format: str, *args: object) -> None:
        return

    def _handle_request(self, send_body: bool) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        if path in {"", "/"}:
            self._log_request("redirect-local", HTTPStatus.FOUND)
            self._redirect("/simple/", HTTPStatus.FOUND)
            return

        if path == "/simple":
            target = "/simple/"
            if parsed.query:
                target += "?" + parsed.query
            self._log_request("redirect-local", HTTPStatus.MOVED_PERMANENTLY)
            self._redirect(target, HTTPStatus.MOVED_PERMANENTLY)
            return

        if path == "/simple/":
            self._serve_simple_root(send_body)
            return

        if path.startswith("/simple/"):
            self._serve_simple_project(path, parsed.query, send_body)
            return

        if path.startswith("/packages/"):
            self._serve_package_file(path, send_body)
            return

        self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
        self._log_request("not-found", HTTPStatus.NOT_FOUND)

    def _serve_simple_root(self, send_body: bool) -> None:
        projects = self.server.package_index.list_projects()
        links = [
            f'<a href="/simple/{quote(project, safe="")}/">{html.escape(project)}</a>'
            for project in projects
        ]
        body = self._simple_root_page(links)
        self._log_request("local-root", HTTPStatus.OK)
        self._send_html(HTTPStatus.OK, body, send_body)

    def _serve_simple_project(self, path: str, query: str, send_body: bool) -> None:
        if not path.endswith("/"):
            target = path + "/"
            if query:
                target += "?" + query
            project_segment = path[len("/simple/") :]
            project = normalize_project_name(unquote(project_segment)) if project_segment else None
            self._log_request(
                "redirect-local",
                HTTPStatus.MOVED_PERMANENTLY,
                project=project,
            )
            self._redirect(target, HTTPStatus.MOVED_PERMANENTLY)
            return

        project_segment = path[len("/simple/") : -1]
        if not project_segment or "/" in project_segment:
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request("not-found", HTTPStatus.NOT_FOUND)
            return

        project_name = unquote(project_segment)
        if not is_valid_project_name(project_name):
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request("not-found", HTTPStatus.NOT_FOUND, project=project_name)
            return

        project = normalize_project_name(project_name)
        package_files = self.server.package_index.get_project_files(project)
        selector_mode, requested_version = version_selector_from_query(query)
        selected_files = select_package_files(
            package_files,
            selector_mode,
            requested_version,
            self.server.config.all_versions,
        )
        if not selected_files:
            upstream_url = upstream_project_url(self.server.config.upstream, project, query)
            self._log_request(
                "redirect-upstream",
                HTTPStatus.FOUND,
                project=project,
                requested_version=requested_version,
                upstream_url=upstream_url,
            )
            self._redirect(
                upstream_url,
                HTTPStatus.FOUND,
            )
            return

        links = []
        for package_file in selected_files:
            href = (
                f"/packages/{quote(project, safe='')}/"
                f"{quote(package_file.filename, safe='')}"
            )
            if package_file.sha256:
                href += f"#sha256={package_file.sha256}"
            escaped_filename = html.escape(package_file.filename)
            links.append(f'<a href="{href}" >{escaped_filename}</a><br />')

        body = self._simple_project_page(project, links)
        self._log_request(
            "local-index",
            HTTPStatus.OK,
            project=project,
            requested_version=requested_version,
            selected_version=latest_version(selected_files),
        )
        self._send_html(HTTPStatus.OK, body, send_body)

    def _serve_package_file(self, path: str, send_body: bool) -> None:
        parts = path.split("/", 3)
        if len(parts) != 4:
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request("not-found", HTTPStatus.NOT_FOUND)
            return

        project_name = unquote(parts[2])
        if not is_valid_project_name(project_name):
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request("not-found", HTTPStatus.NOT_FOUND, project=project_name)
            return

        project = normalize_project_name(project_name)
        filename = unquote(parts[3])
        requested_version = infer_project_version(filename)
        if not filename or "/" in filename or "\\" in filename:
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request(
                "not-found",
                HTTPStatus.NOT_FOUND,
                project=project,
                requested_version=requested_version,
            )
            return

        package_file = self.server.package_index.get_file(project, filename)
        if package_file is None:
            self.server.package_index.refresh(force=True)
            package_file = self.server.package_index.get_file(project, filename)
        if package_file is None:
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request(
                "not-found",
                HTTPStatus.NOT_FOUND,
                project=project,
                requested_version=requested_version,
            )
            return

        try:
            stat_result = package_file.path.stat()
        except OSError:
            self.server.package_index.refresh(force=True)
            self._send_text(HTTPStatus.NOT_FOUND, "Not found.\n", send_body)
            self._log_request(
                "not-found",
                HTTPStatus.NOT_FOUND,
                project=project,
                requested_version=package_file.version,
            )
            return

        etag = f'"{stat_result.st_mtime_ns:x}-{stat_result.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self._log_request(
                "local-file-not-modified",
                HTTPStatus.NOT_MODIFIED,
                project=project,
                requested_version=package_file.version,
                selected_version=package_file.version,
            )
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.end_headers()
            return

        content_type = mimetypes.guess_type(package_file.filename)[0] or "application/octet-stream"
        self._log_request(
            "local-file",
            HTTPStatus.OK,
            project=project,
            requested_version=package_file.version,
            selected_version=package_file.version,
        )
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(stat_result.st_size))
        self.send_header("Last-Modified", formatdate(stat_result.st_mtime, usegmt=True))
        self.send_header("ETag", etag)
        self.end_headers()

        if send_body:
            with package_file.path.open("rb") as handle:
                shutil.copyfileobj(handle, self.wfile)

    def _redirect(self, location: str, status: HTTPStatus) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_html(self, status: HTTPStatus, body: str, send_body: bool) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _send_text(self, status: HTTPStatus, body: str, send_body: bool) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _simple_root_page(self, body_lines: Iterable[str]) -> str:
        lines = [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "  <head>",
            '    <meta name="pypi:repository-version" content="1.4">',
            "    <title>Simple index</title>",
            "  </head>",
            "  <body>",
        ]
        lines.extend(body_lines)
        lines.extend(["  </body>", "</html>", ""])
        return "\n".join(lines)

    def _simple_project_page(self, project: str, body_lines: Iterable[str]) -> str:
        title = f"Links for {project}"
        lines = [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "  <head>",
            '    <meta name="pypi:repository-version" content="1.4">',
            f"    <title>{html.escape(title)}</title>",
            "  </head>",
            "  <body>",
            f"    <h1>{html.escape(title)}</h1>",
        ]
        lines.extend(body_lines)
        lines.extend(["  </body>", "</html>", ""])
        return "\n".join(lines)

    def _log_request(
        self,
        action: str,
        status: HTTPStatus,
        project: Optional[str] = None,
        requested_version: Optional[str] = None,
        selected_version: Optional[str] = None,
        upstream_url: Optional[str] = None,
    ) -> None:
        client_host, client_port = self.client_address[:2]
        fields = [
            f"time={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
            f"client={client_host}:{client_port}",
            f"method={self.command}",
            f"path={self._quote_log_value(self.path)}",
            f"status={int(status)}",
            f"action={action}",
            f"project={self._clean_log_value(project)}",
            f"requested_version={self._clean_log_value(requested_version)}",
            f"selected_version={self._clean_log_value(selected_version)}",
            f"upstream={'yes' if upstream_url else 'no'}",
        ]
        if upstream_url:
            fields.append(f"upstream_url={self._quote_log_value(upstream_url)}")
        print(" ".join(fields), file=sys.stdout, flush=True)

    def _clean_log_value(self, value: Optional[str]) -> str:
        if value is None or value == "":
            return "-"
        return str(value).replace(" ", "_")

    def _quote_log_value(self, value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'


def make_server(config: ServerConfig) -> PyPIRedirectHTTPServer:
    """Create a configured HTTP server instance."""

    normalized_config = ServerConfig(
        package_dir=config.package_dir,
        upstream=validate_upstream_url(config.upstream),
        host=config.host,
        port=config.port,
        rescan_interval=config.rescan_interval,
        include_hashes=config.include_hashes,
        all_versions=config.all_versions,
        quiet=config.quiet,
    )
    index = PackageIndex(
        normalized_config.package_dir,
        normalized_config.rescan_interval,
        normalized_config.include_hashes,
    )
    return PyPIRedirectHTTPServer(
        (normalized_config.host, normalized_config.port),
        PyPIRedirectHandler,
        normalized_config,
        index,
    )


def env_value(name: str, default: str) -> str:
    """Read a server setting from the environment."""

    return os.environ.get(ENV_PREFIX + name, default)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command-line arguments."""

    parser = argparse.ArgumentParser(
        prog="pypi-redirect-server",
        description=(
            "Serve local Python packages through the PyPI Simple API and "
            "redirect cache misses to an upstream repository."
        ),
    )
    parser.add_argument(
        "--package-dir",
        default=env_value("PACKAGE_DIR", DEFAULT_PACKAGE_DIR),
        help=(
            "directory containing cached distribution files "
            f"(default: {DEFAULT_PACKAGE_DIR}; env: {ENV_PREFIX}PACKAGE_DIR)"
        ),
    )
    parser.add_argument(
        "--upstream",
        default=env_value("UPSTREAM", DEFAULT_UPSTREAM),
        help=(
            "upstream PyPI-compatible repository base URL "
            f"(default: {DEFAULT_UPSTREAM}; env: {ENV_PREFIX}UPSTREAM)"
        ),
    )
    parser.add_argument(
        "--host",
        default=env_value("HOST", DEFAULT_HOST),
        help=f"host interface to bind (default: {DEFAULT_HOST}; env: {ENV_PREFIX}HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(env_value("PORT", str(DEFAULT_PORT))),
        help=f"TCP port to bind (default: {DEFAULT_PORT}; env: {ENV_PREFIX}PORT)",
    )
    parser.add_argument(
        "--rescan-interval",
        type=float,
        default=float(env_value("RESCAN_INTERVAL", str(DEFAULT_RESCAN_INTERVAL))),
        help=(
            "seconds between package directory scans "
            f"(default: {DEFAULT_RESCAN_INTERVAL}; env: {ENV_PREFIX}RESCAN_INTERVAL)"
        ),
    )
    parser.add_argument(
        "--no-hashes",
        action="store_true",
        default=env_value("NO_HASHES", "0").lower() in {"1", "true", "yes"},
        help=f"do not add sha256 fragments to local package links (env: {ENV_PREFIX}NO_HASHES)",
    )
    parser.add_argument(
        "--all-versions",
        action="store_true",
        default=env_value("ALL_VERSIONS", "0").lower() in {"1", "true", "yes"},
        help=(
            "return every cached version instead of only the latest matching version "
            f"(env: {ENV_PREFIX}ALL_VERSIONS)"
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        default=env_value("QUIET", "0").lower() in {"1", "true", "yes"},
        help=(
            "suppress startup messages; request routing logs are always written to stdout "
            f"(env: {ENV_PREFIX}QUIET)"
        ),
    )
    return parser.parse_args(argv)


def config_from_args(args: argparse.Namespace) -> ServerConfig:
    """Create a server configuration from parsed arguments."""

    return ServerConfig(
        package_dir=Path(args.package_dir).expanduser().resolve(),
        upstream=args.upstream,
        host=args.host,
        port=args.port,
        rescan_interval=args.rescan_interval,
        include_hashes=not args.no_hashes,
        all_versions=args.all_versions,
        quiet=args.quiet,
    )


def serve(config: ServerConfig) -> None:
    """Run the HTTP server until interrupted."""

    server = make_server(config)
    host, port = server.server_address[:2]
    if not server.config.quiet:
        print(f"Serving local packages from {server.config.package_dir}", file=sys.stderr)
        print(f"Redirecting misses to {upstream_simple_base(server.config.upstream)}", file=sys.stderr)
        print(f"Listening on http://{host}:{port}/simple/", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", file=sys.stderr)
    finally:
        server.server_close()


def main(argv: Optional[List[str]] = None) -> int:
    """Command-line entry point."""

    try:
        args = parse_args(argv)
        serve(config_from_args(args))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0
