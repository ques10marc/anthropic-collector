#!/usr/bin/env python3
"""Scan tracked files and commit metadata for identity and secret leaks.

Checks the content of every file in `git ls-files`, and the author, committer
and message of every commit in `git log`. It fails on:
  * patterns from .git/info/identity-patterns (one case-insensitive literal
    per line; that file is never tracked), and
  * built-in secret patterns.
Files under pages/ are collected third-party text, so they are checked with the
built-in patterns only; identity patterns still apply to every other file and
to all commit metadata.
It prints where a hit is (file and line, or commit and field), never the match.
If the patterns file is missing (always so on the CI runner) only the built-in
patterns run, and that is not a failure.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

# Text removed from a line before matching, so these exact strings are allowed.
ALLOWED = (
    "github.com/ques10marc/anthropic-collector",
    "ques10marc@users.noreply.github.com",
)

# Built-in patterns are assembled from fragments so that this file's own source
# text can never match them.
BUILTIN = (
    ("GitHub token", re.compile(r"\bgh[pousr]" + "_" + r"[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained token", re.compile("github" + "_pat_" + r"[A-Za-z0-9_]{20,}")),
    ("Anthropic API key", re.compile("sk" + "-ant-" + r"[A-Za-z0-9_\-]{20,}")),
    ("AWS access key id", re.compile("AK" + "IA" + r"[0-9A-Z]{16}")),
    ("PEM private key header", re.compile("-----BEGIN " + r"(?:[A-Z0-9]+ )*" + "PRIVATE" + " KEY-----")),
)

GIT_NO_CONFIG_NOISE = ("-c", "core.quotepath=off")


def git(repo, *args, check=True):
    result = subprocess.run(
        ["git", "-C", str(repo)] + list(GIT_NO_CONFIG_NOISE) + list(args),
        capture_output=True,
    )
    if check and result.returncode != 0:
        sys.exit("scan: git %s failed: %s" % (" ".join(args), result.stderr.decode("utf-8", "replace").strip()))
    return result


def load_identity_patterns(repo):
    git_dir = git(repo, "rev-parse", "--absolute-git-dir").stdout.decode().strip()
    path = Path(git_dir) / "info" / "identity-patterns"
    if not path.is_file():
        return None
    patterns = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if line and not line.startswith("#"):
            patterns.append((number, line.lower()))
    return patterns


def strip_allowed(line):
    for allowed in ALLOWED:
        line = re.sub(re.escape(allowed), "", line, flags=re.IGNORECASE)
    return line


def check_line(line, identity):
    """Return labels (never the matched text) for every rule the line breaks."""
    hits = []
    line = strip_allowed(line)
    lowered = line.lower()
    for number, pattern in identity:
        if pattern in lowered:
            hits.append("identity pattern #%d" % number)
    for label, regex in BUILTIN:
        if regex.search(line):
            hits.append(label)
    return hits


def scan_files(repo, identity):
    findings = []
    names = git(repo, "ls-files", "-z").stdout.split(b"\0")
    count = 0
    for raw in names:
        if not raw:
            continue
        name = raw.decode("utf-8", "replace")
        path = Path(repo) / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        count += 1
        file_identity = [] if name.startswith("pages/") else identity
        for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), start=1):
            for label in check_line(line, file_identity):
                findings.append("%s:%d: %s" % (name, number, label))
    return count, findings


def scan_commits(repo, identity):
    findings = []
    result = git(repo, "log", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B%x1e", check=False)
    if result.returncode != 0:
        return 0, findings
    records = [r for r in result.stdout.decode("utf-8", "replace").split("\x1e") if r.strip()]
    for record in records:
        commit, author, author_email, committer, committer_email, message = record.strip("\n").split("\x1f", 5)
        short = commit.strip()[:10]
        fields = (
            ("author name", author), ("author email", author_email),
            ("committer name", committer), ("committer email", committer_email),
        )
        for field, value in fields:
            for label in check_line(value, identity):
                findings.append("commit %s %s: %s" % (short, field, label))
        for number, line in enumerate(message.splitlines(), start=1):
            for label in check_line(line, identity):
                findings.append("commit %s message line %d: %s" % (short, number, label))
    return len(records), findings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=".", help="repository to scan (default: current folder)")
    args = parser.parse_args(argv)

    patterns = load_identity_patterns(args.repo)
    if patterns is None:
        print("scan: .git/info/identity-patterns not found; using built-in patterns only")
        patterns = []

    file_count, file_findings = scan_files(args.repo, patterns)
    commit_count, commit_findings = scan_commits(args.repo, patterns)
    findings = file_findings + commit_findings
    for finding in findings:
        print(finding)
    if findings:
        print("scan: FAILED with %d finding(s) (%d files, %d commits)" % (len(findings), file_count, commit_count))
        return 1
    print("scan: ok (%d files, %d commits)" % (file_count, commit_count))
    return 0


if __name__ == "__main__":
    sys.exit(main())
