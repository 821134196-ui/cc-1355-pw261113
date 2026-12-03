"""统计版本与代价编译器测试。

重点：
- 陈旧粗桶统计对窄参数段给出“桶均值”，无法表达段内 skew；
- 反馈融合权重随样本数增长、上限 0.85，样本不足时只信统计；
- 0.98 迟滞带：scan 只是微弱更便宜时仍选 index（crossover 邻界行为）；
- 污染夹具 step-12 的反馈融合恰好把语句作用域从 index 翻成 scan。
"""

import unittest

from plan_cache_lab.model import PLAN_FULL_SCAN, PLAN_INDEX_SCAN, Table
from plan_cache_lab.stats import Statistics, HistBucket, analyze_table
from plan_cache_lab.feedback import ScopeFeedback, ParamFeedback
from plan_cache_lab.planner import (
    CompileInput, compile_plan, recommend_from_feedback,
    resolve_estimated_count, MIN_FEEDBACK_SAMPLES, FEEDBACK_BLEND_CAP,
)
from plan_cache_lab.contamination import build_contamination_world


def _stale_domain_stats(version=1):
    # 污染夹具的陈旧统计：k∈[0,99] 整域一个均匀桶，2000 行 -> 20 行/键
    return Statistics(
        version=version, n_rows=2000, k_min=0, k_max=99,
        buckets=[HistBucket(lo=0, hi=99, row_count=2000, distinct=100)],
        label="stale-uniform",
    )


def _mixed_feedback_at_step12():
    """复现污染序列 step-12 调度 tick 时语句作用域的反馈状态：
    p=15 已有 10 次恒定 3 行观测；p=0 已有 2 次恒定 1200 行观测。"""
    fb = ScopeFeedback(scope_id="stmt:q_events_by_k", kind="stmt",
                       stmt_id="q_events_by_k", segment_id=None)
    pf15 = ParamFeedback(count_ewma=3.0, reads_ewma=7.0, cost_ewma=7.0, n=10)
    pf0 = ParamFeedback(count_ewma=1200.0, reads_ewma=45.0, cost_ewma=45.0, n=2)
    fb.params = {15: pf15, 0: pf0}
    fb.observations = 12
    return fb


class TestStatistics(unittest.TestCase):
    def test_bucket_avg_and_scope_avg(self):
        s = _stale_domain_stats()
        self.assertAlmostEqual(s.estimate_count(0), 20.0)
        self.assertAlmostEqual(s.estimate_count(15), 20.0)
        # 窄段 [0,0] 与 [1,1] 在 width-16 粗桶下都拿到同一个桶均值
        self.assertAlmostEqual(s.scope_avg_count(0, 0), 20.0)
        self.assertAlmostEqual(s.scope_avg_count(1, 1), 20.0)
        self.assertAlmostEqual(s.domain_avg_count(), 20.0)

    def test_analyze_table_builds_width_buckets_and_counts(self):
        rows = [(i + 1, i % 256) for i in range(4000)]  # 每键约 15-16 行
        table = Table(rows)
        stats = analyze_table(table, 0, 255, bucket_width=16, version=1)
        self.assertEqual(len(stats.buckets), 16)
        self.assertEqual(stats.buckets[0].lo, 0)
        self.assertEqual(stats.buckets[0].hi, 15)
        self.assertEqual(stats.buckets[-1].lo, 240)
        self.assertEqual(stats.buckets[-1].hi, 255)
        self.assertEqual(stats.version, 1)
        self.assertAlmostEqual(stats.buckets[0].avg_rows_per_key(),
                               stats.buckets[0].row_count / 16)
        # 全部桶行数之和 == 表行数
        self.assertEqual(sum(b.row_count for b in stats.buckets), 4000)


class TestPlannerBlendAndHysteresis(unittest.TestCase):
    def _ci(self, stats, feedback=None, lo=None, hi=None, current_p=None):
        return CompileInput(
            stmt_id="q_events_by_k", step=12, stats=stats,
            n_rows=2000, heap_pages=32, scope_id="stmt:q_events_by_k",
            segment_lo=lo, segment_hi=hi, current_p=current_p,
            feedback=feedback,
        )

    def test_low_samples_ignores_feedback(self):
        fb = ScopeFeedback("seg:x", "seg", "q", "x")
        fb.params[0] = ParamFeedback(count_ewma=1200.0, n=3)
        ci = self._ci(_stale_domain_stats(), feedback=fb)
        plan = compile_plan(ci)
        self.assertIn("反馈样本不足", plan.reason)
        # 统计估计 c=20：index 估算 ~19 页 < scan 32 -> index
        self.assertEqual(plan.kind, PLAN_INDEX_SCAN)
        self.assertEqual(plan.feedback_samples, 3)

    def test_step12_statement_flip_matches_contamination_audit(self):
        fb = _mixed_feedback_at_step12()
        ci = self._ci(_stale_domain_stats(), feedback=fb)
        plan = compile_plan(ci)
        self.assertIn("反馈权重0.50", plan.reason)
        self.assertIn("n=12", plan.reason)
        self.assertEqual(plan.kind, PLAN_FULL_SCAN)
        self.assertIn("-> full_scan", plan.reason)
        # 漂移顾问给出同一推荐
        self.assertEqual(recommend_from_feedback(ci), PLAN_FULL_SCAN)
        # 融合估计 = 0.5*20 + 0.5*202.5 = 111.25
        self.assertAlmostEqual(plan.estimated_rows, 111.25, places=1)

    def test_blend_weight_caps_at_085(self):
        fb = ScopeFeedback("stmt:q_events_by_k", "stmt", "q_events_by_k", None)
        for p in range(30):
            fb.params[p] = ParamFeedback(count_ewma=100.0, n=20)
        fb.observations = 600
        ci = CompileInput(
            stmt_id="q_events_by_k", step=999, stats=_stale_domain_stats(),
            n_rows=2000, heap_pages=32, scope_id="stmt:q_events_by_k",
            feedback=fb)
        _est, w, reason = resolve_estimated_count(ci)
        self.assertEqual(w, FEEDBACK_BLEND_CAP)
        self.assertIn("反馈权重0.85", reason)

    def test_hysteresis_prefers_index_on_near_tie(self):
        # H=100、估计 c=300：精确同构估算 scan=100，index≈101
        # （scan 名义便宜 1 页，但未越过 2% 迟滞带）-> 仍选 index。
        stats = Statistics(
            version=2, n_rows=76800, k_min=0, k_max=255,
            buckets=[HistBucket(0, 255, row_count=76800, distinct=256)])
        ci = CompileInput(
            stmt_id="q_events_by_k", step=183, stats=stats,
            n_rows=6400, heap_pages=100, scope_id="seg:seg-00",
            segment_lo=0, segment_hi=255, feedback=None)
        plan = compile_plan(ci)
        self.assertEqual(plan.kind, PLAN_INDEX_SCAN)
        self.assertIn("-> index_scan", plan.reason)
        # 对照：c=400 时 index≈105，scan=100 便宜超过 2% -> scan
        stats2 = Statistics(
            version=2, n_rows=102400, k_min=0, k_max=255,
            buckets=[HistBucket(0, 255, row_count=102400, distinct=256)])
        ci2 = CompileInput(
            stmt_id="q_events_by_k", step=184, stats=stats2,
            n_rows=6400, heap_pages=100, scope_id="seg:seg-00",
            segment_lo=0, segment_hi=255, feedback=None)
        self.assertEqual(compile_plan(ci2).kind, PLAN_FULL_SCAN)

    def test_contamination_world_planner_cold_start_picks_index(self):
        # 污染世界冷编译（陈旧均匀统计、无反馈）：两个参数段冷启动都应选 index，
        # 与 demo 中 sparse-first 10 次全部 index 一致。
        world = build_contamination_world()
        ci = CompileInput(
            stmt_id="q_events_by_k", step=0, stats=world.stats,
            n_rows=len(world.table.rows),
            heap_pages=world.table.heap_page_count,
            scope_id="seg:seg-00", segment_lo=0, segment_hi=15,
            current_p=15, feedback=None)
        plan = compile_plan(ci)
        self.assertEqual(plan.kind, PLAN_INDEX_SCAN)
        self.assertLess(plan.estimated_cost, 32)


if __name__ == "__main__":
    unittest.main()
