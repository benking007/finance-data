"""Read-only licensed exports use synthetic batches and temporary files."""

from datetime import date
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from financedb.dashboard_study_exports import read_export


TODAY = date(2026, 12, 22)


class StudyExportTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"FINANCEDB_DASHBOARD_STUDY_DIR": str(self.root)}))

    def write(self, prefix, day, **fields):
        path = self.root / f"{prefix}-{day}.json"
        path.write_text(json.dumps({"asOf": day, **fields}), encoding="utf8")
        return path

    def test_rejected_batch_preserves_last_complete_same_date_ranking(self):
        ref = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static" / "dividend.json"
        rows = [{"name": r["name"], "gross": 4.2, "percentile": None if r["shortHistory"] else 33}
                for r in json.loads(ref.read_text(encoding="utf8"))["indices"]]
        fields = {"metric": "index_gross_yield_pct_5y_percentile", "source": "iFinD"}
        self.write("dividend", "2026-12-18", indices=rows, **fields)
        result = read_export("dividend", TODAY)
        self.assertFalse(result["exportWarning"])
        self.assertEqual(len(result["dividend"]["indices"]), 46)
        for broken in (rows[:-1], [rows[1], *rows[1:]], [{**rows[0], "gross": None}, *rows[1:]],
                       [{**rows[0], "gross": True}, *rows[1:]], [{**rows[0], "percentile": 101}, *rows[1:]],
                       [{**rows[0], "gross": float("nan")}, *rows[1:]]):
            self.write("dividend", "2026-12-19", indices=broken, **fields)
            with self.assertLogs("financedb.dashboard_study_exports", "WARNING"):
                self.assertEqual(read_export("dividend", TODAY), {**result, "exportWarning": True})
        self.write("dividend", "2026-12-20", indices=list(reversed(rows)), **fields)
        self.assertEqual(read_export("dividend", TODAY)["dividend"]["asOf"], "2026-12-20")

    def test_one_meeting_per_batch_no_overlap_normalization_or_hidden_fields(self):
        fields = {"source": "CME FedWatch", "metric": "target_range_probability_pct", "meeting": "2027-01-27"}
        a = {"lowerBp": 350, "upperBp": 375, "probability": 40}
        b = {"lowerBp": 375, "upperBp": 400, "probability": 60}
        self.write("fedwatch", "2026-12-19", ranges=[b, a], internal="must not be public", **fields)
        valid = read_export("fedscope", TODAY)
        self.assertEqual(valid, {"fedwatch": {"asOf": "2026-12-19", "meeting": "2027-01-27",
                                             "ranges": [a, b]}, "exportWarning": False})
        for invalid in ({"ranges": [a]}, {"ranges": [a, a]}, {"ranges": [a, {**a, "probability": 60}]},
                        {"ranges": [a, {**b, "probability": float("inf")}]}, {"ranges": [a, {**b, "upperBp": 420}]},
                        {"ranges": [a, {**b, "meeting": "2027-03-17"}]}, {"meeting": "2026-12-20"},
                        {"asOf": "2026-12-19"}, {"source": "https://fake.example"}, {"metric": "other"}):
            self.write("fedwatch", "2026-12-20", **{**fields, "ranges": [a, b], **invalid})
            with self.assertLogs("financedb.dashboard_study_exports", "WARNING"):
                self.assertEqual(read_export("fedscope", TODAY), {**valid, "exportWarning": True})

    def test_opt_in_date_guard_symlink_and_size_limits(self):
        self.assertEqual(read_export("dividend", TODAY), {})
        self.write("fedwatch", "2026-12-16")
        self.assertEqual(read_export("fedscope", TODAY), {})
        self.write("fedwatch", "2026-12-23", source="CME FedWatch", metric="target_range_probability_pct",
                   meeting="2027-01-27", ranges=[{"lowerBp": 350, "upperBp": 375, "probability": 100}])
        (self.root / "fedwatch-2026-12-22.json").symlink_to(self.root / "fedwatch-2026-12-22.json")
        (self.root / "fedwatch-2026-12-21.json").write_bytes(b"x" * 65537)
        with self.assertLogs("financedb.dashboard_study_exports", "WARNING") as logs:
            self.assertEqual(read_export("fedscope", TODAY), {"exportWarning": True})
        self.assertEqual(len(logs.output), 3)
        self.assertNotIn(str(self.root), str(logs.output))
        with mock.patch.dict(os.environ, {"FINANCEDB_DASHBOARD_STUDY_DIR": ""}):
            self.assertEqual(read_export("fedscope", TODAY), {})
