import http.server
import importlib.util
import json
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


def mk_post(**overrides):
    """A changelog post as the page data holds it; every optional field is null."""
    post = {
        "_id": "changelog-x", "title": "Title", "slug": "", "publishedDate": "2026-12-01",
        "summary": None, "media": None, "hideMediaInFeed": False, "stage": None,
        "products": None, "models": None, "features": None, "surfaces": None,
        "departments": None, "accountTypes": None,
    }
    post.update(overrides)
    return post


def text_block(text, **extra):
    block = {
        "_type": "block", "_key": "k0", "style": "normal", "markDefs": [],
        "children": [{"_type": "span", "_key": "s0", "text": text, "marks": []}],
    }
    block.update(extra)
    return block


def two_posts():
    """Newest first, as on the real page: one rich post and one bare post."""
    beta = mk_post(
        _id="changelog-beta-tools", title='Say "hi" to Beta', slug="beta-tools",
        publishedDate="2026-12-02", summary=[text_block("Beta is here.")],
        media={
            "type": "image", "imageUrl": "https://example.test/beta.png",
            "videoUrl": None, "youtubeId": None, "embedUrl": None, "alt": "Beta screenshot",
        },
        stage={"name": "Beta", "slug": "beta"},
        products=[{"name": "Claude Code", "slug": "claude-code"}, {"name": "Claude API", "slug": "api"}],
        features=[], surfaces=[{"name": "Web", "slug": "web"}],
    )
    alpha = mk_post(_id="changelog-alpha", title="Alpha", slug="alpha", publishedDate="2026-11-30")
    return [beta, alpha]


def posts_flight(posts, tail=""):
    """Flight text the way Next.js holds it: a row whose props carry the posts array."""
    data = json.dumps(posts, separators=(",", ":"), ensure_ascii=False)
    return '0:["$","div",null,{"posts":%s,"after":1}]\n%s' % (data, tail)


def push_literals(flight, cuts=()):
    """JSON string literals for the flight text cut at the given offsets."""
    pieces = []
    start = 0
    for cut in list(cuts) + [len(flight)]:
        pieces.append(json.dumps(flight[start:cut]))
        start = cut
    return pieces


def next_posts_body(nonce, literals):
    """A page whose flight data sits in one push per literal, after an unrelated [0] push."""
    head = '<html><head><title>MARKER-OK</title><script nonce="%s" src="/app.js" async></script></head>' % nonce
    chunks = '<script nonce="%s">self.__next_f.push([0])</script>' % nonce
    chunks += "".join(
        '<script nonce="%s">self.__next_f.push([1,%s])</script>' % (nonce, literal)
        for literal in literals
    )
    return (head + "<body>" + chunks + "</body></html>\n").encode("utf-8")

def _posts_page(nonce, posts, cut_words):
    flight = posts_flight(posts)
    cuts = [flight.index(word) + 3 for word in cut_words]
    return next_posts_body(nonce, push_literals(flight, cuts))


def _renamed_alpha():
    posts = two_posts()
    posts[1]["title"] = "Alpha renamed"
    return posts


# The same two posts with a new nonce and different chunk splits, then one title changed.
POSTS_A = _posts_page("AbC12345", two_posts(), ("Say", "Beta is"))
POSTS_B = _posts_page("zY98xW76", two_posts(), ("changelog-beta", "claude-code", "Alpha"))
POSTS_C = _posts_page("Q1w2E3r4", _renamed_alpha(), ("Say", "Beta is"))
POSTS_NONE = next_posts_body("N0Posts1", push_literals('0:{"other":[1,2,3]}\n'))

ROUTES = {
    "/posts-a": (200, POSTS_A),
    "/posts-b": (200, POSTS_B),
    "/posts-c": (200, POSTS_C),
    "/posts-none": (200, POSTS_NONE),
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
        """Rows are (path, route, marker), optionally followed by compare and then companion."""
        lines = ["path\turl\tcompare\tcompanion\tmarker"]
        for row in rows:
            path, route, marker = row[:3]
            compare = row[3] if len(row) > 3 else "exact"
            companion = row[4] if len(row) > 4 else "-"
            lines.append("%s\thttp://127.0.0.1:%d%s\t%s\t%s\t%s" % (path, self.port, route, compare, companion, marker))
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
            "path\turl\tcompare\tcompanion\tmarker\n"
            "pages/a/three.html\t%s/good\tMARKER-OK\n"
            "pages/b/good.html\t%s/good\texact\t-\tMARKER-OK\n" % (base, base)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("line 2", result.stderr)
        self.assertFalse((self.out / "pages/a/three.html").exists())
        self.assertEqual((self.out / "pages/b/good.html").read_bytes(), GOOD_BODY)

    def test_unknown_compare_value_is_an_error_and_others_still_collected(self):
        base = "http://127.0.0.1:%d" % self.port
        result = self.run_sources(
            "path\turl\tcompare\tcompanion\tmarker\n"
            "pages/a/fuzzy.html\t%s/good\tfuzzy\t-\tMARKER-OK\n"
            "pages/b/good.html\t%s/good\texact\t-\tMARKER-OK\n" % (base, base)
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
        companion_by_path = {}
        for row in rows:
            self.assertEqual(len(row), 6, "expected (line, path, url, compare, companion, marker): %r" % (row,))
            number, path, url, compare, companion, marker = row
            self.assertIsNotNone(path, marker)
            compare_by_path[path] = compare
            companion_by_path[path] = companion
        self.assertEqual(compare_by_path, {
            "pages/code.claude.com/docs/en/changelog.md": "exact",
            "pages/claude.com/changelog.html": "nextjs",
            "pages/www.anthropic.com/legal/aup.html": "exact",
        })
        self.assertEqual(companion_by_path, {
            "pages/code.claude.com/docs/en/changelog.md": "-",
            "pages/claude.com/changelog.html": "posts",
            "pages/www.anthropic.com/legal/aup.html": "-",
        })

    def collect_posts(self, route):
        return self.run_collect([("pages/site/changelog.html", route, "MARKER-OK", "nextjs", "posts")])

    def test_companion_created_on_first_collect(self):
        result = self.collect_posts("/posts-a")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual((self.out / "pages/site/changelog.html").read_bytes(), POSTS_A)
        companion = self.out / "pages/site/changelog.posts.md"
        self.assertEqual(companion.read_bytes(), TWO_POSTS_RENDERED.encode("utf-8"))
        self.assertEqual(
            tree(self.out),
            {"pages", "pages/site", "pages/site/changelog.html", "pages/site/changelog.posts.md"},
        )

    def test_companion_not_rewritten_when_only_nonce_and_splits_change(self):
        self.assertNotEqual(POSTS_A, POSTS_B)
        self.assertEqual(collect.comparison_key(POSTS_A, "nextjs"), collect.comparison_key(POSTS_B, "nextjs"))
        page = self.out / "pages/site/changelog.html"
        companion = self.out / "pages/site/changelog.posts.md"
        self.assertEqual(self.collect_posts("/posts-a").returncode, 0)
        page_inode = page.stat().st_ino
        companion_inode = companion.stat().st_ino
        companion_bytes = companion.read_bytes()
        result = self.collect_posts("/posts-b")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(page.read_bytes(), POSTS_A)
        self.assertEqual(page.stat().st_ino, page_inode)
        self.assertEqual(companion.read_bytes(), companion_bytes)
        self.assertEqual(companion.stat().st_ino, companion_inode)

    def test_companion_updates_only_the_changed_entry(self):
        page = self.out / "pages/site/changelog.html"
        companion = self.out / "pages/site/changelog.posts.md"
        self.assertEqual(self.collect_posts("/posts-a").returncode, 0)
        before = companion.read_text(encoding="utf-8").splitlines()
        result = self.collect_posts("/posts-c")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(page.read_bytes(), POSTS_C)
        after = companion.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(before), len(after))
        changed = [(old, new) for old, new in zip(before, after) if old != new]
        self.assertEqual(changed, [("## 2026-11-30 - Alpha", "## 2026-11-30 - Alpha renamed")])

    def test_missing_posts_array_keeps_old_companion_and_exits_1(self):
        page = self.out / "pages/site/changelog.html"
        companion = self.out / "pages/site/changelog.posts.md"
        self.assertEqual(self.collect_posts("/posts-a").returncode, 0)
        companion_bytes = companion.read_bytes()
        result = self.collect_posts("/posts-none")
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAILED companion", result.stderr)
        self.assertIn("pages/site/changelog.posts.md", result.stderr)
        self.assertEqual(page.read_bytes(), POSTS_NONE)
        self.assertEqual(companion.read_bytes(), companion_bytes)

    def test_four_field_line_is_an_error_and_others_still_collected(self):
        base = "http://127.0.0.1:%d" % self.port
        result = self.run_sources(
            "path\turl\tcompare\tcompanion\tmarker\n"
            "pages/a/four.html\t%s/good\texact\tMARKER-OK\n"
            "pages/b/good.html\t%s/good\texact\t-\tMARKER-OK\n" % (base, base)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("line 2", result.stderr)
        self.assertFalse((self.out / "pages/a/four.html").exists())
        self.assertEqual((self.out / "pages/b/good.html").read_bytes(), GOOD_BODY)

    def test_companion_html_value_is_an_error_and_others_still_collected(self):
        base = "http://127.0.0.1:%d" % self.port
        result = self.run_sources(
            "path\turl\tcompare\tcompanion\tmarker\n"
            "pages/a/odd.html\t%s/good\texact\thtml\tMARKER-OK\n"
            "pages/b/good.html\t%s/good\texact\t-\tMARKER-OK\n" % (base, base)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("line 2", result.stderr)
        self.assertIn("html", result.stderr)
        self.assertFalse((self.out / "pages/a/odd.html").exists())
        self.assertEqual((self.out / "pages/b/good.html").read_bytes(), GOOD_BODY)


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


COMPANION_HEADER = "# claude.com/changelog: entries\n\nGenerated by collect.py from src.html. Do not edit.\n"

TWO_POSTS_RENDERED = (
    "# claude.com/changelog: entries\n"
    "\n"
    "Generated by collect.py from pages/site/changelog.html. Do not edit.\n"
    "\n"
    '## 2026-12-02 - Say "hi" to Beta\n'
    "\n"
    "id: changelog-beta-tools\n"
    "slug: beta-tools\n"
    "stage: Beta\n"
    "products: Claude Code, Claude API\n"
    "surfaces: Web\n"
    "media: image https://example.test/beta.png\n"
    "media alt: Beta screenshot\n"
    "\n"
    "Beta is here.\n"
    "\n"
    "## 2026-11-30 - Alpha\n"
    "\n"
    "id: changelog-alpha\n"
    "slug: alpha\n"
)


class CompanionTests(unittest.TestCase):
    def render_one(self, post):
        """The rendered entry for one post, without the three header lines."""
        text = collect.render_posts([post], "src.html")
        self.assertTrue(text.startswith(COMPANION_HEADER), text)
        self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"), repr(text))
        return text[len(COMPANION_HEADER):]

    def test_changelog_posts_reads_two_posts_split_over_three_chunks_with_escaped_quote(self):
        flight = posts_flight(two_posts())
        # The first cut falls between the backslash and the quote of an escaped quote in a title.
        cuts = [flight.index("Say") + 5, flight.index("Beta is") + 3]
        literals = push_literals(flight, cuts)
        self.assertEqual(len(literals), 3)
        body = next_posts_body("AbC12345", literals)
        self.assertEqual(body.count(b"self.__next_f.push([1,"), 3)
        self.assertEqual(body.count(b"self.__next_f.push([0])"), 1)
        posts = collect.changelog_posts(body)
        self.assertEqual([post["_id"] for post in posts], ["changelog-beta-tools", "changelog-alpha"])
        self.assertEqual(posts[0]["title"], 'Say "hi" to Beta')
        self.assertEqual(posts, two_posts())

    def test_render_posts_exact_output_for_two_posts(self):
        self.assertEqual(collect.render_posts(two_posts(), "pages/site/changelog.html"), TWO_POSTS_RENDERED)

    def test_render_link_mark(self):
        block = {
            "_type": "block", "_key": "k0", "style": "normal",
            "markDefs": [{"_key": "k1", "_type": "link", "href": "https://example.test/x"}],
            "children": [
                {"_type": "span", "_key": "a", "text": "See ", "marks": []},
                {"_type": "span", "_key": "b", "text": "the docs", "marks": ["k1"]},
                {"_type": "span", "_key": "c", "text": " now.", "marks": ["strong"]},
            ],
        }
        self.assertEqual(
            self.render_one(mk_post(summary=[block])),
            "\n## 2026-12-01 - Title\n\nid: changelog-x\n\nSee [the docs](https://example.test/x) now.\n",
        )

    def test_render_bullet_list_block(self):
        summary = [
            text_block("First", listItem="bullet", level=1),
            text_block("Second", listItem="bullet", level=1),
            text_block("Third", listItem="number", level=1),
        ]
        self.assertEqual(
            self.render_one(mk_post(summary=summary)),
            "\n## 2026-12-01 - Title\n\nid: changelog-x\n\n- First\n\n- Second\n\n1. Third\n",
        )

    def test_render_unsupported_block_type(self):
        summary = [text_block("Before."), {"_type": "image", "_key": "i1"}]
        self.assertEqual(
            self.render_one(mk_post(summary=summary)),
            "\n## 2026-12-01 - Title\n\nid: changelog-x\n\nBefore.\n\n[unsupported summary block: image]\n",
        )

    def test_render_null_media_omits_media_lines(self):
        out = self.render_one(mk_post(media=None, stage={"name": "GA", "slug": "ga"}))
        self.assertEqual(out, "\n## 2026-12-01 - Title\n\nid: changelog-x\nstage: GA\n")
        self.assertNotIn("media", out)

    def test_render_media_with_only_youtube_id(self):
        media = {"type": "youtube", "imageUrl": "", "videoUrl": None, "youtubeId": "abc123", "embedUrl": None, "alt": ""}
        self.assertEqual(
            self.render_one(mk_post(media=media)),
            "\n## 2026-12-01 - Title\n\nid: changelog-x\nmedia: youtube abc123\n",
        )

    def test_render_omits_empty_taxonomy_lists(self):
        post = mk_post(
            products=[], models=None, features=[{"name": "Search", "slug": "search"}],
            surfaces=[], departments=None, accountTypes=[],
        )
        self.assertEqual(
            self.render_one(post),
            "\n## 2026-12-01 - Title\n\nid: changelog-x\nfeatures: Search\n",
        )

    def test_no_pushes_is_companion_error(self):
        with self.assertRaises(collect.CompanionError):
            collect.changelog_posts(b"<html><title>MARKER-OK</title></html>")

    def test_no_posts_array_is_companion_error(self):
        body = next_posts_body("AbC12345", push_literals('0:{"other":[1,2]}\n'))
        with self.assertRaises(collect.CompanionError) as caught:
            collect.changelog_posts(body)
        self.assertIn("0", str(caught.exception))

    def test_two_posts_arrays_is_companion_error(self):
        data = json.dumps([mk_post()], separators=(",", ":"))
        flight = '0:{"posts":%s}\n1:{"posts":%s}\n' % (data, data)
        with self.assertRaises(collect.CompanionError) as caught:
            collect.changelog_posts(next_posts_body("AbC12345", push_literals(flight)))
        self.assertIn("2", str(caught.exception))

    def test_post_missing_title_is_companion_error(self):
        post = mk_post()
        del post["title"]
        body = next_posts_body("AbC12345", push_literals(posts_flight([post])))
        with self.assertRaises(collect.CompanionError):
            collect.changelog_posts(body)

    def test_duplicate_id_is_companion_error(self):
        posts = [mk_post(title="One"), mk_post(title="Two")]
        body = next_posts_body("AbC12345", push_literals(posts_flight(posts)))
        with self.assertRaises(collect.CompanionError):
            collect.changelog_posts(body)

    def test_emoji_split_across_chunks_is_rejoined(self):
        title = "Rocket \U0001F680 launch"
        flight = posts_flight([mk_post(title=title)])
        literal = json.dumps(flight)
        cut = literal.index("\\ud83d") + len("\\ud83d")
        self.assertEqual(literal[cut:cut + len("\\ude80")], "\\ude80")
        # Two push literals, cut between the two halves of the surrogate pair.
        body = next_posts_body("AbC12345", [literal[:cut] + '"', '"' + literal[cut:]])
        self.assertEqual(body.count(b"self.__next_f.push([1,"), 2)
        posts = collect.changelog_posts(body)
        self.assertEqual(posts[0]["title"], title)
        text = collect.render_posts(posts, "src.html")
        self.assertIn(title, text.encode("utf-8").decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
