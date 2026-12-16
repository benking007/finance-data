"""A-share turnover studies use separate reference and public-cache series."""

from datetime import date
import json
from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "financedb" / "dashboard_static"


class CrowdingReferenceTest(unittest.TestCase):
    def test_attachment_has_four_series_aligned_by_day(self):
        data = json.loads((STATIC / "crowding.json").read_text(encoding="utf-8"))
        rows = data["rows"]
        self.assertEqual(len(rows), 2454)
        self.assertEqual(rows[-1], ["2026-12-15", 40.89, 53.9, 13415.8, 3627.56])
        self.assertEqual(rows[-1][0], data["asOf"])
        days = [date.fromisoformat(row[0]) for row in rows]
        self.assertEqual(days, sorted(set(days)))
        self.assertTrue(all(d.weekday() < 5 for d in days))
        self.assertTrue(all(r[2] is None for r in rows[:749]))
        self.assertTrue(all(0 <= r[2] <= 100 for r in rows[749:]))
        self.assertEqual(round(sum(x[1] <= rows[-1][1] for x in rows[-750:]) / 7.5, 1), rows[-1][2])
        self.assertEqual(data["threshold"], 45.9)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for chart checks")
    def test_source_switch_summaries_and_range_controls(self):
        checks = """
const assert=require('node:assert/strict');
const m=require(process.argv[1]), archive=require(process.argv[2]);
const summary=m.aggregate(archive), rows=archive.rows;
assert.equal(summary.count,2454);
assert.equal(summary.mean.toFixed(2),'39.53');
assert.equal(summary.high,55.75);
assert.equal(summary.low,25.72);
assert.equal(summary.rank,53.9);
assert.deepEqual(m.range(rows,2),[0,100]);
assert.equal(m.range([['2026-12-11',null]],1),null);
assert.equal(m.windowStart(rows,0),0);
for (const n of [1,3,5]) {
  const i=m.windowStart(rows,n), start=String(2026-n)+'-12-15';
  assert.ok(rows[i][0]>=start && rows[i-1][0]<start);
}
const db={rows:[['2026-12-14',55.1,null,7000,3100],['2026-12-15',52.5,null,null,3150]]};
assert.equal(m.source('',null),'ref');
assert.equal(m.source('db',{}),'ref');
assert.equal(m.source('',db),'db');
assert.equal(m.source('ref',db),'ref');
assert.equal(m.aggregate(db).rank,null);
assert.equal(m.aggregate(db).mean,53.8);
"""
        subprocess.run(["node", "-e", checks, str(STATIC / "crowding.js"), str(STATIC / "crowding.json")],
                       check=True, timeout=15)
