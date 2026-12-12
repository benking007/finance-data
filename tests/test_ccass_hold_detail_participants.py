import re
import unittest
from unittest.mock import patch

from financedb.catalog import load_profiles
from financedb.ingest import run_ingestion
from financedb.storage import Store


DATASET = "ccass_hold_detail"
DAYS = {"20261209": "20261208", "20261210": "20261209"}
REAL_ID = re.compile(r"[A-Z]\d{5}")


def holding(code, participant, name, shares="1000", stamp="20261209"):
    return {"trade_date": stamp, "ts_code": code, "name": f"名称{code[:5]}",
            "col_participant_id": participant, "col_participant_name": name,
            "col_shareholding": shares, "col_shareholding_percent": "0.01"}


def summary(code, stamp="20261209"):
    return {"trade_date": stamp, "ts_code": code, "name": f"名称{code[:5]}",
            "shareholding": "1000000", "hold_nums": "3", "hold_ratio": "1.00"}


class CcassClient:
    def __init__(self, holdings, summaries, *, cap):
        self.holdings = holdings
        self.summaries = summaries
        self.cap = cap
        self.calls = []

    def query(self, profile, params, *, cancelled=None):
        dataset = profile["id"]
        self.calls.append((dataset, params.copy()))
        if dataset == "hk_tradecal":
            return [{"cal_date": day, "is_open": "1", "pretrade_date": previous} for day, previous in DAYS.items()]
        if dataset == "ccass_hold":
            return [row for row in self.summaries if row["trade_date"] == params["trade_date"]]
        rows = [row for row in self.holdings if row["trade_date"] == params["trade_date"]]
        if "ts_code" in params:
            rows = [row for row in rows if row["ts_code"] == params["ts_code"]]
        return rows[:self.cap]


class CcassDetailParticipantTest(unittest.TestCase):
    def setUp(self):
        self.store = Store("sqlite://")
        self.addCleanup(self.store.close)
        self.store.initialize()
        profiles = load_profiles()
        self.profiles = {key: profiles[key] for key in ("hk_tradecal", "ccass_hold", DATASET)}
        self.assertEqual(self.profiles[DATASET]["key"], ["trade_date", "ts_code", "col_participant_id"])

    def collect(self, client, *, start="2026-12-09", end="2026-12-09"):
        events = []
        with patch("financedb.ingest.ops_log.emit",
                   side_effect=lambda event, *args, **fields: events.append((event, args, fields))):
            result = run_ingestion(self.store, self.profiles, [DATASET], client=client, mode="history",
                                   start=start, end=end, today="2026-12-11")
        report = next(item for item in result["datasets"] if item["dataset_id"] == DATASET)
        return report, events

    def stored(self):
        rows = self.store.query_rows(self.profiles[DATASET], limit=100)["rows"]
        return sorted((row["trade_date"], row["ts_code"], row["col_participant_id"], row["col_participant_name"],
                       row["col_shareholding"]) for row in rows)

    def test_investor_participants_without_an_id_get_a_name_key(self):
        rows = [
            holding("00101.HK", "C00019", "HSBC"),
            holding("00101.HK", None, "AU SHUK MAN", shares="500"),
            holding("00101.HK", "", "Allan Investment  Company Limited", shares="700"),
            holding("00101.HK", "  ", "ＹＵＥＮ ＴＵＮＧ ＨＡ", shares="900"),
        ]
        report, _ = self.collect(CcassClient(rows, [summary("00101.HK")], cap=6000))
        self.assertEqual(report["status"], "complete", report)
        stored = self.stored()
        self.assertEqual([row[2] for row in stored], [
            "C00019", "IP:ALLAN INVESTMENT COMPANY LIMITED", "IP:AU SHUK MAN", "IP:YUEN TUNG HA",
        ])
        self.assertEqual(stored[2][3], "AU SHUK MAN")
        self.assertEqual(stored[1][3], "Allan Investment  Company Limited")
        for _, _, participant, _, _ in stored:
            self.assertTrue(bool(REAL_ID.fullmatch(participant)) != participant.startswith("IP:"), participant)

    def test_the_name_key_is_the_same_on_every_day(self):
        rows = [
            holding("00101.HK", None, "AU SHUK MAN", shares="500", stamp="20261209"),
            holding("00101.HK", None, "Au  Shuk Man", shares="600", stamp="20261210"),
        ]
        summaries = [summary("00101.HK", "20261209"), summary("00101.HK", "20261210")]
        report, _ = self.collect(CcassClient(rows, summaries, cap=6000), end="2026-12-10")
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual({row[2] for row in self.stored()}, {"IP:AU SHUK MAN"})
        self.assertEqual(len(self.stored()), 2)

    def test_a_row_without_id_or_name_is_left_out_with_a_warning(self):
        rows = [
            holding("00101.HK", "C00019", "HSBC"),
            holding("00101.HK", None, None, shares="321"),
            holding("00101.HK", "", " ", shares="654"),
        ]
        report, events = self.collect(CcassClient(rows, [summary("00101.HK")], cap=6000))
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual([row[2] for row in self.stored()], ["C00019"])
        dropped = [(args, fields) for event, args, fields in events if event == "data.unidentified_row_dropped"]
        self.assertEqual(len(dropped), 2)
        self.assertEqual(dropped[0][0], ("WARN",))
        self.assertEqual(dropped[0][1]["kind"], "data")
        self.assertIn("ts_code=00101.HK", dropped[0][1]["message"])
        self.assertEqual({fields["detail"]["row"]["col_shareholding"] for _, fields in dropped}, {"321", "654"})

    def test_capped_day_verifies_investor_rows_in_the_code_child(self):
        self.profiles[DATASET] = self.profiles[DATASET] | {"row_limit": 3}
        rows = [
            holding("00101.HK", None, "AU SHUK MAN", shares="500"),
            holding("00101.HK", "C00019", "HSBC"),
            holding("00700.HK", None, "ZHANG WEN", shares="800"),
            holding("00700.HK", "B01777", "大和"),
        ]
        client = CcassClient(rows, [summary("00101.HK"), summary("00700.HK")], cap=3)
        report, _ = self.collect(client)
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual([row[2] for row in self.stored()],
                         ["C00019", "IP:AU SHUK MAN", "B01777", "IP:ZHANG WEN"])
        self.assertIn((DATASET, {"trade_date": "20261209", "ts_code": "00700.HK"}), client.calls)

    def test_real_participant_ids_are_unchanged(self):
        rows = [holding("00101.HK", "C00019", "HSBC"), holding("00101.HK", "A00003", "CHINA SECURITIES")]
        report, events = self.collect(CcassClient(rows, [summary("00101.HK")], cap=6000))
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual([row[2] for row in self.stored()], ["A00003", "C00019"])
        self.assertFalse([event for event, _, _ in events if event == "data.unidentified_row_dropped"])

    def test_only_the_detail_table_synthesizes_keys(self):
        flagged = {key: profile["key_fallbacks"] for key, profile in load_profiles().items()
                   if profile.get("key_fallbacks")}
        self.assertEqual(flagged, {DATASET: {"col_participant_id": {"field": "col_participant_name", "prefix": "IP:"}}})


if __name__ == "__main__":
    unittest.main()
