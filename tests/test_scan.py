import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCAN = Path(__file__).resolve().parent.parent / "scripts" / "scan.py"

# Everything that could trip this repo's own scan is assembled at runtime.
FAKE_TOKEN = "gh" + "p_" + "a1B2c3D4" * 5
PLANTED = "zzq" + "-planted"
SHORT_PATTERN = "ma" + "rc"
ALLOWED_URL = "https://github.com/ques10marc/anthropic-collector"
ALLOWED_EMAIL = "ques10marc@users.noreply.github.com"
OTHER_REPO = "github.com/ques10" + "ma" + "rc/other-repo"

GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo)] + list(args),
        capture_output=True, text=True, env=GIT_ENV,
    )
    if result.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args), result.stderr))
    return result.stdout


class ScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "test@example.invalid")

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def set_patterns(self, *patterns):
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "identity-patterns").write_text("\n".join(patterns) + "\n", encoding="utf-8")

    def commit(self, message="Add files"):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)

    def scan(self):
        return subprocess.run(
            [sys.executable, str(SCAN), "--repo", str(self.repo)],
            capture_output=True, text=True, env=GIT_ENV,
        )

    def test_clean_file_passes(self):
        self.write("notes.txt", "nothing to see here\n")
        self.commit()
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_planted_token_fails_and_is_not_echoed(self):
        self.write("secret.txt", "first line\ntoken = %s\n" % FAKE_TOKEN)
        self.commit()
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("secret.txt:2", output)
        self.assertNotIn(FAKE_TOKEN, output)

    def test_planted_pattern_fails_case_insensitively_and_is_not_echoed(self):
        self.set_patterns(PLANTED)
        self.write("page.txt", "ok\nok\nsee %s here\n" % PLANTED.upper())
        self.commit()
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("page.txt:3", output)
        self.assertNotIn(PLANTED, output.lower())

    def test_allowed_repo_url_and_noreply_email_pass(self):
        self.set_patterns(SHORT_PATTERN)
        self.write("README.md", "Repo: %s\nContact: %s\n" % (ALLOWED_URL, ALLOWED_EMAIL))
        self.commit()
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_other_text_containing_the_pattern_still_fails(self):
        self.set_patterns(SHORT_PATTERN)
        self.write("README.md", "Repo: %s\nOther: %s\n" % (ALLOWED_URL, OTHER_REPO))
        self.commit()
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("README.md:2", output)
        self.assertNotIn("README.md:1", output)

    def test_missing_patterns_file_uses_builtins_only_and_does_not_fail(self):
        self.write("notes.txt", "nothing to see here\n")
        self.commit()
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("built-in patterns only", result.stdout + result.stderr)

    def test_builtin_patterns_still_apply_without_patterns_file(self):
        self.write("secret.txt", "%s\n" % FAKE_TOKEN)
        self.commit()
        self.assertEqual(self.scan().returncode, 1)

    def test_commit_message_hit_fails(self):
        self.set_patterns(PLANTED)
        self.write("notes.txt", "clean\n")
        self.commit("Fix for %s" % PLANTED)
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("message", output)
        self.assertNotIn(PLANTED, output.lower())

    def test_commit_author_hit_fails(self):
        self.set_patterns(PLANTED)
        git(self.repo, "config", "user.name", "Someone " + PLANTED)
        self.write("notes.txt", "clean\n")
        self.commit()
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("author", output)

    def test_allowed_noreply_author_passes(self):
        self.set_patterns(SHORT_PATTERN)
        git(self.repo, "config", "user.email", ALLOWED_EMAIL)
        self.write("notes.txt", "clean\n")
        self.commit()
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_earlier_commit_message_is_scanned_too(self):
        self.set_patterns(PLANTED)
        self.write("a.txt", "clean\n")
        self.commit("First %s" % PLANTED)
        self.write("b.txt", "clean\n")
        self.commit("Second, clean")
        self.assertEqual(self.scan().returncode, 1)

    def test_identity_pattern_in_a_collected_page_does_not_fail(self):
        self.set_patterns(PLANTED)
        self.write("pages/site/page.html", "ok\nsee %s here\n" % PLANTED)
        self.commit()
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_builtin_token_in_a_collected_page_still_fails(self):
        self.set_patterns(PLANTED)
        self.write("pages/site/page.html", "ok\ntoken = %s\n" % FAKE_TOKEN)
        self.commit()
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("pages/site/page.html:2", output)
        self.assertNotIn(FAKE_TOKEN, output)

    def test_identity_pattern_in_paths_that_only_contain_pages_still_fails(self):
        self.set_patterns(PLANTED)
        self.write("notes/pages.md", "see %s here\n" % PLANTED)
        self.write("other/pages/x.md", "see %s here\n" % PLANTED)
        self.commit()
        result = self.scan()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("notes/pages.md:1", output)
        self.assertIn("other/pages/x.md:1", output)


if __name__ == "__main__":
    unittest.main()
