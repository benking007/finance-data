import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DATASET = "ccass_hold_detail"
DAY = "2025-11-27"
STAMP = "20251127"
ESCAPED = "\\" + "'"


def holding(code, participant, participant_name, *, name=None, shares="1000", percent="0.01"):
    return {"trade_date": STAMP, "ts_code": code, "name": name or f"名称{code[:5]}",
            "col_participant_id": participant, "col_participant_name": participant_name,
            "col_shareholding": shares, "col_shareholding_percent": percent}


def summary(code, name=None):
    return {"trade_date": STAMP, "ts_code": code, "name": name or f"名称{code[:5]}",
            "shareholding": "1000000", "hold_nums": "3", "hold_ratio": "1.00"}


class CcassClient:
    def __init__(self, holdings, summaries, *, cap=6000):
        self.holdings = holdings
        self.summaries = summaries
        self.cap = cap
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "hk_tradecal":
            return [{"cal_date": STAMP, "is_open": "1", "pretrade_date": "20251126"}]
        if dataset == "ccass_hold":
            return [row for row in self.summaries if row["trade_date"] == params["trade_date"]]
        rows = [row for row in self.holdings if row["trade_date"] == params["trade_date"]]
        if "ts_code" in params:
            rows = [row for row in rows if row["ts_code"] == params["ts_code"]]
        return rows[:self.cap]


class CcassDetailNameVariantTest(unittest.TestCase):
    """Shapes from the 2026-12-12 offline run: same key, only a name column differs."""

    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("hk_tradecal", "ccass_hold", DATASET)}

    def reset(self):
        self.store.close()
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()

    def collect(self, client):
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            result = run_ingestion(self.store, self.profiles, [DATASET], client=client, mode="history",
                                   start=DAY, end=DAY, today="2026-12-13")
        report = next(item for item in result["datasets"] if item["dataset_id"] == DATASET)
        return report, [fields for event, _, fields in events if event == "data.name_merged"]

    def stored(self):
        rows = self.store.query_rows(self.profiles[DATASET], limit=100)["rows"]
        return sorted((row["ts_code"], row["col_participant_id"], row["name"], row["col_participant_name"],
                       row["col_shareholding"]) for row in rows)

    def test_profiles_merge_only_name_columns(self):
        flagged = {key: profile["merge_name_variants"] for key, profile in load_profiles().items()
                   if profile.get("merge_name_variants")}
        self.assertEqual(flagged, {"ccass_hold": ["name"], DATASET: ["name", "col_participant_name"]})

    def test_participant_name_spellings_keep_one_row_whatever_the_order(self):
        cases = {
            "case": ("FUTU SECURITIES INTERNATIONAL (HONG KONG) LIMITED",
                     "Futu Securities International (Hong Kong) Limited",
                     "FUTU SECURITIES INTERNATIONAL (HONG KONG) LIMITED"),
            "spaces": ("CHINA  SECURITIES (INTERNATIONAL) BROKERAGE CO LTD ",
                       "CHINA SECURITIES (INTERNATIONAL) BROKERAGE CO LTD",
                       "CHINA SECURITIES (INTERNATIONAL) BROKERAGE CO LTD"),
            "full width": ("ＨＳＢＣ（香港）", "HSBC(香港)", "HSBC(香港)"),
            "apostrophe": (f"MORGAN STANLEY HONG KONG SECURITIES LTD{ESCAPED}S", "MORGAN STANLEY HONG KONG SECURITIES LTD'S",
                           "MORGAN STANLEY HONG KONG SECURITIES LTD'S"),
        }
        for label, (first, second, kept) in cases.items():
            for ordered in ((first, second), (second, first)):
                with self.subTest(label=label, order=ordered):
                    self.reset()
                    rows = [
                        holding("00001.HK", "B01927", ordered[0], shares="125300"),
                        holding("00001.HK", "C00019", "HSBC", shares="900"),
                        holding("00001.HK", "B01927", ordered[1], shares="125300"),
                    ]
                    report, merged = self.collect(CcassClient(rows, [summary("00001.HK")]))
                    self.assertEqual(report["status"], "complete", report)
                    stored = self.stored()
                    self.assertEqual([row[1] for row in stored], ["B01927", "C00019"])
                    self.assertEqual(stored[0][3], kept)
                    self.assertEqual(stored[0][4], "125300")
                    if label == "apostrophe":
                        self.assertEqual(merged, [])
                        continue
                    self.assertEqual(len(merged), 1)
                    detail = merged[0]["detail"]
                    self.assertEqual(detail["field"], "col_participant_name")
                    self.assertEqual(detail["names"], list(ordered))
                    self.assertEqual(detail["kept"], kept)
                    self.assertEqual(detail["key"], {"trade_date": STAMP, "ts_code": "00001.HK",
                                                     "col_participant_id": "B01927"})
                    self.assertEqual(merged[0]["kind"], "data")

    def test_escaped_security_names_collapse_on_the_logged_codes(self):
        plain = {"00120.HK": "COSMOPOL INT'L", "00345.HK": "VITASOY INT'L"}
        escaped = {code: value.replace("'", ESCAPED) for code, value in plain.items()}
        rows = [
            holding("00120.HK", "B01345", "参与者B01345", name=escaped["00120.HK"], shares="11"),
            holding("00120.HK", "B01345", "参与者B01345", name=plain["00120.HK"], shares="11"),
            holding("00345.HK", "C00019", "HSBC", name=plain["00345.HK"], shares="22"),
            holding("00345.HK", "C00019", "HSBC", name=escaped["00345.HK"], shares="22"),
            holding("00345.HK", "A00004", "参与者A00004", name=escaped["00345.HK"], shares="33"),
            holding("00345.HK", "A00004", "参与者A00004", name=plain["00345.HK"], shares="33"),
        ]
        summaries = [summary(code, value) for code, value in plain.items()]
        report, _ = self.collect(CcassClient(rows, summaries))
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.stored(), [
            ("00120.HK", "B01345", "COSMOPOL INT'L", "参与者B01345", "11"),
            ("00345.HK", "A00004", "VITASOY INT'L", "参与者A00004", "33"),
            ("00345.HK", "C00019", "VITASOY INT'L", "HSBC", "22"),
        ])

    def test_both_name_columns_can_differ_at_once(self):
        rows = [
            holding("00120.HK", "B01345", "Bright Smart Securities", name="COSMOPOL INT" + ESCAPED + "L"),
            holding("00120.HK", "B01345", "BRIGHT SMART SECURITIES", name="Cosmopol Int'l"),
        ]
        report, merged = self.collect(CcassClient(rows, [summary("00120.HK")]))
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual(self.stored(), [
            ("00120.HK", "B01345", "COSMOPOL INT'L", "BRIGHT SMART SECURITIES", "1000"),
        ])
        self.assertEqual(sorted(fields["detail"]["field"] for fields in merged),
                         ["col_participant_name", "name"])

    def test_different_holdings_still_fail_the_shard(self):
        for column, value in (("col_shareholding", "125301"), ("col_shareholding_percent", "0.02")):
            with self.subTest(column=column):
                self.reset()
                first = holding("00003.HK", "B01714", "Haitong International Securities Co Ltd", shares="125300")
                second = holding("00003.HK", "B01714", "HAITONG INTERNATIONAL SECURITIES CO LTD", shares="125300")
                second[column] = value
                report, merged = self.collect(CcassClient([first, second], [summary("00003.HK")]))
                self.assertEqual(report["status"], "failed", report)
                self.assertIn("同一分片内有内容不同且业务键相同的记录（trade_date=20251127, ts_code=00003.HK, "
                              "col_participant_id=B01714；不同字段：", report["message"])
                self.assertIn(column, report["message"])
                self.assertNotIn(value, report["message"])
                self.assertEqual(merged, [])
                self.assertEqual(self.store.row_count(DATASET), 0)

    def test_investor_participant_key_is_stable_across_spellings(self):
        spellings = (f"CHAN TAI MAN{ESCAPED}S FAMILY", "Chan  Tai Man's Family")
        for ordered in (spellings, spellings[::-1]):
            with self.subTest(order=ordered):
                self.reset()
                rows = [holding("00016.HK", None, value, shares="500") for value in ordered]
                report, merged = self.collect(CcassClient(rows, [summary("00016.HK")]))
                self.assertEqual(report["status"], "complete", report)
                self.assertEqual(self.stored(), [
                    ("00016.HK", "IP:CHAN TAI MAN'S FAMILY", "名称00016", "CHAN TAI MAN'S FAMILY", "500"),
                ])
                self.assertEqual(len(merged), 1)

    def test_capped_day_completes_when_the_child_sees_both_spellings(self):
        self.profiles[DATASET] = self.profiles[DATASET] | {"row_limit": 3}
        rows = [
            holding("00001.HK", "B01661", "Interactive Brokers Hong Kong Ltd"),
            holding("00003.HK", "B01923", "参与者B01923"),
            holding("00003.HK", "A00003", "参与者A00003"),
            holding("00001.HK", "B01661", "INTERACTIVE BROKERS HONG KONG LTD"),
        ]
        client = CcassClient(rows, [summary("00001.HK"), summary("00003.HK")], cap=3)
        report, _ = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertIn((DATASET, {"trade_date": STAMP, "ts_code": "00001.HK"}), client.calls)
        self.assertEqual([(row[0], row[1], row[3]) for row in self.stored()], [
            ("00001.HK", "B01661", "INTERACTIVE BROKERS HONG KONG LTD"),
            ("00003.HK", "A00003", "参与者A00003"),
            ("00003.HK", "B01923", "参与者B01923"),
        ])


if __name__ == "__main__":
    unittest.main()
