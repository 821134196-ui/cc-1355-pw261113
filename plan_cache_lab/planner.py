"""代价优化器 / 编译器。

编译一个缓存作用域（语句或参数段）的计划时：
1. 取统计给出的作用域代表性选择性（段区间均值 / 全语句域均值 / 当前参数值）；
2. 若该作用域已有足够执行反馈，用反馈的频次加权 EWMA 命中行数与统计做
   收缩融合（反馈样本越多，权重越高，上限 0.85）；
3. 用与物理模型同构的代价公式估算两种计划的加权 I/O 代价，选小者；
4. 记录选择理由，供报告与“为什么这个段选了这个计划”的审计。

注意：编译器只接收调用方传入的、属于该缓存键作用域的 FeedbackView，
因此区间策略在代码路径上就不可能读到其他段的反馈。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .cache import Plan
from .feedback import ScopeFeedback
from .model import (
    PLAN_FULL_SCAN, PLAN_INDEX_SCAN, estimate_reading,
)
from .stats import Statistics

MIN_FEEDBACK_SAMPLES = 6      # 少于该样本数时不做反馈主导的重编译
FEEDBACK_BLEND_CAP = 0.85     # 反馈在选择性估计中的最大权重


@dataclass
class CompileInput:
    stmt_id: str
    step: int
    stats: Statistics
    n_rows: int
    heap_pages: int
    scope_id: str
    segment_lo: Optional[int] = None   # 段作用域的区间；语句作用域为 None
    segment_hi: Optional[int] = None
    current_p: Optional[int] = None    # 冷编译时当前查询参数
    feedback: Optional[ScopeFeedback] = None
    data_epoch: int = 0


def _stats_selectivity(ci: CompileInput) -> tuple[float, str]:
    """统计先验选择性（估计每个参数值的命中行数）。"""
    if ci.segment_lo is not None and ci.segment_hi is not None:
        return ci.stats.scope_avg_count(ci.segment_lo, ci.segment_hi), \
            f"stats区间均值[{ci.segment_lo},{ci.segment_hi}]"
    if ci.current_p is not None:
        return ci.stats.estimate_count(ci.current_p), \
            f"stats点估计p={ci.current_p}"
    return ci.stats.domain_avg_count(), "stats全域均值"


def resolve_estimated_count(ci: CompileInput) -> tuple[float, float, str]:
    """返回 (最终估计行数, 反馈权重, 理由)。"""
    stats_c, stats_src = _stats_selectivity(ci)
    fb = ci.feedback
    if fb is None or fb.total_samples() < MIN_FEEDBACK_SAMPLES:
        return stats_c, 0.0, f"{stats_src}；反馈样本不足"
    fb_c = fb.weighted_count_estimate()
    w = min(FEEDBACK_BLEND_CAP, fb.total_samples() / 24.0)
    est = (1 - w) * stats_c + w * fb_c
    return est, w, (f"{stats_src}={stats_c:.0f} + 段内反馈EWMA={fb_c:.0f}"
                    f"（反馈权重{w:.2f}, n={fb.total_samples()}）")


def compile_plan(ci: CompileInput) -> Plan:
    est_count, fb_w, reason_base = resolve_estimated_count(ci)
    m_scan = estimate_reading(PLAN_FULL_SCAN, est_count, ci.n_rows,
                              ci.heap_pages)
    m_index = estimate_reading(PLAN_INDEX_SCAN, est_count, ci.n_rows,
                               ci.heap_pages)
    cost_scan = m_scan.io_cost
    cost_index = m_index.io_cost
    # 代价相等时偏好索引（对小结果集更稳，且避免全表扫描的大读量）
    if cost_scan < cost_index * 0.98:
        kind = PLAN_FULL_SCAN
        chosen = m_scan
        alternative = m_index
    else:
        kind = PLAN_INDEX_SCAN
        chosen = m_index
        alternative = m_scan
    reason = (f"{reason_base}；估算代价 "
              f"scan={cost_scan:.0f} index={cost_index:.0f} "
              f"-> {kind}")
    return Plan(
        kind=kind,
        estimated_cost=round(chosen.io_cost, 3),
        estimated_reads=float(chosen.raw_reads),
        estimated_rows=round(est_count, 2),
        reason=reason,
        compiled_step=ci.step,
        stats_version=ci.stats.version,
        data_epoch=ci.data_epoch,
        feedback_samples=ci.feedback.total_samples() if ci.feedback else 0,
        scope_id=ci.scope_id,
    )


def recommend_from_feedback(ci: CompileInput) -> Optional[str]:
    """反馈漂移顾问：用当前作用域反馈直接比较两计划代价，返回推荐计划。

    用于判断缓存条目是否需要 feedback 重编译；样本不足返回 None。
    """
    fb = ci.feedback
    if fb is None or fb.total_samples() < MIN_FEEDBACK_SAMPLES:
        return None
    est_count, _w, _r = resolve_estimated_count(ci)
    m_scan = estimate_reading(PLAN_FULL_SCAN, est_count, ci.n_rows,
                              ci.heap_pages)
    m_index = estimate_reading(PLAN_INDEX_SCAN, est_count, ci.n_rows,
                               ci.heap_pages)
    if m_scan.io_cost < m_index.io_cost * 0.98:
        return PLAN_FULL_SCAN
    return PLAN_INDEX_SCAN
