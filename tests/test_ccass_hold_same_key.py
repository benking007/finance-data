import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DAY = "2026-04-29"
STAMP = "20260429"
ESCAPED = "\\" + "'"
ETF_DAYS = (
    "20260507", "20260508", "20260511", "20260512", "20260513", "20260514", "20260515",
)
# The second security's holding stays in the 7.9–8.1 million band on those days.
ETF_OTHER_SHARES = {
    "20260507": "7900000",
    "20260508": "8000000",
    "20260511": "8100000",
    "20260512": "7950000",
    "20260513": "8050000",
    "20260514": "7920000",
    "20260515": "8080000",
}
DIRECTORY = ("00120.HK", "00345.HK", "00001.HK")


def holding(code, name, *, day=STAMP, shares="4576163843", nums="182", ratio="75.30"):
    return {
        "trade_date": day, "ts_code": code, "name": name,
        "shareholding": shares, "hold_nums": nums, "hold_ratio": ratio,
    }


class FixedClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        self.calls.append(params.copy())
        return list(self.rows)


class CappedNameClient:
    """The day stops on the cap. A per-code read returns both apostrophe spellings."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "hk_basic":
            return [{"ts_code": code} for code in DIRECTORY]
        matched = self.rows
        if "ts_code" in params:
            matched = [row for row in self.rows if row["ts_code"] == params["ts_code"]]
            return matched
        return matched[:profile["row_limit"]]


class CcassHoldSameKeyTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profile = profiles["ccass_hold"]
        self.profiles = {"ccass_hold": self.profile, "hk_basic": profiles["hk_basic"]}
        self.assertEqual(self.profile["key"], ["trade_date", "ts_code"])
        self.assertEqual(
            self.profile["fields"],
            ["trade_date", "ts_code", "name", "shareholding", "hold_nums", "hold_ratio"],
        )

    def collect(self, client, *, start=DAY, end=DAY, datasets=("ccass_hold",), profiles=None):
        report = run_ingestion(
            self.store, profiles or {"ccass_hold": self.profile}, list(datasets),
            client=client, mode="history", start=start, end=end, today="2026-12-08",
        )
        return next(item for item in report["datasets"] if item["dataset_id"] == "ccass_hold")

    def stored(self, code=None):
        return self.store.query_rows(self.profile, code=code, limit=20)["rows"]

    def test_matching_quantities_keep_one_unescaped_name(self):
        plain_cosmopol = "COSMOPOL INT'L"
        plain_vitasoy = "VITASOY INT'L"
        escaped_cosmopol = plain_cosmopol.replace("'", ESCAPED)
        escaped_vitasoy = plain_vitasoy.replace("'", ESCAPED)
        self.assertIn(ESCAPED, escaped_cosmopol)
        self.assertNotEqual(escaped_cosmopol, plain_cosmopol)
        rows = [
            holding("00120.HK", escaped_cosmopol),
            holding("00120.HK", plain_cosmopol),
            holding("00345.HK", plain_vitasoy, shares="100", nums="4", ratio="2.50"),
            holding("00345.HK", escaped_vitasoy, shares="100", nums="4", ratio="2.50"),
            holding("00700.HK", "腾讯控股", shares="9", nums="1", ratio="3.00"),
            holding("00700.HK", "腾讯控股", shares="9", nums="1", ratio="3.00"),
        ]
        report = self.collect(FixedClient(rows))
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual(
            [(row["ts_code"], row["name"], row["shareholding"], row["hold_nums"], row["hold_ratio"])
             for row in self.stored()],
            [
                ("00345.HK", plain_vitasoy, "100", "4", "2.50"),
                ("00120.HK", plain_cosmopol, "4576163843", "182", "75.30"),
                ("00700.HK", "腾讯控股", "9", "1", "3.00"),
            ],
        )
        self.assertEqual(len(self.stored("00120.HK")), 1)
        self.assertEqual(len(self.stored("00700.HK")), 1)

    def test_code_child_also_collapses_the_escaped_name(self):
        plain = {"00120.HK": "COSMOPOL INT'L", "00345.HK": "VITASOY INT'L"}
        escaped = {code: name.replace("'", ESCAPED) for code, name in plain.items()}
        rows = [
            holding("00120.HK", escaped["00120.HK"], shares="11", nums="2", ratio="1.10"),
            holding("00345.HK", escaped["00345.HK"], shares="22", nums="3", ratio="2.20"),
            holding("00001.HK", "长和", shares="33", nums="4", ratio="3.30"),
            holding("00120.HK", plain["00120.HK"], shares="11", nums="2", ratio="1.10"),
            holding("00345.HK", plain["00345.HK"], shares="22", nums="3", ratio="2.20"),
        ]
        profile = self.profile | {"row_limit": 3}
        profiles = {"hk_basic": self.profiles["hk_basic"], "ccass_hold": profile}
        client = CappedNameClient(rows)
        report = self.collect(client, datasets=("hk_basic", "ccass_hold"), profiles=profiles)
        self.assertEqual(report["status"], "complete", report)
        self.assertIn(("ccass_hold", {"trade_date": STAMP, "ts_code": "00120.HK"}), client.calls)
        self.assertIn(("ccass_hold", {"trade_date": STAMP, "ts_code": "00345.HK"}), client.calls)
        saved = {row["ts_code"]: row for row in self.stored()}
        self.assertEqual(set(saved), set(DIRECTORY))
        self.assertEqual(saved["00120.HK"]["name"], plain["00120.HK"])
        self.assertEqual(saved["00345.HK"]["name"], plain["00345.HK"])
        self.assertEqual(saved["00120.HK"]["shareholding"], "11")
        self.assertEqual(saved["00345.HK"]["hold_ratio"], "2.20")
        self.assertNotIn("\\", saved["00120.HK"]["name"])

    def test_different_quantities_still_reject_the_whole_shard(self):
        plain = "COSMOPOL INT'L"
        rows = [
            holding("00700.HK", "腾讯控股", shares="500"),
            holding("00120.HK", plain.replace("'", ESCAPED), shares="1000", nums="2", ratio="1.10"),
            holding("00120.HK", plain, shares="1001", nums="2", ratio="1.10"),
        ]
        report = self.collect(FixedClient(rows))
        self.assertEqual(report["status"], "failed", report)
        self.assertIn("业务键相同", report["message"])
        self.assertEqual(self.store.row_count("ccass_hold"), 0)

        self.store.close()
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        other_count = [
            holding("00511.HK", "TVB", shares="1000", nums="5", ratio="1.00"),
            holding("00511.HK", "電視廣播", shares="1000", nums="6", ratio="1.00"),
        ]
        report = self.collect(FixedClient(other_count))
        self.assertEqual(report["status"], "failed", report)
        self.assertIn("不同字段：hold_nums, name", report["message"])
        self.assertEqual(self.store.row_count("ccass_hold"), 0)

    def test_name_only_conflicts_keep_one_row_with_an_order_free_name(self):
        cases = {
            "case": ("TELEVISION BROADCASTS", "Television Broadcasts", "TELEVISION BROADCASTS"),
            "spaces": ("TELEVISION  BROADCASTS ", "TELEVISION BROADCASTS", "TELEVISION BROADCASTS"),
            "full width": ("ＴＶＢ（電視廣播）", "TVB(電視廣播)", "TVB(電視廣播)"),
            "renamed": ("COSMOPOL INT'L", "COSMOPOL INTL", "COSMOPOL INT'L"),
        }
        for label, (first, second, kept) in cases.items():
            for ordered in ((first, second), (second, first)):
                with self.subTest(label=label, order=ordered):
                    self.store.close()
                    self.store = Store("sqlite://")
                    self.addCleanup(self.store.close)
                    self.store.initialize()
                    events = []
                    rows = [holding("00700.HK", "腾讯控股", shares="9", nums="1", ratio="3.00"),
                            *(holding("00511.HK", name, shares="210000000", nums="40",
                                      ratio="47.80") for name in ordered)]
                    with patch("financedb.ingest.ops_log.emit",
                               side_effect=lambda event, *args, **fields: events.append((event, fields))):
                        report = self.collect(FixedClient(rows))
                    self.assertEqual(report["status"], "complete", report)
                    saved = self.stored("00511.HK")
                    self.assertEqual(len(saved), 1)
                    self.assertEqual(saved[0]["name"], kept)
                    self.assertEqual(saved[0]["shareholding"], "210000000")
                    merged = [fields for event, fields in events if event == "data.name_merged"]
                    self.assertEqual(len(merged), 1)
                    self.assertEqual(merged[0]["detail"]["names"], list(ordered))
                    self.assertEqual(merged[0]["detail"]["kept"], kept)

    def test_capped_day_and_code_child_agree_on_the_merged_name(self):
        rows = [
            holding("00120.HK", "COSMOPOL INT'L", shares="11", nums="2", ratio="1.10"),
            holding("00345.HK", "VITASOY INT'L", shares="22", nums="3", ratio="2.20"),
            holding("00001.HK", "长和", shares="33", nums="4", ratio="3.30"),
            holding("00120.HK", "Cosmopol Int'l", shares="11", nums="2", ratio="1.10"),
        ]
        profile = self.profile | {"row_limit": 3}
        profiles = {"hk_basic": self.profiles["hk_basic"], "ccass_hold": profile}
        report = self.collect(CappedNameClient(rows), datasets=("hk_basic", "ccass_hold"), profiles=profiles)
        self.assertEqual(report["status"], "complete", report)
        saved = {row["ts_code"]: row for row in self.stored()}
        self.assertEqual(saved["00120.HK"]["name"], "COSMOPOL INT'L")

    def test_etf67_quantity_conflict_keeps_those_seven_days_failed(self):
        self.assertEqual(len(ETF_DAYS), 7)
        for stamp in ETF_DAYS:
            with self.subTest(day=stamp):
                self.store.close()
                self.store = Store("sqlite://")
                self.addCleanup(self.store.close)
                self.store.initialize()
                day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"
                rows = [
                    holding("00700.HK", "腾讯控股", day=stamp, shares="500", nums="1", ratio="1.00"),
                    holding("ETF67.HK", "安碩恆生科技", day=stamp, shares="1500000000", nums="30", ratio="80.00"),
                    holding(
                        "ETF67.HK", "工銀南方中國", day=stamp,
                        shares=ETF_OTHER_SHARES[stamp], nums="9", ratio="1.10",
                    ),
                ]
                report = self.collect(FixedClient(rows), start=day, end=day)
                self.assertEqual(report["status"], "failed", report)
                self.assertIn("业务键相同", report["message"])
                self.assertEqual(self.store.row_count("ccass_hold"), 0)
                failed = self.store.list_partitions("ccass_hold")
                self.assertEqual(len(failed), 1)
                self.assertEqual(failed[0]["status"], "failed")
                self.assertEqual(failed[0]["params"], {"trade_date": stamp})
                self.assertIn(f"trade_date={stamp}, ts_code=ETF67.HK", failed[0]["message"])
                self.assertIn("不同字段：hold_nums, hold_ratio, name, shareholding", failed[0]["message"])
                self.assertNotIn(ETF_OTHER_SHARES[stamp], failed[0]["message"])

    def test_conflict_message_names_only_the_differing_columns(self):
        rows = [
            holding("00120.HK", "COSMOPOL INT'L", shares="1000"),
            holding("00120.HK", "COSMOPOL INT'L", shares="1001"),
        ]
        report = self.collect(FixedClient(rows))
        self.assertEqual(report["status"], "failed", report)
        message = self.store.list_partitions("ccass_hold")[0]["message"]
        self.assertIn(f"trade_date={STAMP}, ts_code=00120.HK", message)
        self.assertTrue(message.endswith("不同字段：shareholding）"), message)


if __name__ == "__main__":
    unittest.main()
