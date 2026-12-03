"""参数段反馈串用的最小复现实验（contamination demo）。

用一张 2000 行的小表构造两个密度极端的参数：
- D=0：1200 行（60%，全表打乱散布）-> 精确读量下 full_scan 优于 index；
- S=15：仅 3 行 -> index 远优于 full_scan；
其余 797 行均匀填充。统计故意停留在“均匀 20 行/键”的旧版本（统计未更新）。

脚本化查询序列：先稀疏 S（预热出 index 计划与稀疏反馈），再密集 D
（共享缓存被迫先用旧 index，反馈累积后把作用域计划翻成 scan），
最后再访 S —— 观察各复用粒度在第三段的表现：
- statement：唯一计划已被 D 段反馈翻成 scan，S 段被迫全表扫描（串用）；
- range-fixed：D 与 S 同属初始段 seg-00=[0,15]，段级混合反馈同样把整段
  翻成 scan，S 被拖累（固定区间在段内异质时仍会错用）；
- range-adaptive：检测到段内计划偏好翻转，把 seg-00 拆成 [0,7] 与
  [8,15]，D、S 各用各的计划与反馈，S 仍走索引（隔离生效）。

该模块同时被单元测试调用，是“不把一个参数段的反馈错用到另一个参数段”
的可执行证据。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from .engine import QueryEngine, STMT_ID
from .model import Table, PLAN_FULL_SCAN, PLAN_INDEX_SCAN, exact_reading
from .stats import HistBucket, Statistics

DENSE_P = 0
SPARSE_P = 15
N_ROWS = 2000
DENSE_COUNT = 1200
SPARSE_COUNT = 3
K_MAX = 99
INITIAL_WIDTH = 16

SEQUENCE = (
    [SPARSE_P] * 10 +
    [DENSE_P] * 14 +
    [SPARSE_P] * 10
)
PHASE_OF = (["sparse-first"] * 10 +
            ["dense-entry"] * 14 +
            ["sparse-revisit"] * 10)


@dataclass
class MiniWorld:
    table: Table
    stats: Statistics
    data_epoch: int = 0

    @property
    def stats_version(self) -> int:
        return self.stats.version


def build_contamination_world(seed: int = 42) -> MiniWorld:
    rng = random.Random(seed)
    keys: list[int] = [DENSE_P] * DENSE_COUNT + [SPARSE_P] * SPARSE_COUNT
    filler = [k for k in range(0, K_MAX + 1) if k not in (DENSE_P, SPARSE_P)]
    keys.extend(rng.choice(filler) for _ in range(N_ROWS - DENSE_COUNT - SPARSE_COUNT))
    rng.shuffle(keys)
    rows = [(i + 1, k) for i, k in enumerate(keys)]
    table = Table(rows)
    # 陈旧统计：把整个域当成一个均匀桶（2000 行 / 100 键 = 20 行/键）
    stale_stats = Statistics(
        version=1, n_rows=N_ROWS, k_min=0, k_max=K_MAX,
        buckets=[HistBucket(lo=0, hi=K_MAX, row_count=N_ROWS, distinct=100)],
        analyzed_at_step=0, label="stale-uniform",
    )
    return MiniWorld(table=table, stats=stale_stats)


def _run_engine(name: str, world: MiniWorld, key_mode: str,
                adaptive: bool) -> dict[str, Any]:
    eng = QueryEngine(
        policy_name=name, world=world, key_mode=key_mode, adaptive=adaptive,
        recompile_budget=10**9, max_cache_entries=64,
        k_min=0, k_max=K_MAX, initial_width=INITIAL_WIDTH,
        split_min_params=2,   # 最小复现只有稠密/稀疏两个参数值
    )
    traces = []
    for step, (p, phase) in enumerate(zip(SEQUENCE, PHASE_OF)):
        eng.scheduler_tick(step)
        tr = eng.execute(p, phase, step)
        traces.append(tr)

    # oracle 精确读量（同一表，逐参数）
    oracle = {p: min(
        exact_reading(world.table, PLAN_FULL_SCAN, p).raw_reads,
        exact_reading(world.table, PLAN_INDEX_SCAN, p).raw_reads,
    ) for p in (DENSE_P, SPARSE_P)}

    def phase_agg(phase: str) -> dict:
        ts = [t for t, ph in zip(traces, PHASE_OF) if ph == phase]
        return {
            "queries": len(ts),
            "plans": {
                PLAN_FULL_SCAN: sum(1 for t in ts if t.chosen_plan == PLAN_FULL_SCAN),
                PLAN_INDEX_SCAN: sum(1 for t in ts if t.chosen_plan == PLAN_INDEX_SCAN),
            },
            "reads": sum(t.raw_reads for t in ts),
            "oracle_reads": sum(oracle[t.p] for t in ts),
            "excess": sum(t.raw_reads - oracle[t.p] for t in ts),
        }

    revisit = [t for t, ph in zip(traces, PHASE_OF) if ph == "sparse-revisit"]
    return {
        "name": name,
        "key_mode": key_mode,
        "adaptive": adaptive,
        "phases": {ph: phase_agg(ph) for ph in
                   ("sparse-first", "dense-entry", "sparse-revisit")},
        "revisit_plans": [t.chosen_plan for t in revisit],
        "revisit_segment_ids": [t.segment_id for t in revisit],
        "revisit_reads": sum(t.raw_reads for t in revisit),
        "revisit_oracle": sum(oracle[SPARSE_P] for _ in revisit),
        "total_reads": sum(t.raw_reads for t in traces),
        "total_oracle": sum(oracle[t.p] for t in traces),
        "splits": eng.segmenter.lineage(),
        "recompile_log": eng.cache.recompile_log,
        "final_cache": eng.cache.entries_view(),
        "traces": traces,
        "engine": eng,
    }


def run_contamination_demo() -> dict[str, Any]:
    """三个策略共用同一张迷你表与同一条脚本序列（各自独立引擎/缓存/反馈）。"""
    world = build_contamination_world()
    # 先记录 oracle 计划事实，便于报告引用
    m_dense_scan = exact_reading(world.table, PLAN_FULL_SCAN, DENSE_P)
    m_dense_idx = exact_reading(world.table, PLAN_INDEX_SCAN, DENSE_P)
    m_sparse_scan = exact_reading(world.table, PLAN_FULL_SCAN, SPARSE_P)
    m_sparse_idx = exact_reading(world.table, PLAN_INDEX_SCAN, SPARSE_P)
    facts = {
        "n_rows": N_ROWS,
        "heap_pages": world.table.heap_page_count,
        "dense_p": DENSE_P,
        "dense_count": DENSE_COUNT,
        "dense_scan_reads": m_dense_scan.raw_reads,
        "dense_index_reads": m_dense_idx.raw_reads,
        "dense_oracle_plan": PLAN_FULL_SCAN
            if m_dense_scan.raw_reads <= m_dense_idx.raw_reads else PLAN_INDEX_SCAN,
        "sparse_p": SPARSE_P,
        "sparse_count": SPARSE_COUNT,
        "sparse_scan_reads": m_sparse_scan.raw_reads,
        "sparse_index_reads": m_sparse_idx.raw_reads,
        "sparse_oracle_plan": PLAN_FULL_SCAN
            if m_sparse_scan.raw_reads <= m_sparse_idx.raw_reads else PLAN_INDEX_SCAN,
        "sequence": SEQUENCE,
    }
    results = {
        "statement": _run_engine("statement", build_contamination_world(),
                                 "statement", False),
        "range-fixed": _run_engine("range-fixed", build_contamination_world(),
                                   "segment", False),
        "range-adaptive": _run_engine("range-adaptive", build_contamination_world(),
                                      "segment", True),
    }
    # 注意：每个引擎使用独立但同种子重建的同构世界，数据完全一致。
    return {"facts": facts, "results": results}


if __name__ == "__main__":
    import json
    demo = run_contamination_demo()
    print(json.dumps({
        "facts": demo["facts"],
        **{k: {kk: vv for kk, vv in v.items() if kk not in ("traces",)}
           for k, v in demo["results"].items()},
    }, ensure_ascii=False, indent=2, default=str))
