"""CI must collect tests by pattern, not by an explicit file list.

The gap this covers: this repo's CI step listed every test file by name.
Four files were written, run, and then never added to that list, so they
passed locally while CI never saw them:

    test_changelog_order.py
    test_install_claim.py
    test_release_artifact.py
    test_v044_env_collisions.py

That is 30 tests guarding real regressions -- the CHANGELOG listing
releases newest-first, the documented install line pointing at a release
artifact that exists, and a dotted key in an INI file colliding with a
nested config path -- and not one of them ran in CI.

A green CI badge was telling the truth about 128 tests while 30 more sat
unrun in the repository. The same defect had already been found and
fixed once in this repo: the old comment said "Every test file must be
named here", and `test_v042_secret_heuristic.py` -- written for 0.4.2 --
was left off the list, so the 9 tests that justify the masking fix never
ran in CI either.

The fix is one line: `python -m pytest -v` collects by pattern, so a new
file named `test_*.py` runs without another edit. These assertions pin
that, so the list cannot creep back in.
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _pytest_invocations(text: str) -> list[str]:
    """Return every pytest invocation in the workflow.

    Handles the folded (`>-`) and literal (`|`) block styles GitHub
    Actions supports, because an explicit file list is usually written
    that way.
    """
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if "pytest" in stripped:
            out.append(stripped)
    return out


class TestCICollection(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(
            CI_WORKFLOW.exists(),
            "no CI workflow at " + str(CI_WORKFLOW),
        )
        self.text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.invocations = _pytest_invocations(self.text)

    def test_ci_runs_pytest(self) -> None:
        self.assertTrue(self.invocations, "CI workflow never invokes pytest")

    def test_no_explicit_test_file_list(self) -> None:
        """A `python -m pytest <file> <file> ...` list is the bug.

        Bare `python -m pytest` (optionally with `-v`/`-q`/`--ignore=`)
        collects by pattern. Anything that names a `.py` file after the
        pytest arguments is an explicit list, and a file left off it
        silently never runs.
        """
        offenders = []
        for invocation in self.invocations:
            for part in invocation.split():
                if part.endswith(".py"):
                    offenders.append(invocation)
                    break
        self.assertEqual(
            offenders,
            [],
            "CI passes an explicit test-file list; a new test file would "
            "silently never run:\n  " + "\n  ".join(offenders),
        )

    def test_workflow_documents_the_pattern_rule(self) -> None:
        """The workflow must explain why, so nobody 'tidies' it back.

        A comment is the only thing that stops the next person from
        replacing the pattern with an explicit list -- which is a change
        that looks like tidiness and silently disables new tests.
        """
        self.assertRegex(
            self.text,
            r"Collect by pattern",
            "the CI workflow should say why it collects by pattern",
        )

    def test_every_test_file_is_collected(self) -> None:
        """Every `test_*.py` in the repo must be collectable by pattern.

        Guards the actual outcome, not just the workflow text: if pytest's
        default collection misses a file (a bad package layout, a name
        pytest does not treat as a test module), this fails.
        """
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        collected = result.stdout
        self.assertEqual(result.returncode, 0, collected + result.stderr)

        missing = []
        for path in sorted(REPO_ROOT.rglob("test_*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel not in collected:
                missing.append(rel)
        self.assertEqual(
            missing,
            [],
            "test files pytest does not collect by default: " + ", ".join(missing),
        )


if __name__ == "__main__":
    unittest.main()
