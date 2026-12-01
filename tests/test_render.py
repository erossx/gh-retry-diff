"""Report visibility and Markdown escaping."""
import unittest

from retry_diff.compare import compare
from retry_diff.render import field, markdown


class RenderTests(unittest.TestCase):
    def test_retained_rows_have_links_on_request(self):
        def run(attempt):
            return {"id": 44, "workflow_id": 8, "run_attempt": attempt, "head_sha": "c" * 40,
                    "status": "completed", "conclusion": "success"}

        job = {"id": 12, "name": "docs", "run_id": 44, "run_attempt": 1, "status": "completed",
               "conclusion": "success", "steps": [], "html_url": "https://untrusted.invalid/"}
        report = compare(run(1), run(2), [job], [job])
        report.update(repository="example/project", kind="comparison")
        report["run"].update(before_url="https://github.com/example/project/actions/runs/44/attempts/1",
                             after_url="https://github.com/example/project/actions/runs/44/attempts/2")
        default = markdown(report)
        self.assertIn("--all-jobs", default)
        self.assertNotIn("/job/12", default)
        full = markdown(report, all_jobs=True)
        self.assertIn("https://github.com/example/project/actions/runs/44/job/12", full)
        self.assertNotIn("untrusted.invalid", full)

    def test_untrusted_table_text_stays_in_one_cell(self):
        rendered = field("compile\n| <img>\x1b[0m\u202e")
        self.assertNotIn("|", rendered)
        self.assertNotIn("<img>", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\u202e", rendered)
