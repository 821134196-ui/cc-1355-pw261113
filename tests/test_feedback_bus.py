"""反馈总线的作用域隔离、访问审计与分裂迁移测试。"""

import unittest

from plan_cache_lab.feedback import FeedbackBus, ExecutionObservation, ScopeFeedback
from plan_cache_lab.experiment import _check_scope_isolation
from plan_cache_lab.contamination import run_contamination_demo


def _obs(step, p, rows, scope_segment="seg-00"):
    return ExecutionObservation(
        step=step, stmt_id="q_events_by_k", p=p, segment_id=scope_segment,
        fixed_bucket=f"seg-{p // 16:02d}", data_epoch=0, stats_version=1,
        plan="index_scan", est_count=float(rows), actual_rows=rows,
        raw_reads=7, io_cost=7.0, rows_examined=rows, elapsed_ns=1,
        cache_state="hit_fresh", phase="test")


class TestFeedbackBusScope(unittest.TestCase):
    def test_scopes_are_independent(self):
        bus = FeedbackBus()
        bus.record(_obs(0, 0, 1200), scope_id="seg:seg-00-L",
                   kind="seg", segment_id="seg-00-L")
        bus.record(_obs(1, 15, 3), scope_id="seg:seg-00-R",
                   kind="seg", segment_id="seg-00-R")
        left = bus.view("seg:seg-00-L", step=1, purpose="compile")
        right = bus.view("seg:seg-00-R", step=1, purpose="compile")
        self.assertEqual(set(left.params), {0})
        self.assertEqual(set(right.params), {15})
        # 每个 scope 只能看到自己的加权估计
        self.assertEqual(left.weighted_count_estimate(), 1200.0)
        self.assertEqual(right.weighted_count_estimate(), 3.0)
        # 访问审计记录 (step, scope, purpose)
        self.assertIn((1, "seg:seg-00-L", "compile"), bus.access_log)
        self.assertIn((1, "seg:seg-00-R", "compile"), bus.access_log)

    def test_statement_scope_mixes_all_params_by_design(self):
        bus = FeedbackBus()
        bus.record(_obs(0, 0, 1200, "__statement__"),
                   scope_id="stmt:q_events_by_k", kind="stmt", segment_id=None)
        bus.record(_obs(1, 15, 3, "__statement__"),
                   scope_id="stmt:q_events_by_k", kind="stmt", segment_id=None)
        view = bus.view("stmt:q_events_by_k")
        # 频次加权：p=0 只有 1 次但 EWMA=1200，p=15 同理；这里各 n=1
        self.assertEqual(view.total_samples(), 2)
        self.assertAlmostEqual(view.weighted_count_estimate(), 601.5)
        self.assertEqual(bus.scope_ids(), ["stmt:q_events_by_k"])

    def test_migrate_segment_splits_param_feedback_by_boundary(self):
        bus = FeedbackBus()
        for i in range(10):
            bus.record(_obs(i, 15, 3), scope_id="seg:seg-00",
                       kind="seg", segment_id="seg-00")
        for i in range(14):
            bus.record(_obs(10 + i, 0, 1200), scope_id="seg:seg-00",
                       kind="seg", segment_id="seg-00")
        old = bus.scope("seg:seg-00")
        self.assertEqual(old.total_samples(), 24)
        pf0_before = old.params[0]
        pf15_before = old.params[15]

        left, right = bus.migrate_segment(
            "seg-00", "seg-00-L", "seg-00-R", boundary=8)

        # 旧 scope 已移除，两个子 scope 按 p < 8 / p >= 8 瓜分
        self.assertIsNone(bus.scope("seg:seg-00"))
        self.assertEqual(set(left.params), {0})
        self.assertEqual(set(right.params), {15})
        # ParamFeedback 对象原样迁移（EWMA 历史不丢失）
        self.assertIs(left.params[0], pf0_before)
        self.assertIs(right.params[15], pf15_before)
        self.assertEqual(left.total_samples(), 14)
        self.assertEqual(right.total_samples(), 10)
        self.assertEqual(left.weighted_count_estimate(), 1200.0)
        self.assertEqual(right.weighted_count_estimate(), 3.0)
        self.assertEqual(bus.scope_ids(),
                         ["seg:seg-00-L", "seg:seg-00-R"])

    def test_engine_scope_audit_zero_violations_on_contamination(self):
        demo = run_contamination_demo()
        for name in ("statement", "range-fixed", "range-adaptive"):
            eng = demo["results"][name]["engine"]
            violations = _check_scope_isolation(eng)
            self.assertEqual(violations, 0, msg=f"{name} scope violations")
            # 审计日志中出现的 scope 前缀必须与键模式一致
            prefix = "stmt:" if eng.key_mode == "statement" else "seg:"
            bad = [sid for _s, sid, _p in eng.bus.access_log
                   if not sid.startswith(prefix)]
            self.assertEqual(bad, [], msg=f"{name}: {bad[:5]}")
            if eng.key_mode == "statement":
                self.assertEqual(eng.bus.scope_ids(),
                                 ["stmt:q_events_by_k"])
            else:
                self.assertTrue(all(s.startswith("seg:")
                                    for s in eng.bus.scope_ids()))


if __name__ == "__main__":
    unittest.main()
