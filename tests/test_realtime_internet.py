import unittest
from unittest.mock import patch

import httpx

from financedb.realtime_internet import InternetQuotes


def tencent_quote(symbol, number, source_time="20260105093009", price="10.05"):
    fields = [""] * 35
    fields[1:6] = ["测试行情", number, price, "9.8", "9.9"]
    fields[30] = source_time
    fields[33:35] = ["10.1", "9.7"]
    return f'v_{symbol}="{"~".join(fields)}";\n'


class InternetQuoteTest(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def _source(self, response, sources=("tencent",)):
        def handler(request):
            self.requests.append(request)
            return response

        client = InternetQuotes(sources=sources, transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        return client

    def test_tencent_batches_only_matching_symbols_and_preserves_quote_time(self):
        text = (tencent_quote("sh600000", "600000") + tencent_quote("sz000001", "000001", price="nan")
                + tencent_quote("sz000002", "000003") + tencent_quote("sh600001", "600001"))
        client = self._source(httpx.Response(200, content=text.encode("gb18030")))
        rows = client.fetch("rt_k", ("600000.SH", "000001.SZ", "000002.SZ", "BAD/../CODE"))

        self.assertEqual([str(request.url) for request in self.requests],
                         ["https://qt.gtimg.cn/q=sh600000,sz000001,sz000002"])
        self.assertEqual(list(rows), ["600000.SH"])
        self.assertEqual(rows["600000.SH"]["source"], "tencent")
        self.assertEqual(rows["600000.SH"]["source_time"], "2026-01-05T01:30:09Z")
        self.assertEqual(rows["600000.SH"]["close"], 10.05)
        self.assertEqual(rows["600000.SH"]["pre_close"], 9.8)

    def test_only_etf_turnover_is_converted_from_ten_thousand_yuan(self):
        for dataset, code in (("rt_etf_k", "510300"), ("rt_k", "600000")):
            text = tencent_quote("sh" + code, code).replace('";', '~~~392704";')
            client = self._source(httpx.Response(200, content=text.encode("gb18030")))
            row = client.fetch(dataset, (code + ".SH",))[code + ".SH"]
            if dataset == "rt_etf_k":
                self.assertEqual(row["amount"], 3_927_040_000)
            else:
                self.assertNotIn("amount", row)

    def test_hong_kong_quote_accepts_its_source_date_format(self):
        content = tencent_quote("hk00700", "700", "2026/01/05 12:33:16").encode("gb18030")
        client = self._source(httpx.Response(200, content=content))
        row = client.fetch("rt_hk_k", ("00700.HK",))["00700.HK"]
        self.assertEqual(row["source_time"], "2026-01-05T04:33:16Z")

    def test_venue_and_asset_prefixes_prevent_quotes_from_the_wrong_market_type(self):
        text = tencent_quote("sh000001", "000001") + tencent_quote("sh600000", "600000")
        client = self._source(httpx.Response(200, content=text.encode("gb18030")))
        for dataset, codes in (
            ("rt_k", ("000001.SH", "399001.SZ", "159915.SZ", "430001.BJ")),
            ("rt_idx_k", ("600000.SH", "300001.SZ")),
            ("rt_etf_k", ("600000.SH", "113688.SH", "501001.SH")),
            ("rt_cb_k", ("600000.SH", "115216.SH", "159915.SZ")),
        ):
            with self.subTest(dataset=dataset):
                self.assertEqual(client.fetch(dataset, codes), {})
        self.assertEqual(self.requests, [])

        self.assertEqual(list(client.fetch("rt_k", ("000001.SH", "600000.SH"))), ["600000.SH"])
        self.assertEqual(list(client.fetch("rt_idx_k", ("000001.SH", "600000.SH"))), ["000001.SH"])
        self.assertEqual([request.url.path for request in self.requests], ["/q=sh600000", "/q=sh000001"])

    def test_provider_errors_and_non_quote_datasets_fall_through(self):
        client = self._source(httpx.Response(429))
        self.assertEqual(client.fetch("rt_min", ("600000.SH",)), {})
        self.assertEqual(self.requests, [])
        self.assertEqual(client.fetch("rt_k", ("600000.SH",)), {})
        self.assertEqual(len(self.requests), 1)

    def test_no_default_provider_without_public_source_configuration(self):
        with patch.dict("os.environ", {"FINANCEDB_REALTIME_INTERNET_SOURCES": ""}):
            client = self._source(httpx.Response(200), sources=None)
        self.assertEqual(client.fetch("rt_k", ("600000.SH",)), {})
        self.assertEqual(self.requests, [])
