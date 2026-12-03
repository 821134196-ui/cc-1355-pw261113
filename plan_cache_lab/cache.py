"""本地计划缓存。

两种键粒度（对照实验的核心变量）：
- key_mode="statement": 键只有 (stmt_id)，一条语句全局一个缓存计划，
  与参数属于哪个参数段无关 —— 按语句复用；
- key_mode="segment":    键为 (stmt_id, segment_id)，每个参数段一个
  缓存条目，段与段的计划与失效互不影响 —— 按区间复用。

条目状态：
- fresh:        计划针对当前 stats_version 与最新反馈编译；
- stale_stats:  ANALYZE 后统计版本前进，旧计划仍可服务但已入重编译队列；
- dirty_feedback: 反馈证据表明当前计划不再是该作用域最优，入队重编译。

调度器每个查询步按预算 recompiles_per_step 从队列取优先级最高的条目
渐进重编译；未轮到的条目继续服务旧计划（实验中可观测的过渡窗口）。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Optional

from .model import PLAN_FULL_SCAN


def deep_size(obj: Any, seen: Optional[set[int]] = None) -> int:
    """递归估算对象占用字节（仅用于缓存占用报告，非精确内存 profiler）。"""
    if seen is None:
        seen = set()
    oid = id(obj)
    if oid in seen:
        return 0
    seen.add(oid)
    if isinstance(obj, str):
        return sys.getsizeof(obj)
    if isinstance(obj, (int, float, bool)) or obj is None:
        return sys.getsizeof(obj)
    if isinstance(obj, (tuple, list, set, frozenset)):
        return sys.getsizeof(obj) + sum(deep_size(x, seen) for x in obj)
    if isinstance(obj, dict):
        return sys.getsizeof(obj) + sum(
            deep_size(k, seen) + deep_size(v, seen) for k, v in obj.items()
        )
    # dataclass / 普通对象：算 __dict__ 与 __slots__
    total = sys.getsizeof(obj)
    d = getattr(obj, "__dict__", None)
    if isinstance(d, dict):
        total += deep_size(d, seen)
    for cls in type(obj).__mro__:
        slots = getattr(cls, "__slots__", None)
        if slots:
            for name in slots:
                if hasattr(obj, name):
                    total += deep_size(getattr(obj, name), seen)
    return total


@dataclass
class Plan:
    kind: str
    estimated_cost: float
    estimated_reads: float
    estimated_rows: float
    reason: str
    compiled_step: int = 0
    stats_version: int = 0
    data_epoch: int = 0
    feedback_samples: int = 0
    scope_id: str = ""

    def signature(self) -> tuple:
        return (self.kind, round(self.estimated_cost, 3),
                round(self.estimated_rows, 2), self.stats_version,
                self.feedback_samples)


@dataclass
class CacheEntry:
    key: tuple
    scope_id: str
    segment_id: Optional[str]
    plan: Plan
    created_step: int
    last_used_step: int = 0
    hits: int = 0
    misses_served: int = 0
    compile_count: int = 1
    stats_recompiles: int = 0
    feedback_recompiles: int = 0
    state: str = "fresh"              # fresh | stale_stats | dirty_feedback
    enqueued_step: Optional[int] = None
    dirty_reason: str = ""
    size_bytes: int = 0

    def touch(self, step: int) -> None:
        self.hits += 1
        self.last_used_step = step


class PlanCache:
    def __init__(self, key_mode: str = "segment", max_entries: int = 64,
                 name: str = "cache"):
        if key_mode not in ("statement", "segment"):
            raise ValueError(key_mode)
        self.key_mode = key_mode
        self.max_entries = max_entries
        self.name = name
        self._entries: dict[tuple, CacheEntry] = {}
        self._lru: list[tuple] = []   # 最近使用在末尾
        # 重编译队列：key -> 优先级分数（每次 tick 重算/维护）
        self._queue: dict[tuple, float] = {}
        self.lru_evictions = 0
        self.split_discards = 0
        self.eviction_reasons: list[str] = []
        self.peak_entries = 0
        self.peak_bytes = 0
        self.total_lookups = 0
        self.total_hits_fresh = 0
        self.total_stale_served = 0
        self.total_misses = 0
        self.recompile_log: list[dict] = []
        self._step = 0

    # ---- 键 -------------------------------------------------------------
    def make_key(self, stmt_id: str, segment_id: Optional[str]) -> tuple:
        if self.key_mode == "statement":
            return ("stmt", stmt_id)
        return ("seg", stmt_id, segment_id)

    # ---- 查找 / 写入 -----------------------------------------------------
    def lookup(self, key: tuple, step: int) -> Optional[CacheEntry]:
        self.total_lookups += 1
        entry = self._entries.get(key)
        if entry is None:
            self.total_misses += 1
            return None
        entry.touch(step)
        self._move_lru(key)
        if entry.state == "fresh":
            self.total_hits_fresh += 1
        else:
            self.total_stale_served += 1
        return entry

    def put(self, key: tuple, scope_id: str, segment_id: Optional[str],
            plan: Plan, step: int, state: str = "fresh") -> CacheEntry:
        if key in self._entries:
            entry = self._entries[key]
            entry.plan = plan
            entry.state = state
            entry.last_used_step = step
            entry.size_bytes = self._entry_size(key, plan)
            return entry
        entry = CacheEntry(
            key=key, scope_id=scope_id, segment_id=segment_id, plan=plan,
            created_step=step, last_used_step=step, state=state,
            size_bytes=self._entry_size(key, plan),
        )
        self._entries[key] = entry
        self._lru.append(key)
        self._enforce_cap(step)
        self._update_peak()
        return entry

    def replace_plan(self, key: tuple, plan: Plan, step: int,
                     kind: str) -> CacheEntry:
        entry = self._entries[key]
        old_kind = entry.plan.kind
        entry.plan = plan
        entry.state = "fresh"
        entry.enqueued_step = None
        entry.dirty_reason = ""
        entry.compile_count += 1
        if kind == "stats":
            entry.stats_recompiles += 1
        elif kind == "feedback":
            entry.feedback_recompiles += 1
        entry.size_bytes = self._entry_size(key, plan)
        self._queue.pop(key, None)
        self.recompile_log.append({
            "step": step, "key": list(key), "segment": entry.segment_id,
            "old_plan": old_kind, "new_plan": plan.kind,
            "reason": kind, "compile_count": entry.compile_count,
        })
        self._update_peak()
        return entry

    def discard(self, key: tuple, reason: str = "split", step: int = 0) -> None:
        if key in self._entries:
            del self._entries[key]
            if key in self._lru:
                self._lru.remove(key)
            self._queue.pop(key, None)
            self.split_discards += 1
            self.eviction_reasons.append(f"{reason}@{step}")

    # ---- 失效 / 队列 -----------------------------------------------------
    def mark_stats_stale(self, stats_version: int, step: int) -> list[tuple]:
        """统计版本前进：所有条目标记 stale_stats 并入队。"""
        due = []
        for key, entry in self._entries.items():
            if entry.plan.stats_version < stats_version or entry.state == "fresh":
                entry.state = "stale_stats"
                entry.enqueued_step = step
                entry.dirty_reason = f"stats_version={stats_version}"
                self._queue[key] = self._priority(entry)
                due.append(key)
        return due

    def mark_feedback_dirty(self, key: tuple, reason: str, step: int,
                            priority: Optional[float] = None) -> bool:
        entry = self._entries.get(key)
        if entry is None or entry.state == "stale_stats":
            # 统计失效优先级更高，保持在 stats 队列状态
            return False
        entry.state = "dirty_feedback"
        entry.enqueued_step = step
        entry.dirty_reason = reason
        self._queue[key] = priority if priority is not None else self._priority(entry)
        return True

    def due_keys(self) -> list[tuple]:
        return list(self._queue.keys())

    def scheduler_tick(self, budget: int, step: int,
                       recompile_fn) -> list[dict]:
        """按预算渐进重编译；recompile_fn(key, entry) -> Plan。

        优先级：缓存命中次数（流量）降序，其次入队早的先做。
        """
        done: list[dict] = []
        if budget <= 0 or not self._queue:
            return done
        ordered = sorted(
            self._queue.keys(),
            key=lambda k: (-self._priority(self._entries[k]),
                           self._entries[k].enqueued_step or 0,
                           str(k)),
        )
        for key in ordered[:budget]:
            entry = self._entries.get(key)
            if entry is None:
                self._queue.pop(key, None)
                continue
            reason_kind = ("stats" if entry.state == "stale_stats"
                           else "feedback")
            plan = recompile_fn(key, entry, reason_kind)
            self.replace_plan(key, plan, step, reason_kind)
            done.append(self.recompile_log[-1])
        return done

    def _priority(self, entry: CacheEntry) -> float:
        # 流量越大优先级越高；stats 失效略加权
        base = float(entry.hits)
        if entry.state == "stale_stats":
            base += 1000.0
        return base

    # ---- 占用 -----------------------------------------------------------
    def _entry_size(self, key: tuple, plan: Plan) -> int:
        return deep_size(key) + deep_size(plan) + 96  # 条目骨架开销

    def _enforce_cap(self, step: int) -> None:
        while len(self._entries) > self.max_entries and self._lru:
            victim = self._lru.pop(0)
            if victim in self._entries:
                del self._entries[victim]
                self._queue.pop(victim, None)
                self.lru_evictions += 1
                self.eviction_reasons.append(f"lru_cap@{step}")

    def _move_lru(self, key: tuple) -> None:
        if key in self._lru:
            self._lru.remove(key)
        self._lru.append(key)

    def _update_peak(self) -> None:
        self.peak_entries = max(self.peak_entries, len(self._entries))
        self.peak_bytes = max(self.peak_bytes, self.resident_bytes())

    def resident_entries(self) -> int:
        return len(self._entries)

    def resident_bytes(self) -> int:
        return sum(e.size_bytes for e in self._entries.values())

    def occupancy_snapshot(self) -> dict:
        return {
            "entries": len(self._entries),
            "bytes": self.resident_bytes(),
            "peak_entries": self.peak_entries,
            "peak_bytes": self.peak_bytes,
            "lru_evictions": self.lru_evictions,
            "split_discards": self.split_discards,
            "key_mode": self.key_mode,
        }

    def entries_view(self) -> list[dict]:
        return [
            {
                "key": list(e.key),
                "segment": e.segment_id,
                "plan": e.plan.kind,
                "state": e.state,
                "hits": e.hits,
                "compile_count": e.compile_count,
                "stats_recompiles": e.stats_recompiles,
                "feedback_recompiles": e.feedback_recompiles,
                "bytes": e.size_bytes,
                "stats_version": e.plan.stats_version,
                "feedback_samples": e.plan.feedback_samples,
                "reason": e.plan.reason,
            }
            for e in sorted(self._entries.values(),
                            key=lambda e: str(e.key))
        ]
