import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import PAGINATION_VERIFIED_MESSAGE, Store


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


class OverCapClient:
    """The unpaged response is the whole day and is longer than the configured cap."""

    def __init__(self, rows):
        self.rows = rows

    def query(self, profile, params, *, cancelled=None):
        if "offset" in params:
            return self.rows[params["offset"]:params["offset"] + params["limit"]]
        return list(self.rows)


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

    def test_different_quantities_drop_that_key_and_keep_the_day(self):
        plain = "COSMOPOL INT'L"
        rows = [
            holding("00700.HK", "腾讯控股", shares="500"),
            holding("00120.HK", plain.replace("'", ESCAPED), shares="1000", nums="2", ratio="1.10"),
            holding("00120.HK", plain, shares="1001", nums="2", ratio="1.10"),
        ]
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            report = self.collect(FixedClient(rows))
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual([row["ts_code"] for row in self.stored()], ["00700.HK"])
        checkpoint = self.store.list_partitions("ccass_hold")[0]
        self.assertEqual(checkpoint["status"], "complete")
        self.assertIn("已丢弃业务键冲突的记录", checkpoint["message"])
        self.assertIn(f"trade_date={STAMP}, ts_code=00120.HK", checkpoint["message"])
        self.assertIn("不同字段：shareholding", checkpoint["message"])
        self.assertNotIn("1001", checkpoint["message"])
        dropped = [(args, fields) for event, args, fields in events if event == "data.key_conflict_dropped"]
        self.assertEqual(len(dropped), 1)
        args, fields = dropped[0]
        self.assertEqual(args, ("WARN",))
        self.assertEqual(fields["kind"], "data")
        self.assertEqual(fields["detail"]["key"], {"trade_date": STAMP, "ts_code": "00120.HK"})
        self.assertEqual([row["shareholding"] for row in fields["detail"]["rows"]], ["1000", "1001"])

        self.store.close()
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        other_count = [
            holding("00511.HK", "TVB", shares="1000", nums="5", ratio="1.00"),
            holding("00700.HK", "腾讯控股", shares="9", nums="1", ratio="3.00"),
            holding("00511.HK", "電視廣播", shares="1000", nums="6", ratio="1.00"),
        ]
        report = self.collect(FixedClient(other_count))
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual([row["ts_code"] for row in self.stored()], ["00700.HK"])
        self.assertIn("不同字段：hold_nums, name", self.store.list_partitions("ccass_hold")[0]["message"])

    def test_same_quantities_in_both_orders_drop_the_key_whatever_comes_first(self):
        first = holding("300302.SZ", "同有科技", day="20260630", shares="3000000", nums="12", ratio="0.62")
        second = holding("300302.SZ", "OTHER SECURITY", day="20260630", shares="45000000", nums="31", ratio="9.10")
        neighbour = holding("600000.SH", "浦發銀行", day="20260630", shares="7", nums="1", ratio="0.10")
        for ordered in ((first, second), (second, first)):
            with self.subTest(first=ordered[0]["name"]):
                self.store.close()
                self.store = Store("sqlite://")
                self.addCleanup(self.store.close)
                self.store.initialize()
                report = self.collect(FixedClient([ordered[0], neighbour, ordered[1]]),
                                      start="2026-06-30", end="2026-06-30")
                self.assertEqual(report["status"], "complete", report)
                self.assertEqual([row["ts_code"] for row in self.stored()], ["600000.SH"])
                self.assertEqual(self.stored("300302.SZ"), [])
                message = self.store.list_partitions("ccass_hold")[0]["message"]
                self.assertIn("trade_date=20260630, ts_code=300302.SZ", message)
                self.assertIn("不同字段：hold_nums, hold_ratio, name, shareholding", message)

    def test_tables_without_the_flag_still_reject_the_whole_shard(self):
        flagged = [key for key, profile in load_profiles().items() if profile.get("drop_conflicting_keys")]
        self.assertCountEqual(flagged, ["ccass_hold", "us_etf_daily"])
        strict = {key: value for key, value in self.profile.items() if key != "drop_conflicting_keys"}
        rows = [
            holding("00700.HK", "腾讯控股", shares="500"),
            holding("00120.HK", "COSMOPOL INT'L", shares="1000"),
            holding("00120.HK", "COSMOPOL INT'L", shares="1001"),
        ]
        report = self.collect(FixedClient(rows), profiles={"ccass_hold": strict})
        self.assertEqual(report["status"], "failed", report)
        self.assertIn("业务键相同", report["message"])
        self.assertEqual(self.store.row_count("ccass_hold"), 0)

    def test_a_conflict_split_by_the_cap_is_dropped_in_the_code_child(self):
        rows = [
            holding("00120.HK", "COSMOPOL INT'L", shares="11", nums="2", ratio="1.10"),
            holding("300302.SZ", "同有科技", shares="3000000", nums="12", ratio="0.62"),
            holding("00345.HK", "VITASOY INT'L", shares="22", nums="3", ratio="2.20"),
            holding("00001.HK", "长和", shares="33", nums="4", ratio="3.30"),
            holding("300302.SZ", "OTHER SECURITY", shares="45000000", nums="31", ratio="9.10"),
        ]
        profile = self.profile | {"row_limit": 3}
        profiles = {"hk_basic": self.profiles["hk_basic"], "ccass_hold": profile}
        client = CappedNameClient(rows)
        report = self.collect(client, datasets=("hk_basic", "ccass_hold"), profiles=profiles)
        self.assertEqual(report["status"], "complete", report)
        self.assertIn(("ccass_hold", {"trade_date": STAMP, "ts_code": "300302.SZ"}), client.calls)
        self.assertCountEqual([row["ts_code"] for row in self.stored()], DIRECTORY)
        child = next(item for item in self.store.list_partitions("ccass_hold")
                     if item["params"].get("ts_code") == "300302.SZ")
        self.assertEqual(child["status"], "empty")
        self.assertIn("ts_code=300302.SZ", child["message"])

    def test_verified_pages_keep_the_exact_completion_message(self):
        rows = [holding(f"{index:05d}.HK", "样本", shares=str(index)) for index in range(1, 6)]
        rows.insert(2, holding("ETF67.HK", "安碩恆生科技", shares="1500000000", nums="30", ratio="80.00"))
        rows.append(holding("ETF67.HK", "工銀南方中國", shares="7900000", nums="9", ratio="1.10"))
        profile = self.profile | {"row_limit": 4}
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append(event)):
            report = self.collect(OverCapClient(rows), profiles={"ccass_hold": profile})
        self.assertEqual(report["status"], "complete", report)
        checkpoint = self.store.list_partitions("ccass_hold")[0]
        self.assertEqual(checkpoint["message"], PAGINATION_VERIFIED_MESSAGE)
        self.assertEqual(self.store.row_count("ccass_hold"), 5)
        self.assertEqual(self.stored("ETF67.HK"), [])
        self.assertEqual(events.count("data.key_conflict_dropped"), 1)
        self.assertIn("ETF67.HK", report["message"])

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

    def test_etf67_quantity_conflict_drops_that_code_on_those_seven_days(self):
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
                self.assertEqual(report["status"], "complete", report)
                self.assertEqual([row["ts_code"] for row in self.stored()], ["00700.HK"])
                saved = self.store.list_partitions("ccass_hold")
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0]["status"], "complete")
                self.assertEqual(saved[0]["params"], {"trade_date": stamp})
                self.assertIn(f"trade_date={stamp}, ts_code=ETF67.HK", saved[0]["message"])
                self.assertIn("不同字段：hold_nums, hold_ratio, name, shareholding", saved[0]["message"])
                self.assertNotIn(ETF_OTHER_SHARES[stamp], saved[0]["message"])

    def block_mislabel(self, count):
        """20260630: ETF rows came back under a run of consecutive A-share codes."""
        rows = [holding("600000.SH", "浦發銀行", day="20260630", shares="7", nums="1", ratio="0.10")]
        for index in range(count):
            code = f"{603000 + index}.SH"
            rows.append(holding(code, f"股票{index}", day="20260630", shares=str(1000 + index), nums="12", ratio="0.50"))
            rows.append(holding(code, f"ETF{index}", day="20260630", shares=str(9000 + index), nums="7", ratio="0.30"))
        # Only the ETF row came back for this code, so it does not conflict.
        rows.append(holding(f"{603000 + count}.SH", "成段错配ETF", day="20260630", shares="5", nums="3", ratio="0.01"))
        return rows

    def test_many_conflicts_in_one_response_reject_the_whole_day(self):
        self.assertEqual(self.profile["max_conflicting_keys"], 5)
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            report = self.collect(FixedClient(self.block_mislabel(6)), start="2026-06-30", end="2026-06-30")
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(self.store.row_count("ccass_hold"), 0)
        checkpoint = self.store.list_partitions("ccass_hold")[0]
        self.assertEqual(checkpoint["status"], "failed")
        self.assertIn("业务键冲突 6 组，超过 5 组", checkpoint["message"])
        self.assertIn("trade_date=20260630, ts_code=603000.SH", checkpoint["message"])
        self.assertNotIn("9000", checkpoint["message"])
        rejected = [(args, fields) for event, args, fields in events if event == "data.key_conflicts_rejected"]
        self.assertEqual(len(rejected), 1)
        args, fields = rejected[0]
        self.assertEqual(args, ("WARN",))
        self.assertEqual(fields["detail"]["count"], 6)
        self.assertEqual(fields["detail"]["conflicts"][0]["key"], {"trade_date": "20260630", "ts_code": "603000.SH"})
        self.assertEqual([row["name"] for row in fields["detail"]["conflicts"][0]["rows"]], ["股票0", "ETF0"])
        self.assertNotIn("data.key_conflict_dropped", [event for event, _, _ in events])

    def test_conflicts_up_to_the_limit_are_still_dropped(self):
        report = self.collect(FixedClient(self.block_mislabel(5)), start="2026-06-30", end="2026-06-30")
        self.assertEqual(report["status"], "complete", report)
        self.assertCountEqual([row["ts_code"] for row in self.stored()], ["600000.SH", "603005.SH"])

    def test_a_capped_sample_over_the_limit_fails_before_the_split(self):
        rows = self.block_mislabel(6)
        profile = self.profile | {"row_limit": len(rows) - 1}
        profiles = {"hk_basic": self.profiles["hk_basic"], "ccass_hold": profile}
        client = CappedNameClient(rows)
        report = self.collect(client, datasets=("hk_basic", "ccass_hold"), profiles=profiles,
                              start="2026-06-30", end="2026-06-30")
        self.assertEqual(report["status"], "failed", report)
        self.assertIn("超过 5 组", report["message"])
        self.assertEqual(self.store.row_count("ccass_hold"), 0)
        self.assertFalse([params for dataset, params in client.calls
                          if dataset == "ccass_hold" and "ts_code" in params])

    def test_only_conflicting_codes_are_listed_once_the_day_completes(self):
        rows = [
            holding("00120.HK", "COSMOPOL INT'L", shares="1000"),
            holding("00120.HK", "COSMOPOL INT'L", shares="1001"),
        ]
        report = self.collect(FixedClient(rows))
        self.assertEqual(report["status"], "complete", report)
        checkpoint = self.store.list_partitions("ccass_hold")[0]
        self.assertEqual(checkpoint["status"], "empty")
        self.assertEqual(
            checkpoint["message"],
            f"已丢弃业务键冲突的记录（trade_date={STAMP}, ts_code=00120.HK；不同字段：shareholding）",
        )


if __name__ == "__main__":
    unittest.main()
