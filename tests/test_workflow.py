import re
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "collect.yml"

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
FINAL_CONDITION = "steps.collect.outcome == 'failure'"


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_workflow_dispatch_and_twice_daily_central_schedule_are_present(self):
        self.assertRegex(self.text, r"(?m)^  workflow_dispatch:")
        crons = re.findall(r'(?m)^\s*- cron:\s*"([^"]*)"', self.text)
        self.assertEqual(crons, ["47 7,19 * * *"])
        self.assertRegex(
            self.text,
            r'(?m)^    - cron: "47 7,19 \* \* \*"\n      timezone: "America/Chicago"$',
        )

    def test_permissions_grant_contents_write_and_nothing_else(self):
        self.assertEqual(len(re.findall(r"(?m)^\s*permissions:", self.text)), 1)
        block = re.search(r"(?m)^permissions:\n((?:[ \t]+\S.*\n?)+)", self.text)
        self.assertIsNotNone(block, "expected a top-level permissions block")
        granted = {}
        for line in block.group(1).splitlines():
            key, _, value = line.strip().partition(":")
            granted[key.strip()] = value.strip()
        self.assertEqual(granted, {"contents": "write"})

    def test_every_uses_line_is_pinned_to_a_full_commit_sha(self):
        uses = re.findall(r"(?m)^\s*(?:-\s+)?uses:\s*(\S+)", self.text)
        self.assertTrue(uses, "expected at least one uses: line")
        for reference in uses:
            self.assertRegex(reference, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
        self.assertEqual({u.split("@")[0] for u in uses}, {"actions/checkout"})

    def test_commit_author_is_the_actions_bot(self):
        self.assertIn('git config user.name "%s"' % BOT_NAME, self.text)
        self.assertIn('git config user.email "%s"' % BOT_EMAIL, self.text)
        self.assertIn("Collect pages", self.text)

    def test_steps_run_in_the_expected_order(self):
        positions = [
            self.text.index("actions/checkout@"),
            self.text.index("unittest discover"),
            self.text.index("python3 collect.py"),
            self.text.index("git add pages"),
            self.text.index("git diff --cached --quiet"),
            self.text.index("git push"),
        ]
        self.assertEqual(positions, sorted(positions))

    def test_collect_step_cannot_skip_the_commit_step(self):
        step = re.search(r"(?m)^      - name: Collect pages\n((?:        .*\n)+)", self.text)
        self.assertIsNotNone(step)
        self.assertIn("id: collect", step.group(1))
        self.assertIn("continue-on-error: true", step.group(1))

    def test_final_step_fails_the_job_when_collect_failed(self):
        steps = re.split(r"(?m)^      - ", self.text)
        final = steps[-1]
        self.assertIn("if: " + FINAL_CONDITION, final)
        self.assertIn("exit 1", final)
        commit_index = next(i for i, s in enumerate(steps) if "git diff --cached --quiet" in s)
        self.assertGreater(len(steps) - 1, commit_index)


if __name__ == "__main__":
    unittest.main()
