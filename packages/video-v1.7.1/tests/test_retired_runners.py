from pathlib import Path
import tempfile
import unittest
import json

from tools.workflow import grouped
from orchestrator.application.cli import _paper_opening_speech


class RetiredRunnerTests(unittest.TestCase):
    def test_old_launchers_absent(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("jy_poll.ps1", "run_task.template.ps1", "run_batch.ps1",
                     "scripts/run_pipeline.ps1", "tools/workflow/scheduled.py",
                     "doubao-jianying-orchestrator/orchestrator/selection/ai_editor.py"):
            self.assertFalse((root / name).exists(), name)

    def test_no_automatic_selection_on_missing_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "in.json"
            queue.write_text(json.dumps([dict(record_id="missing", delivery_mode="preview")]))
            work = Path(tmp) / "work"
            result = grouped.run_once(queue, work, dry_run=True)
            self.assertEqual(result["tasks"][0]["reason"], "EDIT_PLAN_REQUIRED")
            self.assertFalse(work.exists())

    def test_paper_count_is_not_quantity(self):
        self.assertEqual(_paper_opening_speech("1234，数一数", "1 2 3 4，数一数"), "一，二，三，四，数一数")
        for text in ("320抽", "1234，年份", "1 2 4，错序", "1 2 3包"):
            self.assertEqual(_paper_opening_speech(text, text), text)

    def test_paper_fast_count_needs_multiple_windows(self):
        from tools.acceptance.catalog_cut_qc import _paper_count_sequence
        setup = dict(category="zhipin", kind="sentence", texts=["一包两包三包"], windows=[{}, {}, {}])
        self.assertTrue(_paper_count_sequence(setup))
        self.assertFalse(_paper_count_sequence(dict(setup, category="weipin")))
        self.assertFalse(_paper_count_sequence(dict(setup, texts=["320抽"])))
        self.assertFalse(_paper_count_sequence(dict(setup, windows=[{}])))
