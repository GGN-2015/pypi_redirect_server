from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pypi_redirect_server.server import (  # noqa: E402
    ServerConfig,
    is_valid_project_name,
    make_server,
    normalize_project_name,
    upstream_project_url,
)


class ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.stdout = io.StringIO()
        self.stdout_redirect = contextlib.redirect_stdout(self.stdout)
        self.stdout_redirect.__enter__()
        self.addCleanup(self.stdout_redirect.__exit__, None, None, None)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.package_dir = Path(self.tempdir.name) / "packages"
        self.package_dir.mkdir()

    def write_package(self, filename: str, content: bytes = b"package") -> Path:
        path = self.package_dir / filename
        path.write_bytes(content)
        return path

    def start_server(
        self,
        upstream: str = "https://example.invalid/pypi",
        all_versions: bool = False,
    ):
        config = ServerConfig(
            package_dir=self.package_dir,
            upstream=upstream,
            host="127.0.0.1",
            port=0,
            rescan_interval=0,
            all_versions=all_versions,
            quiet=True,
        )
        server = make_server(config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def url(self, server, path: str) -> str:
        host, port = server.server_address[:2]
        return f"http://{host}:{port}{path}"

    def open_without_redirects(self, url: str):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        return opener.open(url, timeout=5)

    def logs(self) -> str:
        return self.stdout.getvalue()

    def test_normalizes_project_names(self) -> None:
        self.assertEqual(normalize_project_name("My_Pkg.Name"), "my-pkg-name")
        self.assertTrue(is_valid_project_name("My_Pkg.Name"))
        self.assertFalse(is_valid_project_name("../not-a-project"))

    def test_serves_local_simple_project_and_file(self) -> None:
        content = b"wheel bytes"
        self.write_package("demo_pkg-1.0.0-py3-none-any.whl", content)
        server = self.start_server()

        with urllib.request.urlopen(self.url(server, "/simple/demo-pkg/"), timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn("demo_pkg-1.0.0-py3-none-any.whl", body)
            self.assertIn("#sha256=", body)

        with urllib.request.urlopen(
            self.url(server, "/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"),
            timeout=5,
        ) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), content)

        request = urllib.request.Request(
            self.url(server, "/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"),
            method="HEAD",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Length"], str(len(content)))

        logs = self.logs()
        self.assertIn("action=local-index", logs)
        self.assertIn("action=local-file", logs)
        self.assertIn("project=demo-pkg", logs)
        self.assertIn("selected_version=1.0.0", logs)
        self.assertIn("upstream=no", logs)

    def test_serves_latest_version_by_default(self) -> None:
        self.write_package("demo_pkg-1.0.0-py3-none-any.whl")
        self.write_package("demo_pkg-2.0.0-py3-none-any.whl")
        server = self.start_server()

        with urllib.request.urlopen(self.url(server, "/simple/demo-pkg/"), timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn("demo_pkg-2.0.0-py3-none-any.whl", body)
            self.assertNotIn("demo_pkg-1.0.0-py3-none-any.whl", body)

        self.assertIn("selected_version=2.0.0", self.logs())

    def test_simple_root_has_plain_pypi_style_link_list(self) -> None:
        self.write_package("demo_pkg-1.0.0-py3-none-any.whl")
        server = self.start_server()

        with urllib.request.urlopen(self.url(server, "/simple/"), timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn('<meta name="pypi:repository-version" content="1.4">', body)
            self.assertIn("<title>Simple index</title>", body)
            self.assertIn('<a href="/simple/demo-pkg/">demo-pkg</a>', body)
            self.assertNotIn("<h1>", body)
            self.assertNotIn("Local packages", body)

    def test_can_select_exact_or_minor_version_with_query(self) -> None:
        self.write_package("demo_pkg-1.0.0-py3-none-any.whl")
        self.write_package("demo_pkg-1.2.0-py3-none-any.whl")
        self.write_package("demo_pkg-1.2.5-py3-none-any.whl")
        self.write_package("demo_pkg-2.0.0-py3-none-any.whl")
        server = self.start_server()

        with urllib.request.urlopen(
            self.url(server, "/simple/demo-pkg/?version=1.0.0"),
            timeout=5,
        ) as response:
            exact_body = response.read().decode("utf-8")
            self.assertIn("demo_pkg-1.0.0-py3-none-any.whl", exact_body)
            self.assertNotIn("demo_pkg-2.0.0-py3-none-any.whl", exact_body)

        with urllib.request.urlopen(
            self.url(server, "/simple/demo-pkg/?minor=1.2"),
            timeout=5,
        ) as response:
            minor_body = response.read().decode("utf-8")
            self.assertIn("demo_pkg-1.2.5-py3-none-any.whl", minor_body)
            self.assertNotIn("demo_pkg-1.2.0-py3-none-any.whl", minor_body)
            self.assertNotIn("demo_pkg-2.0.0-py3-none-any.whl", minor_body)

        logs = self.logs()
        self.assertIn("requested_version=1.0.0", logs)
        self.assertIn("requested_version=1.2", logs)

    def test_can_return_all_versions_when_configured(self) -> None:
        self.write_package("demo_pkg-1.0.0-py3-none-any.whl")
        self.write_package("demo_pkg-2.0.0-py3-none-any.whl")
        server = self.start_server(all_versions=True)

        with urllib.request.urlopen(self.url(server, "/simple/demo-pkg/"), timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertIn("demo_pkg-1.0.0-py3-none-any.whl", body)
            self.assertIn("demo_pkg-2.0.0-py3-none-any.whl", body)

    def test_redirects_missing_project_to_configured_upstream(self) -> None:
        server = self.start_server(upstream="https://mirror.example/root/simple")

        with self.assertRaises(urllib.error.HTTPError) as error:
            self.open_without_redirects(self.url(server, "/simple/missing_pkg/?format=html"))

        self.assertEqual(error.exception.code, 302)
        self.assertEqual(
            error.exception.headers["Location"],
            "https://mirror.example/root/simple/missing-pkg/?format=html",
        )
        self.assertIn("action=redirect-upstream", self.logs())
        self.assertIn("upstream=yes", self.logs())

    def test_redirects_to_trailing_slash(self) -> None:
        server = self.start_server()

        with self.assertRaises(urllib.error.HTTPError) as error:
            self.open_without_redirects(self.url(server, "/simple"))

        self.assertEqual(error.exception.code, 301)
        self.assertEqual(error.exception.headers["Location"], "/simple/")

    def test_uses_parent_directory_as_fallback_for_unusual_names(self) -> None:
        project_dir = self.package_dir / "custom-project"
        project_dir.mkdir()
        (project_dir / "artifact.whl").write_bytes(b"not a valid wheel name")
        server = self.start_server()

        with urllib.request.urlopen(self.url(server, "/simple/custom-project/"), timeout=5) as response:
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertIn("artifact.whl", body)

    def test_builds_upstream_project_urls_from_base_or_simple_url(self) -> None:
        self.assertEqual(
            upstream_project_url("https://pypi.org", "demo"),
            "https://pypi.org/simple/demo/",
        )
        self.assertEqual(
            upstream_project_url("https://mirror.example/root/simple/", "demo"),
            "https://mirror.example/root/simple/demo/",
        )


if __name__ == "__main__":
    unittest.main()
