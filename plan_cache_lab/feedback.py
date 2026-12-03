"""执行反馈通道。

每次查询执行后，引擎把 ExecutionObservation 推入 FeedbackBus。反馈按
“作用域”(scope) 存放：
- statement 复用策略：所有参数的观测进入同一个 scope=("stmt", stmt_id)，
  语句级缓存只能看到这份混合反馈 —— 一个参数段的偏斜会污染整条语句的
  计划选择（本实验要复现的反模式）；
- 区间复用策略：观测进入 scope=("seg", segment_id)，每个参数段独立维护
  逐参数 EWMA 选择性与计划实测代价；编译某个段的缓存条目时只能读取
  该段自己的 ScopeFeedback —— 结构上保证段间反馈不串用。

自适应分裂时，旧段的逐参数反馈按参数归属迁移到两个子段，证据不丢失，
但子段从此各自独立累计。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ExecutionObservation:
    step: int
    stmt_id: str
    p: int
    segment_id: str                 # 策略实际使用的段（语句策略为 STMT_SCOPE）
    fixed_bucket: str
    data_epoch: int
    stats_version: int
    plan: str
    est_count: float
    actual_rows: int
    raw_reads: int
    io_cost: float
    rows_examined: int
    elapsed_ns: int
    cache_state: str                 # miss_compile / stale_served / hit_fresh
    phase: str = ""


@dataclass
class ParamFeedback:
    """单个参数值在某作用域内的反馈摘要（EWMA 跟踪数据渐变）。"""

    count_ewma: float = 0.0
    reads_ewma: float = 0.0
    cost_ewma: float = 0.0
    n: int = 0
    last_step: int = 0

    def update(self, obs: ExecutionObservation, alpha: float = 0.4) -> None:
        if self.n == 0:
            self.count_ewma = float(obs.actual_rows)
            self.reads_ewma = float(obs.raw_reads)
            self.cost_ewma = float(obs.io_cost)
        else:
            a = alpha
            self.count_ewma = (1 - a) * self.count_ewma + a * obs.actual_rows
            self.reads_ewma = (1 - a) * self.reads_ewma + a * obs.raw_reads
            self.cost_ewma = (1 - a) * self.cost_ewma + a * obs.io_cost
        self.n += 1
        self.last_step = obs.step


@dataclass
class ScopeFeedback:
    scope_id: str
    kind: str                        # "stmt" | "seg"
    stmt_id: str
    segment_id: Optional[str]
    observations: int = 0
    params: dict[int, ParamFeedback] = field(default_factory=dict)
    last_plan: Optional[str] = None
    last_step: int = -1

    def param_means(self) -> tuple[dict[int, float], dict[int, int]]:
        means = {p: pf.count_ewma for p, pf in self.params.items()}
        counts = {p: pf.n for p, pf in self.params.items()}
        return means, counts

    def weighted_count_estimate(self) -> float:
        """按查询频次（样本数）加权的典型命中行数 —— 编译该作用域计划用。"""
        total_n = sum(pf.n for pf in self.params.values())
        if total_n == 0:
            return 0.0
        return sum(pf.count_ewma * pf.n for pf in self.params.values()) / total_n

    def total_samples(self) -> int:
        return sum(pf.n for pf in self.params.values())

    def approx_bytes(self) -> int:
        # 粗略占用估算：每条 ParamFeedback 约 6 个机器字 + dict 开销
        return len(self.params) * 160 + 128


class FeedbackBus:
    """反馈总线：写入与读取都带 scope 键，提供段迁移与访问审计。"""

    STMT_SCOPE = "__statement__"

    def __init__(self) -> None:
        self._scopes: dict[str, ScopeFeedback] = {}
        self.log: list[ExecutionObservation] = []
        # 访问审计：记录每次 scope 读取，便于测试/报告证明隔离边界
        self.access_log: list[tuple[int, str, str]] = []  # (step, scope_id, purpose)

    # ---- 写入 -----------------------------------------------------------
    def record(self, obs: ExecutionObservation, scope_id: str,
               kind: str, segment_id: Optional[str]) -> ScopeFeedback:
        scope = self._scopes.get(scope_id)
        if scope is None:
            scope = ScopeFeedback(
                scope_id=scope_id, kind=kind,
                stmt_id=obs.stmt_id, segment_id=segment_id,
            )
            self._scopes[scope_id] = scope
        pf = scope.params.get(obs.p)
        if pf is None:
            pf = ParamFeedback()
            scope.params[obs.p] = pf
        pf.update(obs)
        scope.observations += 1
        scope.last_plan = obs.plan
        scope.last_step = obs.step
        self.log.append(obs)
        return scope

    # ---- 读取（唯一的反馈消费入口） --------------------------------------
    def view(self, scope_id: str, step: int = -1,
             purpose: str = "compile") -> Optional[ScopeFeedback]:
        self.access_log.append((step, scope_id, purpose))
        return self._scopes.get(scope_id)

    def require(self, scope_id: str, step: int = -1,
                purpose: str = "compile") -> ScopeFeedback:
        scope = self.view(scope_id, step, purpose)
        if scope is None:
            scope = ScopeFeedback(scope_id=scope_id, kind="unknown",
                                  stmt_id="?", segment_id=None)
            self._scopes[scope_id] = scope
        return scope

    def scope_ids(self) -> list[str]:
        return sorted(self._scopes)

    def scope(self, scope_id: str) -> Optional[ScopeFeedback]:
        return self._scopes.get(scope_id)

    # ---- 自适应分裂时的反馈迁移 ------------------------------------------
    def migrate_segment(self, old_sid: str, left_sid: str, right_sid: str,
                        boundary: int) -> tuple[ScopeFeedback, ScopeFeedback]:
        """把旧段 scope 中按参数归属的反馈拆分到两个子段 scope。"""
        old = self._scopes.pop(f"seg:{old_sid}", None)
        left = ScopeFeedback(f"seg:{left_sid}", "seg", old.stmt_id, left_sid)
        right = ScopeFeedback(f"seg:{right_sid}", "seg", old.stmt_id, right_sid)
        if old is not None:
            for p, pf in old.params.items():
                target = left if p < boundary else right
                target.params[p] = pf
                target.observations += pf.n
            left.observations = sum(pf.n for pf in left.params.values())
            right.observations = sum(pf.n for pf in right.params.values())
        self._scopes[f"seg:{left_sid}"] = left
        self._scopes[f"seg:{right_sid}"] = right
        return left, right

    # ---- 占用与快照 ------------------------------------------------------
    def approx_bytes(self) -> int:
        return sum(s.approx_bytes() for s in self._scopes.values())

    def snapshot(self) -> dict:
        return {
            sid: {
                "kind": s.kind,
                "segment_id": s.segment_id,
                "observations": s.observations,
                "params": {str(p): {"n": pf.n, "count_ewma": round(pf.count_ewma, 2)}
                           for p, pf in sorted(s.params.items())},
            }
            for sid, s in sorted(self._scopes.items())
        }
