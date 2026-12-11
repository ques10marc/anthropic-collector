#!/usr/bin/env python3
"""Fetch the pages listed in a sources file and write them to disk.

Each source is one tab-separated line: path, URL, compare, companion, marker
(the first line is a header). A page is written only if the response is HTTP
200, the body is non-empty and under 10 MB, and the marker occurs in the decoded
text. A failed source leaves any existing file untouched and does not stop the
others.

The compare column decides when a new fetch replaces an existing file. With
"exact" it always does. With "nextjs" it does not when the two copies are equal
after ignoring the per-request CSP nonce and where the page data is split into
script chunks; the file on disk is always the exact bytes the server sent.

The companion column is "-" for none, or "posts" to also write a readable
Markdown list of the changelog posts held in the stored page's data. It goes
next to the page, with the suffix replaced by ".posts.md", and is built from
the stored file (never fetched), so it is rewritten only when its text changes.
If it cannot be built, "FAILED companion ..." is reported, the old companion and
the page are kept, and the exit status is 1.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

USER_AGENT = (
    "anthropic-collector/0.1 "
    "(+https://github.com/ques10marc/anthropic-collector)"
)
TIMEOUT = 30
MAX_BYTES = 10 * 1024 * 1024
CHUNK = 64 * 1024


COMPARE_MODES = ("exact", "nextjs")
COMPANION_KINDS = ("-", "posts")


class SourceError(Exception):
    """A single source failed; the message says why."""


def parse_sources(sources_file):
    """Return (line_number, path, url, compare, companion, marker) tuples, skipping header and blanks.

    A bad line becomes (line_number, None, None, None, None, error message).
    """
    rows = []
    with open(sources_file, encoding="utf-8", newline="") as handle:
        for number, line in enumerate(handle, start=1):
            if number == 1:
                continue
            line = line.rstrip("\r\n")
            if not line.strip():
                continue
            fields = line.split("\t", 4)
            if len(fields) != 5 or not all(fields):
                message = "line %d: expected path, URL, compare, companion, marker separated by tabs" % number
                rows.append((number, None, None, None, None, message))
                continue
            if fields[2] not in COMPARE_MODES:
                message = "line %d: compare must be exact or nextjs, got %r" % (number, fields[2])
                rows.append((number, None, None, None, None, message))
                continue
            if fields[3] not in COMPANION_KINDS:
                message = "line %d: companion must be - or posts, got %r" % (number, fields[3])
                rows.append((number, None, None, None, None, message))
                continue
            rows.append((number, fields[0], fields[1], fields[2], fields[3], fields[4]))
    return rows


def destination(out_dir, rel_path):
    pure = PurePosixPath(rel_path)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        raise SourceError("path must be relative and stay inside the output folder")
    return Path(out_dir).joinpath(*pure.parts)


def fetch(url):
    """Return (body, content_charset). Raises SourceError on any failure."""
    scheme = urllib.parse.urlparse(url).scheme
    if scheme not in ("http", "https"):
        raise SourceError("unsupported URL scheme %r" % scheme)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    deadline = time.monotonic() + TIMEOUT
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise SourceError("HTTP %d" % response.status)
            charset = response.headers.get_content_charset()
            chunks = []
            total = 0
            while True:
                if time.monotonic() > deadline:
                    raise SourceError("timed out after %d s" % TIMEOUT)
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise SourceError("body larger than 10 MB")
                chunks.append(chunk)
    except SourceError:
        raise
    except urllib.error.HTTPError as error:
        raise SourceError("HTTP %d" % error.code)
    except urllib.error.URLError as error:
        raise SourceError("request failed: %s" % error.reason)
    except (OSError, ValueError) as error:
        raise SourceError("request failed: %s" % error)
    return b"".join(chunks), charset


def check_body(body, charset, marker):
    if not body:
        raise SourceError("empty body")
    try:
        text = body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    if marker not in text:
        raise SourceError("marker not found (possible block or challenge page)")


# The seam between two page-data chunks: Next.js splits its data over many
# <script nonce="...">self.__next_f.push([1,"..."])</script> tags, and the split
# points move from fetch to fetch.
NEXTJS_CHUNK_BOUNDARY = re.compile(
    rb'"\]\)</script><script(?: nonce="[^"]*")?>self\.__next_f\.push\(\[1,"'
)
NEXTJS_NONCE = re.compile(rb'nonce="([^"]+)"')


def comparison_key(body, compare):
    """Return bytes that are equal for two fetches of the same content.

    "exact" returns the body itself. "nextjs" joins the page-data chunks and
    replaces the per-request CSP nonce (found in the script attributes and
    again inside the page data) with a fixed word.
    """
    if compare != "nextjs":
        return body
    body = NEXTJS_CHUNK_BOUNDARY.sub(b"", body)
    match = NEXTJS_NONCE.search(body)
    if match:
        body = body.replace(match.group(1), b"NONCE")
    return body


class CompanionError(Exception):
    """A readable companion could not be built from a stored page; the message says why."""


NEXTJS_PUSH = re.compile(rb'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
POSTS_KEY = '"posts":['
TAXONOMY_KEYS = ("products", "models", "features", "surfaces", "departments", "accountTypes")
MEDIA_URL_KEYS = ("imageUrl", "videoUrl", "youtubeId", "embedUrl")


def nextjs_flight(body):
    """Return a Next.js page's data: every self.__next_f.push([1,"..."]) payload, decoded and joined in order."""
    parts = []
    for match in NEXTJS_PUSH.finditer(body):
        try:
            parts.append(json.loads(match.group(1).decode("utf-8")))
        except ValueError as error:
            raise CompanionError("page data chunk is not valid JSON text: %s" % error)
    if not parts:
        raise CompanionError("no page data found (no self.__next_f.push([1,...]) calls)")
    joined = "".join(parts)
    # A chunk can end between the two halves of a surrogate pair; the joined text then holds
    # two lone surrogates, which this recombines (and rejects if one is truly unpaired).
    try:
        return joined.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError as error:
        raise CompanionError("page data has an unpaired surrogate: %s" % error)


def _check_post(index, post):
    where = "post %d" % index
    if not isinstance(post, dict):
        raise CompanionError("%s is not an object" % where)
    for key in ("_id", "title", "publishedDate"):
        if not isinstance(post.get(key), str) or not post[key]:
            raise CompanionError("%s has no %s" % (where, key))
    where = "post %s" % post["_id"]
    if post.get("summary") is not None and not isinstance(post["summary"], list):
        raise CompanionError("%s: summary is not a list" % where)
    if post.get("stage") is not None and not isinstance(post["stage"], dict):
        raise CompanionError("%s: stage is not an object" % where)
    if post.get("media") is not None and not isinstance(post["media"], dict):
        raise CompanionError("%s: media is not an object" % where)
    for key in TAXONOMY_KEYS:
        value = post.get(key)
        if value is not None and not (isinstance(value, list) and all(isinstance(item, dict) for item in value)):
            raise CompanionError("%s: %s is not a list of objects" % (where, key))


def changelog_posts(body):
    """Return the list of posts held in the page data of a stored claude.com/changelog page."""
    flight = nextjs_flight(body)
    count = flight.count(POSTS_KEY)
    if count != 1:
        raise CompanionError('expected one %s array in the page data, found %d' % (POSTS_KEY, count))
    start = flight.index(POSTS_KEY) + len(POSTS_KEY) - 1
    try:
        posts, _ = json.JSONDecoder().raw_decode(flight, start)
    except ValueError as error:
        raise CompanionError("posts array is not valid JSON: %s" % error)
    if not isinstance(posts, list) or not posts:
        raise CompanionError("posts array is empty")
    seen = set()
    for index, post in enumerate(posts):
        _check_post(index, post)
        if post["_id"] in seen:
            raise CompanionError("duplicate post id %s" % post["_id"])
        seen.add(post["_id"])
    return posts


def _text(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _one_line(value):
    return re.sub(r"[\r\n  ]+", " ", _text(value))


def _render_block(block):
    """One summary block as one paragraph, or None if it has no text."""
    if not isinstance(block, dict) or block.get("_type") != "block":
        kind = block.get("_type") if isinstance(block, dict) else type(block).__name__
        return "[unsupported summary block: %s]" % (_text(kind) or "unknown")
    links = {}
    for definition in block.get("markDefs") or []:
        if isinstance(definition, dict) and definition.get("_type") == "link" and definition.get("href"):
            links[definition.get("_key")] = _text(definition["href"])
    pieces = []
    for child in block.get("children") or []:
        if not isinstance(child, dict) or child.get("_type") != "span":
            continue
        text = _text(child.get("text"))
        href = next((links[m] for m in child.get("marks") or [] if isinstance(m, str) and m in links), None)
        pieces.append("[%s](%s)" % (text, href) if href and text else text)
    text = _one_line("".join(pieces))
    if not text.strip():
        return None
    return {"bullet": "- ", "number": "1. "}.get(block.get("listItem"), "") + text


def render_posts(posts, source_path):
    """Render posts (newest first, as on the page) as Markdown, one entry per post."""
    lines = [
        "# claude.com/changelog: entries",
        "",
        "Generated by collect.py from %s. Do not edit." % _one_line(source_path),
    ]
    for post in posts:
        lines += ["", "## %s - %s" % (_one_line(post["publishedDate"]), _one_line(post["title"])), ""]
        lines.append("id: %s" % _one_line(post["_id"]))
        if _one_line(post.get("slug")):
            lines.append("slug: %s" % _one_line(post["slug"]))
        stage = post.get("stage")
        if stage and _one_line(stage.get("name")):
            lines.append("stage: %s" % _one_line(stage["name"]))
        for key in TAXONOMY_KEYS:
            names = [_one_line(item.get("name")) for item in post.get(key) or [] if _one_line(item.get("name"))]
            if names:
                lines.append("%s: %s" % (key, ", ".join(names)))
        media = post.get("media")
        if media:
            url = next((_one_line(media[key]) for key in MEDIA_URL_KEYS if _one_line(media.get(key))), "")
            described = " ".join(part for part in (_one_line(media.get("type")), url) if part)
            if described:
                lines.append("media: %s" % described)
            if _one_line(media.get("alt")):
                lines.append("media alt: %s" % _one_line(media["alt"]))
        for block in post.get("summary") or []:
            paragraph = _render_block(block)
            if paragraph is not None:
                lines += ["", paragraph]
    return "\n".join(line.rstrip(" ") for line in lines) + "\n"


def write_atomic(dest, body):
    dest.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix="." + dest.name + ".", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(handle, "wb") as temp:
            temp.write(body)
            temp.flush()
            os.fsync(temp.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, str(dest))
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def write_companion(out_dir, rel_path, dest):
    """Rebuild the readable companion of a stored page; return 1 after reporting a failure, else 0.

    The old companion file is left alone on failure, and is rewritten only if its bytes change.
    """
    companion_rel = str(PurePosixPath(rel_path).with_suffix(".posts.md"))
    try:
        data = render_posts(changelog_posts(dest.read_bytes()), rel_path).encode("utf-8")
        target = destination(out_dir, companion_rel)
        if not target.is_file() or target.read_bytes() != data:
            write_atomic(target, data)
    except (CompanionError, ValueError, OSError) as error:
        print("FAILED companion %s: %s" % (companion_rel, error), file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sources", default="sources.tsv", help="sources file (default: sources.tsv)")
    parser.add_argument("--out", default=str(here), help="output folder (default: the repo root)")
    args = parser.parse_args(argv)

    sources = Path(args.sources)
    if not sources.is_absolute() and not sources.exists() and (here / sources).exists():
        sources = here / sources
    try:
        rows = parse_sources(sources)
    except OSError as error:
        print("cannot read sources file %s: %s" % (args.sources, error), file=sys.stderr)
        return 2

    show_progress = sys.stderr.isatty()
    failed = 0
    for index, (number, rel_path, url, compare, companion, marker) in enumerate(rows, start=1):
        label = rel_path or "line %d" % number
        if show_progress:
            print("%d of %d: %s" % (index, len(rows), label), file=sys.stderr)
        try:
            if rel_path is None:
                raise SourceError(marker)
            dest = destination(args.out, rel_path)
            body, charset = fetch(url)
            check_body(body, charset, marker)
            unchanged = (
                compare == "nextjs"
                and dest.is_file()
                and comparison_key(dest.read_bytes(), compare) == comparison_key(body, compare)
            )
            if not unchanged:
                write_atomic(dest, body)
        except (SourceError, OSError) as error:
            failed += 1
            print("FAILED %s (%s): %s" % (label, url, error), file=sys.stderr)
            continue
        if companion == "posts":
            failed += write_companion(args.out, rel_path, dest)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
