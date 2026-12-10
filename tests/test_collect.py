import http.server
import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COLLECT = REPO / "collect.py"

_spec = importlib.util.spec_from_file_location("collect_under_test", COLLECT)
collect = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collect)

GOOD_BODY = b"<html><h1>Fixture page</h1>\r\nMARKER-OK \xff\xfe raw bytes\r\n</html>\n"
CHALLENGE_BODY = b"<html>Just a moment... checking your browser</html>"
MAX_BYTES = 10 * 1024 * 1024

def next_page(nonce, cuts, word):
    """A small Next.js-style page: the nonce is in every script tag and inside the page data.

    The page data is cut into flight chunks at the character offsets in cuts.
    """
    payload = '1:{\\"nonce\\":\\"%s\\",\\"text\\":\\"%s and the rest of the words\\"}\\n' % (nonce, word)
    pieces = []
    start = 0
    for cut in list(cuts) + [len(payload)]:
        if payload[cut - 1] == "\\":
            raise ValueError("cut %d would split an escape sequence" % cut)
        pieces.append(payload[start:cut])
        start = cut
    chunks = "".join(
        '<script nonce="%s">self.__next_f.push([1,"%s"])</script>' % (nonce, piece)
        for piece in pieces
    )
    head = '<html><head><title>MARKER-OK</title><script nonce="%s" src="/app.js" async></script></head>' % nonce
    return (head + "<body>" + chunks + "</body></html>\n").encode("utf-8")


NEXT_A = next_page("AbC12345", (18, 40), "alpha")
NEXT_B = next_page("zY98xW76", (7, 22, 48), "alpha")
NEXT_C = next_page("Q1w2E3r4", (30,), "omega")

ROUTES = {
    "/next-a": (200, NEXT_A),
    "/next-b": (200, NEXT_B),
    "/next-c": (200, NEXT_C),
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
        """Rows are (path, route, marker) or (path, route, marker, compare)."""
        lines = ["path\turl\tcompare\tmarker"]
        for row in rows:
            path, route, marker = row[:3]
            compare = row[3] if len(row) > 3 else "exact"
            lines.append("%s\thttp://127.0.0.1:%d%s\t%s\t%s" % (path, self.port, route, compare, marker))
        return self.run_sources("\n".join(lines) + "\n")

    def run_sources(self, text):
        sources = self.work / "sources.tsv"
        sources.write_text(text, encoding="utf-8")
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

    def test_line_with_three_fields_is_an_error_and_others_still_collected(self):
        base = "http://127.0.0.1:%d" % self.port
        result = self.run_sources(
            "path\turl\tcompare\tmarker\n"
            "pages/a/three.html\t%s/good\tMARKER-OK\n"
            "pages/b/good.html\t%s/good\texact\tMARKER-OK\n" % (base, base)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("line 2", result.stderr)
        self.assertFalse((self.out / "pages/a/three.html").exists())
        self.assertEqual((self.out / "pages/b/good.html").read_bytes(), GOOD_BODY)

    def test_unknown_compare_value_is_an_error_and_others_still_collected(self):
        base = "http://127.0.0.1:%d" % self.port
        result = self.run_sources(
            "path\turl\tcompare\tmarker\n"
            "pages/a/fuzzy.html\t%s/good\tfuzzy\tMARKER-OK\n"
            "pages/b/good.html\t%s/good\texact\tMARKER-OK\n" % (base, base)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("line 2", result.stderr)
        self.assertIn("fuzzy", result.stderr)
        self.assertFalse((self.out / "pages/a/fuzzy.html").exists())
        self.assertEqual((self.out / "pages/b/good.html").read_bytes(), GOOD_BODY)

    def test_nextjs_collect_keeps_file_for_nonce_and_split_changes_then_writes_real_change(self):
        page = self.out / "pages/site/next.html"
        for route in ("/next-a", "/next-b"):
            result = self.run_collect([("pages/site/next.html", route, "MARKER-OK", "nextjs")])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(page.read_bytes(), NEXT_A)
        result = self.run_collect([("pages/site/next.html", "/next-c", "MARKER-OK", "nextjs")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(page.read_bytes(), NEXT_C)
        self.assertEqual(tree(self.out), {"pages", "pages/site", "pages/site/next.html"})

    def test_exact_source_writes_the_new_bytes_even_if_only_nonce_changes(self):
        page = self.out / "pages/site/next.html"
        for route, expected in (("/next-a", NEXT_A), ("/next-b", NEXT_B)):
            result = self.run_collect([("pages/site/next.html", route, "MARKER-OK", "exact")])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(page.read_bytes(), expected)

    def test_repo_sources_file_parses_cleanly(self):
        rows = collect.parse_sources(REPO / "sources.tsv")
        self.assertEqual(len(rows), 3)
        compare_by_path = {}
        for row in rows:
            self.assertEqual(len(row), 5, "expected (line, path, url, compare, marker): %r" % (row,))
            number, path, url, compare, marker = row
            self.assertIsNotNone(path, marker)
            compare_by_path[path] = compare
        self.assertEqual(compare_by_path, {
            "pages/code.claude.com/docs/en/changelog.md": "exact",
            "pages/claude.com/changelog.html": "nextjs",
            "pages/www.anthropic.com/legal/aup.html": "exact",
        })


class ComparisonKeyTests(unittest.TestCase):
    def test_fixtures_differ_in_bytes_nonce_and_chunk_splits(self):
        self.assertNotEqual(NEXT_A, NEXT_B)
        self.assertNotIn(b"AbC12345", NEXT_B)
        self.assertNotEqual(NEXT_A.count(b"self.__next_f.push"), NEXT_B.count(b"self.__next_f.push"))

    def test_nextjs_key_ignores_nonce_value_and_chunk_splits(self):
        self.assertEqual(
            collect.comparison_key(NEXT_A, "nextjs"),
            collect.comparison_key(NEXT_B, "nextjs"),
        )

    def test_nextjs_key_differs_when_a_word_changes(self):
        self.assertNotEqual(
            collect.comparison_key(NEXT_A, "nextjs"),
            collect.comparison_key(NEXT_C, "nextjs"),
        )

    def test_exact_key_returns_the_body_unchanged(self):
        self.assertEqual(collect.comparison_key(NEXT_A, "exact"), NEXT_A)
        self.assertEqual(collect.comparison_key(GOOD_BODY, "exact"), GOOD_BODY)

    def test_nextjs_key_ignores_an_empty_nonce_attribute(self):
        body = b'<html><script nonce="">x</script><p>a</p></html>'
        self.assertEqual(collect.comparison_key(body, "nextjs"), body)

    def test_nextjs_key_without_a_nonce_only_joins_chunks(self):
        one = b'<p>1</p><script>self.__next_f.push([1,"abcdef"])</script>'
        two = (
            b'<p>1</p><script>self.__next_f.push([1,"abc"])</script>'
            b'<script>self.__next_f.push([1,"def"])</script>'
        )
        self.assertNotEqual(one, two)
        self.assertEqual(collect.comparison_key(one, "nextjs"), collect.comparison_key(two, "nextjs"))


if __name__ == "__main__":
    unittest.main()
