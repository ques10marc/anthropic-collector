#!/usr/bin/env python3
"""Fetch the pages listed in a sources file and write them to disk.

Each source is one tab-separated line: path, URL, marker (the first line is a
header). A page is written only if the response is HTTP 200, the body is
non-empty and under 10 MB, and the marker occurs in the decoded text. A failed
source leaves any existing file untouched and does not stop the others.
"""
import argparse
import os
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


class SourceError(Exception):
    """A single source failed; the message says why."""


def parse_sources(sources_file):
    """Return (line_number, path, url, marker) tuples, skipping header and blanks."""
    rows = []
    with open(sources_file, encoding="utf-8", newline="") as handle:
        for number, line in enumerate(handle, start=1):
            if number == 1:
                continue
            line = line.rstrip("\r\n")
            if not line.strip():
                continue
            fields = line.split("\t", 2)
            if len(fields) != 3 or not all(fields):
                rows.append((number, None, None, "line %d: expected path, URL, marker separated by tabs" % number))
                continue
            rows.append((number, fields[0], fields[1], fields[2]))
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
    for index, (number, rel_path, url, marker) in enumerate(rows, start=1):
        label = rel_path or "line %d" % number
        if show_progress:
            print("%d of %d: %s" % (index, len(rows), label), file=sys.stderr)
        try:
            if rel_path is None:
                raise SourceError(marker)
            dest = destination(args.out, rel_path)
            body, charset = fetch(url)
            check_body(body, charset, marker)
            write_atomic(dest, body)
        except (SourceError, OSError) as error:
            failed += 1
            print("FAILED %s (%s): %s" % (label, url, error), file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
