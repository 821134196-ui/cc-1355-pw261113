"""端到端 smoke 规模回放测试（含真实 SQLite 语义交叉核对）。

锁定已人工审计的确定性结果（seed=26111355）：
- 四策略读量排序与精确总量；
- 3 次自适应分裂的步骤/边界谱系；
- 渐进重编译窗口的 stale_served 与那 11 页 smoke 残余超额；
- sweep 22 个参数中 adaptive 仅 p=1 残留（crossover 邻界）；
- 全部记录结果正确、SQLite 参照一致、作用域审计零越界；
- 同种子二次回放读量完全一致（确定性）。
"""

import unittest

from plan_cache_lab.experiment import run_experiment
from plan_cache_lab.report import assertions_ok
from plan_cache_lab.sqlite_check import crosscheck_table
from plan_cache_lab.contamination import build_contamination_world


class TestSmokeEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_experiment(scale="smoke", seed=26111355,
                                   do_sqlite=True)
        cls.pols = cls.result["policies"]
        cls.records = cls.result["records"]

    def test_assertions_all_pass(self):
        self.assertTrue(assertions_ok(self.result, do_sqlite=True))
        a = self.result["assertions"]
        self.assertTrue(a["all_query_results_match_reference"])
        self.assertTrue(a["sqlite_crosscheck_ok"])
        self.assertEqual(a["statement_mismatches"], 0)
        self.assertEqual(a["range_adaptive_mismatches"], 0)
        self.assertTrue(a["range_adaptive_reads_lt_statement"])
        self.assertTrue(a["range_fixed_reads_lt_statement"])
        self.assertTrue(a["range_adaptive_split_happened"])
        self.assertTrue(a["progressive_window_has_stale_served"])
        self.assertTrue(a["full_recompile_has_no_stale_served"])

    def test_locked_read_totals_and_ordering(self):
        rt = self.result["assertions"]["read_totals"]
        self.assertEqual(rt, {
            "statement": 17144,
            "range-fixed": 12591,
            "range-adaptive": 10702,
            "range-adaptive-full": 10702,
            "oracle": 10511,
        })
        self.assertLess(rt["oracle"], rt["range-adaptive"])
        self.assertEqual(rt["range-adaptive"], rt["range-adaptive-full"])
        self.assertLess(rt["range-adaptive"], rt["range-fixed"])
        self.assertLess(rt["range-fixed"], rt["statement"])
        # 每条记录的超额非负（oracle 是逐参数精确下界）
        self.assertTrue(all(r["excess_raw"] >= 0 for r in self.records))

    def test_all_results_correct_and_sqlite_crosscheck(self):
        self.assertTrue(self.result["all_results_correct"])
        self.assertTrue(all(r["correct"] for r in self.records))
        sc = self.result["sqlite_check"]
        self.assertIsNotNone(sc)
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["mismatches"], [])
        self.assertGreaterEqual(sc["checked_params"], 30)
        self.assertIn("sqlite_version", sc)

    def test_small_sqlite_crosscheck_direct(self):
        world = build_contamination_world()
        report = crosscheck_table(world.table, [0, 15, 1, 7, 8, 99])
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked_params"], 6)
        self.assertEqual(report["mismatches"], [])

    def test_split_lineage_and_leaf_count(self):
        ra = self.pols["range-adaptive"]
        self.assertEqual(ra["split_count"], 3)
        self.assertEqual(
            [(e["step"], e["parent"], e["boundary"])
             for e in ra["split_events"]],
            [(24, "seg-00", 1),
             (75, "seg-00-R", 4),
             (97, "seg-00-R-L", 2)])
        leaf_bounds = sorted((s["lo"], s["hi"]) for s in ra["leaf_segments"])
        self.assertIn((0, 0), leaf_bounds)
        self.assertIn((1, 1), leaf_bounds)
        self.assertIn((2, 3), leaf_bounds)
        self.assertIn((4, 15), leaf_bounds)
        self.assertEqual(len(ra["leaf_segments"]), 19)
        # seg-14=[224,239] 在 smoke 查询流中从未被访问 -> 18 个缓存条目
        self.assertEqual(ra["cache"]["entries"], 18)
        self.assertGreaterEqual(ra["cache"]["peak_entries"], 18)

    def test_stale_window_facts(self):
        ra = self.pols["range-adaptive"]
        raf = self.pols["range-adaptive-full"]
        self.assertEqual(ra["phases"]["refresh"]["cache_stale_served"], 4)
        self.assertEqual(raf["phases"]["refresh"]["cache_stale_served"], 0)
        st = self.pols["statement"]
        self.assertEqual(st["phases"]["refresh"]["cache_stale_served"], 0)
        # 4 次 stale_served 的 qidx 与超额
        stale_rows = [r for r in self.records
                      if r["policy"] == "range-adaptive"
                      and r["phase"] == "refresh"
                      and r["cache_state"] == "stale_served"]
        self.assertEqual([r["qidx"] for r in stale_rows],
                         [144, 145, 146, 147])
        self.assertEqual([r["excess_raw"] for r in stale_rows],
                         [0, 11, 0, 0])
        self.assertEqual(sum(r["excess_raw"] for r in stale_rows), 11)
        # 渐进变体 refresh 总超额 22（另有 q183 p=1 命中 step-153 旧索引 11）
        self.assertEqual(ra["phases"]["refresh"]["excess_raw"], 22)
        self.assertEqual(raf["phases"]["refresh"]["excess_raw"], 22)

    def test_sweep_param_level_isolation_result(self):
        ra = self.pols["range-adaptive"]
        sweep = ra["sweep_breakdown"]
        self.assertEqual(len(sweep), 22)
        bad = [x for x in sweep
               if abs(x["avg_chosen_reads"] - x["avg_oracle_reads"]) >= 0.01]
        self.assertEqual([x["p"] for x in bad], [1])
        p1 = next(x for x in sweep if x["p"] == 1)
        self.assertEqual(p1["avg_chosen_reads"], 176.0)
        self.assertEqual(p1["avg_oracle_reads"], 165.0)
        self.assertEqual(p1["plan_shares"]["index_scan"], 1.0)
        self.assertEqual(ra["phases"]["sweep"]["excess_raw"], 22)
        # 语句策略 sweep 全部 44 次 scan，22 个参数中仅 p=0,1 等于 oracle
        st_sweep = self.pols["statement"]["sweep_breakdown"]
        st_ok = [x["p"] for x in st_sweep
                 if abs(x["avg_chosen_reads"] - x["avg_oracle_reads"]) < 0.01]
        self.assertEqual(st_ok, [0, 1])
        self.assertEqual(
            self.pols["statement"]["phases"]["sweep"]["full_scan_chosen"], 44)

    def test_scope_audit_zero_for_all_policies(self):
        for name, pol in self.pols.items():
            self.assertEqual(pol["scope_access_violations"], 0, msg=name)
            self.assertGreaterEqual(pol["feedback_scopes"], 1)

    def test_deterministic_replay_without_sqlite(self):
        second = run_experiment(scale="smoke", seed=26111355,
                                do_sqlite=False)
        rt1 = self.result["assertions"]["read_totals"]
        rt2 = second["assertions"]["read_totals"]
        self.assertEqual(rt1, rt2)
        # 逐记录的计划与读量完全可复现
        for r1, r2 in zip(self.records, second["records"]):
            self.assertEqual((r1["policy"], r1["qidx"], r1["p"]),
                             (r2["policy"], r2["qidx"], r2["p"]))
            self.assertEqual(r1["chosen_plan"], r2["chosen_plan"])
            self.assertEqual(r1["chosen_raw_reads"], r2["chosen_raw_reads"])


if __name__ == "__main__":
    unittest.main()
