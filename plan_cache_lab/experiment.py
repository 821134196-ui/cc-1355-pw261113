"""多策略对照实验：一次时间线回放，四个缓存策略共享同一数据世界。

策略：
- statement          按语句复用：缓存键仅 (stmt)，反馈是语句级混合聚合；
- range-fixed        按区间复用：固定 16 个等宽参数段，段内反馈隔离；
- range-adaptive     按区间复用 + 反馈驱动的段分裂 + 预算渐进重编译；
- range-adaptive-full 同 adaptive，但统计刷新后预算无限（立即全量重编译），
                     作为“渐进 vs 全量”的对照。

每个查询同时计算 oracle（两种计划的精确读量），用于核对读量下界与后悔值。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, asdict
from typing import Any, Optional

from .engine import QueryEngine, STMT_ID
from .feedback import FeedbackBus
from .model import (
    PLAN_FULL_SCAN, PLAN_INDEX_SCAN, exact_reading, oracle_choice,
)
from .scenario import (
    Scenario, World, build_scenario, param_class,
    DataEvent, QueryEvent, SWEEP_PARAMS,
)
from .sqlite_check import crosscheck_table

PHASE_ORDER = ["baseline"] + [f"skew-l{i}" for i in range(1, 6)] + ["refresh", "sweep"]

# 图表配色：取自 dataviz 校验过的参考分类色板（相邻序列对通过 CVD/正常视觉
# 分离闸门）；oracle 用中性灰虚线作参照；full 变体用紫色 + 虚线 secondary encoding。
POLICY_STYLE = {
    "oracle":              {"label": "Oracle 最优（逐参数精确读量）", "color": "#52514e", "dash": "5 4", "width": 1.6},
    "statement":           {"label": "按语句复用（单计划+语句级反馈）", "color": "#e34948", "dash": "", "width": 2.4},
    "range-fixed":         {"label": "按区间复用·固定16段", "color": "#eb6834", "dash": "", "width": 2.2},
    "range-adaptive":      {"label": "按区间复用·自适应分裂+渐进重编译", "color": "#2a78d6", "dash": "", "width": 2.6},
    "range-adaptive-full": {"label": "按区间自适应·统计后全量重编译", "color": "#6250d6", "dash": "6 3", "width": 2.0},
}


@dataclass
class PolicySpec:
    name: str
    key_mode: str
    adaptive: bool
    budget: int
    description: str


POLICY_SPECS: list[PolicySpec] = [
    PolicySpec("statement", "statement", False, 1,
               "缓存键=语句；一条语句一个计划；反馈为全参数混合聚合"),
    PolicySpec("range-fixed", "segment", False, 1,
               "缓存键=语句+固定等宽参数段；反馈按段隔离；统计后预算1条目/步渐进重编译"),
    PolicySpec("range-adaptive", "segment", True, 1,
               "固定段起步，段内计划偏好异质时按边界分裂；反馈按子段迁移；预算1/步"),
    PolicySpec("range-adaptive-full", "segment", True, 10**9,
               "同 adaptive，但统计刷新后一次性重编译全部失效条目"),
]

RECORD_FIELDS = [
    "qidx", "step_phase_index", "phase", "policy", "p", "param_class",
    "segment_id", "fixed_bucket", "scope_id", "cache_state", "chosen_plan",
    "oracle_cost_plan", "correct", "actual_rows",
    "chosen_raw_reads", "chosen_io_cost",
    "scan_raw", "index_raw", "scan_cost", "index_cost",
    "oracle_raw_best", "oracle_cost_best",
    "excess_raw", "cost_regret",
    "est_count", "rows_examined", "elapsed_us",
    "entries_resident", "cache_bytes", "recompiles_total", "splits_total",
    "stats_version", "data_epoch", "compile_reason",
]


def _phase_summary(rows: list[dict]) -> dict:
    n = len(rows)
    mismatches = sum(1 for r in rows if not r["correct"])
    return {
        "queries": n,
        "mismatches": mismatches,
        "cache_hit_fresh": sum(1 for r in rows if r["cache_state"] == "hit_fresh"),
        "cache_stale_served": sum(1 for r in rows if r["cache_state"] == "stale_served"),
        "cache_miss_compile": sum(1 for r in rows if r["cache_state"] == "miss_compile"),
        "full_scan_chosen": sum(1 for r in rows if r["chosen_plan"] == PLAN_FULL_SCAN),
        "index_scan_chosen": sum(1 for r in rows if r["chosen_plan"] == PLAN_INDEX_SCAN),
        "total_raw_reads": sum(r["chosen_raw_reads"] for r in rows),
        "total_io_cost": round(sum(r["chosen_io_cost"] for r in rows), 1),
        "oracle_raw_sum": sum(r["oracle_raw_best"] for r in rows),
        "oracle_cost_sum": round(sum(r["oracle_cost_best"] for r in rows), 1),
        "excess_raw": sum(r["excess_raw"] for r in rows),
        "cost_regret": round(sum(r["cost_regret"] for r in rows), 1),
        "avg_elapsed_us": round(sum(r["elapsed_us"] for r in rows) / max(1, n), 2),
    }


def _class_summary(rows: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for cls in ("hot", "mixed-bucket", "tail"):
        cr = [r for r in rows if r["param_class"] == cls]
        if not cr:
            continue
        out[cls] = {
            "queries": len(cr),
            "total_raw_reads": sum(r["chosen_raw_reads"] for r in cr),
            "oracle_raw_sum": sum(r["oracle_raw_best"] for r in cr),
            "excess_raw": sum(r["excess_raw"] for r in cr),
            "full_scan_share": round(
                sum(1 for r in cr if r["chosen_plan"] == PLAN_FULL_SCAN) / len(cr), 3),
            "avg_reads_per_query": round(
                sum(r["chosen_raw_reads"] for r in cr) / len(cr), 1),
            "oracle_avg_reads": round(
                sum(r["oracle_raw_best"] for r in cr) / len(cr), 1),
        }
    return out


def _param_breakdown(rows: list[dict], params: list[int]) -> list[dict]:
    out = []
    for p in params:
        cr = [r for r in rows if r["p"] == p]
        if not cr:
            continue
        out.append({
            "p": p,
            "param_class": param_class(p),
            "queries": len(cr),
            "avg_chosen_reads": round(
                sum(r["chosen_raw_reads"] for r in cr) / len(cr), 1),
            "avg_oracle_reads": round(
                sum(r["oracle_raw_best"] for r in cr) / len(cr), 1),
            "plan_shares": {
                PLAN_FULL_SCAN: round(
                    sum(1 for r in cr if r["chosen_plan"] == PLAN_FULL_SCAN)
                    / len(cr), 2),
                PLAN_INDEX_SCAN: round(
                    sum(1 for r in cr if r["chosen_plan"] == PLAN_INDEX_SCAN)
                    / len(cr), 2),
            },
        })
    return out


def run_experiment(scale: str = "full", seed: Optional[int] = None,
                   do_sqlite: bool = True) -> dict[str, Any]:
    scenario: Scenario = build_scenario(scale=scale, seed=seed)
    world = World()
    specs = {s.name: s for s in POLICY_SPECS}
    engines: dict[str, QueryEngine] = {}
    for spec in POLICY_SPECS:
        engines[spec.name] = QueryEngine(
            policy_name=spec.name, world=world,
            key_mode=spec.key_mode, adaptive=spec.adaptive,
            recompile_budget=spec.budget,
            k_min=0, k_max=255,
        )

    records: list[dict] = []
    qidx = 0
    phase_query_index: dict[str, int] = {}
    sqlite_report: Optional[dict] = None

    for ev in scenario.events:
        if isinstance(ev, DataEvent):
            if ev.kind == "bootstrap":
                world.load_initial(ev.keys, step=0)
            elif ev.kind == "replace":
                world.replace_table(ev.keys)
            elif ev.kind == "analyze":
                world.refresh_stats(step=qidx, label=ev.label)
                for eng in engines.values():
                    eng.on_stats_change(world.stats_version, qidx)
            continue

        # QueryEvent
        phase_local_idx = phase_query_index.get(ev.phase, 0)
        phase_query_index[ev.phase] = phase_local_idx + 1

        for eng in engines.values():
            eng.scheduler_tick(qidx)

        # ---- oracle（每个查询只算一次，与策略无关） ----
        m_scan = exact_reading(world.table, PLAN_FULL_SCAN, ev.p)
        m_index = exact_reading(world.table, PLAN_INDEX_SCAN, ev.p)
        if m_scan.io_cost <= m_index.io_cost:
            oracle_cost_plan = PLAN_FULL_SCAN
            oracle_cost_best = m_scan.io_cost
        else:
            oracle_cost_plan = PLAN_INDEX_SCAN
            oracle_cost_best = m_index.io_cost
        oracle_raw_best = min(m_scan.raw_reads, m_index.raw_reads)

        for spec in POLICY_SPECS:
            eng = engines[spec.name]
            tr = eng.execute(ev.p, ev.phase, qidx)
            row = {
                "qidx": qidx,
                "step_phase_index": phase_local_idx,
                "phase": ev.phase,
                "policy": spec.name,
                "p": ev.p,
                "param_class": param_class(ev.p),
                "segment_id": tr.segment_id,
                "fixed_bucket": tr.fixed_bucket,
                "scope_id": tr.scope_id,
                "cache_state": tr.cache_state,
                "chosen_plan": tr.chosen_plan,
                "oracle_cost_plan": oracle_cost_plan,
                "correct": bool(tr.correct),
                "actual_rows": tr.actual_rows,
                "chosen_raw_reads": tr.raw_reads,
                "chosen_io_cost": round(tr.io_cost, 2),
                "scan_raw": m_scan.raw_reads,
                "index_raw": m_index.raw_reads,
                "scan_cost": round(m_scan.io_cost, 2),
                "index_cost": round(m_index.io_cost, 2),
                "oracle_raw_best": oracle_raw_best,
                "oracle_cost_best": round(oracle_cost_best, 2),
                "excess_raw": tr.raw_reads - oracle_raw_best,
                "cost_regret": round(tr.io_cost - oracle_cost_best, 2),
                "est_count": tr.est_count,
                "rows_examined": tr.rows_examined,
                "elapsed_us": round(tr.elapsed_ns / 1000.0, 3),
                "entries_resident": tr.entries_resident,
                "cache_bytes": tr.cache_bytes,
                "recompiles_total": tr.recompiles_total,
                "splits_total": tr.splits_total,
                "stats_version": tr.stats_version,
                "data_epoch": tr.data_epoch,
                "compile_reason": tr.compile_reason,
            }
            records.append(row)
        qidx += 1

    # ---- SQLite 独立语义核对（最终表 + 全部探针 + 随机抽样） ----
    if do_sqlite:
        check_params = list(scenario.probe_params)
        rng_sample = []
        import random as _r
        r = _r.Random(scenario.config["seed"] + 7)
        all_p = list(range(0, 256))
        r.shuffle(all_p)
        check_params = sorted(set(check_params + all_p[:16]))
        sqlite_report = crosscheck_table(world.table, check_params)

    # ---- 聚合 ----
    policies_out: dict[str, Any] = {}
    for spec in POLICY_SPECS:
        rows = [r for r in records if r["policy"] == spec.name]
        eng = engines[spec.name]
        phase_summaries = {ph: _phase_summary(
            [r for r in rows if r["phase"] == ph])
            for ph in PHASE_ORDER if any(r["phase"] == ph for r in rows)}
        policies_out[spec.name] = {
            "spec": asdict(spec),
            "total": _phase_summary(rows),
            "phases": phase_summaries,
            "by_param_class": _class_summary(rows),
            "param_breakdown": _param_breakdown(
                rows, sorted(set(scenario.probe_params)
                             | {0, 1, 2, 3, 4, 8, 16, 64, 128, 200, 255})),
            "sweep_breakdown": _param_breakdown(
                [r for r in rows if r["phase"] == "sweep"],
                list(SWEEP_PARAMS),
            ),
            "cache": eng.cache.occupancy_snapshot(),
            "cache_entries": eng.cache.entries_view(),
            "feedback_bytes": eng.bus.approx_bytes(),
            "feedback_scopes": len(eng.bus.scope_ids()),
            "feedback_snapshot": eng.bus.snapshot(),
            "split_events": eng.segmenter.lineage() if hasattr(
                eng.segmenter, "lineage") else [],
            "leaf_segments": [
                {"sid": s.sid, "lo": s.lo, "hi": s.hi, "depth": s.depth,
                 "parent_sid": s.parent_sid}
                for s in eng.segmenter.leaf_segments()
            ] if hasattr(eng.segmenter, "leaf_segments") else [],
            "recompile_log": eng.cache.recompile_log,
            "drift_marks": eng.drift_marks,
            "split_count": eng.split_count,
            "scope_access_violations": _check_scope_isolation(eng),
        }

    total_queries = qidx
    all_correct = all(r["correct"] for r in records)
    config_out = {
        "initial_n": scenario.config["initial_n"],
        "baseline_queries": scenario.config["baseline_queries"],
        "ramp_queries_per_level": scenario.config["ramp_queries_per_level"],
        "progress_queries": scenario.config["progress_queries"],
        "tail_random_probes": scenario.config["tail_random_probes"],
        "seed": scenario.config["seed"],
        "ramp_levels": [
            {"n_rows": n, "hot_share": s, "hot_weights": list(w),
             "query_hot_prob": q}
            for (n, s, w, q) in scenario.config["ramp_levels"]
        ],
    }
    result = {
        "scenario_scale": scale,
        "seed": scenario.config["seed"],
        "config": config_out,
        "probe_params": scenario.probe_params,
        "total_rows_final": scenario.total_rows_final,
        "total_query_events": total_queries,
        "records": records,
        "policies": policies_out,
        "sqlite_check": sqlite_report,
        "all_results_correct": all_correct,
        "assertions": _build_assertions(policies_out, sqlite_report,
                                        all_correct),
    }
    return result


def _check_scope_isolation(eng: QueryEngine) -> int:
    """结构审计：引擎的所有反馈读取必须落在其键模式对应的作用域内。"""
    violations = 0
    expected_stmt_scope = f"stmt:{STMT_ID}"
    for _step, scope_id, _purpose in eng.bus.access_log:
        if eng.key_mode == "segment" and not scope_id.startswith("seg:"):
            violations += 1
        if eng.key_mode == "statement" and scope_id != expected_stmt_scope:
            violations += 1
    # 总线中语句策略也不应出现任何 seg: 作用域
    if eng.key_mode == "statement":
        violations += sum(1 for sid in eng.bus.scope_ids()
                          if sid.startswith("seg:"))
    return violations


def _build_assertions(policies: dict, sqlite_report: Optional[dict],
                      all_correct: bool) -> dict:
    st = policies["statement"]["total"]
    rf = policies["range-fixed"]["total"]
    ra_pol = policies["range-adaptive"]
    ra = ra_pol["total"]
    raf = policies["range-adaptive-full"]["total"]
    return {
        "all_query_results_match_reference": all_correct,
        "sqlite_crosscheck_ok": bool(sqlite_report and sqlite_report["ok"]),
        "statement_mismatches": st["mismatches"],
        "range_adaptive_mismatches": ra["mismatches"],
        "range_adaptive_reads_lt_statement":
            ra["total_raw_reads"] < st["total_raw_reads"],
        "range_fixed_reads_lt_statement":
            rf["total_raw_reads"] < st["total_raw_reads"],
        "range_adaptive_cost_regret_lt_statement":
            ra["cost_regret"] < st["cost_regret"],
        "range_adaptive_cache_entries_gt_statement":
            ra_pol["cache"]["entries"] > policies["statement"]["cache"]["entries"],
        "range_adaptive_split_happened": ra_pol["split_count"] > 0,
        "progressive_window_has_stale_served":
            policies["range-adaptive"]["phases"].get("refresh", {})
            .get("cache_stale_served", 0) > 0,
        "full_recompile_has_no_stale_served":
            policies["range-adaptive-full"]["phases"].get("refresh", {})
            .get("cache_stale_served", 0) == 0,
        "read_totals": {
            "statement": st["total_raw_reads"],
            "range-fixed": rf["total_raw_reads"],
            "range-adaptive": ra["total_raw_reads"],
            "range-adaptive-full": raf["total_raw_reads"],
            "oracle": st["oracle_raw_sum"],
        },
    }


def export_summary_json(result: dict) -> dict:
    """去掉逐查询大记录后的可序列化摘要。"""
    return {k: v for k, v in result.items() if k != "records"}
