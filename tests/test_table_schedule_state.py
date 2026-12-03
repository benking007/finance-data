import unittest

from financedb.schedule_state import DEFAULT_TABLE_PLAN, inherit_table_plans, normalize_table_schedule


class TableScheduleStateTest(unittest.TestCase):
    def test_migration_keeps_selection_and_previous_run_and_uses_per_table_default(self):
        profiles = {name: {} for name in ("daily", "ths_hot", "stock_basic")}
        legacy = [{
            "category": "股票数据", "datasets": ["daily", "ths_hot", "obsolete"],
            "enabled": True, "time": "21:30", "default_time": "21:30",
            "enabled_since": "2026-12-01T12:00:00Z", "last_target": "2026-12-03",
            "last_status": "partial", "last_finished_at": "2026-12-03T13:55:00Z",
        }]

        result = inherit_table_plans(profiles, legacy)
        self.assertEqual(set(result["plans"]), {"daily", "ths_hot"})
        for dataset_id in result["plans"]:
            self.assertEqual(result["plans"][dataset_id], DEFAULT_TABLE_PLAN | {
                "enabled": True, "enabled_since": "2026-12-01T12:00:00Z", "last_target": "2026-12-03",
            })
            self.assertEqual(result["runs"][dataset_id], {
                "last_target": "2026-12-03", "last_status": "partial", "last_finished_at": "2026-12-03T13:55:00Z",
            })

    def test_preserves_custom_time_for_disabled_plan_and_prioritizes_first_resolved_row(self):
        legacy = [
            {"category": "港股数据", "datasets": ["hk_daily"], "enabled": False, "time": "20:05"},
            {"category": "全局", "datasets": ["hk_daily", "hk_basic"], "enabled": True, "time": "21:30"},
        ]
        result = inherit_table_plans({"hk_daily", "hk_basic"}, legacy, {"港股数据": "21:30", "全局": "21:30"})
        self.assertEqual(result["plans"], {
            "hk_daily": DEFAULT_TABLE_PLAN | {"time": "20:05"},
            "hk_basic": DEFAULT_TABLE_PLAN | {"enabled": True},
        })
        self.assertEqual(result["runs"], {})

    def test_normalization_keeps_run_metadata_and_drops_obsolete_datasets(self):
        saved = {
            "plans": {
                "daily": {"enabled": True, "time": "25:00", "enabled_since": "2026-12-03T16:00:00"},
                "ths_member": {"enabled": False, "time": "22:00", "last_target": "tomorrow"},
                "obsolete": {"enabled": True},
            },
            "runs": {
                "daily": {"last_target": "20261203", "progress": {"partitions_done": 2}, "attempts": 2},
                "ths_member": {"last_target": "tomorrow"},
                "obsolete": {"last_status": "complete"},
            },
        }
        normalized = normalize_table_schedule({"daily", "ths_member"}, saved)
        self.assertEqual(normalized, {
            "plans": {
                "daily": DEFAULT_TABLE_PLAN | {"enabled": True, "enabled_since": "2026-12-03T16:00:00+08:00"},
                "ths_member": DEFAULT_TABLE_PLAN | {"time": "22:00"},
            },
            "runs": {
                "daily": {"last_target": "2026-12-03", "progress": {"partitions_done": 2}, "attempts": 2},
                "ths_member": {"last_target": None, "attempts": 0},
            },
        })
        normalized["runs"]["daily"]["progress"]["partitions_done"] = 3
        self.assertEqual(saved["runs"]["daily"]["progress"]["partitions_done"], 2)


if __name__ == "__main__":
    unittest.main()
