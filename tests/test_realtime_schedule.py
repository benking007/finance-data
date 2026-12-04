import os
from threading import Event
import unittest
from unittest.mock import patch

from financedb.ops import REALTIME_INTERVAL, JobManager


class RealtimeScheduleTest(unittest.TestCase):
    def test_two_minute_worker_waits_for_credentials_then_repeats(self):
        self.assertEqual(REALTIME_INTERVAL, 120)
        refreshed = Event()
        calls = []

        def update(store, client, *, cancelled):
            self.assertFalse(cancelled())
            calls.append((store, client))
            if len(calls) == 2:
                refreshed.set()
            return [{"id": "rt_k", "title": "A股实时日线", "status": "complete", "rows": 1}]

        with (patch.dict(os.environ, {"TUSHARE_TOKEN": ""}),
              patch("financedb.ops.REALTIME_INTERVAL", 0.1),
              patch("financedb.ops.initialize_realtime") as initialize,
              patch("financedb.ops.update_realtime", side_effect=update)):
            manager = JobManager("sqlite://", client_factory=lambda token: token, realtime_enabled=True)
            try:
                self.assertEqual(manager.state()["realtime"]["status"], "waiting")
                manager.set_token("test-token")
                self.assertTrue(refreshed.wait(3))
                self.assertEqual([client for _, client in calls[:2]], ["test-token", "test-token"])
                initialize.assert_called_once_with(manager.store)
                manager.clear_token()
                self.assertEqual(manager.state()["realtime"]["status"], "waiting")
            finally:
                manager.close()
