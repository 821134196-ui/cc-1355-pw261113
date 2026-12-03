"""物理层：页式堆表、二级索引、读量计量与两种访问计划。

这是一个确定性的“迷你存储引擎”：
- 堆表按固定行数打包成页（ROWS_PER_PAGE），顺序扫描逐页读取；
- 索引是按 (k, rowid) 排序的真实二级索引，索引项打包成索引叶页
  （INDEX_ENTRIES_PER_PAGE），等值查找定位连续切片；
- 每次执行用一个 ReadMeter 精确统计页读：顺序堆页、经索引随机回表的
  堆页（同一次执行内同页只计一次，等价于查询内缓冲池命中）、索引页。

代价模型中随机回表页的 I/O 权重高于顺序页（RANDOM_IO_WEIGHT），
这正是“稀疏值走索引、密集值全表扫描更快”的 crossover 来源。
所有读量都是对真实页结构的精确计数，不是估算。
"""

from __future__ import annotations

import bisect
import math
import time
from dataclasses import dataclass, field
from typing import Optional

# ---- 存储与代价常量（实验台的“硬件/引擎”参数，报告中公开） -----------------
ROWS_PER_PAGE = 64          # 每个堆页容纳的行数（模拟定长行）
INDEX_ENTRIES_PER_PAGE = 128  # 每个索引叶页容纳的索引项
INDEX_SEEK_READS = 3       # 一次等值索引查找的 B-tree traversal 读（根+中间+叶定位）
# 实验台的优化目标就是题目要求核对的“读量”：一次逻辑页读计 1 个读单位，
# 顺序堆页 / 随机回表堆页 / 索引页同权。ReadMeter 仍分别记录三类页，
# 如需研究随机 I/O 惩罚，可把 RANDOM_IO_WEIGHT 调大（代价公式同构）。
SEQ_IO_WEIGHT = 1.0        # 顺序堆页读代价权重
RANDOM_IO_WEIGHT = 1.0     # 索引回表堆页读代价权重（逻辑读口径）
INDEX_PAGE_WEIGHT = 1.0    # 索引页读代价权重

PLAN_FULL_SCAN = "full_scan"
PLAN_INDEX_SCAN = "index_scan"
PLAN_KINDS = (PLAN_FULL_SCAN, PLAN_INDEX_SCAN)


@dataclass
class ReadMeter:
    """一次查询执行内的页读计量（查询内同页去重）。"""

    seq_heap_pages: int = 0
    random_heap_pages: int = 0
    index_pages: int = 0
    _heap_seen: set[int] = field(default_factory=set)

    def read_sequential_heap_page(self, pid: int) -> None:
        self.seq_heap_pages += 1

    def read_index_page(self, count: int = 1) -> None:
        self.index_pages += count

    def read_index_heap_page(self, pid: int) -> bool:
        """经索引读取堆页；返回 True 表示本次执行首次读到该页（计一次 I/O）。"""
        if pid in self._heap_seen:
            return False
        self._heap_seen.add(pid)
        self.random_heap_pages += 1
        return True

    @property
    def raw_reads(self) -> int:
        """总页读量（题目要求核对的“读量”）。"""
        return self.seq_heap_pages + self.random_heap_pages + self.index_pages

    @property
    def io_cost(self) -> float:
        """加权 I/O 代价（优化器选择计划的依据）。"""
        return (
            self.seq_heap_pages * SEQ_IO_WEIGHT
            + self.random_heap_pages * RANDOM_IO_WEIGHT
            + self.index_pages * INDEX_PAGE_WEIGHT
        )


@dataclass
class ExecOutcome:
    plan: str
    ids: list[int]
    meter: ReadMeter
    rows_examined: int
    elapsed_ns: int

    @property
    def raw_reads(self) -> int:
        return self.meter.raw_reads

    @property
    def io_cost(self) -> float:
        return self.meter.io_cost


class Index:
    """k 列上的二级索引：有序 (k, row_position) 项 + 叶页打包模型。

    row_position 是行在 Table.rows 中的下标，对应堆页
    ``row_position // ROWS_PER_PAGE``。
    """

    def __init__(self, rows: list[tuple[int, int]],
                 entries_per_page: int = INDEX_ENTRIES_PER_PAGE):
        self.entries: list[tuple[int, int]] = sorted(
            (k, pos) for pos, (_row_id, k) in enumerate(rows)
        )
        self.keys: list[int] = [e[0] for e in self.entries]
        self.ipp = entries_per_page

    def eq_slice(self, p: int) -> tuple[int, int]:
        """返回 k == p 的索引项在有序数组中的半开区间 [lo, hi)。"""
        lo = bisect.bisect_left(self.keys, p)
        hi = bisect.bisect_right(self.keys, p)
        return lo, hi

    def leaf_pages(self, lo: int, hi: int) -> int:
        """切片覆盖的索引叶页数（至少 0）。"""
        if hi <= lo:
            return 0
        first = lo // self.ipp
        last = (hi - 1) // self.ipp
        return last - first + 1

    def lookup_ids(self, rows: list[tuple[int, int]], p: int) -> list[int]:
        """索引语义下的结果（按 row_position 顺序，即主键/插入顺序）。"""
        lo, hi = self.eq_slice(p)
        return [rows[pos][0] for _k, pos in self.entries[lo:hi]]

    def distinct_heap_pages(self, p: int, rpp: int = ROWS_PER_PAGE) -> int:
        """该等值查询回表会触及的不同堆页数量（精确）。"""
        lo, hi = self.eq_slice(p)
        pages = {pos // rpp for _k, pos in self.entries[lo:hi]}
        return len(pages)


class Table:
    """页式堆表。rows 为 [(id, k), ...]，id 即主键。"""

    def __init__(self, rows: list[tuple[int, int]],
                 rows_per_page: int = ROWS_PER_PAGE):
        self.rows: list[tuple[int, int]] = list(rows)
        self.rpp = rows_per_page
        self.heap_page_count = (
            (len(self.rows) + self.rpp - 1) // self.rpp if self.rows else 0
        )
        self.index = Index(self.rows)

    def reference_select(self, p: int) -> list[int]:
        """暴力全表扫描的 ground truth（小表测试 / 正确性对照用）。"""
        return [row_id for row_id, k in self.rows if k == p]

    # ---- 计划执行 -------------------------------------------------------
    def execute_full_scan(self, p: int, meter: Optional[ReadMeter] = None,
                          timed: bool = True) -> ExecOutcome:
        meter = meter or ReadMeter()
        t0 = time.perf_counter_ns() if timed else 0
        ids: list[int] = []
        examined = 0
        n = len(self.rows)
        for pid in range(self.heap_page_count):
            meter.read_sequential_heap_page(pid)
            start = pid * self.rpp
            end = min(start + self.rpp, n)
            for row_id, k in self.rows[start:end]:
                examined += 1
                if k == p:
                    ids.append(row_id)
        elapsed = time.perf_counter_ns() - t0 if timed else 0
        return ExecOutcome(PLAN_FULL_SCAN, ids, meter, examined, elapsed)

    def execute_index_scan(self, p: int, meter: Optional[ReadMeter] = None,
                           timed: bool = True) -> ExecOutcome:
        meter = meter or ReadMeter()
        t0 = time.perf_counter_ns() if timed else 0
        meter.read_index_page(INDEX_SEEK_READS)
        lo, hi = self.index.eq_slice(p)
        meter.read_index_page(self.index.leaf_pages(lo, hi))
        ids: list[int] = []
        for _k, pos in self.index.entries[lo:hi]:
            row_id, _k2 = self.rows[pos]
            meter.read_index_heap_page(pos // self.rpp)
            ids.append(row_id)
        elapsed = time.perf_counter_ns() - t0 if timed else 0
        return ExecOutcome(PLAN_INDEX_SCAN, ids, meter, hi - lo, elapsed)

    def execute(self, plan: str, p: int,
                meter: Optional[ReadMeter] = None) -> ExecOutcome:
        if plan == PLAN_FULL_SCAN:
            return self.execute_full_scan(p, meter)
        if plan == PLAN_INDEX_SCAN:
            return self.execute_index_scan(p, meter)
        raise ValueError(f"unknown plan: {plan!r}")


# ---- 不经执行的精确代价测算（评估器 / oracle 用） ---------------------------

def exact_reading(table: Table, plan: str, p: int) -> ReadMeter:
    """按真实页结构计算某计划对参数 p 的精确读量（不产出结果行）。"""
    meter = ReadMeter()
    if plan == PLAN_FULL_SCAN:
        meter.seq_heap_pages = table.heap_page_count
        return meter
    if plan == PLAN_INDEX_SCAN:
        lo, hi = table.index.eq_slice(p)
        meter.index_pages = INDEX_SEEK_READS + table.index.leaf_pages(lo, hi)
        meter.random_heap_pages = table.index.distinct_heap_pages(p, table.rpp)
        return meter
    raise ValueError(f"unknown plan: {plan!r}")


def oracle_choice(table: Table, p: int,
                  metric: str = "cost") -> tuple[str, ReadMeter, ReadMeter]:
    """返回该参数下的最优计划与两个计划的精确计量。

    metric='cost' 按加权 I/O 代价选（优化器目标）；
    metric='reads' 按原始页读量选（读量下界对照）。
    """
    m_scan = exact_reading(table, PLAN_FULL_SCAN, p)
    m_index = exact_reading(table, PLAN_INDEX_SCAN, p)
    if metric == "cost":
        scan_better = m_scan.io_cost <= m_index.io_cost
    elif metric == "reads":
        scan_better = m_scan.raw_reads <= m_index.raw_reads
    else:
        raise ValueError(metric)
    best = PLAN_FULL_SCAN if scan_better else PLAN_INDEX_SCAN
    return best, m_scan, m_index


# ---- 优化器用的代价估算公式（与精确模型同构，输入是估计行数） ---------------

def estimate_reading(plan: str, est_count: float, n_rows: int,
                     heap_pages: int) -> ReadMeter:
    """用估计命中行数估算计划读量/代价。

    索引回表触及的不同堆页数用“球投入盒”期望公式：
    H * (1 - (1 - 1/H)^c)，假设命中行在堆中均匀散布；
    实际执行以精确页集合计量，反馈通道负责纠正估计偏差。
    """
    meter = ReadMeter()
    if plan == PLAN_FULL_SCAN:
        meter.seq_heap_pages = heap_pages
        return meter
    c = max(0.0, float(est_count))
    leaf = math.ceil(c / INDEX_ENTRIES_PER_PAGE) if c > 0 else 0
    meter.index_pages = INDEX_SEEK_READS + leaf
    if c > 0 and heap_pages > 0:
        meter.random_heap_pages = int(round(
            heap_pages * (1.0 - (1.0 - 1.0 / heap_pages) ** c)
        ))
    return meter
