from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from financedb import ops_log
from financedb.catalog import load_profiles
from financedb.ingest import TushareClient, run_ingestion
from financedb.ops import JobManager
from financedb.storage import Store
from financedb.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ADMIN = {"username": "log-admin", "password": "fixture-log-password"}
MEMBER = {"username": "log-reader", "password": "fixture-reader-password"}
TOKEN = "fixture-secret-token-0123456789"


def stored_text(log):
    log.flush()
    return json.dumps(log.query(limit=200)["events"], ensure_ascii=False)


class OpsLogStoreTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.log = ops_log.OpsLog(self.directory / "ops.sqlite3", interval=0.05)
        self.addCleanup(self.log.close)

    def test_file_is_private_and_sits_beside_the_private_database(self):
        log = ops_log.OpsLog.beside(self.directory / "private-v2.sqlite3", interval=0.05)
        self.addCleanup(log.close)
        self.assertEqual(log.path.name, "private-v2.ops-log.sqlite3")
        self.assertEqual(os.stat(log.path).st_mode & 0o777, 0o600)
        memory = ops_log.OpsLog.beside(":memory:", start=False)
        self.assertTrue(memory.memory_only)
        memory.close()

    def test_unwritable_path_falls_back_to_memory_without_raising(self):
        blocker = self.directory / "file"
        blocker.write_text("x")
        log = ops_log.OpsLog(blocker / "nested" / "ops.sqlite3", interval=0.05)
        self.addCleanup(log.close)
        self.assertTrue(log.memory_only)
        self.assertIn("只在内存保留", log.status()["error"])
        log.emit("job.started", run_id="r1")
        log.flush()
        self.assertEqual(log.query()["events"][0]["run_id"], "r1")

    def test_secrets_tushare_links_and_query_strings_are_never_stored(self):
        self.log.add_secret(TOKEN)
        self.log.emit("request.failed", "WARN", message=f"token={TOKEN} 调用 https://api.tushare.pro/x?token=abc 失败",
                      upstream_host="api.tushare.pro", upstream_path="/x",
                      detail={"token": TOKEN, "url": "https://example.com/p?ut=secret-ut&x=1", "note": f"Bearer {TOKEN}"})
        self.log.emit("request.failed", "WARN", message='{"api_key": "abcdef123456"} password=hunter2-long')
        text = stored_text(self.log)
        for leaked in (TOKEN, "tushare.pro", "secret-ut", "abcdef123456", "hunter2-long", "?ut="):
            self.assertNotIn(leaked, text)
        first = self.log.query(filters={"q": "调用"})["events"][0]
        self.assertIsNone(first["upstream_host"])
        self.assertIn("[tushare]", first["message"])
        self.assertEqual(ops_log.upstream("https://hq.sinajs.cn/list=x?a=1"), ("hq.sinajs.cn", "/list=x"))
        self.assertEqual(ops_log.upstream("http://api.tushare.pro/"), (None, None))

    def test_classify_maps_common_failures(self):
        class GatewayError(Exception):
            retryable = True

        cases = [
            (GatewayError("Tushare HTTP 502"), "gateway"),
            (httpx.ConnectError("boom"), "network"),
            (RuntimeError("每分钟最多访问该接口 200 次，频次超限"), "quota"),
            (RuntimeError("HTTP 404"), "http_4xx"),
            (RuntimeError("HTTP 503"), "http_5xx"),
            (ValueError("bad"), "parse"),
            (RuntimeError("??"), "unknown"),
        ]
        for error, code in cases:
            with self.subTest(code=code):
                self.assertEqual(ops_log.classify(error)[0], code)

    def test_classify_separates_a_retired_tushare_interface_from_permission(self):
        replies = {"ggt_monthly": (40101, "请指定正确的接口名"),
                   "us_ppi": (40203, "抱歉，您没有接口(us_ppi)访问权限")}

        def respond(request):
            code, msg = replies[json.loads(request.content)["api_name"]]
            return httpx.Response(200, json={"request_id": "", "code": code, "data": None, "msg": msg})

        profiles = load_profiles()
        with TushareClient("fixture", attempts=1, workers=1, transport=httpx.MockTransport(respond)) as client:
            for api_name, code in (("ggt_monthly", "api_unavailable"), ("us_ppi", "permission")):
                with self.subTest(api_name=api_name), self.assertRaises(Exception) as caught:
                    client.query(profiles["ggt_monthly"] | {"api_name": api_name}, {"month": "202611"})
                self.assertEqual(ops_log.classify(caught.exception), (code, False))

    def test_exception_keeps_a_trimmed_traceback_without_locals(self):
        def explode(secret):
            raise RuntimeError(f"写入失败 {secret}")

        self.log.add_secret(TOKEN)
        try:
            explode(TOKEN)
        except RuntimeError as error:
            self.log.exception("job.crashed", error, run_id="r9")
        self.log.flush()
        event = self.log.query()["events"][0]
        self.assertEqual((event["level"], event["error_type"], event["kind"]), ("ERROR", "RuntimeError", "job"))
        trace = event["detail"]["traceback"]
        self.assertTrue(trace[-1].startswith("RuntimeError: 写入失败"))
        self.assertNotIn(TOKEN, json.dumps(event, ensure_ascii=False))

    def test_full_queue_drops_and_records_how_many(self):
        log = ops_log.OpsLog(None, queue_size=2, urgent_size=1, start=False)
        self.addCleanup(log.close)
        ids = [log.emit("dataset.started") for _ in range(4)]
        self.assertEqual(sum(item is not None for item in ids), 2)
        log.emit("dataset.finished", "ERROR")
        self.assertIsNone(log.emit("dataset.finished", "ERROR"))
        log._pending = log._take()
        log._write_pending()
        log._pending = log._take()
        log._write_pending()
        dropped = log.query(filters={"event": "log.dropped"})["events"]
        self.assertEqual(len(dropped), 1)
        self.assertEqual(sum(dropped[0]["detail"]["dropped"].values()), 3)

    def test_urgent_events_keep_time_order_within_a_batch(self):
        log = ops_log.OpsLog(None, start=False)
        self.addCleanup(log.close)
        log.emit("job.started")
        log.emit("dataset.finished", "WARN")
        log.emit("job.finished")
        log._pending = log._take()
        log._write_pending()
        self.assertEqual([row["event"] for row in log.query()["events"]],
                         ["job.finished", "dataset.finished", "job.started"])

    def test_emit_never_raises_on_bad_fields(self):
        self.assertIsNone(self.log.emit("partition.failed", attempt="not-a-number"))
        self.assertIsNone(ops_log.emit("nothing.installed"))

    def test_prune_applies_seven_days_then_the_size_cap(self):
        # The writer prunes once monotonic() passes the interval, i.e. an hour
        # after boot, and would delete these rows before the explicit prune.
        self.log._last_prune = monotonic()
        old = (datetime.now(timezone.utc) - timedelta(days=8))
        with self.log._db_lock, self.log._db:
            for index in range(3):
                self.log._db.execute("INSERT INTO ops_events (event_id, ts, level, kind, event, target_id) "
                                     "VALUES (?, ?, 'INFO', 'job', 'job.started', '')",
                                     (f"old{index}", ops_log.timestamp(old)))
        self.log.emit("job.started", run_id="fresh")
        self.log.flush()
        self.assertEqual(self.log.prune(), 3)
        self.log.flush()
        self.assertEqual([row["run_id"] for row in self.log.query(filters={"event": "job.started"})["events"]], ["fresh"])

        self.log.max_bytes = 1
        self.log.prune()
        self.log.flush()
        remaining = self.log.query(filters={"event": "job.started"})["events"]
        self.assertEqual(remaining, [])
        self.assertTrue(self.log.query(filters={"event": "log.pruned"})["events"])

    def test_query_pages_tails_filters_exports_and_summarises(self):
        for index in range(5):
            self.log.emit("partition.failed", "WARN", dataset_id="daily" if index % 2 else "income",
                          partition_id=f"trade_date=2026120{index}", error_code="gateway", target_id="t1",
                          message=f"第 {index} 个分片")
        self.log.emit("job.finished", target_id="t2", detail={"rows": 1})
        self.log.flush()
        page = self.log.query(limit=2)
        self.assertEqual(len(page["events"]), 2)
        self.assertTrue(page["has_more"])
        rest = self.log.query(before_seq=page["next_before"], limit=10)
        self.assertEqual(len(rest["events"]), 4)
        self.assertIsNone(rest["next_before"])
        self.log.emit("job.started", target_id="t1")
        self.log.flush()
        tail = self.log.query(after_seq=page["latest_seq"])
        self.assertEqual([row["event"] for row in tail["events"]], ["job.started"])
        self.assertGreater(tail["latest_seq"], page["latest_seq"])

        self.assertEqual(len(self.log.query({"dataset_id": "daily"})["events"]), 2)
        self.assertEqual(len(self.log.query({"partition_id": "trade_date=2026120"})["events"]), 5)
        self.assertEqual(len(self.log.query({"level": ["warn"], "target_id": "t1"})["events"]), 5)
        self.assertEqual(len(self.log.query({"q": "第 3"})["events"]), 1)
        self.assertEqual(self.log.query({"since": "2999-01-01T00:00:00"})["events"], [])
        with self.assertRaises(ValueError):
            self.log.query({"since": "yesterday"})

        csv_text = "".join(self.log.export({"kind": "partition"}, "csv"))
        self.assertTrue(csv_text.startswith("\ufeffevent_id,ts,level"))
        self.assertEqual(len(csv_text.strip().splitlines()), 6)
        lines = "".join(self.log.export({}, "jsonl")).splitlines()
        self.assertEqual(json.loads(lines[-1])["event"], "job.started")

        summary = self.log.summary("t1")
        self.assertEqual(summary["day"], {"WARN": 5, "INFO": 1})
        self.assertEqual(summary["top_dataset_id"][0], {"value": "income", "count": 3})
        self.assertEqual(summary["top_error_code"], [{"value": "gateway", "count": 5}])
        event_id = self.log.query({"event": "job.finished"})["events"][0]["event_id"]
        self.assertEqual(self.log.get(event_id)["detail"], {"rows": 1})
        self.assertIsNone(self.log.get("missing"))

    def test_dashboard_view_keeps_target_scope_and_follows_new_events(self):
        self.log.emit("job.started", target_id="t1", lane="dashboard_check")
        self.log.emit("partition.failed", target_id="t1", dataset_id="index_daily")
        self.log.emit("job.started", target_id="t1", dataset_id="income")
        self.log.emit("partition.failed", target_id="t2", dataset_id="index_daily")
        self.log.flush()
        filters = {"kind": "dashboard", "target_id": "t1"}
        page = self.log.query(filters)
        self.assertEqual(len(page["events"]), 2)
        self.log.emit("realtime.flow_attempt", "WARN", target_id="t1", dataset_id="rt_sector_flow",
                      http_status=502, detail={"delay_seconds": 300})
        self.log.flush()
        tail = self.log.query(filters, after_seq=page["latest_seq"])
        self.assertEqual([e["http_status"] for e in tail["events"]], [502])
        exported = list(self.log.export(dict(filters, dataset_id="rt_sector_flow"), "jsonl"))
        self.assertEqual(len(exported), 1)
        self.assertIn("delay_seconds", exported[0])

    def test_context_follows_thread_pool_submissions(self):
        ops_log.install(self.log)
        self.addCleanup(ops_log.uninstall, self.log)

        def work(index):
            with ops_log.request_stats({}) as stats:
                ops_log.note_retry(1.5)
                ops_log.note_request_id(f"req-{index}")
                ops_log.emit("partition.finished", partition_id=f"p{index}", request_stats=stats)

        with ops_log.bind(run_id="run-1", dataset_id="daily"), ThreadPoolExecutor(2) as pool:
            for future in [pool.submit(ops_log.carry(work), index) for index in range(2)]:
                future.result()
        ops_log.emit("outside")
        self.log.flush()
        events = {row["partition_id"]: row for row in self.log.query({"kind": "partition"})["events"]}
        self.assertEqual(set(events), {"p0", "p1"})
        for index, row in enumerate((events["p0"], events["p1"])):
            self.assertEqual((row["run_id"], row["dataset_id"]), ("run-1", "daily"))
            self.assertEqual((row["retries"], row["retry_wait_ms"], row["upstream_request_id"]),
                             (1, 1500, f"req-{index}"))
        self.assertIsNone(self.log.query({"event": "outside"})["events"][0]["run_id"])

    def test_financedb_warnings_are_bridged_unless_quiet(self):
        import logging
        ops_log.install(self.log)
        self.addCleanup(ops_log.uninstall, self.log)
        logger = logging.getLogger("financedb.fixture")
        with patch("sys.stderr"):
            logger.warning("桥接这一条")
            logger.warning("不要这一条", extra={"ops_log": False})
            logger.info("信息级别不桥接")
        self.log.flush()
        messages = [row["message"] for row in self.log.query({"event": "system.logger"})["events"]]
        self.assertEqual(messages, ["桥接这一条"])


class IngestionLogTest(unittest.TestCase):
    def setUp(self):
        self.log = ops_log.OpsLog(None, interval=0.05)
        self.addCleanup(self.log.close)
        ops_log.install(self.log)
        self.addCleanup(ops_log.uninstall, self.log)

    def test_gateway_retries_and_failed_partition_are_logged_without_tushare_links(self):
        profile = load_profiles()["etf_sh_cons"]

        def respond(request):
            stamp = json.loads(request.content)["params"]["trade_date"]
            if stamp == "20261117":
                return httpx.Response(502)
            fields = json.loads(request.content)["fields"].split(",")
            row = {"ts_code": "517030.SH", "con_code": "600000.SH", "trade_date": stamp, "qty": 10}
            return httpx.Response(200, json={"code": 0, "request_id": f"rid-{stamp}",
                                             "data": {"fields": fields, "items": [[row.get(f) for f in fields]]}})

        with closing(Store("sqlite://")) as store, patch("financedb.ingest._wait"), TushareClient(
            TOKEN, workers=1, transport=httpx.MockTransport(respond),
        ) as client, ops_log.bind(run_id="run-ingest"):
            self.log.add_secret(TOKEN)
            run_ingestion(store, {"etf_sh_cons": profile}, ["etf_sh_cons"], client=client, mode="history",
                          today="20261128", start="20261116", end="20261118")
        self.log.flush()
        retries = self.log.query({"event": "request.retry"})["events"]
        self.assertEqual(len(retries), 2)
        self.assertTrue(all(row["error_code"] == "gateway" and row["api_name"] == "etf_sh_cons" for row in retries))
        failed, = self.log.query({"event": "partition.failed"})["events"]
        self.assertEqual((failed["dataset_id"], failed["run_id"], failed["error_code"]),
                         ("etf_sh_cons", "run-ingest", "gateway"))
        self.assertEqual(failed["retries"], 2)
        self.assertEqual(failed["partition_params"], {"trade_date": "20261117"})
        finished = self.log.query({"event": "dataset.finished"})["events"]
        self.assertEqual(finished, [])
        text = stored_text(self.log)
        self.assertNotIn("tushare.pro", text)
        self.assertNotIn(TOKEN, text)


class JobManagerLogTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        daily = load_profiles()["daily"]
        self.profiles = {"daily": daily | {"request": {"strategy": "date", "date_param": "trade_date"}}}
        self.enterContext(patch.dict("os.environ", {"TUSHARE_TOKEN": ""}))
        self.enterContext(patch("financedb.ops.load_profiles", return_value=self.profiles))

    def manager(self, runner):
        url = f"sqlite:///{self.directory / 'target.sqlite3'}"
        manager = JobManager(url, client_factory=lambda _: object(), runner=runner)
        self.addCleanup(manager.close)
        manager.set_token(TOKEN)
        return manager, url

    def wait_for(self, manager, event):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            manager.ops_log.flush()
            rows = manager.ops_log.query({"event": event})["events"]
            if rows:
                return rows
            sleep(0.02)
        self.fail(f"没有等到 {event}")

    def test_job_lifecycle_dataset_progress_and_token_are_logged(self):
        def runner(store, profiles, datasets, *, progress, **kwargs):
            progress({"event": "dataset_started", "dataset_id": "daily"})
            progress({"event": "dataset_finished", "dataset_id": "daily", "status": "partial", "rows": 3,
                      "failed": 1, "message": "1 个分片失败"})
            return {"status": "partial"}

        manager, _ = self.manager(runner)
        self.assertEqual(manager.ops_log.path.name, "target.ops-log.sqlite3")
        job = manager.start_job(mode="incremental", datasets=["daily"])
        finished, = self.wait_for(manager, "job.finished")
        self.assertEqual(finished["run_id"], job["id"])
        started, = manager.ops_log.query({"event": "job.started"})["events"]
        self.assertEqual((started["run_id"], started["mode"]), (job["id"], "incremental"))
        dataset, = manager.ops_log.query({"event": "dataset.finished"})["events"]
        self.assertEqual((dataset["level"], dataset["dataset_id"], dataset["run_id"]), ("WARN", "daily", job["id"]))
        self.assertTrue(manager.ops_log.query({"event": "token.changed"})["events"])
        self.assertTrue(all(row["target_id"] == manager.target_id() for row in manager.ops_log.query()["events"]
                            if row["kind"] in ("job", "dataset")))
        self.assertNotIn(TOKEN, stored_text(manager.ops_log))
        self.assertEqual(manager.state()["ops_log"]["target_id"], manager.target_id())

    def test_runner_crash_is_logged_with_a_traceback(self):
        def runner(*args, **kwargs):
            raise RuntimeError("fixture crash")

        manager, _ = self.manager(runner)
        job = manager.start_job(mode="incremental", datasets=["daily"])
        rows = self.wait_for(manager, "job.crashed")
        self.assertEqual(rows[0]["run_id"], job["id"])
        self.assertEqual(rows[0]["level"], "ERROR")
        self.assertIn("RuntimeError: fixture crash", rows[0]["detail"]["traceback"][-1])

    def test_log_endpoints_are_admin_only_and_filter_by_target(self):
        def runner(store, profiles, datasets, *, progress, **kwargs):
            return {"status": "complete"}

        manager, url = self.manager(runner)
        manager.ops_log.emit("job.started", target_id="other-target", run_id="elsewhere")
        job = manager.start_job(mode="incremental", datasets=["daily"])
        self.wait_for(manager, "job.finished")
        browser = self.enterContext(TestClient(
            create_app(url, job_manager=manager, accounts_path=str(self.directory / "accounts.sqlite3")),
            base_url=ORIGIN, headers={"Origin": ORIGIN}, client=("127.0.0.1", 49000),
        ))
        self.assertEqual(browser.get("/ops/logs").status_code, 401)
        self.assertEqual(browser.post("/auth/register", json=ADMIN).status_code, 200)

        current = browser.get("/ops/logs", params={"run_id": job["id"]}).json()
        self.assertEqual({row["run_id"] for row in current["events"]}, {job["id"]})
        self.assertIsNone(current["status"]["error"])
        everything = browser.get("/ops/logs", params={"target": "all", "event": "job.started"}).json()
        self.assertEqual({row["run_id"] for row in everything["events"]}, {job["id"], "elsewhere"})
        scoped = browser.get("/ops/logs", params={"event": "job.started"}).json()
        self.assertEqual([row["run_id"] for row in scoped["events"]], [job["id"]])
        warn_only = browser.get("/ops/logs", params=[("level", "WARN"), ("level", "ERROR")]).json()
        self.assertTrue(all(row["level"] in ("WARN", "ERROR") for row in warn_only["events"]))
        self.assertEqual(browser.get("/ops/logs", params={"since": "昨天"}).status_code, 422)
        self.assertEqual(browser.get("/ops/logs", params={"q": "x" * 201}).status_code, 422)

        summary = browser.get("/ops/logs/summary").json()
        self.assertIn("INFO", summary["day"])
        exported = browser.get("/ops/logs/export", params={"format": "jsonl", "run_id": job["id"]})
        self.assertEqual(exported.status_code, 200)
        self.assertIn("attachment; filename=\"ops-log-", exported.headers["content-disposition"])
        self.assertTrue(all(json.loads(line)["run_id"] == job["id"] for line in exported.text.splitlines()))
        event_id = current["events"][0]["event_id"]
        self.assertEqual(browser.get(f"/ops/logs/{event_id}").json()["event_id"], event_id)
        self.assertEqual(browser.get("/ops/logs/missing").status_code, 404)

        page = browser.get("/operations").text
        self.assertIn('id="ops-log-panel"', page)
        self.assertNotIn("tushare.pro", page)

        browser.post("/auth/logout")
        self.assertEqual(browser.post("/auth/register", json=MEMBER).status_code, 200)
        self.assertEqual(browser.get("/ops/logs").status_code, 403)
        self.assertEqual(browser.get("/ops/logs/export").status_code, 403)


class RealtimeSourceLogTest(unittest.TestCase):
    def test_failed_precious_metal_source_is_logged_with_host_but_no_query(self):
        from financedb import realtime_precious

        log = ops_log.OpsLog(None, interval=0.05)
        self.addCleanup(log.close)
        ops_log.install(log)
        self.addCleanup(ops_log.uninstall, log)

        def respond(request):
            return httpx.Response(503)

        errors = []
        with httpx.Client(transport=httpx.MockTransport(respond)) as client, patch("sys.stderr"):
            response = realtime_precious._get(client, "fixture", "https://quote.example.com/list?code=AU&key=abcdef1234",
                                              errors)
        self.assertIsNone(response)
        self.assertEqual(len(errors), 1)
        log.flush()
        row, = log.query({"event": "realtime.source_failed"})["events"]
        self.assertEqual((row["upstream_host"], row["upstream_path"], row["http_status"]),
                         ("quote.example.com", "/list", 503))
        self.assertNotIn("abcdef1234", stored_text(log))


if __name__ == "__main__":
    unittest.main()
