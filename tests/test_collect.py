import http.server
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

COLLECT = Path(__file__).resolve().parent.parent / "collect.py"

GOOD_BODY = b"<html><h1>Fixture page</h1>\r\nMARKER-OK \xff\xfe raw bytes\r\n</html>\n"
CHALLENGE_BODY = b"<html>Just a moment... checking your browser</html>"
MAX_BYTES = 10 * 1024 * 1024

ROUTES = {
    "/good": (200, GOOD_BODY),
    "/forbidden": (403, b"MARKER-OK but forbidden"),
    "/challenge": (200, CHALLENGE_BODY),
    "/empty": (200, b""),
    "/huge": (200, b"MARKER-OK" + b"x" * MAX_BYTES),
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = ROUTES.get(self.path, (404, b"not found"))
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def tree(root):
    """All files and folders under root, as relative posix paths."""
    found = set()
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            found.add(Path(base, name).relative_to(root).as_posix())
    return found


class CollectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        self.out = self.work / "out"
        self.out.mkdir()

    def run_collect(self, rows):
        lines = ["path\turl\tmarker"]
        for path, route, marker in rows:
            lines.append("%s\thttp://127.0.0.1:%d%s\t%s" % (path, self.port, route, marker))
        sources = self.work / "sources.tsv"
        sources.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(COLLECT), "--sources", str(sources), "--out", str(self.out)],
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_good_page_is_written_byte_for_byte(self):
        result = self.run_collect([("pages/site/good.html", "/good", "MARKER-OK")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.out / "pages/site/good.html").read_bytes(), GOOD_BODY)
        self.assertEqual(tree(self.out), {"pages", "pages/site", "pages/site/good.html"})

    def test_403_leaves_existing_file_unchanged(self):
        existing = self.out / "pages/site/page.html"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"old content")
        result = self.run_collect([("pages/site/page.html", "/forbidden", "MARKER-OK")])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(existing.read_bytes(), b"old content")
        self.assertIn("pages/site/page.html", result.stderr)
        self.assertIn("403", result.stderr)
        self.assertEqual(tree(self.out), {"pages", "pages/site", "pages/site/page.html"})

    def test_missing_marker_leaves_existing_file_unchanged(self):
        existing = self.out / "pages/site/page.html"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"old content")
        result = self.run_collect([("pages/site/page.html", "/challenge", "MARKER-OK")])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(existing.read_bytes(), b"old content")
        self.assertIn("pages/site/page.html", result.stderr)
        self.assertIn("marker", result.stderr)
        self.assertEqual(tree(self.out), {"pages", "pages/site", "pages/site/page.html"})

    def test_failed_source_does_not_stop_the_others(self):
        result = self.run_collect([
            ("pages/a/bad.html", "/forbidden", "MARKER-OK"),
            ("pages/b/good.html", "/good", "MARKER-OK"),
        ])
        self.assertEqual(result.returncode, 1)
        self.assertEqual((self.out / "pages/b/good.html").read_bytes(), GOOD_BODY)
        self.assertFalse((self.out / "pages/a/bad.html").exists())

    def test_empty_body_is_rejected(self):
        result = self.run_collect([("pages/site/empty.html", "/empty", "MARKER-OK")])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(tree(self.out), set())

    def test_body_over_10_mb_is_rejected(self):
        result = self.run_collect([("pages/site/huge.html", "/huge", "MARKER-OK")])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(tree(self.out), set())

    def test_path_outside_out_folder_is_rejected(self):
        result = self.run_collect([
            ("../escaped.html", "/good", "MARKER-OK"),
            ("/tmp/absolute.html", "/good", "MARKER-OK"),
        ])
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.work / "escaped.html").exists())
        self.assertEqual(tree(self.out), set())

    def test_no_progress_output_when_stderr_is_not_a_terminal(self):
        result = self.run_collect([("pages/site/good.html", "/good", "MARKER-OK")])
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
