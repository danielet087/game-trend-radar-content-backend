"""Workflow commands never contain a ${{ }} expression: its value would be read as part of the command."""
from pathlib import Path
import re
import unittest

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def run_lines(source):
    """(line number, text) of every line in a `run:` step, one-line and block forms."""
    indent = None
    for number, line in enumerate(source.splitlines(), 1):
        depth = len(line) - len(line.lstrip())
        if indent is not None and line.strip() and depth <= indent:
            indent = None
        start = re.match(r"(\s*(?:- )?)run:(.*)", line)
        if indent is None and start:
            indent = len(start[1])
            yield number, start[2]
        elif indent is not None:
            yield number, line


class WorkflowCommandTests(unittest.TestCase):
    def test_no_expression_is_written_into_a_command(self):
        files = sorted(WORKFLOWS.glob("*.yml"))
        self.assertTrue(files)
        found = [f"{path.name}:{number}" for path in files
                 for number, line in run_lines(path.read_text(encoding="utf-8")) if "${{" in line]
        self.assertEqual(found, [])

    def test_the_check_sees_both_forms_and_nothing_else(self):
        source = "steps:\n  - run: echo ${{ a }}\n  - name: x\n    env:\n      A: ${{ b }}\n    run: |\n      echo\n\n      ${{ c }}\n    with:\n      d: ${{ d }}\n"
        self.assertEqual([number for number, line in run_lines(source) if "${{" in line], [2, 9])


if __name__ == "__main__":
    unittest.main()
