"""查询引擎：把缓存、分段、反馈总线、优化器与物理执行串成一条通道。

每次 execute 的固定流程：
  1. 按策略解析缓存键（语句键 / 段键）与反馈作用域；
  2. 调度器先按预算渐进重编译到期条目；
  3. 缓存查找：未命中则用当前统计+作用域反馈当场编译；
     命中但 stale/dirty 则继续服务旧计划（渐进窗口可观测）；
  4. 在当前 World 的页式表上执行计划，精确计量读量；
  5. 执行观测写入 FeedbackBus（作用域隔离）；
  6. 自适应段检查分裂；反馈漂移顾问把条目置 dirty，等待调度重编译。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .cache import PlanCache
from .feedback import ExecutionObservation, FeedbackBus
from .model import (
    PLAN_FULL_SCAN, PLAN_INDEX_SCAN, estimate_reading,
)
from .planner import CompileInput, compile_plan, recommend_from_feedback
from .segments import Segmenter

STMT_ID = "q_events_by_k"
SQL_TEXT = "SELECT id, k FROM events WHERE k = :p"
FEEDBACK_RECOMPILE_COOLDOWN = 3   # 同一缓存条目两次反馈重编译的最小查询步间隔


@dataclass
class EngineTrace:
    policy: str
    step: int
    phase: str
    p: int
    segment_id: str
    fixed_bucket: str
    scope_id: str
    cache_state: str
    chosen_plan: str
    est_count: float
    est_cost: float
    actual_rows: int
    raw_reads: int
    io_cost: float
    rows_examined: int
    elapsed_ns: int
    correct: Optional[bool] = None
    reference_ids: list[int] = field(default_factory=list)
    entries_resident: int = 0
    cache_bytes: int = 0
    recompiles_total: int = 0
    splits_total: int = 0
    stats_version: int = 0
    data_epoch: int = 0
    compile_reason: str = ""


class QueryEngine:
    def __init__(self, policy_name: str, world: Any,
                 key_mode: str = "segment", adaptive: bool = False,
                 recompile_budget: int = 2, max_cache_entries: int = 64,
                 k_min: int = 0, k_max: int = 255,
                 initial_width: int = 16, split_min_params: int = 3):
        self.policy = policy_name
        self.world = world
        self.key_mode = key_mode
        self.adaptive = adaptive and key_mode == "segment"
        self.recompile_budget = recompile_budget
        self.k_min = k_min
        self.k_max = k_max
        self.initial_width = initial_width

        self.cache = PlanCache(key_mode=key_mode, max_entries=max_cache_entries,
                               name=policy_name)
        self.bus = FeedbackBus()
        if key_mode == "segment":
            self.segmenter = Segmenter(
                k_min=k_min, k_max=k_max, initial_width=initial_width,
                adaptive=self.adaptive, split_min_params=split_min_params,
            )
        else:
            # 仅用于生成跨策略公共标签 fixed_bucket
            self.segmenter = Segmenter(
                k_min=k_min, k_max=k_max, initial_width=initial_width,
                adaptive=False,
            )
        self._last_recompile_step: dict[tuple, int] = {}
        self.split_count = 0
        self.drift_marks = 0

    # ---- 作用域解析 -----------------------------------------------------
    def _resolve_scope(self, p: int) -> tuple[Optional[Any], str, str]:
        """返回 (segment_or_None, segment_id_for_obs, scope_id)。"""
        if self.key_mode == "statement":
            return None, FeedbackBus.STMT_SCOPE, f"stmt:{STMT_ID}"
        seg = self.segmenter.resolve(p)
        return seg, seg.sid, f"seg:{seg.sid}"

    def _segment_bounds_for_key(self, segment_id: Optional[str]):
        if segment_id is None or self.key_mode == "statement":
            return None, None
        seg = self.segmenter.segments.get(segment_id)
        if seg is None:
            return None, None
        return seg.lo, seg.hi

    # ---- 重编译回调（调度器调用） ---------------------------------------
    def _build_compile_input(self, key: tuple, entry, step: int) -> CompileInput:
        segment_id = entry.segment_id
        lo, hi = self._segment_bounds_for_key(segment_id)
        scope_id = entry.scope_id
        fb = self.bus.view(scope_id, step=step, purpose="recompile")
        return CompileInput(
            stmt_id=STMT_ID,
            step=step,
            stats=self.world.stats,
            n_rows=len(self.world.table.rows),
            heap_pages=self.world.table.heap_page_count,
            scope_id=scope_id,
            segment_lo=lo,
            segment_hi=hi,
            current_p=None,
            feedback=fb,
            data_epoch=self.world.data_epoch,
        )

    def _recompile(self, key: tuple, entry, reason_kind: str):
        ci = self._build_compile_input(key, entry, step=entry.last_used_step)
        plan = compile_plan(ci)
        self._last_recompile_step[key] = ci.step
        return plan

    def scheduler_tick(self, step: int) -> list[dict]:
        return self.cache.scheduler_tick(
            budget=self.recompile_budget, step=step,
            recompile_fn=self._recompile,
        )

    def _param_preferences(self, fb_view, table) -> dict[int, str]:
        """用逐参数学到的选择性 + 代价公式，推断各参数的最优计划。

        这是分裂边界的证据：反馈只提供真实命中行数，计划偏好由与执行
        计量同构的代价模型推导，不依赖任何“替代计划实际执行”。
        """
        h_pages = table.heap_page_count
        n_rows = len(table.rows)
        prefs: dict[int, str] = {}
        for p, pf in fb_view.params.items():
            m_scan = estimate_reading(PLAN_FULL_SCAN, pf.count_ewma,
                                      n_rows, h_pages)
            m_index = estimate_reading(PLAN_INDEX_SCAN, pf.count_ewma,
                                       n_rows, h_pages)
            prefs[p] = (PLAN_FULL_SCAN
                        if m_scan.raw_reads <= m_index.raw_reads
                        else PLAN_INDEX_SCAN)
        return prefs

    def on_stats_change(self, stats_version: int, step: int) -> list[tuple]:
        return self.cache.mark_stats_stale(stats_version, step)

    # ---- 主执行入口 -----------------------------------------------------
    def execute(self, p: int, phase: str, step: int) -> EngineTrace:
        table = self.world.table
        stats = self.world.stats
        seg, segment_id, scope_id = self._resolve_scope(p)
        fixed_bucket = self.segmenter.fixed_bucket_id(p)
        key = self.cache.make_key(STMT_ID, segment_id
                                  if self.key_mode == "segment" else None)

        entry = self.cache.lookup(key, step)
        if entry is None:
            # 冷/新段：未命中，当场编译
            fb = self.bus.require(scope_id, step=step, purpose="cold_compile")
            lo = seg.lo if seg is not None else None
            hi = seg.hi if seg is not None else None
            ci = CompileInput(
                stmt_id=STMT_ID, step=step, stats=stats,
                n_rows=len(table.rows), heap_pages=table.heap_page_count,
                scope_id=scope_id, segment_lo=lo, segment_hi=hi,
                current_p=p, feedback=fb, data_epoch=self.world.data_epoch,
            )
            plan = compile_plan(ci)
            entry = self.cache.put(key, scope_id,
                                    segment_id if self.key_mode == "segment" else None,
                                    plan, step)
            cache_state = "miss_compile"
        else:
            plan = entry.plan
            cache_state = ("hit_fresh" if entry.state == "fresh"
                           else "stale_served")

        # ---- 执行（真实走计划，精确计量） ----
        outcome = table.execute(plan.kind, p)
        reference_ids = table.index.lookup_ids(table.rows, p)
        correct = outcome.ids == reference_ids

        obs = ExecutionObservation(
            step=step, stmt_id=STMT_ID, p=p, segment_id=segment_id,
            fixed_bucket=fixed_bucket, data_epoch=self.world.data_epoch,
            stats_version=stats.version, plan=plan.kind,
            est_count=plan.estimated_rows, actual_rows=len(outcome.ids),
            raw_reads=outcome.raw_reads, io_cost=outcome.io_cost,
            rows_examined=outcome.rows_examined, elapsed_ns=outcome.elapsed_ns,
            cache_state=cache_state, phase=phase,
        )
        self.bus.record(
            obs, scope_id=scope_id,
            kind="stmt" if self.key_mode == "statement" else "seg",
            segment_id=(segment_id if self.key_mode == "segment" else None),
        )

        # ---- 自适应分裂（仅 range-adaptive） ----
        if self.adaptive and seg is not None:
            fb_view = self.bus.scope(scope_id)
            if fb_view is not None:
                means, ns = fb_view.param_means()
                preferences = self._param_preferences(fb_view, table)
                boundary = self.segmenter.suggest_split(
                    seg, means, ns, preferences=preferences)
                if boundary is not None:
                    left, right = self.segmenter.split(seg.sid, boundary, step)
                    self.bus.migrate_segment(seg.sid, left.sid, right.sid,
                                              boundary)
                    old_key = self.cache.make_key(
                        STMT_ID, seg.sid)
                    self.cache.discard(old_key, reason="segment_split",
                                      step=step)
                    self.split_count += 1

        # ---- 反馈漂移顾问：置 dirty，由调度器渐进重编译 ----
        if entry.key in self.cache._entries and entry.state == "fresh":
            fb_view = self.bus.view(scope_id, step=step,
                                    purpose="drift_advisor")
            ci = CompileInput(
                stmt_id=STMT_ID, step=step, stats=stats,
                n_rows=len(table.rows), heap_pages=table.heap_page_count,
                scope_id=scope_id,
                segment_lo=(seg.lo if seg is not None else None),
                segment_hi=(seg.hi if seg is not None else None),
                current_p=p, feedback=fb_view,
                data_epoch=self.world.data_epoch,
            )
            rec = recommend_from_feedback(ci)
            last_rc = self._last_recompile_step.get(entry.key, -10**9)
            if (rec is not None and rec != entry.plan.kind
                    and step - last_rc >= FEEDBACK_RECOMPILE_COOLDOWN):
                if self.cache.mark_feedback_dirty(
                        entry.key,
                        reason=f"feedback prefers {rec} (observed "
                               f"n={fb_view.total_samples()})",
                        step=step):
                    self.drift_marks += 1

        occ = self.cache.occupancy_snapshot()
        return EngineTrace(
            policy=self.policy, step=step, phase=phase, p=p,
            segment_id=segment_id, fixed_bucket=fixed_bucket,
            scope_id=scope_id, cache_state=cache_state,
            chosen_plan=plan.kind, est_count=plan.estimated_rows,
            est_cost=plan.estimated_cost, actual_rows=len(outcome.ids),
            raw_reads=outcome.raw_reads, io_cost=outcome.io_cost,
            rows_examined=outcome.rows_examined,
            elapsed_ns=outcome.elapsed_ns, correct=correct,
            reference_ids=reference_ids,
            entries_resident=occ["entries"], cache_bytes=occ["bytes"],
            recompiles_total=len(self.cache.recompile_log),
            splits_total=self.split_count,
            stats_version=stats.version, data_epoch=self.world.data_epoch,
            compile_reason=plan.reason,
        )
