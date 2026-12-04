from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx

from financedb.catalog import load_profiles
from financedb.ingest import HourlyQuotaError, TushareClient
from financedb.realtime import initialize_realtime, read_realtime, update_realtime
from financedb.realtime_query import RealtimeQuery
from financedb.storage import Store


class RealtimeBondsTest(unittest.TestCase):
    def test_hourly_market_rotation_persists_and_reuses_the_other_market_snapshot(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        database_url = f"sqlite:///{directory / 'quotes.sqlite3'}"
        store = Store(database_url)
        self.addCleanup(store.close)
        store.initialize()
        initialize_realtime(store)
        store.commit_partition(load_profiles()["cb_basic"], "roster", {}, [
            {"ts_code": "113688.SH"}, {"ts_code": "123001.SZ"},
        ])
        current_time = datetime(2026, 12, 4, 1, 30, tzinfo=timezone.utc)
        client = Mock()
        client.query.side_effect = [
            [{"ts_code": "113688.SH", "close": 120}],
            [{"ts_code": "123001.SZ", "close": 125}],
        ]

        def refresh(target):
            return update_realtime(target, client, scopes={"rt_cb_k": None})[0]

        with patch("financedb.realtime.datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: current_time.astimezone(zone)
            self.assertEqual(refresh(store)["status"], "complete")
            self.assertEqual(refresh(store)["status"], "quota_wait")
            store.close()

            reopened = Store(database_url)
            self.addCleanup(reopened.close)
            current_time += timedelta(minutes=59)
            self.assertEqual(refresh(reopened)["status"], "quota_wait")
            current_time += timedelta(minutes=1)
            self.assertEqual(refresh(reopened)["status"], "complete")
            self.assertEqual(read_realtime(reopened, "rt_cb_k", ["113688.SH", "123001.SZ"]).keys(),
                             {"113688.SH", "123001.SZ"})
        self.assertEqual([call.args[1] for call in client.query.call_args_list], [
            {"ts_code": "11*.SH"}, {"ts_code": "12*.SZ"},
        ])

    def test_reported_hourly_quota_is_never_retried_inside_the_request(self):
        upstream = []

        def response(request):
            upstream.append(json.loads(request.content)["api_name"])
            return httpx.Response(200, json={
                "code": 40203, "msg": "您访问接口(rt_cb_k)频率超限(1次/小时)",
            })

        with TushareClient("fixture", transport=httpx.MockTransport(response)) as client:
            with self.assertRaises(HourlyQuotaError):
                client.query({"api_name": "rt_cb_k", "fields": ("ts_code",)}, {"ts_code": "11*.SH"})
        self.assertEqual(upstream, ["rt_cb_k"])

    def test_public_queries_do_not_use_the_convertible_bond_upstream_quota(self):
        api_client = Mock()
        internet = Mock()
        now = datetime.now(timezone.utc).isoformat()
        internet.fetch.return_value = {"113688.SH": {
            "ts_code": "113688.SH", "close": 120, "collected_at": now, "source": "tencent",
        }}
        with patch("financedb.realtime_query.read_realtime", return_value={"123001.SZ": {
            "ts_code": "123001.SZ", "close": 125, "collected_at": now,
        }}) as cache:
            result = RealtimeQuery(Mock(), internet, api_client).quotes("rt_cb_k", ("113688.SH", "123001.SZ"))
        self.assertEqual([row["source_layer"] for row in result["rows"]], ["internet", "platform"])
        self.assertEqual(cache.call_args.args[2], ("123001.SZ",))
        api_client.query.assert_not_called()
