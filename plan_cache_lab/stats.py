"""统计信息：等宽直方图 + 版本号。

关键实验条件“统计未更新”由版本机制表达：
- World 在初始装载后 ANALYZE 一次，得到 stats_version=1 的统计；
- 偏斜数据以追加批次逐步加入，但不 ANALYZE，统计对象保持旧版本，
  优化器仍按初始均匀分布估计每个参数的命中行数；
- 偏斜引入完成后再次 ANALYZE，stats_version=2，缓存条目据此标记失效，
  进入渐进重编译窗口。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import Table


@dataclass(frozen=True)
class HistBucket:
    lo: int          # 闭区间下界（参数域整数）
    hi: int          # 闭区间上界
    row_count: int   # 桶内行数
    distinct: int    # 桶内不同 k 值数

    @property
    def width(self) -> int:
        return self.hi - self.lo + 1

    def avg_rows_per_key(self) -> float:
        """桶内均匀假设下，单个参数值的估计命中行数。"""
        return self.row_count / self.width


@dataclass
class Statistics:
    version: int
    n_rows: int
    k_min: int
    k_max: int          # 闭区间
    buckets: list[HistBucket] = field(default_factory=list)
    analyzed_at_step: int = 0
    label: str = ""

    def estimate_count(self, p: int) -> float:
        """统计对参数 p 的命中行数估计（桶内均匀）。"""
        for b in self.buckets:
            if b.lo <= p <= b.hi:
                return b.avg_rows_per_key()
        # 落在直方图外（理论上不会）：全局均匀兜底
        ndv = max(1, self.k_max - self.k_min + 1)
        return self.n_rows / ndv

    def scope_avg_count(self, lo: int, hi: int) -> float:
        """参数区间 [lo, hi] 内“每个参数值”的平均统计命中估计。

        计划缓存按区间复用时，一个区间条目服务该区间内所有参数，
        编译期用区间均值作为代表性选择性。
        """
        total_weighted = 0.0
        total_width = 0
        for b in self.buckets:
            overlap_lo = max(lo, b.lo)
            overlap_hi = min(hi, b.hi)
            if overlap_lo > overlap_hi:
                continue
            w = overlap_hi - overlap_lo + 1
            total_weighted += w * b.avg_rows_per_key()
            total_width += w
        if total_width == 0:
            ndv = max(1, self.k_max - self.k_min + 1)
            return self.n_rows / ndv
        return total_weighted / total_width

    def domain_avg_count(self) -> float:
        return self.n_rows / max(1, self.k_max - self.k_min + 1)


def analyze_table(table: Table, k_min: int, k_max: int,
                  bucket_width: int = 16, version: int = 1,
                  step: int = 0, label: str = "") -> Statistics:
    """从当前表构建等宽直方图统计。"""
    buckets: list[HistBucket] = []
    counts: dict[int, int] = {}
    for _row_id, k in table.rows:
        counts[k] = counts.get(k, 0) + 1
    lo = k_min
    while lo <= k_max:
        hi = min(k_max, lo + bucket_width - 1)
        row_count = sum(c for k, c in counts.items() if lo <= k <= hi)
        distinct = sum(1 for k in counts if lo <= k <= hi)
        buckets.append(HistBucket(lo=lo, hi=hi, row_count=row_count,
                                 distinct=distinct))
        lo = hi + 1
    return Statistics(
        version=version,
        n_rows=len(table.rows),
        k_min=k_min,
        k_max=k_max,
        buckets=buckets,
        analyzed_at_step=step,
        label=label,
    )
