"""Public as-of pages are counted after filtering and restoring revisions."""

from types import SimpleNamespace
import unittest

from sqlalchemy import event

from financedb.catalog import load_profiles
from financedb.public_query import PublicQuery, PublicQueryError
from financedb.storage import Store


FULL = SimpleNamespace(scopes=None, csv=True)


def report(number, announced, amount, period="20260630", **extra):
    return {"ts_code": f"{number:06}.SZ", "end_date": period, "report_type": "1", "comp_type": "1",
            "f_ann_date": announced, "revenue": str(amount), **extra}


class AsOfPagesTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        self.profiles = load_profiles()
        self.income = self.profiles["income"]
        self.api = PublicQuery(self.store, self.profiles, b"x" * 32)
        self.addCleanup(self.api.close)

    def test_later_announcement_does_not_consume_the_json_or_csv_page(self):
        self.store.commit_partition(self.income, "reports", {}, [
            report(1, "20261031", 100, "20260930"), report(1, "20260731", 85),
        ])
        options = dict(code="000001.SZ", fields="end_date,revenue", as_of="2026-08-01", limit=1)
        page = self.api.rows("income", FULL, **options)
        self.assertEqual(page["rows"], [{"end_date": "20260630", "revenue": "85"}])
        self.assertEqual(page["page_count"], 1)
        self.assertIsNone(page["next_cursor"])
        csv = self.api.rows("income", FULL, file_format="csv", **options)
        self.assertEqual(csv.body.decode("utf-8-sig"), "end_date,revenue\r\n20260630,85\r\n")
        self.assertEqual(self.api.rows("income", FULL, start="2026-07-01", **options)["rows"], [])

    def test_cursor_skips_hidden_rows_within_one_date_and_across_batches(self):
        # The first visible record is beyond one raw batch, with holes on both
        # sides of the cursor. The last page has a hidden record at its end.
        self.store.commit_partition(self.income, "reports", {}, [
            report(i, "20260731" if i in (135, 137, 140, 146) else "20260901", i)
            for i in range(1, 150)
        ] + [report(1, "20260430", 9, "20260331"), report(2, "20260901", 10, "20260331")])
        opts = dict(fields="revenue", as_of="20260801", limit=2)
        first = self.api.rows("income", FULL, **opts)
        second = self.api.rows("income", FULL, cursor=first["next_cursor"], **opts)
        third = self.api.rows("income", FULL, cursor=second["next_cursor"], **opts)
        self.assertEqual([[r["revenue"] for r in p["rows"]] for p in (first, second, third)],
                         [["135", "137"], ["140", "146"], ["9"]])
        self.assertIsNone(third["next_cursor"])
        csv = self.api.rows("income", FULL, cursor=first["next_cursor"], file_format="csv", **opts)
        self.assertEqual(csv.body.decode("utf-8-sig"), "revenue\r\n140\r\n146\r\n")
        with self.assertRaises(PublicQueryError) as error:
            self.api.rows("income", FULL, cursor=first["next_cursor"], **(opts | {"as_of": "20260802"}))
        self.assertEqual(error.exception.error_code, "invalid_cursor")

    def test_revisions_are_batched_and_projected_with_the_full_business_key(self):
        self.store.commit_partition(self.income, "current", {}, [report(i, "20261001", 999) for i in range(1, 65)])
        self.store.commit_partition(self.income, "old", {}, [
            report(i, "20260801", i, report_type=1, comp_type=1) for i in range(1, 65)
        ])
        self.store.commit_partition(self.income, "others", {}, [
            report(1, "20260801", 42, update_flag="1"), report(1, "20260730", 12), report(1, "", 888),
            report(1, "20260802", 75, report_type="2"),
        ])
        history = []

        @event.listens_for(self.store.engine, "before_cursor_execute")
        def count_history(conn, cursor, statement, parameters, context, executemany):
            if "FROM dataset_revisions" in statement:
                history.append(statement)

        page = self.store.query_rows(self.income, fields=["revenue"], as_of="20260801")
        self.assertEqual(page["rows"], [{"revenue": str(i)} for i in (42, *range(2, 65))])
        self.assertIsNone(page["next_cursor"])
        self.assertEqual(len(history), 1)
        self.assertIn("dataset_revisions.record_key IN", history[0])
        self.assertEqual(self.store.query_rows(self.income, fields=["revenue"], limit=1)["rows"],
                         [{"revenue": "999"}])

    def test_projection_cannot_use_hidden_revision_fields_or_identifiers(self):
        self.store.commit_partition(self.income, "current", {}, [report(1, "20260901", 20)])
        self.store.commit_partition(self.income, "old", {}, [report(1, "20260701", 10)])
        allowed = {*self.income["key"], "revenue", "f_ann_date", "ann_date"}
        for hidden in ("f_ann_date", "report_type"):
            policy = SimpleNamespace(scopes={"income": allowed - {hidden}}, csv=True)
            with self.assertRaises(PublicQueryError) as error:
                self.api.rows("income", policy, as_of="20260801", fields="revenue")
            self.assertEqual((error.exception.status, error.exception.error_code), (422, "invalid_query"))
        policy = SimpleNamespace(scopes={"income": allowed}, csv=True)
        page = self.api.rows("income", policy, as_of="20260801", fields="revenue")
        self.assertEqual(page["rows"], [{"revenue": "10"}])

    def test_mixed_announcement_formats_filter_before_pagination(self):
        nav = self.profiles["fund_nav"]
        self.store.commit_partition(nav, "nav", {}, [
            {"ts_code": f"{i:06}.OF", "nav_date": "20260630", "ann_date": day, "unit_nav": str(i)}
            for i, day in enumerate(("2026-07-10", "20260802", "20260630", " 2026-07-01 ", "", None), 1)
        ])
        first = self.store.query_rows(nav, fields=["unit_nav"], as_of="20260701", limit=1)
        second = self.store.query_rows(nav, fields=["unit_nav"], as_of="20260701",
                                       cursor=first["next_cursor"], limit=1)
        self.assertEqual(first["rows"] + second["rows"], [{"unit_nav": "3"}, {"unit_nav": "4"}])
        self.assertIsNone(second["next_cursor"])
